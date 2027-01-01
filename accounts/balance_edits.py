"""
Platform staff setting a member's share capital and savings balance.

For putting right a figure that is simply wrong: opening balances typed in
badly at onboarding, or a paper record found later. No money moves.

Share capital is a stored figure, so it is changed in place. Savings are not
stored anywhere — they are the sum of the member's ledger lines — so "set the
balance to X" posts one balanced journal for the difference:

    raise:  Dr Balance Adjustments (3900)   Cr Member Funds (2000) [member]
    lower:  Dr Member Funds (2000) [member] Cr Balance Adjustments (3900)

The other side is an equity account of its own. Cash would claim money arrived
or left; income or retained surplus would change what the society may pay out
as dividends. Here it stays visible on the balance sheet as what it is.
"""
from __future__ import annotations

import uuid
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

ADJUSTMENTS_ACCOUNT_CODE = "3900"


class BalanceEditError(Exception):
    """The edit was refused."""


class StaleBalanceError(BalanceEditError):
    """The figure changed after the person editing it last saw it."""


def _adjustments_account(cooperative):
    from ledger.models import Account

    account, _ = Account.all_objects.get_or_create(
        cooperative=cooperative, code=ADJUSTMENTS_ACCOUNT_CODE,
        defaults={"name": "Balance Adjustments", "kind": Account.Kind.EQUITY,
                  "system": True})
    if account.kind != Account.Kind.EQUITY:
        raise BalanceEditError(
            f"Account {account.code} {account.name} is already used for "
            f"something else in this cooperative, so the change cannot be "
            f"posted.")
    return account


def _check_current(label, expected, current):
    if expected != current:
        raise StaleBalanceError(
            f"{label} is now {current:,.2f}, not {expected:,.2f}: it changed "
            f"while you were editing. Check the new figure and try again.")


@transaction.atomic
def set_member_balances(membership, *, actor, reason, share_capital=None,
                        expected_share_capital=None, savings_balance=None,
                        expected_savings_balance=None):
    """Set either figure or both; ``None`` leaves that one alone.

    The ``expected_*`` values are what the editor was looking at. Without them
    a contribution landing while the form was open would be silently wiped out.
    Both changes and the audit entry succeed or fail together.
    """
    from accounts.models import Membership
    from audit.services import record_action
    from ledger.models import Account
    from ledger.services import Line, member_balance, post_journal

    # Serialises two staff editing the same member.
    membership = (Membership.all_objects.select_for_update()
                  .select_related("user", "cooperative")
                  .get(pk=membership.pk))
    coop = membership.cooperative
    before, after = {}, {}

    if share_capital is not None:
        current = membership.share_capital
        _check_current("Share capital", expected_share_capital, current)
        if share_capital != current:
            if share_capital > 0 and not membership.is_member:
                raise BalanceEditError(
                    "Non-members hold no shares. Convert this person to a "
                    "member to record share capital.")
            membership.share_capital = share_capital
            membership.save(update_fields=["share_capital", "updated_at"])
            before["share_capital"] = str(current)
            after["share_capital"] = str(share_capital)

    if savings_balance is not None:
        current = member_balance(membership)
        _check_current("The savings balance", expected_savings_balance,
                       current)
        difference = savings_balance - current
        if difference:
            funds = Account.all_objects.get(cooperative=coop, code="2000")
            side, other = (("credit", "debit") if difference > 0
                           else ("debit", "credit"))
            amount = abs(Decimal(difference))
            journal = post_journal(
                cooperative=coop,
                reference=f"ADJ-{timezone.now():%y%m%d}-"
                          f"{uuid.uuid4().hex[:8].upper()}",
                # Members can read journals, so the reason (which may say
                # something private) is kept to the audit log.
                memo=f"Balance adjustment — {membership.member_no}",
                created_by=actor,
                lines=[
                    Line(account=funds, membership=membership,
                         description="Balance adjustment", **{side: amount}),
                    Line(account=_adjustments_account(coop),
                         description=f"Balance adjustment — "
                                     f"{membership.member_no}",
                         **{other: amount}),
                ],
            )
            before["savings_balance"] = str(current)
            after["savings_balance"] = str(savings_balance)
            after["journal"] = journal.reference

    if not after:
        raise BalanceEditError("Neither figure was changed.")

    record_action(cooperative=coop, actor=actor,
                  action="member.balances_edited_by_platform",
                  entity=membership, before=before,
                  after={**after, "reason": reason})
    return membership
