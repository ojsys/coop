"""
The rules that decide whether a movement of money looks suspicious.

Each rule looks at one :class:`Movement` and returns zero or more
:class:`Finding`. Nothing here writes to the database or sends anything; that
is ``risk.services``. Kept apart so a rule can be read, and tested, on its own.

The thresholds are in naira and read from ``settings.RISK`` (see
``limits()``), so the platform can tune them per deployment without a code
change. The defaults are deliberately cautious for a typical Nigerian
cooperative; the share-of-funds rules scale with the society's size so a large
society is not drowned in alerts and a small one is not left unwatched.
"""
from __future__ import annotations

import contextvars
import re
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

HIGH, MEDIUM, LOW = "high", "medium", "low"
_RANK = {HIGH: 3, MEDIUM: 2, LOW: 1}

DEFAULT_LIMITS = {
    # A loan or withdrawal at or over this is reported to the platform.
    "LARGE_AMOUNT": Decimal("500000"),
    # ...and at or over this it is held until the platform releases it.
    "HOLD_AMOUNT": Decimal("2000000"),
    # Money leaving with no loan or withdrawal behind it (the society emptying
    # its own wallet, an internal transfer, a reversed contribution). Held.
    "UNLINKED_AMOUNT": Decimal("250000"),
    # One movement taking this share of everything members have saved.
    "SHARE_OF_FUNDS": Decimal("0.20"),
    # Everything that left in 24 hours, as a share of member funds. Held.
    "VELOCITY_SHARE": Decimal("0.30"),
    # The share rules stay quiet below these, so a society that has only just
    # started recording savings is not flagged for its first ordinary loan.
    "SHARE_MIN_FUNDS": Decimal("500000"),
    "SHARE_MIN_AMOUNT": Decimal("100000"),
    # Payouts to an account changed this recently. Held when an officer made
    # the change; reported when the member changed it themselves.
    "FRESH_MEMBER_BANK_HOURS": 48,
    # A wallet withdrawal to a collection account changed this recently. Held.
    "FRESH_COOP_BANK_HOURS": 72,
    # Large money to someone who joined this recently.
    "NEW_MEMBER_DAYS": 30,
    "NEW_MEMBER_AMOUNT": Decimal("100000"),
    # A sole Secretary approving their own request over this is held.
    "SELF_APPROVAL_LIMIT": Decimal("250000"),
    # Witnesses: loans and withdrawals at or over this are shown to members.
    "WITNESS_AMOUNT": Decimal("500000"),
    "WITNESS_COUNT": 5,
    "WITNESS_WINDOW_HOURS": 24,
    # A member is not asked again within this many days.
    "WITNESS_REST_DAYS": 30,
}


def limits() -> dict:
    """The thresholds in force: the defaults, overridden by ``settings.RISK``."""
    merged = dict(DEFAULT_LIMITS)
    for key, value in (getattr(settings, "RISK", None) or {}).items():
        default = DEFAULT_LIMITS.get(key)
        merged[key] = (Decimal(str(value)) if isinstance(default, Decimal)
                       else value)
    return merged


def limit(name):
    return limits()[name]


# Set by approvals.decide_request while it executes a request its own maker
# approved (the sole-Secretary exception), so the payout it triggers knows
# nobody else looked at it. A context variable rather than a parameter: the
# payout sits three calls down, behind loans and savings code that has no
# business knowing about approvals.
self_approved = contextvars.ContextVar("risk_self_approved", default=False)
# Set while any approvals-queue request executes: the money it moves was
# checked by a second officer (or, with self_approved, by nobody but the maker).
via_approvals = contextvars.ContextVar("risk_via_approvals", default=False)


@dataclass
class Finding:
    rule: str
    severity: str
    message: str

    def as_dict(self) -> dict:
        return {"rule": self.rule, "severity": self.severity,
                "message": self.message}


@dataclass
class Movement:
    """Money that is about to leave, or has just moved inside the books."""

    cooperative: object
    subject_kind: str
    subject_id: int | None
    amount: Decimal
    summary: str
    # Tied to a member's own request — a loan or a savings withdrawal. Money
    # moving without one is what the platform most wants to hear about.
    linked: bool
    # Whether the money is still here, so a hold can stop it.
    can_hold: bool = True
    beneficiary: object = None  # Membership
    destination_account_no: str = ""
    destination_bank_code: str = ""
    # Whose name the destination account should be in, for the name check.
    expected_name: str = ""
    actor: object = None
    # A loan payout: the loan, for the single-officer check.
    loan: object = None
    extra: dict = field(default_factory=dict)


def worst(findings) -> str | None:
    if not findings:
        return None
    return max((f.severity for f in findings), key=_RANK.__getitem__)


def _money(value) -> str:
    return f"₦{Decimal(value):,.2f}"


def member_funds(cooperative) -> Decimal:
    from ledger.models import Account
    from ledger.services import account_balance

    account = Account.all_objects.filter(cooperative=cooperative,
                                         code="2000").first()
    return account_balance(account) if account else Decimal("0")


def outflow_since(cooperative, since, *, exclude=None) -> Decimal:
    """Money that left the society after ``since``: payouts not undone, and
    savings withdrawals posted. ``exclude`` is the (kind, id) being screened,
    whose row may already exist and must not be counted twice."""
    from django.db.models import Sum

    from payments.models import Payout
    from savings.models import Withdrawal

    payouts = (Payout.all_objects
               .filter(cooperative=cooperative, created_at__gte=since)
               .exclude(status__in=[Payout.Status.FAILED,
                                    Payout.Status.REVERSED]))
    withdrawals = Withdrawal.all_objects.filter(cooperative=cooperative,
                                                paid_at__gte=since)
    if exclude and exclude[0] == "payout":
        payouts = payouts.exclude(pk=exclude[1])
    if exclude and exclude[0] == "withdrawal":
        withdrawals = withdrawals.exclude(pk=exclude[1])
    paid = payouts.aggregate(s=Sum("amount"))["s"] or Decimal("0")
    withdrawn = withdrawals.aggregate(s=Sum("amount"))["s"] or Decimal("0")
    return paid + withdrawn


# ── The rules ───────────────────────────────────────────────────────────────
def rule_amount(m: Movement, lim: dict) -> list[Finding]:
    if m.linked:
        if m.amount >= lim["HOLD_AMOUNT"]:
            return [Finding("very_large_amount", HIGH,
                            f"{_money(m.amount)} is at or over the "
                            f"{_money(lim['HOLD_AMOUNT'])} hold limit.")]
        if m.amount >= lim["LARGE_AMOUNT"]:
            return [Finding("large_amount", MEDIUM,
                            f"{_money(m.amount)} is at or over the "
                            f"{_money(lim['LARGE_AMOUNT'])} reporting limit.")]
        return []
    if m.amount >= lim["UNLINKED_AMOUNT"]:
        return [Finding("unlinked_outflow", HIGH,
                        f"{_money(m.amount)} moved with no member loan or "
                        f"withdrawal behind it.")]
    return []


def rule_share_of_funds(m: Movement, lim: dict) -> list[Finding]:
    funds = member_funds(m.cooperative)
    if funds < lim["SHARE_MIN_FUNDS"] or m.amount < lim["SHARE_MIN_AMOUNT"]:
        return []
    out = []
    share = m.amount / funds
    if share >= lim["SHARE_OF_FUNDS"]:
        out.append(Finding(
            "share_of_funds", MEDIUM if m.linked else HIGH,
            f"{_money(m.amount)} is {share:.0%} of the {_money(funds)} "
            f"members have saved."))

    day = outflow_since(m.cooperative, timezone.now() - timedelta(hours=24),
                        exclude=(m.subject_kind, m.subject_id))
    total = day + m.amount
    if total / funds >= lim["VELOCITY_SHARE"]:
        out.append(Finding(
            "velocity", HIGH,
            f"{_money(total)} has left in 24 hours including this — "
            f"{total / funds:.0%} of member funds."))
    return out


def rule_fresh_destination(m: Movement, lim: dict) -> list[Finding]:
    now = timezone.now()
    b = m.beneficiary
    if (b is not None and m.destination_account_no
            and getattr(b, "bank_changed_at", None)
            and m.destination_account_no == b.bank_account_no):
        hours = lim["FRESH_MEMBER_BANK_HOURS"]
        if b.bank_changed_at >= now - timedelta(hours=hours):
            by_member = b.bank_changed_by_id == b.user_id
            return [Finding(
                "fresh_destination", MEDIUM if by_member else HIGH,
                f"The account being paid was changed "
                f"{'by the member' if by_member else 'by an officer'} less "
                f"than {hours} hours ago.")]

    if m.subject_kind == "payout" and m.extra.get("wallet_withdrawal"):
        from tenants.models import BankDetailChange

        hours = lim["FRESH_COOP_BANK_HOURS"]
        changed = BankDetailChange.all_objects.filter(
            cooperative=m.cooperative, applied_at__gte=now - timedelta(
                hours=hours)).exists()
        if changed:
            return [Finding(
                "fresh_destination", HIGH,
                f"The society's collection account was changed less than "
                f"{hours} hours ago, and this sends the wallet to it.")]
    return []


def rule_shared_account(m: Movement, lim: dict) -> list[Finding]:
    """Several members paid into one account is how ghost members look."""
    from accounts.models import Membership

    if not (m.destination_account_no and m.beneficiary is not None):
        return []
    others = (Membership.all_objects
              .filter(cooperative=m.cooperative,
                      bank_account_no=m.destination_account_no)
              .exclude(pk=m.beneficiary.pk)
              .select_related("user", "role"))
    others = list(others[:5])
    if not others:
        return []
    names = ", ".join(
        f"{o.member_no}{' (officer)' if o.role and o.role.is_officer else ''}"
        for o in others)
    return [Finding("shared_account", HIGH,
                    f"Account {m.destination_account_no} is also on file for "
                    f"{names}.")]


def rule_new_member(m: Movement, lim: dict) -> list[Finding]:
    b = m.beneficiary
    if b is None or m.amount < lim["NEW_MEMBER_AMOUNT"]:
        return []
    days = lim["NEW_MEMBER_DAYS"]
    added = b.created_at
    if added and added >= timezone.now() - timedelta(days=days):
        return [Finding("new_member", MEDIUM,
                        f"{_money(m.amount)} to someone added to the register "
                        f"less than {days} days ago.")]
    return []


def rule_officer_benefits(m: Movement, lim: dict) -> list[Finding]:
    out = []
    b, actor = m.beneficiary, m.actor
    if b is not None and actor is not None and b.user_id == getattr(
            actor, "id", None):
        out.append(Finding("pays_self", MEDIUM,
                           "The officer who released this money is the person "
                           "receiving it."))
    if self_approved.get() and m.amount >= lim["SELF_APPROVAL_LIMIT"]:
        out.append(Finding(
            "self_approved", HIGH,
            f"Approved by the society's only officer on their own request, "
            f"over the {_money(lim['SELF_APPROVAL_LIMIT'])} limit for that."))
    loan = m.loan
    if (loan is not None and m.amount >= lim["LARGE_AMOUNT"]
            and not via_approvals.get()):
        from approvals.models import ApprovalRequest

        # Approved through the queue earlier, and only paid now.
        checked = ApprovalRequest.all_objects.filter(
            cooperative=m.cooperative, object_id=loan.id,
            action=ApprovalRequest.Action.LOAN_APPROVE,
            status=ApprovalRequest.Status.APPROVED).exists()
        if not checked:
            out.append(Finding(
                "single_officer", MEDIUM,
                "Approved by one officer directly, not through the approvals "
                "queue."))
    return out


def _name_tokens(name: str) -> set[str]:
    return {t for t in re.split(r"[^a-z]+", (name or "").lower()) if len(t) >= 3}


def rule_name_mismatch(m: Movement, lim: dict) -> list[Finding]:
    """Ask the bank whose account it is. Advisory: no answer, no finding."""
    if not (m.destination_account_no and m.destination_bank_code
            and m.expected_name):
        return []
    from payments.providers import get_provider

    try:
        holder = get_provider("paystack").resolve_account(
            account_number=m.destination_account_no,
            bank_code=m.destination_bank_code)
    except Exception:  # noqa: BLE001 — a name check never blocks a payout
        return []
    if not holder:
        return []
    if _name_tokens(holder) & _name_tokens(m.expected_name):
        return []
    return [Finding("name_mismatch", HIGH,
                    f"The bank says account {m.destination_account_no} belongs "
                    f"to “{holder}”, not “{m.expected_name}”.")]


RULES = (rule_amount, rule_share_of_funds, rule_fresh_destination,
         rule_shared_account, rule_new_member, rule_officer_benefits,
         rule_name_mismatch)


def evaluate(m: Movement) -> list[Finding]:
    lim = limits()
    findings = []
    for rule in RULES:
        findings.extend(rule(m, lim))
    findings.sort(key=lambda f: _RANK[f.severity], reverse=True)
    return findings
