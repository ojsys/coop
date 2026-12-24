"""The developer guide at /admin/dev-docs/ is readable by staff only.

It describes the security controls and fraud thresholds, so an anonymous
visitor or an ordinary member must never get the page.
"""
from __future__ import annotations

import pytest

from accounts.models import User

URL = "/admin/dev-docs/"


@pytest.mark.django_db
def test_anonymous_is_sent_to_login(client):
    response = client.get(URL)
    assert response.status_code == 302
    assert "/admin/login/" in response["Location"]


@pytest.mark.django_db
def test_non_staff_user_is_refused(client):
    user = User.objects.create_user(email="member@example.com", password="x")
    client.force_login(user)
    response = client.get(URL)
    assert response.status_code == 302
    assert "/admin/login/" in response["Location"]


@pytest.mark.django_db
def test_staff_without_admin_access_can_read_it(client):
    user = User.objects.create_user(email="dev@example.com", password="x",
                                    is_staff=True)
    client.force_login(user)
    response = client.get(URL)
    assert response.status_code == 200
    body = response.content.decode()
    assert "CooperativeOS" in body
    assert response["X-Robots-Tag"] == "noindex, nofollow"
    assert "no-cache" in response["Cache-Control"]


@pytest.mark.django_db
def test_inactive_staff_is_refused(client):
    user = User.objects.create_user(email="old@example.com", password="x",
                                    is_staff=True, is_active=False)
    client.force_login(user)
    assert client.get(URL).status_code == 302


def test_the_page_is_not_under_a_served_directory():
    from django.conf import settings

    from core.views_web import DEV_DOCS
    assert DEV_DOCS.is_file()
    served = [settings.STATIC_ROOT, settings.FRONTEND_DIST,
              *getattr(settings, "STATICFILES_DIRS", [])]
    for root in served:
        if root:
            assert not str(DEV_DOCS).startswith(str(root))


@pytest.mark.django_db
def test_staff_can_log_in_through_the_admin_form_and_land_on_it(client):
    """The real path: a staff-only account signs in at the admin login page.

    The admin itself would refuse this account (it is not a platform admin),
    so this checks the login form still accepts it and follows ``next``.
    """
    User.objects.create_user(email="intern@example.com",
                             password="a-long-password-1", is_staff=True)
    response = client.post(f"/admin/login/?next={URL}",
                           {"username": "intern@example.com",
                            "password": "a-long-password-1",
                            "next": URL})
    assert response.status_code == 302
    assert response["Location"] == URL
    assert client.get(URL).status_code == 200
    # ...and the admin proper stays closed to it.
    assert client.get("/admin/").status_code == 302
