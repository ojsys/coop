"""
A member's name, phone and bank details, saved from their page in /admin/.

Through the real page: the form's own save() did this correctly all along, but
the admin saves with commit=False, so none of it used to happen.
"""
from __future__ import annotations

import pytest

from accounts.models import Membership, User
from loans.models import Loan, LoanProduct
from tests.test_admin_balance_edits import (  # noqa: F401
    open_page, operator, url)

pytestmark = pytest.mark.django_db


def post(client, member, **changes):
    return client.post(url(member), {**open_page(client, member), **changes})


def errors(resp):
    assert resp.status_code == 200
    return resp.context["adminform"].form.errors


def test_name_and_phone_are_saved(client, operator, member):  # noqa: F811
    resp = post(client, member, full_name="Adebayo A. Okonkwo",
                phone="0803 000 0001")
    assert resp.status_code == 302
    member.user.refresh_from_db()
    assert member.user.full_name == "Adebayo A. Okonkwo"
    assert member.user.phone == "+2348030000001"


@pytest.mark.parametrize("phone", ["12", "not a phone"])
def test_an_invalid_phone_is_refused(client, operator, member,  # noqa: F811
                                     phone):
    assert "phone" in errors(post(client, member, phone=phone))


def test_someone_elses_phone_is_refused(client, operator, member,  # noqa: F811
                                        make_member):
    other = make_member(phone="08030000009")
    assert "phone" in errors(post(client, member, phone="08030000009"))
    other.user.refresh_from_db()
    assert other.user.phone == "+2348030000009"


def test_phone_can_be_cleared_only_if_there_is_an_email(
        client, operator, member):  # noqa: F811
    assert post(client, member, phone="").status_code == 302
    member.user.refresh_from_db()
    assert member.user.phone is None

    User.objects.filter(pk=member.user_id).update(
        email=None, phone="+2348030000002")
    assert "phone" in errors(post(client, member, phone=""))


def test_a_blank_name_is_refused(client, operator, member):  # noqa: F811
    assert "full_name" in errors(post(client, member, full_name=" "))


def test_an_old_unparseable_phone_does_not_block_other_edits(
        client, operator, member):  # noqa: F811
    User.objects.filter(pk=member.user_id).update(phone="ext 12")
    assert post(client, member, occupation="Trader").status_code == 302
    member.user.refresh_from_db()
    assert member.user.phone == "ext 12"


def test_switching_the_user_does_not_rename_the_new_one(
        client, operator, member):  # noqa: F811
    new = User.objects.create_user(email="new@example.com",
                                   full_name="New Person",
                                   phone="08030000003")
    assert post(client, member, user=new.pk).status_code == 302
    assert Membership.all_objects.get(pk=member.pk).user == new
    new.refresh_from_db()
    assert (new.full_name, new.phone) == ("New Person", "+2348030000003")


def test_bank_details_reach_a_pending_loan(client, operator,  # noqa: F811
                                           member):
    product = LoanProduct.all_objects.create(
        cooperative=member.cooperative, name="Quick")
    loan = Loan.all_objects.create(
        cooperative=member.cooperative, membership=member, product=product,
        principal="1000", term_months=3, status=Loan.Status.PENDING)

    resp = post(client, member, bank_name="GTBank", bank_code="058",
                bank_account_no="0123456789")
    assert resp.status_code == 302
    loan.refresh_from_db()
    assert loan.destination_account_no == "0123456789"
    assert loan.destination_bank_code == "058"
