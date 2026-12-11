"""
Featured placement on Find a cooperative (/cooperatives).

A society pays to sit at the top of the directory's top list for a number of
days. Paid places come first, at most ``PlatformProfile.featured_slots`` of
them at once; the rest of the list (``directory_top_size`` in all) is earned
by activity (tenants.public_page.directory). When every slot is taken a new
purchase waits for the next one to free up, and the officer is told when it
will start before paying.

Money flows to the platform, like a subscription invoice: no subaccount, a
``FEAT-`` reference, settled by the browser's return, the Paystack webhook or
a recheck — whichever comes first, idempotently. The amount charged is
checked against the price, because the on-page checkout takes its amount from
the browser.
"""
from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from platform_admin.models import (FeaturedPackage, FeaturedPlacement,
                                   PlatformProfile)

logger = logging.getLogger(__name__)

REFERENCE_PREFIX = "FEAT-"
REMIND_BEFORE = timedelta(days=3)


class FeaturedError(Exception):
    """A purchase or grant that cannot go ahead; the message says why."""


# ── Who may be featured ─────────────────────────────────────────────────────
def ineligible_reason(cooperative) -> str | None:
    """Why this society cannot be featured now, or None if it can.

    Featuring shows a society's public page to strangers, so that page has to
    be visible: paying for a place nobody can open would be money for nothing.
    """
    from tenants.models import Cooperative

    if PlatformProfile.load().featured_slots == 0:
        return "Featured places aren't on sale at the moment."
    if cooperative.status != Cooperative.Status.ACTIVE:
        return "Only a live cooperative can be featured."
    if not cooperative.publicly_listed:
        return ("The platform has unlisted this cooperative, so it cannot be "
                "featured. Contact support.")
    if not cooperative.public_page_enabled:
        return ("Your public page is switched off. Turn it on under Settings "
                "→ Public page first.")
    if not cooperative.public_directory:
        return ("Your cooperative is not listed in Find a cooperative. Tick "
                "“List us in Find a cooperative” under Settings → Public page "
                "first.")
    return None


# ── Slots ───────────────────────────────────────────────────────────────────
def _paid():
    return FeaturedPlacement.objects.filter(
        status=FeaturedPlacement.Status.PAID,
        starts_at__isnull=False, ends_at__isnull=False)


def live_placements(now: datetime | None = None):
    now = now or timezone.now()
    return _paid().filter(starts_at__lte=now, ends_at__gt=now)


def _peak(intervals, start, end) -> int:
    """Most of ``intervals`` overlapping at any instant in [start, end)."""
    points = {start} | {s for s, _ in intervals if start < s < end}
    return max((sum(1 for s, e in intervals if s <= p < e) for p in points),
               default=0)


def next_start(cooperative, days: int, *, now: datetime | None = None,
               exclude_pk=None) -> datetime:
    """When a new placement of ``days`` for this society would start.

    Straight away if a slot is free for the whole period; otherwise when one
    frees up. A society already featured runs on from the end of its current
    placement, so buying again extends rather than doubling up.
    """
    now = now or timezone.now()
    slots = max(1, PlatformProfile.load().featured_slots)
    paid = _paid().filter(ends_at__gt=now)
    if exclude_pk is not None:
        paid = paid.exclude(pk=exclude_pk)
    own_end = max((p.ends_at for p in paid if p.cooperative_id == cooperative.pk),
                  default=now)
    earliest = max(now, own_end)
    others = [(p.starts_at, p.ends_at) for p in paid
              if p.cooperative_id != cooperative.pk]
    length = timedelta(days=days)
    for t in sorted({earliest} | {e for _, e in others if e > earliest}):
        if _peak(others, t, t + length) < slots:
            return t
    # Unreachable while slots >= 1: after the last end nothing overlaps.
    return max(e for _, e in others)


def quote(cooperative, package: FeaturedPackage) -> dict:
    start = next_start(cooperative, package.days)
    return {"starts_at": start, "ends_at": start + timedelta(days=package.days),
            "waits": start > timezone.now() + timedelta(minutes=1)}


# ── Buying ──────────────────────────────────────────────────────────────────
def start_purchase(cooperative, package: FeaturedPackage, *, actor=None):
    """A pending placement with a fresh reference, ready for checkout."""
    reason = ineligible_reason(cooperative)
    if reason:
        raise FeaturedError(reason)
    if not package.active:
        raise FeaturedError("That package is no longer offered.")
    placement = FeaturedPlacement.objects.create(
        cooperative=cooperative, package=package, days=package.days,
        amount=package.price, status=FeaturedPlacement.Status.PENDING,
        source=FeaturedPlacement.Source.PURCHASE, created_by=actor)
    placement.psp_reference = (
        f"{REFERENCE_PREFIX}{placement.pk}-{secrets.token_hex(6).upper()}")
    placement.save(update_fields=["psp_reference", "updated_at"])
    return placement


def initialize_checkout(placement, *, email, callback_url=None):
    """The Paystack checkout URL, or None when there is no live key (the
    client then uses the inline modal, or the dev stand-in)."""
    from django.conf import settings

    from payments.models import Provider
    from payments.providers import get_provider

    return get_provider(Provider.PAYSTACK).initialize_transaction(
        email=email, amount=placement.amount,
        reference=placement.psp_reference, subaccount_code=None,
        callback_url=callback_url or (settings.PAYSTACK_CALLBACK_URL or None))


def settle(placement, *, amount=None, to_subaccount=False) -> bool:
    """Mark a placement paid and give it its dates. Idempotent.

    ``amount`` is what was actually charged (None only on the dev key, where
    nothing is). Short or misrouted charges are left for the platform team.
    """
    if to_subaccount:
        logger.warning("Featured %s: charge went to a subaccount; not settled.",
                       placement.pk)
        return False
    if amount is not None and Decimal(str(amount)) < placement.amount:
        logger.warning("Featured %s: charged %s of %s; not settled.",
                       placement.pk, amount, placement.amount)
        return False
    with transaction.atomic():
        locked = FeaturedPlacement.objects.select_for_update().get(
            pk=placement.pk)
        if locked.status != FeaturedPlacement.Status.PENDING:
            placement.refresh_from_db()
            return locked.status == FeaturedPlacement.Status.PAID
        # Scheduled now, not at checkout: the quoted slot may have gone.
        start = next_start(locked.cooperative, locked.days,
                           exclude_pk=locked.pk)
        locked.starts_at = start
        locked.ends_at = start + timedelta(days=locked.days)
        locked.status = FeaturedPlacement.Status.PAID
        locked.paid_at = timezone.now()
        locked.save(update_fields=["starts_at", "ends_at", "status",
                                   "paid_at", "updated_at"])
    placement.refresh_from_db()

    from audit.services import record_action
    record_action(actor=placement.created_by, action="featured.paid",
                  entity=placement, cooperative=placement.cooperative,
                  after={"days": placement.days, "amount": str(placement.amount),
                         "starts_at": placement.starts_at.isoformat()})
    _tell_officers(placement, paid=True)
    return True


def verify(reference: str):
    """Ask Paystack about a FEAT- reference and settle it. Returns the
    placement, or None if the reference matches nothing."""
    from payments.models import Provider
    from payments.providers import get_provider

    placement = FeaturedPlacement.objects.filter(
        psp_reference=reference).select_related("cooperative").first()
    if placement is None:
        return None
    if placement.status != FeaturedPlacement.Status.PENDING:
        return placement
    detail = get_provider(Provider.PAYSTACK).fetch_transaction(reference)
    if detail and detail.get("success"):
        settle(placement, amount=detail.get("amount"),
               to_subaccount=detail.get("subaccount", False))
    return placement


def handle_event(*, event, payload):
    """A Paystack ``charge.success`` webhook for a FEAT- reference.

    Like a subscription invoice, this is the platform charging a society, so
    it is recorded with no cooperative and stays out of the society's own
    reconciliation.
    """
    from payments.models import PaymentEvent

    placement = FeaturedPlacement.objects.filter(
        psp_reference=event.reference).first()
    payment = PaymentEvent(
        cooperative=None, provider=event.provider, event_id=event.event_id,
        reference=event.reference, amount=event.amount,
        currency=event.currency, payload=payload)
    if placement is None:
        payment.status = PaymentEvent.Status.UNMATCHED
        payment.note = "Featured reference matches no placement."
    elif not event.success:
        payment.status = PaymentEvent.Status.IGNORED
        payment.note = f"Non-success event for featured placement {placement.pk}."
    elif placement.status != FeaturedPlacement.Status.PENDING:
        payment.status = PaymentEvent.Status.DUPLICATE
        payment.note = f"Featured placement {placement.pk} was already settled."
    elif settle(placement, amount=event.amount):
        payment.status = PaymentEvent.Status.MATCHED
        payment.note = f"Featured placement {placement.pk} paid."
    else:
        payment.status = PaymentEvent.Status.PARTIAL
        payment.note = (f"Featured placement {placement.pk}: charge did not "
                        f"cover {placement.amount}; settle by hand.")
    payment.save()
    return payment


# ── The platform's own hand ─────────────────────────────────────────────────
def grant(cooperative, *, days: int, actor=None, note=""):
    """A complimentary placement — a launch offer, a make-good. Scheduled
    like a purchase, so it never takes more than the slots allow."""
    reason = ineligible_reason(cooperative)
    if reason:
        raise FeaturedError(reason)
    if not 1 <= days <= 366:
        raise FeaturedError("Choose between 1 and 366 days.")
    start = next_start(cooperative, days)
    placement = FeaturedPlacement.objects.create(
        cooperative=cooperative, days=days, amount=Decimal("0"),
        status=FeaturedPlacement.Status.PAID,
        source=FeaturedPlacement.Source.COMPLIMENTARY, starts_at=start,
        ends_at=start + timedelta(days=days), paid_at=timezone.now(),
        created_by=actor, note=note[:255])
    from audit.services import record_action
    record_action(actor=actor, action="featured.granted", entity=placement,
                  cooperative=cooperative,
                  after={"days": days, "starts_at": start.isoformat()})
    _tell_officers(placement, paid=True)
    return placement


def cancel(placement, *, actor=None, note=""):
    """Stop a placement now. Any refund is arranged outside the platform."""
    if placement.status == FeaturedPlacement.Status.CANCELLED:
        return placement
    before = placement.status
    placement.status = FeaturedPlacement.Status.CANCELLED
    if note:
        placement.note = note[:255]
    now = timezone.now()
    if placement.ends_at and placement.ends_at > now:
        placement.ends_at = max(now, placement.starts_at or now)
    placement.save(update_fields=["status", "note", "ends_at", "updated_at"])
    from audit.services import record_action
    record_action(actor=actor, action="featured.cancelled", entity=placement,
                  cooperative=placement.cooperative,
                  before={"status": before}, after={"status": "cancelled"})
    return placement


# ── What visitors see ───────────────────────────────────────────────────────
def featured_cooperative_ids(now: datetime | None = None) -> list[int]:
    """The societies featured right now, longest-running first, capped at the
    slot count even if the platform lowered it after selling more."""
    slots = PlatformProfile.load().featured_slots
    seen: list[int] = []
    for coop_id in (live_placements(now).order_by("starts_at", "paid_at")
                    .values_list("cooperative_id", flat=True)):
        if coop_id not in seen:
            seen.append(coop_id)
    return seen[:slots]


def count_page_view(cooperative) -> None:
    """A visit to a featured society's page, credited to its live placement."""
    live_placements().filter(cooperative=cooperative).update(
        page_views=F("page_views") + 1)


def join_requests_during(placement) -> int:
    """Requests to join that arrived while the placement was live."""
    from accounts.join_models import JoinRequest

    if not placement.starts_at:
        return 0
    end = min(placement.ends_at or timezone.now(), timezone.now())
    return JoinRequest.all_objects.filter(
        cooperative=placement.cooperative,
        created_at__gte=placement.starts_at, created_at__lt=end).count() \
        if end > placement.starts_at else 0


# ── Telling the society ─────────────────────────────────────────────────────
def _tell_officers(placement, *, paid: bool):
    from communications.receipts import notify_officers_by_email

    coop = placement.cooperative
    when = timezone.localtime(placement.starts_at)
    until = timezone.localtime(placement.ends_at)
    live_now = placement.starts_at <= timezone.now()
    if paid:
        title = f"{coop.name} is featured on Find a cooperative"
        intro = (
            f"{coop.name} is now at the top of Find a cooperative until "
            f"{until:%-d %B %Y}." if live_now else
            f"Every featured place is taken at the moment, so {coop.name} "
            f"will be featured from {when:%-d %B %Y} until {until:%-d %B %Y}.")
        rows = [("Period", f"{placement.days} days"),
                ("Starts", f"{when:%-d %b %Y, %H:%M}"),
                ("Ends", f"{until:%-d %b %Y, %H:%M}")]
        if placement.amount:
            rows.append(("Paid", f"{placement.currency} {placement.amount:,.2f}"))
    else:
        title = f"Your featured place ends on {until:%-d %B}"
        intro = (f"{coop.name} stops being featured on Find a cooperative on "
                 f"{until:%-d %B %Y}. Renew from the console under Get "
                 f"featured to stay at the top.")
        rows = [("Page visits while featured", str(placement.page_views)),
                ("Join requests while featured",
                 str(join_requests_during(placement)))]
    notify_officers_by_email(coop, subject=title, heading=title, intro=intro,
                             rows=rows)


def send_ending_reminders(now: datetime | None = None) -> int:
    """Remind officers a few days before a placement ends, once each. Skips a
    society with another paid placement already lined up after it."""
    now = now or timezone.now()
    due = _paid().filter(ends_at__gt=now, ends_at__lte=now + REMIND_BEFORE,
                         reminded_at__isnull=True).select_related("cooperative")
    sent = 0
    for placement in due:
        follows = _paid().filter(cooperative=placement.cooperative,
                                 starts_at__gte=placement.ends_at).exists()
        if not follows:
            _tell_officers(placement, paid=False)
            sent += 1
        placement.reminded_at = now
        placement.save(update_fields=["reminded_at", "updated_at"])
    return sent


def recheck_pending(now: datetime | None = None) -> int:
    """Settle checkouts whose confirmation never came back (a closed tab, a
    missed webhook). Looks back two days; older pending ones are abandoned.
    Skipped on the dev key, which reports every reference as paid."""
    from payments.services import provider_is_simulated

    if provider_is_simulated():
        return 0
    now = now or timezone.now()
    settled = 0
    for placement in FeaturedPlacement.objects.filter(
            status=FeaturedPlacement.Status.PENDING,
            created_at__gte=now - timedelta(days=2)).exclude(psp_reference=""):
        verify(placement.psp_reference)
        placement.refresh_from_db(fields=["status"])
        settled += placement.status == FeaturedPlacement.Status.PAID
    return settled
