"""
Correcting share capital and savings from a member's page in /admin/.

Driven through the real page, GET then POST, so the hidden "figure shown"
inputs and the fieldsets are exercised as staff meet them.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from accounts.models import MemberDocument, Membership, User
from audit.models import AuditLog
from contributions.services import record_contribution
from ledger.models import Journal
from reports.financials import balance_sheet

pytestmark = pytest.mark.django_db
ACTION = "member.balances_edited_by_platform"


@pytest.fixture
def operator(client):
    user = User.objects.create_user(
        email="ops@example.com", full_name="Ops", password="x", is_staff=True,
        is_superuser=True, two_factor_enabled=True)
    client.force_login(user)
    return user


def contribute(member, dues_type, amount):
    record_contribution(cooperative=member.cooperative, membership=member,
                        contribution_type=dues_type, amount=Decimal(amount),
                        channel="cash")


@pytest.fixture
def saved(member, dues_type):
    contribute(member, dues_type, "5000")
    return member


def url(member):
    return f"/admin/accounts/membership/{member.pk}/change/"


def open_page(client, member):
    """Everything a browser would post back from the page, unedited."""
    resp = client.get(url(member))
    assert resp.status_code == 200
    form = resp.context["adminform"].form
    data = {}
    for bound in form:
        value = bound.value()
        if bound.name == "photo":
            continue
        data[bound.html_name] = "" if value is None else value
        if bound.field.show_hidden_initial:
            assert f'name="{bound.html_initial_name}"' in resp.content.decode()
            data[bound.html_initial_name] = value
    for formset in resp.context["inline_admin_formsets"]:
        for bound in formset.formset.management_form:
            data[bound.html_name] = bound.value()
        for row in formset.formset.forms:
            for bound in row:
                if bound.name not in ("file", "DELETE"):
                    value = bound.value()
                    data[bound.html_name] = "" if value is None else value
    return data


def figures(member):
    fresh = Membership.all_objects.get(pk=member.pk)
    return fresh.share_capital, fresh.savings_balance


def test_both_figures_can_be_corrected(client, operator, saved):
    data = open_page(client, saved)
    assert Decimal(data["new_savings_balance"]) == Decimal("5000")
    data.update(share_capital="300000", new_savings_balance="7500.50",
                balance_reason="Passbook found")

    resp = client.post(url(saved), data)

    assert resp.status_code == 302, resp.context["errors"]
    assert figures(saved) == (Decimal("300000"), Decimal("7500.50"))
    log = AuditLog.all_objects.get(action=ACTION)
    assert log.actor == operator
    assert log.after["reason"] == "Passbook found"
    assert log.before == {"share_capital": "250000.00",
                          "savings_balance": "5000.00"}
    assert balance_sheet(saved.cooperative)["balanced"]


def add_document(member, **extra):
    return MemberDocument.all_objects.create(
        cooperative=member.cooperative, membership=member, doc_type="id",
        file="member_documents/id.pdf", **extra)


def test_a_member_with_documents_can_be_saved(client, operator, saved):
    doc = add_document(saved)
    data = open_page(client, saved)
    assert str(data["documents-0-id"]) == str(doc.pk)
    data.update({"new_savings_balance": "7500", "balance_reason": "x",
                 "documents-0-label": "NIN slip"})

    assert client.post(url(saved), data).status_code == 302

    assert figures(saved)[1] == Decimal("7500")
    doc.refresh_from_db()
    assert doc.label == "NIN slip" and doc.file.name


def test_a_document_of_another_member_cannot_be_slipped_in(
        client, operator, saved, make_member):
    add_document(saved)
    other = add_document(make_member(), label="Theirs")
    data = open_page(client, saved)
    data.update({"documents-0-id": other.pk, "documents-0-label": "Taken"})

    client.post(url(saved), data)

    other.refresh_from_db()
    assert other.label == "Theirs" and other.membership_id != saved.pk


def test_saving_something_else_leaves_the_balances_alone(
        client, operator, saved):
    journals = Journal.all_objects.count()
    data = open_page(client, saved)
    data["occupation"] = "Trader"

    assert client.post(url(saved), data).status_code == 302

    saved.refresh_from_db()
    assert saved.occupation == "Trader"
    assert figures(saved) == (Decimal("250000"), Decimal("5000"))
    assert Journal.all_objects.count() == journals
    assert not AuditLog.all_objects.filter(action=ACTION).exists()


@pytest.mark.parametrize("changes,field", [
    ({"new_savings_balance": "9000"}, "balance_reason"),
    ({"share_capital": "1"}, "balance_reason"),
    ({"new_savings_balance": "-1", "balance_reason": "x"},
     "new_savings_balance"),
    ({"share_capital": "-1", "balance_reason": "x"}, "share_capital"),
])
def test_refusals_are_shown_on_the_form(client, operator, saved, changes,
                                        field):
    resp = client.post(url(saved), {**open_page(client, saved), **changes})
    assert resp.status_code == 200
    assert field in resp.context["adminform"].form.errors
    assert figures(saved) == (Decimal("250000"), Decimal("5000"))


def test_a_contribution_made_meanwhile_is_not_wiped_out(
        client, operator, saved, dues_type):
    data = open_page(client, saved)
    contribute(saved, dues_type, "1000")
    data.update(new_savings_balance="5500", balance_reason="x")

    resp = client.post(url(saved), data)

    assert "new_savings_balance" in resp.context["adminform"].form.errors
    assert figures(saved)[1] == Decimal("6000")


def test_an_old_page_does_not_undo_newer_figures(
        client, operator, saved, dues_type):
    data = open_page(client, saved)
    contribute(saved, dues_type, "1000")
    Membership.all_objects.filter(pk=saved.pk).update(share_capital="260000")
    data["occupation"] = "Trader"

    assert client.post(url(saved), data).status_code == 302
    assert figures(saved) == (Decimal("260000"), Decimal("6000"))


def test_without_2fa_the_page_shows_savings_but_changes_nothing(
        client, operator, saved):
    data = open_page(client, saved)
    User.objects.filter(pk=operator.pk).update(two_factor_enabled=False)

    body = client.get(url(saved)).content.decode()
    assert "5000" in body and 'name="new_savings_balance"' not in body
    data.update(new_savings_balance="9000", balance_reason="x")
    assert client.post(url(saved), data).status_code == 403
    assert figures(saved)[1] == Decimal("5000")


def test_the_add_page_has_no_balance_correction(client, operator):
    resp = client.get("/admin/accounts/membership/add/")
    assert resp.status_code == 200
    assert 'name="new_savings_balance"' not in resp.content.decode()
