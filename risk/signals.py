"""Open a witness window when a large loan or withdrawal is first requested.

Signals rather than calls at each creation site: a loan is created by an
officer in the console, by a member in the app and by imports, and a witness
check that one of them forgot would be a gap nobody notices.
"""
from __future__ import annotations

import logging
from decimal import Decimal

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

logger = logging.getLogger(__name__)


def _open(**kwargs):
    from risk.witnesses import open_window

    try:
        open_window(**kwargs)
    except Exception:  # noqa: BLE001 — never fail the request over this
        logger.exception("Could not open a witness window for %s #%s",
                         kwargs.get("subject_kind"), kwargs.get("subject_id"))


@receiver(post_save, sender="loans.Loan")
def loan_requested(sender, instance, created, **kwargs):
    from risk.models import Subject
    from risk.rules import limit

    if not created or instance.status != "pending":
        return
    if Decimal(str(instance.principal)) < limit("WITNESS_AMOUNT"):
        return
    transaction.on_commit(lambda: _open(
        cooperative=instance.cooperative, subject_kind=Subject.LOAN,
        subject_id=instance.pk, amount=Decimal(str(instance.principal)),
        purpose=instance.purpose, beneficiary=instance.membership))


@receiver(post_save, sender="savings.Withdrawal")
def withdrawal_requested(sender, instance, created, **kwargs):
    from risk.models import Subject
    from risk.rules import limit

    if not created or Decimal(str(instance.amount)) < limit("WITNESS_AMOUNT"):
        return
    requester = instance.requested_by
    name = ""
    if requester is not None and requester.pk != instance.membership.user_id:
        name = requester.full_name
    transaction.on_commit(lambda: _open(
        cooperative=instance.cooperative, subject_kind=Subject.WITHDRAWAL,
        subject_id=instance.pk, amount=Decimal(str(instance.amount)),
        purpose=instance.reason, beneficiary=instance.membership,
        requested_by_name=name))
