"""
Featured placement on Find a cooperative.

Pinned: the top list puts paid societies first, never more than the slot
count, then fills with the most active; a purchase only holds a place once it
is paid, waits for a free slot when all are taken, and extends a society's
own run; a short charge never settles; the webhook settles once; officers
buy, platform admins price, grant and cancel, and nobody else can; visits are
credited to the live placement; officers are told when it starts and before
it ends.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core import mail
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Membership, Role, User
from core.context import use_tenant
from payments.providers import NormalizedEvent
from platform_admin import featured
from platform_admin.models import (FeaturedPackage, FeaturedPlacement,
                                   PlatformProfile)
from tenants.models import Cooperative
from tenants.services import provision_cooperative

pytestmark = pytest.mark.django_db

_PHONES = iter(range(10_000, 99_999))


def _society(slug, members=3):
    coop = provision_cooperative(name=f"{slug.title()} Society", slug=slug)
    with use_tenant(coop):
        for i in range(members):
            user = User.objects.create_user(
                email=f"{slug}{i}@example.test", full_name=f"{slug} {i}",
                phone=f"080600{next(_PHONES)}")
            Membership.objects.create(user=user, member_no=f"{slug}-{i}")
    return coop


def _officer(coop, role="chairperson"):
    with use_tenant(coop):
        user = User.objects.create_user(
            email=f"{role}@{coop.slug}.test", full_name="Ada Officer",
            password="x", phone=f"080700{next(_PHONES)}")
        Membership.objects.create(user=user, member_no=f"O-{role}",
                                  role=Role.objects.get(slug=role))
    client = APIClient()
    client.force_authenticate(user)
    client.credentials(HTTP_X_COOPERATIVE_ID=str(coop.pk))
    return client


@pytest.fixture
def admin():
    user = User.objects.create_user(email="ops@platform.test", full_name="Ops",
                                    password="x", is_platform_admin=True)
    client = APIClient()
    client.force_authenticate(user)
    return client


@pytest.fixture
def month():
    return FeaturedPackage.objects.get(days=30)


def _paid(coop, *, start, days=30):
    return FeaturedPlacement.objects.create(
        cooperative=coop, days=days, amount=Decimal("1"),
        status=FeaturedPlacement.Status.PAID, starts_at=start,
        ends_at=start + timedelta(days=days), paid_at=start)


def _slots(n, top=15):
    PlatformProfile.objects.filter(pk=PlatformProfile.load().pk).update(
        featured_slots=n, directory_top_size=top)


# ── The top list ───────────────────────────────────────────────────────────
def test_starter_packages_exist():
    assert list(FeaturedPackage.objects.values_list("days", flat=True)) == \
        [7, 30, 90]


def test_featured_come_first_then_the_most_active(db):
    organic = [_society(s, members=5) for s in ("alpha", "beta")]
    paid = _society("gamma", members=1)  # below the minimum: it paid
    _paid(paid, start=timezone.now() - timedelta(days=1))

    rows = APIClient().get("/api/v1/public/directory/top/").data["results"]

    assert [r["slug"] for r in rows][0] == "gamma"
    assert rows[0]["featured"] is True
    assert {r["slug"] for r in rows[1:]} == {c.slug for c in organic}
    assert not any(r["featured"] for r in rows[1:])


def test_paid_places_never_exceed_the_slots_and_the_list_its_size(db):
    _slots(2, top=4)
    now = timezone.now()
    for i, slug in enumerate(("p1", "p2", "p3")):
        _paid(_society(slug), start=now - timedelta(days=3 - i))
    for slug in ("o1", "o2", "o3"):
        _society(slug, members=4)

    rows = APIClient().get("/api/v1/public/directory/top/").data["results"]

    assert len(rows) == 4
    assert [r["slug"] for r in rows[:2]] == ["p1", "p2"]
    assert sum(r["featured"] for r in rows) == 2


def test_a_society_that_left_the_directory_is_not_featured(db):
    coop = _society("hidden")
    _paid(coop, start=timezone.now() - timedelta(hours=1))
    Cooperative.objects.filter(pk=coop.pk).update(public_directory=False)

    rows = APIClient().get("/api/v1/public/directory/top/").data["results"]

    assert "hidden" not in [r["slug"] for r in rows]


def test_the_full_list_marks_featured_societies(db):
    coop = _society("marked")
    _paid(coop, start=timezone.now() - timedelta(hours=1))

    rows = APIClient().get("/api/v1/public/directory/").data["results"]

    assert rows[0]["featured"] is True


def test_ended_and_future_placements_are_not_live(db):
    now = timezone.now()
    _paid(_society("past"), start=now - timedelta(days=40))
    _paid(_society("future"), start=now + timedelta(days=2))

    assert featured.featured_cooperative_ids() == []


# ── Scheduling ─────────────────────────────────────────────────────────────
def test_a_free_slot_starts_now(db):
    coop = _society("now")
    before = timezone.now()
    assert featured.next_start(coop, 30) >= before
    assert featured.next_start(coop, 30) - before < timedelta(seconds=5)


def test_a_full_house_waits_for_the_first_slot_to_free(db):
    _slots(2)
    now = timezone.now()
    _paid(_society("a"), start=now - timedelta(days=20))   # ends in 10 days
    _paid(_society("b"), start=now - timedelta(days=5))    # ends in 25 days

    start = featured.next_start(_society("c"), 30, now=now)

    assert start == now + timedelta(days=10)


def test_a_featured_society_extends_its_own_run(db):
    now = timezone.now()
    coop = _society("again")
    current = _paid(coop, start=now - timedelta(days=10))

    assert featured.next_start(coop, 7, now=now) == current.ends_at


# ── Buying, from the console ───────────────────────────────────────────────
def test_officer_buys_and_is_featured_after_paying(db, month):
    coop = _society("buyer")
    client = _officer(coop)

    overview = client.get("/api/v1/featured/").data
    assert overview["ineligible_reason"] is None
    assert [p["days"] for p in overview["packages"]] == [7, 30, 90]

    started = client.post("/api/v1/featured/purchase/",
                          {"package": month.pk}, format="json")
    assert started.status_code == 201, started.data
    assert started.data["reference"].startswith("FEAT-")
    assert started.data["amount"] == "15000.00"
    # Not featured until paid.
    assert featured.featured_cooperative_ids() == []

    mail.outbox.clear()
    done = client.post("/api/v1/featured/verify/",
                       {"reference": started.data["reference"]}, format="json")

    assert done.data["paid"] is True
    assert done.data["placement"]["phase"] == "live"
    assert featured.featured_cooperative_ids() == [coop.pk]
    assert any("featured" in m.subject for m in mail.outbox)


def test_a_short_charge_does_not_settle(db, month):
    coop = _society("short")
    placement = featured.start_purchase(coop, month)

    assert featured.settle(placement, amount=Decimal("100")) is False
    placement.refresh_from_db()
    assert placement.status == FeaturedPlacement.Status.PENDING


def test_the_webhook_settles_once(db, month):
    placement = featured.start_purchase(_society("hook"), month)
    event = NormalizedEvent(provider="paystack", event_id="evt-1",
                            reference=placement.psp_reference,
                            amount=Decimal("15000"), currency="NGN",
                            subaccount_code="", success=True)

    first = featured.handle_event(event=event, payload={})
    event.event_id = "evt-2"
    second = featured.handle_event(event=event, payload={})

    assert first.status == "matched"
    assert second.status == "duplicate"
    placement.refresh_from_db()
    assert placement.status == FeaturedPlacement.Status.PAID


def test_cannot_buy_with_the_page_hidden(db, month):
    coop = _society("shy")
    Cooperative.objects.filter(pk=coop.pk).update(public_page_enabled=False)
    client = _officer(coop)

    response = client.post("/api/v1/featured/purchase/",
                           {"package": month.pk}, format="json")

    assert response.status_code == 400
    assert "public page" in response.data["detail"]


def test_a_plain_member_cannot_buy(db, month):
    client = _officer(_society("plain"), role="member")

    assert client.get("/api/v1/featured/").status_code == 403
    assert client.post("/api/v1/featured/purchase/", {"package": month.pk},
                       format="json").status_code == 403


def test_one_society_cannot_settle_anothers_payment(db, month):
    theirs = featured.start_purchase(_society("theirs"), month)
    client = _officer(_society("mine"))

    response = client.post("/api/v1/featured/verify/",
                           {"reference": theirs.psp_reference}, format="json")

    assert response.status_code == 404


def test_page_visits_are_credited_to_the_live_placement(db):
    coop = _society("visited")
    placement = _paid(coop, start=timezone.now() - timedelta(hours=1))

    for _ in range(3):
        APIClient().get(f"/api/v1/public/societies/{coop.slug}/")

    placement.refresh_from_db()
    assert placement.page_views == 3


# ── The platform's controls ────────────────────────────────────────────────
def test_admin_grants_and_cancels(db, admin):
    coop = _society("gift")

    granted = admin.post("/api/v1/featured-placements/grant/",
                         {"cooperative": coop.pk, "days": 14,
                          "note": "Launch offer"}, format="json")
    assert granted.status_code == 201, granted.data
    assert granted.data["source"] == "complimentary"
    assert featured.featured_cooperative_ids() == [coop.pk]

    admin.post(f"/api/v1/featured-placements/{granted.data['id']}/cancel/")
    assert featured.featured_cooperative_ids() == []


def test_admin_prices_packages_and_sets_slots(db, admin):
    created = admin.post("/api/v1/featured-packages/",
                         {"name": "2 weeks", "days": 14, "price": "9000"},
                         format="json")
    assert created.status_code == 201

    ok = admin.patch("/api/v1/featured-settings/",
                     {"featured_slots": 3, "directory_top_size": 12},
                     format="json")
    assert ok.status_code == 200 and ok.data["featured_slots"] == 3

    too_many = admin.patch("/api/v1/featured-settings/",
                           {"featured_slots": 20}, format="json")
    assert too_many.status_code == 400


def test_zero_slots_stops_sales(db, month):
    _slots(0)
    with pytest.raises(featured.FeaturedError):
        featured.start_purchase(_society("closed"), month)


def test_only_platform_admins_manage_featuring(db):
    client = _officer(_society("nosy"))

    assert client.get("/api/v1/featured-placements/").status_code == 403
    assert client.get("/api/v1/featured-settings/").status_code == 403
    assert client.post("/api/v1/featured-packages/", {}).status_code == 403


# ── Reminders ──────────────────────────────────────────────────────────────
def test_officers_are_reminded_once_before_it_ends(db):
    coop = _society("ending")
    _officer(coop)
    _paid(coop, start=timezone.now() - timedelta(days=28))  # ends in 2 days
    mail.outbox.clear()

    assert featured.send_ending_reminders() == 1
    assert featured.send_ending_reminders() == 0
    assert any("ends on" in m.subject for m in mail.outbox)


def test_no_reminder_when_a_renewal_is_lined_up(db):
    coop = _society("renewed")
    _officer(coop)
    first = _paid(coop, start=timezone.now() - timedelta(days=28))
    _paid(coop, start=first.ends_at)

    assert featured.send_ending_reminders() == 0
