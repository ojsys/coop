"""The audit log names members and their figures: office-holders only."""
from __future__ import annotations

import pytest
from rest_framework.test import APIClient

from accounts.models import Role, User
from audit.services import record_action

pytestmark = pytest.mark.django_db

URL = "/api/v1/audit-logs/"


def read(user, coop):
    client = APIClient()
    client.force_authenticate(user)
    client.credentials(HTTP_X_COOPERATIVE_ID=str(coop.pk))
    return client.get(URL)


@pytest.fixture(autouse=True)
def entry(coop, member):
    return record_action(cooperative=coop, action="member.test",
                         entity=member)


@pytest.mark.parametrize("slug", ["member", None])
def test_an_ordinary_member_cannot_read_it(coop, member, slug):
    member.role = slug and Role.all_objects.get(cooperative=coop, slug=slug)
    member.save()
    assert read(member.user, coop).status_code == 403


@pytest.mark.parametrize("slug", ["secretary", "treasurer", "chairperson"])
def test_officers_can(coop, member, slug):
    member.role = Role.all_objects.get(cooperative=coop, slug=slug)
    member.save()
    resp = read(member.user, coop)
    assert resp.status_code == 200
    assert resp.json()["count"] == 1


def test_a_read_only_office_can(coop, member, observer_role):
    member.role = observer_role
    member.save()
    assert read(member.user, coop).status_code == 200


def test_platform_staff_can(coop):
    staff = User.objects.create_user(email="ops@example.com", password="pw",
                                     full_name="Ops", is_platform_admin=True)
    assert read(staff, coop).json()["count"] == 1


def test_an_officer_of_another_society_cannot(coop, member, other_coop):
    member.role = Role.all_objects.get(cooperative=coop, slug="secretary")
    member.save()
    assert read(member.user, other_coop).status_code == 403


def test_signed_out_cannot(coop):
    assert APIClient().get(URL).status_code in (401, 403)
