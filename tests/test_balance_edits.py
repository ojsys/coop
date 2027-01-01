"""
Platform staff correcting a member's share capital and savings balance.

Pinned here: only platform admins can; savings change by a balanced journal and
never touch cash or distributable surplus; a stale form cannot wipe out a
contribution; every edit is audited with its reason.
"""
from __future__ import annotations

from decimal import Decimal

import pytest
from rest_framework.test import APIClient

from accounts.models import Membership, Role, User
from audit.models import AuditLog
from contributions.services import record_contribution
from dividends.services import distributable_surplus
from ledger.models import Account, Journal
from ledger.services import account_balance, member_statement
from reports.financials import balance_sheet, trial_balance

pytestmark = pytest.mark.django_db


def client_for(user, coop):
    client = APIClient()
    client.force_authenticate(user)
    client.credentials(HTTP_X_COOPERATIVE_ID=str(coop.pk))
    return client


@pytest.fixture
def staff(db):
    return User.objects.create_user(
        email="ops@example.com", full_name="Ops Desk", password="pw",
        is_platform_admin=True)


@pytest.fixture
def saved(coop, member, dues_type):
    """The member, holding 5,000 in savings."""
    record_contribution(cooperative=coop, membership=member,
                        contribution_type=dues_type, amount=Decimal("5000"),
                        channel="cash")
    return member


def edit(user, member, **body):
    body.setdefault("reason", "Opening balance was typed in wrong")
    return client_for(user, member.cooperative).post(
        f"/api/v1/members/{member.pk}/set-balances/", body, format="json")


@pytest.mark.parametrize("target", ["12500.50", "1200.00", "0"])
def test_savings_are_set_by_a_balanced_journal(coop, saved, staff, target):
    cash = Account.all_objects.get(cooperative=coop, code="1000")
    surplus = distributable_surplus(coop)["available"]

    resp = edit(staff, saved, savings_balance=target,
                expected_savings_balance="5000.00")

    assert resp.status_code == 200, resp.content
    assert Decimal(resp.json()["savings_balance"]) == Decimal(target)
    assert Membership.all_objects.get(
        pk=saved.pk).savings_balance == Decimal(target)
    assert member_statement(saved)[-1]["balance"] == Decimal(target)
    assert account_balance(cash) == Decimal("5000")
    assert distributable_surplus(coop)["available"] == surplus
    assert trial_balance(coop)["balanced"]
    assert balance_sheet(coop)["balanced"]


def test_share_capital_is_set_without_a_journal(coop, member, staff):
    resp = edit(staff, member, share_capital="300000",
                expected_share_capital="250000.00")

    assert resp.status_code == 200, resp.content
    member.refresh_from_db()
    assert member.share_capital == Decimal("300000")
    assert not Journal.all_objects.filter(cooperative=coop).exists()


def test_both_are_audited_with_the_reason_kept_out_of_the_ledger(saved, staff):
    edit(staff, saved, share_capital="1000", expected_share_capital="250000",
         savings_balance="6000", expected_savings_balance="5000",
         reason="Private note")

    log = AuditLog.all_objects.get(action="member.balances_edited_by_platform")
    assert log.actor == staff and log.cooperative == saved.cooperative
    assert log.before == {"share_capital": "250000.00",
                          "savings_balance": "5000.00"}
    assert log.after["share_capital"] == "1000.00"
    assert log.after["savings_balance"] == "6000.00"
    assert log.after["reason"] == "Private note"
    journal = Journal.all_objects.get(reference=log.after["journal"])
    assert "Private" not in journal.memo
    assert not journal.entries(manager="all_objects").filter(
        description__contains="Private").exists()


def test_a_stale_figure_is_refused_and_nothing_is_saved(saved, staff):
    resp = edit(staff, saved, share_capital="1", expected_share_capital="250000",
                savings_balance="100", expected_savings_balance="0")

    assert resp.status_code == 409
    saved.refresh_from_db()
    assert saved.share_capital == Decimal("250000")
    assert saved.savings_balance == Decimal("5000")
    assert not AuditLog.all_objects.filter(
        action="member.balances_edited_by_platform").exists()


@pytest.mark.parametrize("body", [
    {"savings_balance": "-1", "expected_savings_balance": "5000"},
    {"share_capital": "-1", "expected_share_capital": "250000"},
    {"savings_balance": "NaN", "expected_savings_balance": "5000"},
    {"savings_balance": "9000"},
    {"savings_balance": "5000", "expected_savings_balance": "5000"},
    {"savings_balance": "9000", "expected_savings_balance": "5000",
     "reason": " "},
    {},
])
def test_bad_requests_change_nothing(saved, staff, body):
    assert edit(staff, saved, **body).status_code == 400
    assert saved.savings_balance == Decimal("5000")


def test_non_members_can_hold_savings_but_not_shares(make_member, staff):
    person = make_member()
    person.kind = Membership.Kind.NON_MEMBER
    person.save()

    assert edit(staff, person, share_capital="10",
                expected_share_capital="0").status_code == 400
    assert edit(staff, person, savings_balance="10",
                expected_savings_balance="0").status_code == 200


@pytest.mark.parametrize("slug", ["member", "treasurer", "chairperson"])
def test_nobody_in_the_society_can(coop, saved, slug):
    saved.role = Role.all_objects.get(cooperative=coop, slug=slug)
    saved.save()

    resp = edit(saved.user, saved, savings_balance="9000",
                expected_savings_balance="5000")

    assert resp.status_code == 403
    assert saved.savings_balance == Decimal("5000")


def test_a_member_of_another_society_is_not_found(saved, other_coop, staff):
    resp = client_for(staff, other_coop).post(
        f"/api/v1/members/{saved.pk}/set-balances/",
        {"savings_balance": "1", "expected_savings_balance": "5000",
         "reason": "x"}, format="json")
    assert resp.status_code == 404
