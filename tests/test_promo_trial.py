"""
Free-trial promotions: every non-paying society on a trial until a date, at once.

The property that matters most is what a promo must *not* do: stop a paying
society's billing, or lift a suspension staff made by hand. Then that a lapsed
society really starts clean — its unpaid invoices voided and a billing
suspension lifted — and that a preview writes nothing.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from audit.models import AuditLog
from platform_admin.billing import (PromoTrialError, ensure_subscription,
                                    grant_promo_trial, open_invoice)
from platform_admin.models import Invoice, Plan, Subscription
from tenants.models import Cooperative
from tenants.services import provision_cooperative, set_cooperative_status

pytestmark = pytest.mark.django_db

URL = "/api/v1/subscriptions/promo-trial/"


@pytest.fixture
def plan():
    return Plan.objects.create(name="Starter", tier=Plan.Tier.SMALL,
                               price_monthly=Decimal("10000"))


@pytest.fixture
def today():
    return timezone.localdate()


@pytest.fixture
def until(today):
    return today + timedelta(days=60)


def _coop(slug):
    return provision_cooperative(name=f"{slug.title()} Cooperative", slug=slug)


def _sub(coop, *, status, end):
    sub = ensure_subscription(coop)
    sub.status = status
    sub.current_period_end = end
    sub.save(update_fields=["status", "current_period_end"])
    return sub


def _admin_client():
    user = User.objects.create_user(email="ops@platform.test", password="x",
                                    is_platform_admin=True)
    client = APIClient()
    client.force_authenticate(user)
    return client


# ── Who it applies to ───────────────────────────────────────────────────────
def test_a_running_trial_is_extended_to_the_promo_end(plan, today, until):
    sub = _sub(_coop("trialing"), status=Subscription.Status.TRIAL,
               end=today + timedelta(days=5))
    sub.trial_reminded_days = 7
    sub.save(update_fields=["trial_reminded_days"])

    report = grant_promo_trial(until)

    sub.refresh_from_db()
    assert report["extended"] == [sub.cooperative.name]
    assert sub.status == Subscription.Status.TRIAL
    assert sub.current_period_end == until
    assert sub.trial_reminded_days is None, \
        "the trial-ending emails must count down to the new date"


def test_a_trial_already_longer_is_not_shortened(plan, today, until):
    later = until + timedelta(days=10)
    sub = _sub(_coop("long"), status=Subscription.Status.TRIAL, end=later)

    report = grant_promo_trial(until)

    sub.refresh_from_db()
    assert report["already_longer"] == [sub.cooperative.name]
    assert sub.current_period_end == later


def test_a_paying_society_is_never_touched(plan, today, until):
    end = today + timedelta(days=12)
    sub = _sub(_coop("paying"), status=Subscription.Status.ACTIVE, end=end)
    invoice = open_invoice(sub)

    report = grant_promo_trial(until)

    sub.refresh_from_db()
    invoice.refresh_from_db()
    assert report["paying"] == [sub.cooperative.name]
    assert sub.status == Subscription.Status.ACTIVE
    assert sub.current_period_end == end
    assert invoice.status == Invoice.Status.SENT, "a paying society still owes"


@pytest.mark.parametrize("status,end_offset", [
    (Subscription.Status.PAST_DUE, -20),
    (Subscription.Status.CANCELED, -90),
    (Subscription.Status.TRIAL, -3),       # an expired trial
])
def test_a_lapsed_society_restarts_on_a_trial(plan, today, until, status,
                                              end_offset):
    sub = _sub(_coop("lapsed"), status=status,
               end=today + timedelta(days=end_offset))

    report = grant_promo_trial(until)

    sub.refresh_from_db()
    assert report["restarted"] == [sub.cooperative.name]
    assert sub.status == Subscription.Status.TRIAL
    assert sub.current_period_start == today
    assert sub.current_period_end == until


def test_a_live_society_without_a_subscription_is_given_one(plan, until):
    coop = _coop("unbilled")
    Subscription.objects.filter(cooperative=coop).delete()

    report = grant_promo_trial(until)

    assert report["started"] == [coop.name]
    sub = Subscription.objects.get(cooperative=coop)
    assert (sub.status, sub.current_period_end) == (
        Subscription.Status.TRIAL, until)


def test_prospective_and_closed_societies_are_skipped(plan, today, until):
    for slug, status in (("prospect", Cooperative.Status.PROSPECTIVE),
                         ("closed", Cooperative.Status.CLOSED)):
        coop = _coop(slug)
        _sub(coop, status=Subscription.Status.PAST_DUE, end=today)
        Cooperative.objects.filter(pk=coop.pk).update(status=status)

    report = grant_promo_trial(until)

    assert not report["restarted"]
    assert Subscription.objects.filter(
        status=Subscription.Status.PAST_DUE).count() == 2


# ── Starting clean ──────────────────────────────────────────────────────────
def test_unpaid_invoices_are_voided_not_deleted(plan, today, until):
    sub = _sub(_coop("owing"), status=Subscription.Status.PAST_DUE,
               end=today - timedelta(days=40))
    invoice = open_invoice(sub)
    Invoice.objects.filter(pk=invoice.pk).update(status=Invoice.Status.OVERDUE)

    report = grant_promo_trial(until)

    invoice.refresh_from_db()
    assert report["voided_invoices"] == [invoice.number]
    assert invoice.status == Invoice.Status.VOID
    assert AuditLog.all_objects.filter(action="invoice.void_promo").exists()


def test_a_billing_suspension_is_lifted(plan, today, until):
    coop = _coop("unpaid")
    _sub(coop, status=Subscription.Status.PAST_DUE, end=today)
    set_cooperative_status(coop, Cooperative.Status.SUSPENDED,
                           verb="suspend_unpaid")

    report = grant_promo_trial(until)

    coop.refresh_from_db()
    assert report["reactivated"] == [coop.name]
    assert coop.status == Cooperative.Status.ACTIVE


def test_a_suspension_made_by_staff_is_left_alone(plan, today, until):
    """It may be for fraud or compliance; a promotion must not override it."""
    coop = _coop("flagged")
    _sub(coop, status=Subscription.Status.PAST_DUE, end=today)
    set_cooperative_status(coop, Cooperative.Status.SUSPENDED,
                           verb="suspend_unpaid")
    set_cooperative_status(coop, Cooperative.Status.ACTIVE, verb="reactivate")
    set_cooperative_status(coop, Cooperative.Status.SUSPENDED, verb="suspend")

    report = grant_promo_trial(until)

    coop.refresh_from_db()
    assert report["left_suspended"] == [coop.name]
    assert coop.status == Cooperative.Status.SUSPENDED


# ── Safety ──────────────────────────────────────────────────────────────────
def test_a_dry_run_reports_but_writes_nothing(plan, today, until):
    sub = _sub(_coop("preview"), status=Subscription.Status.PAST_DUE,
               end=today - timedelta(days=40))
    invoice = open_invoice(sub)
    audit_before = AuditLog.all_objects.count()

    report = grant_promo_trial(until, dry_run=True)

    sub.refresh_from_db()
    invoice.refresh_from_db()
    assert report["restarted"] == [sub.cooperative.name]
    assert report["voided_invoices"] == [invoice.number]
    assert sub.status == Subscription.Status.PAST_DUE
    assert invoice.status == Invoice.Status.SENT
    assert AuditLog.all_objects.count() == audit_before


@pytest.mark.parametrize("days", [0, -1, 367])
def test_the_end_date_is_bounded(plan, today, days):
    with pytest.raises(PromoTrialError):
        grant_promo_trial(today + timedelta(days=days))


def test_each_change_is_audited_with_who_made_it(plan, today, until):
    _sub(_coop("audited"), status=Subscription.Status.TRIAL,
         end=today + timedelta(days=2))
    actor = User.objects.create_user(email="ops2@platform.test", password="x",
                                     is_platform_admin=True)

    grant_promo_trial(until, actor=actor)

    entry = AuditLog.all_objects.get(action="subscription.promo_trial")
    assert entry.actor == actor
    assert entry.after["current_period_end"] == str(until)


# ── The endpoint ────────────────────────────────────────────────────────────
def test_the_endpoint_previews_then_applies(plan, today, until):
    sub = _sub(_coop("api"), status=Subscription.Status.TRIAL,
               end=today + timedelta(days=3))
    client = _admin_client()

    preview = client.post(URL, {"until": until.isoformat(), "dry_run": True},
                          format="json")
    assert preview.status_code == 200
    assert preview.data["dry_run"] is True
    sub.refresh_from_db()
    assert sub.current_period_end != until

    applied = client.post(URL, {"until": until.isoformat()}, format="json")
    assert applied.status_code == 200
    sub.refresh_from_db()
    assert sub.current_period_end == until


def test_the_endpoint_rejects_a_past_date(plan, today):
    response = _admin_client().post(
        URL, {"until": today.isoformat()}, format="json")
    assert response.status_code == 400
    assert "until" in response.data


def test_only_platform_admins_may_run_a_promo(plan, coop, until):
    officer = User.objects.create_user(email="sec@imole.coop", password="x")
    client = APIClient()
    client.force_authenticate(officer)
    response = client.post(URL, {"until": until.isoformat()}, format="json")
    assert response.status_code == 403
