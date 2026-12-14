"""
Screening money as it moves, holding what looks wrong, and the platform's
decision on what was held.

The entry point for callers is :func:`screen`. It runs the rules, and when any
fire it records a :class:`RiskAlert` and tells the platform owners. A *high*
finding on money that has not left yet makes the alert ``HELD``: the caller
sees ``alert.is_held`` and stops short of sending the money.

The platform then decides, with :func:`release`, :func:`block` or
:func:`dismiss`. Releasing hands back to the owning app (payments, savings,
loans) to finish what it started; blocking asks it to undo.

:func:`blocking_reason` is the gate every money path checks first: a held
alert, or a witness window still open, stops a loan or a withdrawal going
anywhere until it is resolved.
"""
from __future__ import annotations

import logging

from django.db import transaction
from django.utils import timezone

from risk.models import RiskAlert, Subject
from risk.rules import HIGH, Movement, evaluate, worst

logger = logging.getLogger(__name__)


class RiskError(Exception):
    """A platform decision on an alert could not be carried out."""


def screen(movement: Movement) -> RiskAlert | None:
    """Run the rules over ``movement``. Returns the alert, or None if clean."""
    findings = evaluate(movement)
    if not findings:
        return None
    severity = worst(findings)
    held = severity == HIGH and movement.can_hold
    alert = RiskAlert.all_objects.create(
        cooperative=movement.cooperative,
        subject_kind=movement.subject_kind,
        subject_id=movement.subject_id or 0,
        amount=movement.amount,
        summary=movement.summary[:255],
        severity=severity,
        findings=[f.as_dict() for f in findings],
        status=RiskAlert.Status.HELD if held else RiskAlert.Status.OPEN,
        actor=movement.actor if getattr(movement.actor, "pk", None) else None,
    )
    from audit.services import record_action

    record_action(
        cooperative=movement.cooperative, actor=None, actor_label="System",
        action="risk.held" if held else "risk.flagged", entity=alert,
        after={"severity": severity, "amount": str(movement.amount),
               "rules": [f.rule for f in findings]},
    )
    transaction.on_commit(lambda: notify_platform(alert))
    if held:
        transaction.on_commit(lambda: _tell_officers_held(alert))
    return alert


def raise_alert(*, cooperative, subject_kind, subject_id, amount, summary,
                findings, hold, source=RiskAlert.Source.RULES, actor=None):
    """Record an alert that did not come from :func:`screen` — a witness
    objecting. Merges into an alert already holding the same subject."""
    existing = RiskAlert.all_objects.filter(
        cooperative=cooperative, subject_kind=subject_kind,
        subject_id=subject_id, status=RiskAlert.Status.HELD).first()
    if existing is not None:
        existing.findings = list(findings) + list(existing.findings)
        existing.severity = HIGH if hold else existing.severity
        existing.save(update_fields=["findings", "severity", "updated_at"])
        transaction.on_commit(lambda: notify_platform(existing))
        return existing
    alert = RiskAlert.all_objects.create(
        cooperative=cooperative, subject_kind=subject_kind,
        subject_id=subject_id, amount=amount, summary=summary[:255],
        severity=HIGH if hold else worst_of(findings), findings=list(findings),
        source=source,
        status=RiskAlert.Status.HELD if hold else RiskAlert.Status.OPEN,
        actor=actor)
    transaction.on_commit(lambda: notify_platform(alert))
    if hold:
        transaction.on_commit(lambda: _tell_officers_held(alert))
    return alert


def worst_of(findings) -> str:
    ranks = {"high": 3, "medium": 2, "low": 1}
    return max((f["severity"] for f in findings), key=ranks.__getitem__,
               default="low")


# ── The gate ────────────────────────────────────────────────────────────────
def held_alert(subject_kind, subject_id) -> RiskAlert | None:
    return RiskAlert.all_objects.filter(
        subject_kind=subject_kind, subject_id=subject_id,
        status=RiskAlert.Status.HELD).first()


def is_blocked(subject_kind, subject_id) -> bool:
    return RiskAlert.all_objects.filter(
        subject_kind=subject_kind, subject_id=subject_id,
        status=RiskAlert.Status.BLOCKED).exists()


def blocking_reason(subject_kind, subject_id) -> str | None:
    """Why this loan or withdrawal may not be paid yet, or None if it may."""
    from risk.witnesses import window_ends

    if is_blocked(subject_kind, subject_id):
        return ("The platform stopped this payment after a fraud review. It "
                "cannot be paid.")
    if held_alert(subject_kind, subject_id) is not None:
        return ("This is held for review by the platform team, after a "
                "fraud check or a member's objection. It can be paid once "
                "they release it.")
    if subject_kind == Subject.LOAN:
        from payments.models import Payout

        held = Payout.all_objects.filter(
            kind=Payout.Kind.LOAN, object_id=subject_id,
            status=Payout.Status.HELD).exists()
        if held:
            return ("A payout for this loan is already held for review by the "
                    "platform team. Wait for their decision rather than "
                    "paying it again.")
    ends = window_ends(subject_kind, subject_id)
    if ends is not None:
        local = timezone.localtime(ends)
        return (f"Members picked at random have been shown this large "
                f"payment and have until {local:%d %b %Y, %H:%M} to raise a "
                f"concern. It can be paid after that.")
    return None


# ── Platform decisions ──────────────────────────────────────────────────────
def _decide(alert, *, status, actor, note):
    alert.status = status
    alert.reviewed_by = actor
    alert.reviewed_at = timezone.now()
    alert.review_note = (note or "")[:255]
    alert.save(update_fields=["status", "reviewed_by", "reviewed_at",
                              "review_note", "updated_at"])
    from audit.services import record_action

    record_action(cooperative=alert.cooperative, actor=actor,
                  action=f"risk.{status}", entity=alert,
                  after={"note": alert.review_note})
    return alert


@transaction.atomic
def release(alert, *, actor, note=""):
    """Let held money go, finishing what was paused."""
    alert = RiskAlert.all_objects.select_for_update().get(pk=alert.pk)
    if alert.status != RiskAlert.Status.HELD:
        raise RiskError("Only a held alert can be released.")
    _decide(alert, status=RiskAlert.Status.RELEASED, actor=actor, note=note)

    if alert.subject_kind == Subject.PAYOUT:
        from payments.models import Payout
        from payments.services import release_held_payout

        payout = Payout.all_objects.get(pk=alert.subject_id)
        release_held_payout(payout, actor=actor)
    elif alert.subject_kind == Subject.WITHDRAWAL:
        from savings.models import Withdrawal
        from savings.services import pay_withdrawal

        withdrawal = Withdrawal.all_objects.get(pk=alert.subject_id)
        # Only one that was approved and held at payment is paid now; one held
        # by an objection before approval still goes through approval.
        if alert.source == RiskAlert.Source.RULES and not withdrawal.is_paid:
            pay_withdrawal(withdrawal, actor=alert.actor, screened=True)
    # A loan held by an objection simply becomes approvable again.
    transaction.on_commit(lambda: _tell_officers_decided(alert))
    return alert


@transaction.atomic
def block(alert, *, actor, note=""):
    """Stop held money for good, and undo whatever was waiting on it."""
    alert = RiskAlert.all_objects.select_for_update().get(pk=alert.pk)
    if alert.status != RiskAlert.Status.HELD:
        raise RiskError("Only a held alert can be blocked.")
    _decide(alert, status=RiskAlert.Status.BLOCKED, actor=actor, note=note)

    reason = f"Stopped by the platform after a fraud review. {note}".strip()
    if alert.subject_kind == Subject.PAYOUT:
        from payments.models import Payout
        from payments.services import block_held_payout

        payout = Payout.all_objects.get(pk=alert.subject_id)
        block_held_payout(payout, actor=actor, reason=reason)
    elif alert.subject_kind == Subject.LOAN:
        _reject_loan(alert.subject_id, reason=reason)
    transaction.on_commit(lambda: _tell_officers_decided(alert))
    return alert


def _reject_loan(loan_id, *, reason):
    from loans.models import Loan

    loan = Loan.all_objects.filter(pk=loan_id).first()
    if loan is not None and loan.status in (Loan.Status.PENDING,
                                            Loan.Status.APPROVED):
        loan.status = Loan.Status.REJECTED
        loan.save(update_fields=["status", "updated_at"])


def dismiss(alert, *, actor, note=""):
    """Acknowledge an alert that held nothing."""
    if alert.status != RiskAlert.Status.OPEN:
        raise RiskError("Only an open alert can be dismissed; a held one is "
                        "released or blocked.")
    return _decide(alert, status=RiskAlert.Status.DISMISSED, actor=actor,
                   note=note)


# ── Telling people ──────────────────────────────────────────────────────────
def platform_recipients() -> list[str]:
    """Every platform admin with an email, plus the support inbox."""
    from accounts.models import User
    from communications.email import platform_support_email

    emails = set(User.objects.filter(is_platform_admin=True, is_active=True)
                 .exclude(email__isnull=True).exclude(email="")
                 .values_list("email", flat=True))
    support = platform_support_email()
    if support:
        emails.add(support)
    return sorted(emails)


def notify_platform(alert) -> None:
    """Email the platform owners. Never raises: an alert is already recorded."""
    from communications.email import _absolute, send_alert_email

    try:
        to = platform_recipients()
        if not to:
            logger.error("Risk alert %s has nobody to email", alert.pk)
            return
        held = alert.status == RiskAlert.Status.HELD
        rows = [("Cooperative", alert.cooperative.name),
                ("What", alert.summary),
                ("Amount", f"₦{alert.amount:,.2f}"),
                ("Severity", alert.get_severity_display())]
        rows += [(f["severity"].title(), f["message"])
                 for f in alert.findings]
        send_alert_email(
            to=to,
            subject=(f"{'HELD' if held else 'Flagged'}: ₦{alert.amount:,.0f} "
                     f"at {alert.cooperative.name}"),
            heading=("Money is held for your review" if held
                     else "Suspicious money movement"),
            intro=("Nothing has been paid. Release it or block it from the "
                   "platform console." if held else
                   "This went through. Review it in the platform console."),
            rows=rows,
            cta_url=_absolute("/platform/risk"), cta_label="Review",
        )
    except Exception:  # noqa: BLE001
        logger.exception("Could not email the platform about alert %s",
                         alert.pk)


def _tell_officers_held(alert) -> None:
    from communications.receipts import notify_officers_by_email

    try:
        notify_officers_by_email(
            alert.cooperative,
            subject=f"Held for review: ₦{alert.amount:,.2f}",
            heading="A payment is held for review",
            intro=("The platform's fraud checks paused this payment. Nothing "
                   "has been sent. The platform team will release or stop it; "
                   "do not pay it another way in the meantime."),
            rows=[("What", alert.summary),
                  ("Amount", f"₦{alert.amount:,.2f}")],
        )
    except Exception:  # noqa: BLE001
        logger.exception("Could not tell officers about held alert %s",
                         alert.pk)


def _tell_officers_decided(alert) -> None:
    from communications.receipts import notify_officers_by_email

    released = alert.status == RiskAlert.Status.RELEASED
    try:
        notify_officers_by_email(
            alert.cooperative,
            subject=(f"{'Released' if released else 'Stopped'}: "
                     f"₦{alert.amount:,.2f}"),
            heading=("The platform released a held payment" if released
                     else "The platform stopped a held payment"),
            intro=("It is going ahead." if released else
                   "It will not be paid. Any money set aside for it is back "
                   "where it came from."),
            rows=[("What", alert.summary),
                  ("Amount", f"₦{alert.amount:,.2f}"),
                  ("Note", alert.review_note or "—")],
        )
    except Exception:  # noqa: BLE001
        logger.exception("Could not tell officers about alert %s", alert.pk)
