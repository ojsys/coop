"""
A society's public page, /c/<slug>: what a would-be member reads before asking
to join.

Pinned: it shows what the officers wrote and nothing private; it disappears
(as a plain 404) when the society is not live, is unlisted by the platform or
has the page switched off; the optional facts appear only when switched on;
only the society's officers can edit it; link previews carry the society's
name; and a platform email can send every society to its own page.
"""
from __future__ import annotations

import pytest
from django.core import mail
from django.test import override_settings
from rest_framework.test import APIClient

from accounts.models import Membership, Role, User
from core.context import use_tenant
from loans.models import LoanProduct
from platform_admin import mailing
from tenants.models import Cooperative

pytestmark = pytest.mark.django_db


def _page(slug):
    return f"/api/v1/public/societies/{slug}/"


def _officer(coop, role="secretary", email="sec@imole.test"):
    with use_tenant(coop):
        user = User.objects.create_user(email=email, full_name="Sola Sec",
                                        password="x")
        Membership.objects.create(
            user=user, member_no="S1",
            role=Role.objects.filter(slug=role).first())
    client = APIClient()
    client.force_authenticate(user)
    return client


@pytest.fixture
def described(coop):
    Cooperative.objects.filter(pk=coop.pk).update(
        tagline="Savings and loans for Lagos traders",
        about="Founded by market women.", eligibility="Trade in Lagos.",
        member_benefits="Low-interest loans.", founded_year=2009,
        website="https://imole.coop", contact_email="hello@imole.test",
        bank_account_no="0123456789")
    coop.refresh_from_db()
    return coop


def test_the_page_shows_what_the_officers_wrote(described, member):
    response = APIClient().get(_page("imole"))

    assert response.status_code == 200
    data = response.data
    assert data["name"] == described.name
    assert data["tagline"] == "Savings and loans for Lagos traders"
    assert data["eligibility"] == "Trade in Lagos."
    assert data["founded_year"] == 2009
    assert data["contact_email"] == "hello@imole.test"
    assert data["summary"] == data["tagline"]
    assert data["verified"] is True


def test_nothing_private_is_on_it(described, member):
    data = APIClient().get(_page("imole")).data

    for private in ("bank_account_no", "bank_name", "status", "tier",
                    "member_cap", "join_code", "statement_footer"):
        assert private not in data
    assert data["member_count"] is None, "member count is opt-in"


def test_member_count_and_products_follow_the_switches(described, member):
    with use_tenant(described):
        LoanProduct.objects.create(name="Quick Loan", interest_rate="10",
                                   max_term_months=6)
        LoanProduct.objects.create(name="Retired", active=False)

    data = APIClient().get(_page("imole")).data
    assert [p["name"] for p in data["products"]["loans"]] == ["Quick Loan"]

    Cooperative.objects.filter(pk=described.pk).update(
        public_show_member_count=True, public_show_products=False)
    data = APIClient().get(_page("imole")).data
    assert data["member_count"] == 1
    assert data["products"] is None


@pytest.mark.parametrize("change", [
    {"public_page_enabled": False},
    {"publicly_listed": False},
    {"status": Cooperative.Status.SUSPENDED},
])
def test_a_hidden_society_is_a_plain_404(coop, change):
    Cooperative.objects.filter(pk=coop.pk).update(**change)

    assert APIClient().get(_page("imole")).status_code == 404


def test_an_unknown_society_is_a_404(db):
    assert APIClient().get(_page("nobody")).status_code == 404


def test_summary_falls_back_when_nothing_is_written(coop):
    data = APIClient().get(_page("imole")).data

    assert "multipurpose" in data["summary"]
    assert "Lagos" in data["summary"]


def test_officers_edit_the_page(coop):
    client = _officer(coop)

    response = client.patch(f"/api/v1/cooperatives/{coop.id}/", {
        "tagline": "Hello", "about": "  We save together.  ",
        "founded_year": 2001, "public_show_member_count": True,
        "public_page_enabled": False,
    }, format="json", HTTP_X_COOPERATIVE_ID=str(coop.id))

    assert response.status_code == 200, response.data
    coop.refresh_from_db()
    assert coop.tagline == "Hello"
    assert coop.about == "We save together."
    assert coop.public_show_member_count is True
    assert coop.public_page_enabled is False


def test_a_founding_year_in_the_future_is_refused(coop):
    response = _officer(coop).patch(
        f"/api/v1/cooperatives/{coop.id}/", {"founded_year": 3000},
        format="json", HTTP_X_COOPERATIVE_ID=str(coop.id))

    assert response.status_code == 400
    assert "founded_year" in response.data


def test_a_plain_member_cannot_edit_it(coop):
    client = _officer(coop, role="member", email="plain@imole.test")

    response = client.patch(f"/api/v1/cooperatives/{coop.id}/",
                            {"tagline": "Hijacked"}, format="json",
                            HTTP_X_COOPERATIVE_ID=str(coop.id))

    assert response.status_code in (403, 404)
    coop.refresh_from_db()
    assert coop.tagline == ""


# ── Link previews ──────────────────────────────────────────────────────────
@pytest.fixture
def built_index(tmp_path, settings):
    (tmp_path / "index.html").write_text(
        "<html><head><title>CooperativeOS</title>"
        '<meta name="description" content="Platform" />'
        '<meta property="og:title" content="CooperativeOS" />'
        '<meta property="og:description" content="Platform" />'
        '<meta property="og:url" content="https://example.test/" />'
        '<meta name="twitter:title" content="CooperativeOS" />'
        "</head></html>", encoding="utf-8")
    settings.FRONTEND_DIST = str(tmp_path)


def test_a_shared_page_previews_as_the_society(built_index, described):
    html = APIClient().get("/c/imole").content.decode()

    assert f"<title>{described.name}</title>" in html
    assert f'og:title" content="{described.name}"' in html
    assert 'twitter:title" content="' + described.name in html
    assert 'og:description" content="Savings and loans for Lagos traders"' in html
    assert "/c/imole" in html


def test_a_hidden_society_previews_as_the_platform(built_index, coop):
    Cooperative.objects.filter(pk=coop.pk).update(public_page_enabled=False)

    html = APIClient().get("/c/imole").content.decode()

    assert "<title>CooperativeOS</title>" in html


def test_preview_text_is_escaped(built_index, coop):
    Cooperative.objects.filter(pk=coop.pk).update(
        tagline='"><script>x</script>')

    html = APIClient().get("/c/imole").content.decode()

    assert "<script>" not in html


# ── Announcing it ──────────────────────────────────────────────────────────
@override_settings(SITE_URL="https://app.example.test")
def test_each_society_is_sent_its_own_page(coop, other_coop):
    _officer(coop, role="chairperson", email="chair@imole.test")
    _officer(other_coop, role="secretary", email="sec@aba.test")
    admin = User.objects.create_user(email="ops@platform.test",
                                     full_name="Ops", password="x",
                                     is_platform_admin=True)
    client = APIClient()
    client.force_authenticate(admin)
    mail.outbox.clear()

    draft = client.post("/api/v1/platform-emails/", {
        "subject": "New: your public page",
        "body": "See [your page]({{public_page}}).",
        "audience": "selected", "cooperatives": [coop.id, other_coop.id],
        "include_contact_email": False,
    }, format="json")
    assert draft.status_code == 201, draft.data
    client.post(f"/api/v1/platform-emails/{draft.data['id']}/send/")

    html = {m.to[0]: m.alternatives[0][0] for m in mail.outbox}
    assert 'href="https://app.example.test/c/imole"' in html["chair@imole.test"]
    assert 'href="https://app.example.test/c/aba"' in html["sec@aba.test"]


def test_the_placeholder_has_a_fallback():
    text = mailing.personalise("{{public_page}}", name="", cooperative="")
    assert text.endswith("/c/")


# ── Find a cooperative (/cooperatives) ─────────────────────────────────────
DIRECTORY = "/api/v1/public/directory/"


_PHONES = iter(range(10_000, 99_999))


def _members(coop, n, prefix):
    out = []
    with use_tenant(coop):
        for i in range(n):
            user = User.objects.create_user(
                email=f"{prefix}{i}@example.test", full_name=f"{prefix} {i}",
                phone=f"080500{next(_PHONES)}")
            out.append(Membership.objects.create(
                user=user, member_no=f"{prefix}-{i}"))
    return out


def _pay(coop, memberships, dues):
    from contributions.services import record_contribution

    for m in memberships:
        record_contribution(cooperative=coop, membership=m,
                            contribution_type=dues, amount="1000",
                            channel="cash")


@pytest.fixture
def dues_for():
    from contributions.models import ContributionType
    from ledger.models import Account

    def make(coop):
        with use_tenant(coop):
            return ContributionType.objects.create(
                name="Dues", slug="dues",
                frequency=ContributionType.Frequency.MONTHLY,
                kind=ContributionType.Kind.MANDATORY, expected_amount="1000",
                gl_account=Account.all_objects.get(cooperative=coop,
                                                   code="2000"))
    return make


def test_the_most_active_society_ranks_first(coop, other_coop, dues_for):
    big_idle = _members(coop, 6, "imo")
    small_busy = _members(other_coop, 4, "aba")
    _pay(coop, big_idle[:1], dues_for(coop))
    _pay(other_coop, small_busy, dues_for(other_coop))

    active = APIClient().get(DIRECTORY).data
    largest = APIClient().get(DIRECTORY, {"sort": "largest"}).data

    assert [r["slug"] for r in active["results"]] == ["aba", "imole"]
    assert active["results"][0]["activity"] == "Very active"
    assert [r["slug"] for r in largest["results"]] == ["imole", "aba"]


def test_member_numbers_stay_private_unless_published(coop):
    _members(coop, 3, "imo")
    row = APIClient().get(DIRECTORY).data["results"][0]
    assert row["member_count"] is None

    Cooperative.objects.filter(pk=coop.pk).update(public_show_member_count=True)
    row = APIClient().get(DIRECTORY).data["results"][0]
    assert row["member_count"] == 3
    for private in ("n_members", "n_active", "contact_email", "bank_account_no"):
        assert private not in row


@pytest.mark.parametrize("change", [
    {"public_directory": False},
    {"public_page_enabled": False},
    {"publicly_listed": False},
    {"status": Cooperative.Status.SUSPENDED},
])
def test_a_society_can_stay_out(coop, change):
    _members(coop, 3, "imo")
    Cooperative.objects.filter(pk=coop.pk).update(**change)

    assert APIClient().get(DIRECTORY).data["count"] == 0


def test_an_empty_society_is_not_listed_yet(coop):
    _members(coop, 2, "imo")

    assert APIClient().get(DIRECTORY).data["count"] == 0
    assert APIClient().get(_page("imole")).status_code == 200


def test_search_and_filters(coop, other_coop):
    _members(coop, 3, "imo")
    _members(other_coop, 3, "aba")
    Cooperative.objects.filter(pk=other_coop.pk).update(
        state="Abia", coop_type="Traders")

    client = APIClient()
    assert [r["slug"] for r in client.get(DIRECTORY, {"q": "imole"}).data["results"]] == ["imole"]
    assert [r["slug"] for r in client.get(DIRECTORY, {"state": "abia"}).data["results"]] == ["aba"]
    assert [r["slug"] for r in client.get(DIRECTORY, {"type": "traders"}).data["results"]] == ["aba"]
    facets = client.get(DIRECTORY).data["facets"]
    assert facets["states"] == ["Abia", "Lagos"]
    assert "traders" in facets["types"]


def test_the_directory_is_paged(coop):
    from tenants.services import provision_cooperative

    for i in range(13):
        c = provision_cooperative(name=f"Society {i}", slug=f"society-{i}")
        _members(c, 3, f"s{i}x")

    first = APIClient().get(DIRECTORY).data
    second = APIClient().get(DIRECTORY, {"page": 2}).data
    assert first["count"] == 13 and len(first["results"]) == 12
    assert len(second["results"]) == 1


def test_the_directory_previews_as_itself(built_index, db):
    html = APIClient().get("/cooperatives").content.decode()

    assert "<title>Find a cooperative</title>" in html
    assert 'og:title" content="Find a cooperative"' in html
