"""
Member witnesses: a few ordinary members shown each large loan or withdrawal.

Dual control fails when the officers collude. The people it would hurt are the
members, and they are the only check the officers cannot appoint. So when a
large loan or withdrawal is requested, a handful of active, verified members
are picked at random and told — in the app, by email and by text — the amount,
the purpose and who asked for it. Any of them can say "this looks wrong"
within the window, and the money is held for the platform to review.

It is an objection window, not a vote. Nobody has to act for a legitimate
payment to go ahead; it simply cannot be paid until the window has closed.

What a witness is shown is limited on purpose: the beneficiary appears as a
member number and initials, never a full name or bank account.
"""
from __future__ import annotations

import logging
import secrets
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from risk.models import RiskAlert, Subject, WitnessNotice
from risk.rules import limit

logger = logging.getLogger(__name__)

_random = secrets.SystemRandom()


class WitnessError(Exception):
    pass


def window_ends(subject_kind, subject_id):
    """When the objection window closes, or None if it is not open."""
    notice = (WitnessNotice.all_objects
              .filter(subject_kind=subject_kind, subject_id=subject_id,
                      window_ends_at__gt=timezone.now())
              .order_by("-window_ends_at").first())
    return notice.window_ends_at if notice else None


def _initials(name: str) -> str:
    return "".join(p[0].upper() for p in (name or "").split() if p)[:4] or "?"


def pick_witnesses(cooperative, *, exclude_ids, count):
    """Active members to witness, chosen at random.

    Officers are left out — they are who is being checked — and so is the
    person being paid. Verified members are preferred, since a verified member
    is known to be a real person. Members asked recently are rested, so the
    same few are not asked every time, unless that leaves too few.
    """
    from accounts.models import Membership

    pool = [
        m for m in (Membership.all_objects
                    .filter(cooperative=cooperative,
                            status=Membership.Status.ACTIVE)
                    .exclude(pk__in=exclude_ids)
                    .select_related("role", "user"))
        if not (m.role and m.role.is_officer)
    ]
    rest_since = timezone.now() - timedelta(days=limit("WITNESS_REST_DAYS"))
    recent = set(WitnessNotice.all_objects
                 .filter(cooperative=cooperative, created_at__gte=rest_since)
                 .values_list("membership_id", flat=True))

    def tier(m):
        # Lower is better: verified and rested, then rested, then the rest.
        return (0 if m.verified_at else 1) + (0 if m.pk not in recent else 2)

    _random.shuffle(pool)
    pool.sort(key=tier)
    return pool[:count]


def open_window(*, cooperative, subject_kind, subject_id, amount, purpose,
                beneficiary, requested_by_name=""):
    """Pick witnesses and tell them. Returns how many were asked."""
    if WitnessNotice.all_objects.filter(subject_kind=subject_kind,
                                        subject_id=subject_id).exists():
        return 0
    exclude = {beneficiary.pk}
    chosen = pick_witnesses(cooperative, exclude_ids=exclude,
                            count=limit("WITNESS_COUNT"))
    if not chosen:
        return 0
    ends = timezone.now() + timedelta(hours=limit("WITNESS_WINDOW_HOURS"))
    label = f"{beneficiary.member_no} ({_initials(beneficiary.user.full_name)})"
    notices = [
        WitnessNotice.all_objects.create(
            cooperative=cooperative, subject_kind=subject_kind,
            subject_id=subject_id, membership=m, amount=amount,
            purpose=(purpose or "")[:255], beneficiary_label=label,
            requested_by_name=(requested_by_name or "")[:200],
            window_ends_at=ends)
        for m in chosen
    ]
    transaction.on_commit(lambda: [_tell_witness(n) for n in notices])
    return len(notices)


def _tell_witness(notice) -> None:
    from communications.models import Notification
    from communications.services import notify_member
    from communications.sms import send_sms

    what = ("loan" if notice.subject_kind == Subject.LOAN
            else "savings withdrawal")
    local = timezone.localtime(notice.window_ends_at)
    body = (
        f"You have been picked at random to look over a large {what} at "
        f"{notice.cooperative.name}.\n\n"
        f"Amount: ₦{notice.amount:,.2f}\n"
        f"For member: {notice.beneficiary_label}\n"
        f"Purpose: {notice.purpose or 'not given'}\n"
        f"Requested by: {notice.requested_by_name or 'the member'}\n\n"
        f"If anything about it looks wrong — you do not believe this member "
        f"exists, or the amount makes no sense — open Checks in the app and "
        f"tap “This looks wrong” before {local:%d %b, %H:%M}. The platform "
        f"team, not your officers, will review it. You do not need to do "
        f"anything if it looks fine.\n\n"
        f"Please keep this to yourself."
    )
    try:
        notify_member(notice.membership, kind=Notification.Kind.WITNESS,
                      title=f"Please check a ₦{notice.amount:,.0f} {what}",
                      body=body)
        phone = notice.membership.user.phone
        if phone:
            send_sms(phone,
                     f"{notice.cooperative.name}: you were picked to check a "
                     f"N{notice.amount:,.0f} {what} for "
                     f"{notice.beneficiary_label}. If it looks wrong, open "
                     f"Checks in the app before {local:%d %b %H:%M}.",
                     purpose="witness", cooperative=notice.cooperative)
    except Exception:  # noqa: BLE001
        logger.exception("Could not tell witness notice %s", notice.pk)


@transaction.atomic
def object_to(notice, *, note=""):
    """A witness says it looks wrong. Holds the subject for the platform."""
    from risk.services import raise_alert

    notice = WitnessNotice.all_objects.select_for_update().get(pk=notice.pk)
    if notice.objected_at:
        raise WitnessError("You have already raised a concern about this.")
    # Late objections are still taken: if it has been paid the platform is
    # told anyway, and if not it is held like any other.
    notice.objected_at = timezone.now()
    notice.objection_note = (note or "")[:500]

    paid = _already_paid(notice)
    what = "Loan" if notice.subject_kind == Subject.LOAN else "Withdrawal"
    finding = {
        "rule": "witness_objection", "severity": "high",
        "message": (f"A member picked as a witness objected"
                    f"{': ' + notice.objection_note if notice.objection_note else '.'}"
                    + (" It had already been paid." if paid else "")),
    }
    alert = raise_alert(
        cooperative=notice.cooperative, subject_kind=notice.subject_kind,
        subject_id=notice.subject_id, amount=notice.amount,
        summary=(f"{what} #{notice.subject_id} · ₦{notice.amount:,.2f} to "
                 f"{notice.beneficiary_label} — member objected"),
        findings=[finding], hold=not paid,
        source=RiskAlert.Source.WITNESS)
    notice.alert = alert
    notice.save(update_fields=["objected_at", "objection_note", "alert",
                               "updated_at"])
    return notice


def _already_paid(notice) -> bool:
    if notice.subject_kind == Subject.LOAN:
        from loans.models import Loan

        loan = Loan.all_objects.filter(pk=notice.subject_id).first()
        return loan is not None and loan.status not in (
            Loan.Status.PENDING, Loan.Status.APPROVED, Loan.Status.REJECTED)
    from savings.models import Withdrawal

    w = Withdrawal.all_objects.filter(pk=notice.subject_id).first()
    return w is not None and w.is_paid
