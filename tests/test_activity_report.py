"""The society activity report: a period's figures, exported as a PDF."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from accounts.models import Membership, Role, User
from contributions.services import record_contribution
from core.context import use_tenant
from loans.models import Loan, LoanProduct
from loans.services import approve_loan
from reports.activity_report import (ReportPeriodError, build_activity_report,
                                     parse_period, render_activity_report_pdf)

pytestmark = pytest.mark.django_db


def _client(user):
    token, _ = Token.objects.get_or_create(user=user)
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
    return c


def _officer(coop, email="sec@imole.coop", slug=Role.SECRETARY):
    with use_tenant(coop):
        user = User.objects.create_user(email=email, full_name="Sade Secretary",
                                        password="x")
        Membership.objects.create(user=user, member_no="SEC1",
                                  role=Role.objects.filter(slug=slug).first())
    return user


def _today():
    return timezone.localdate()


@pytest.fixture
def busy(coop, member, dues_type):
    """A month with a contribution, a cash loan and a repayment due."""
    with use_tenant(coop):
        record_contribution(cooperative=coop, membership=member,
                            contribution_type=dues_type, amount="5000",
                            channel="cash")
        record_contribution(cooperative=coop, membership=member,
                            contribution_type=dues_type, amount="7000",
                            channel="cash",
                            occurred_at=timezone.now() - timedelta(days=400))
        product = LoanProduct.objects.create(
            name="Quick", interest_rate=Decimal("10"),
            max_amount=Decimal("400000"), max_term_months=6)
        loan = Loan.objects.create(membership=member, product=product,
                                   principal=Decimal("100000"), term_months=6)
    from loans.services import disburse_loan

    officer = _officer(coop)
    with use_tenant(coop):
        approve_loan(loan, actor=officer, approve=True, auto_disburse=False)
        loan.refresh_from_db()
        disburse_loan(loan, actor=officer)
    return coop


def test_the_period_defaults_to_this_month():
    start, end = parse_period(None, None)
    assert start == _today().replace(day=1) and end == _today()


@pytest.mark.parametrize("s,e", [("2026-02-01", "2026-01-01"),
                                 ("2024-01-01", "2026-01-01"),
                                 ("yesterday", None)])
def test_bad_periods_are_refused(s, e):
    with pytest.raises(ReportPeriodError):
        parse_period(s, e)


def test_only_the_periods_money_is_counted(busy, member):
    data = build_activity_report(busy, _today().replace(day=1), _today())

    s = data["summary"]
    # The contribution from 400 days ago is outside the period.
    assert s["contributions"] == Decimal("5000")
    assert s["contribution_count"] == 1
    assert s["loans_disbursed"] == Decimal("100000")
    assert s["loans_disbursed_count"] == 1
    assert s["savings_close"] - s["savings_open"] == Decimal("5000")
    assert data["loans"]["disbursed"][0]["member_no"] == member.member_no
    assert data["largest_outflows"][0]["what"] == "Loan disbursed"


def test_an_empty_period_still_renders(coop):
    data = build_activity_report(coop, date(2025, 1, 1), date(2025, 1, 31))
    pdf = render_activity_report_pdf(data, coop)
    assert pdf[:4] == b"%PDF"


def test_officers_download_it(busy):
    officer = User.objects.get(email="sec@imole.coop")
    r = _client(officer).get(
        "/api/v1/reports/activity-report-pdf/",
        {"start": str(_today().replace(day=1)), "end": str(_today())},
        HTTP_X_COOPERATIVE_ID=str(busy.id))

    assert r.status_code == 200, r.content[:200]
    assert r["Content-Type"] == "application/pdf"
    assert r.content[:4] == b"%PDF"
    assert "activity-report-imole" in r["Content-Disposition"]


def test_ordinary_members_cannot(busy, member):
    member.user.set_password("x")
    member.user.save()
    r = _client(member.user).get("/api/v1/reports/activity-report-pdf/",
                                 HTTP_X_COOPERATIVE_ID=str(busy.id))
    assert r.status_code == 403


def test_a_bad_period_is_a_400(busy):
    officer = User.objects.get(email="sec@imole.coop")
    r = _client(officer).get("/api/v1/reports/activity-report-pdf/",
                             {"start": "2026-05-01", "end": "2026-04-01"},
                             HTTP_X_COOPERATIVE_ID=str(busy.id))
    assert r.status_code == 400
