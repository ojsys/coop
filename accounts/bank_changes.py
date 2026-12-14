"""Changing a member's bank account — the account their money is paid to.

Three ways it changes, treated differently because the risk differs:

* **The member changes their own.** Applied at once (MemberSelfSerializer
  already refuses it while a loan is live). The member is told anyway, so a
  stolen password shows up.
* **An officer fills in a blank.** Applied at once: nothing is being redirected.
  The member is told.
* **An officer replaces an existing account.** Not applied. It becomes a
  :class:`MemberBankChange` for a second officer to approve, and the member is
  told when it is applied. The fraud checks then hold any payout to it for a
  couple of days (risk.rules.rule_fresh_destination).
"""
from __future__ import annotations

import logging

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

BANK_FIELDS = ("bank_name", "bank_code", "bank_account_no")


class BankChangeError(Exception):
    pass


def needs_approval(membership, proposed: dict) -> bool:
    """Whether an officer's edit replaces an account that was already set."""
    return any(
        field in proposed
        and (proposed[field] or "") != (getattr(membership, field) or "")
        and (getattr(membership, field) or "")
        for field in ("bank_code", "bank_account_no")
    )


def pending_change(membership):
    from accounts.models import MemberBankChange

    return (MemberBankChange.all_objects
            .filter(membership=membership, applied_at__isnull=True)
            .order_by("-created_at").first())


def propose_member_bank_change(membership, *, actor, proposed: dict):
    """Send an officer's replacement of a member's account for approval."""
    from accounts.models import MemberBankChange
    from approvals.models import ApprovalRequest
    from approvals.services import submit_request

    change = MemberBankChange.all_objects.create(
        cooperative=membership.cooperative, membership=membership,
        bank_name=proposed.get("bank_name", membership.bank_name) or "",
        bank_code=proposed.get("bank_code", membership.bank_code) or "",
        bank_account_no=(proposed.get("bank_account_no",
                                      membership.bank_account_no) or ""),
        previous_bank_name=membership.bank_name,
        previous_bank_code=membership.bank_code,
        previous_bank_account_no=membership.bank_account_no,
        requested_by=actor,
    )
    submit_request(cooperative=membership.cooperative,
                   action=ApprovalRequest.Action.MEMBER_BANK_UPDATE,
                   object_id=change.pk, requested_by=actor)
    return change


def mark_changed(membership, *, actor) -> None:
    """Record when and by whom the account changed, and tell the member."""
    membership.bank_changed_at = timezone.now()
    membership.bank_changed_by = actor if getattr(actor, "pk", None) else None
    membership.save(update_fields=["bank_changed_at", "bank_changed_by",
                                   "updated_at"])
    transaction.on_commit(lambda: notify_bank_changed(membership, actor=actor))


@transaction.atomic
def apply_member_bank_change(change, *, actor=None):
    """Write an approved change onto the member. Called from approvals."""
    from audit.services import record_action
    from loans.services import refresh_pending_destinations

    if change.is_applied:
        return change
    membership = change.membership
    before = {f: getattr(membership, f) for f in BANK_FIELDS}
    for field in BANK_FIELDS:
        setattr(membership, field, getattr(change, field))
    membership.save(update_fields=[*BANK_FIELDS, "updated_at"])
    change.applied_at = timezone.now()
    change.save(update_fields=["applied_at", "updated_at"])
    # Whoever *proposed* it changed it; the approver only agreed.
    mark_changed(membership, actor=change.requested_by)
    refresh_pending_destinations(membership)
    record_action(cooperative=membership.cooperative, actor=actor,
                  action="member.bank_changed", entity=membership,
                  before=before,
                  after={f: getattr(membership, f) for f in BANK_FIELDS})
    return change


def notify_bank_changed(membership, *, actor) -> None:
    """Tell the member, on the contacts they already had. Never raises."""
    from communications.models import Notification
    from communications.services import notify_member
    from communications.sms import send_sms

    own = actor is not None and getattr(actor, "pk", None) == membership.user_id
    who = "You" if own else (getattr(actor, "full_name", "") or "An officer")
    account = membership.bank_account_no or ""
    masked = f"****{account[-4:]}" if len(account) >= 4 else "(none)"
    body = (
        f"{who} changed the bank account {membership.cooperative.name} pays "
        f"you to. It is now {membership.bank_name or 'a bank'} {masked}.\n\n"
        f"If you did not ask for this, contact the platform's support team "
        f"straight away — not only your officers. Payments to a newly changed "
        f"account are held for review for a short time.")
    try:
        notify_member(membership, kind=Notification.Kind.SECURITY,
                      title="Your bank account was changed", body=body)
        phone = membership.user.phone
        if phone:
            send_sms(phone,
                     f"{membership.cooperative.name}: the bank account you are "
                     f"paid to was changed to {masked}. If this was not you, "
                     f"report it in the app now.",
                     purpose="bank_change", cooperative=membership.cooperative)
    except Exception:  # noqa: BLE001
        logger.exception("Could not tell member %s about a bank change",
                         membership.pk)
