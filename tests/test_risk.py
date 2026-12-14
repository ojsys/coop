"""
Fraud checks: the platform watching money leave a society.

The threat is a society's own officers. Dual control stops one of them; it does
not stop two working together, a sole Secretary, or an officer quietly pointing
a member's account at their own. So money leaving is screened, the platform
owners are told, high-risk payments are held until the platform releases them,
and a few random members are shown each large loan or withdrawal.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core import mail
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from accounts.models import Membership, Role, User
from approvals.models import ApprovalRequest
from approvals.services import ApprovalError, decide_request
from core.context import use_tenant
from ledger.models import Account
from ledger.services import Line, post_journal
from loans.models import Loan, LoanProduct
from loans.services import LoanError, approve_loan
from payments.models import Payout
from payments.services import wallet_balance, withdraw_wallet
from risk import services as risk
from risk.models import RiskAlert, WitnessNotice

pytestmark = pytest.mark.django_db


# ── Fixtures ────────────────────────────────────────────────────────────────
def _client(user):
    token, _ = Token.objects.get_or_create(user=user)
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
    return c


def _h(coop):
    return {"HTTP_X_COOPERATIVE_ID": str(coop.id)}


def _person(coop, email, slug=Role.MEMBER, *, verified=True, account=""):
    with use_tenant(coop):
        user = User.objects.create_user(email=email, full_name=f"{email} Name",
                                        password="x")
        m = Membership.objects.create(
            user=user, member_no=email[:6],
            role=Role.objects.filter(slug=slug).first(),
            verified_at=timezone.now() if verified else None,
            bank_account_no=account)
    _age(m)
    return m


def _age(membership, days=400):
    """Members in these tests joined long ago, unless a test says otherwise."""
    Membership.all_objects.filter(pk=membership.pk).update(
        created_at=timezone.now() - timedelta(days=days))
    membership.refresh_from_db()


def _acct(coop, code, name, kind=Account.Kind.ASSET):
    a, _ = Account.all_objects.get_or_create(
        cooperative=coop, code=code,
        defaults={"name": name, "kind": kind, "system": True})
    return a


@pytest.fixture(autouse=True)
def limits(settings):
    settings.RISK = {
        "LARGE_AMOUNT": "500000", "HOLD_AMOUNT": "2000000",
        "UNLINKED_AMOUNT": "250000", "WITNESS_AMOUNT": "500000",
        "SHARE_MIN_FUNDS": "100000000",  # share rules off unless a test wants
    }


@pytest.fixture
def platform_admin(db):
    return User.objects.create_user(email="owner@platform.test",
                                    full_name="Platform Owner", password="x",
                                    is_platform_admin=True)


@pytest.fixture
def banked_coop(coop):
    coop.bank_name, coop.bank_code = "Access Bank", "044"
    coop.bank_account_name = "Imole Cooperative Society"
    coop.bank_account_no = "0123456789"
    coop.save()
    return coop


@pytest.fixture
def funded(banked_coop):
    with use_tenant(banked_coop):
        post_journal(cooperative=banked_coop, reference="FUND", memo="fund",
                     lines=[Line(account=_acct(banked_coop, "1020", "Wallet"),
                                 debit=Decimal("5000000")),
                            Line(account=_acct(banked_coop, "1010", "Bank"),
                                 credit=Decimal("5000000"))])
    return banked_coop


@pytest.fixture
def stub(monkeypatch):
    from payments import services

    class _Stub:
        sent = []

        def create_transfer_recipient(self, **kw):
            return "RCP_1"

        def initiate_transfer(self, **kw):
            _Stub.sent.append(kw)
            return {"status": "pending", "transfer_code": "TRF_1",
                    "raw": {"status": "pending"}}

    _Stub.sent = []
    monkeypatch.setattr(services, "get_provider", lambda n: _Stub())
    return _Stub


@pytest.fixture
def secretary(coop):
    return _person(coop, "sec@imole.coop", Role.SECRETARY).user


@pytest.fixture
def treasurer(coop):
    return _person(coop, "tre@imole.coop", Role.TREASURER).user


@pytest.fixture
def borrower(coop, member):
    member.bank_name, member.bank_code = "Access Bank", "044"
    member.bank_account_no = "1111111111"
    member.save()
    _age(member)
    return member


@pytest.fixture
def product(coop):
    with use_tenant(coop):
        return LoanProduct.objects.create(
            name="Big", interest_rate=Decimal("10"),
            max_amount=Decimal("10000000"), max_term_months=12)


def _loan(coop, membership, product, principal):
    with use_tenant(coop):
        loan = Loan.objects.create(
            membership=membership, product=product,
            principal=Decimal(principal), interest_rate=Decimal("10"),
            term_months=6)
    loan.snapshot_destination()
    loan.save()
    return loan


# ── Money not tied to a member's request ───────────────────────────────────
def test_a_large_wallet_withdrawal_is_held_not_sent(funded, stub,
                                                    platform_admin):
    with use_tenant(funded):
        payout = withdraw_wallet(funded, amount="300000")

    assert payout.status == Payout.Status.HELD
    assert stub.sent == []  # the provider was never called
    # Set aside, so nothing else can spend it while the platform decides.
    assert wallet_balance(funded) == Decimal("4700000")
    alert = RiskAlert.all_objects.get()
    assert alert.status == RiskAlert.Status.HELD
    assert alert.findings[0]["rule"] == "unlinked_outflow"


def test_the_platform_owners_are_emailed(funded, stub, platform_admin,
                                         django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        with use_tenant(funded):
            withdraw_wallet(funded, amount="300000")

    to_platform = [m for m in mail.outbox if platform_admin.email in m.to]
    assert to_platform and "HELD" in to_platform[0].subject


def test_a_small_wallet_withdrawal_goes_straight_through(funded, stub):
    with use_tenant(funded):
        payout = withdraw_wallet(funded, amount="50000")

    assert payout.status == Payout.Status.PENDING
    assert not RiskAlert.all_objects.exists()


def test_releasing_sends_it(funded, stub, platform_admin):
    with use_tenant(funded):
        payout = withdraw_wallet(funded, amount="300000")
    alert = RiskAlert.all_objects.get()

    risk.release(alert, actor=platform_admin, note="Called the chair")

    payout.refresh_from_db()
    assert payout.status == Payout.Status.PENDING
    assert len(stub.sent) == 1
    alert.refresh_from_db()
    assert alert.status == RiskAlert.Status.RELEASED
    assert alert.reviewed_by == platform_admin


def test_blocking_returns_the_money_to_the_wallet(funded, stub,
                                                  platform_admin):
    with use_tenant(funded):
        payout = withdraw_wallet(funded, amount="300000")

    risk.block(RiskAlert.all_objects.get(), actor=platform_admin)

    payout.refresh_from_db()
    assert payout.status == Payout.Status.FAILED
    assert payout.reversal_journal is not None
    assert wallet_balance(funded) == Decimal("5000000")
    assert stub.sent == []


def test_a_wallet_withdrawal_after_a_collection_account_change_is_held(
        funded, stub):
    from tenants.models import BankDetailChange

    BankDetailChange.all_objects.create(
        cooperative=funded, bank_account_no="0123456789",
        applied_at=timezone.now())
    with use_tenant(funded):
        payout = withdraw_wallet(funded, amount="10000")

    assert payout.status == Payout.Status.HELD
    assert "fresh_destination" in [
        f["rule"] for f in RiskAlert.all_objects.get().findings]


def test_a_big_share_of_member_funds_leaving_in_a_day_is_held(
        funded, stub, settings, member, member_funds):
    settings.RISK = {**settings.RISK, "SHARE_MIN_FUNDS": "100000",
                     "UNLINKED_AMOUNT": "100000000"}
    with use_tenant(funded):
        post_journal(cooperative=funded, reference="SAVE", memo="saved",
                     lines=[Line(account=_acct(funded, "1010", "Bank"),
                                 debit=Decimal("1000000")),
                            Line(account=member_funds, membership=member,
                                 credit=Decimal("1000000"))])
        first = withdraw_wallet(funded, amount="150000")
        second = withdraw_wallet(funded, amount="200000")

    assert first.status == Payout.Status.PENDING
    assert second.status == Payout.Status.HELD  # 350k is 35% of 1m in a day
    rules = [f["rule"] for f in RiskAlert.all_objects.get(
        subject_id=second.pk).findings]
    assert "velocity" in rules


# ── Loans ───────────────────────────────────────────────────────────────────
def test_a_loan_to_an_account_an_officer_just_changed_is_held(
        funded, stub, borrower, product, secretary):
    borrower.bank_changed_at = timezone.now()
    borrower.bank_changed_by = secretary
    borrower.save()
    loan = _loan(funded, borrower, product, "100000")

    with use_tenant(funded):
        approve_loan(loan, actor=secretary, approve=True)

    loan.refresh_from_db()
    # Not disbursed: no schedule, no "your loan has been paid" to the member.
    assert loan.status == Loan.Status.APPROVED
    assert Payout.all_objects.get().status == Payout.Status.HELD
    assert stub.sent == []


def test_a_held_loan_cannot_be_paid_another_way(funded, stub, borrower,
                                                product, secretary):
    from loans.services import disburse_loan

    borrower.bank_changed_at = timezone.now()
    borrower.bank_changed_by = secretary
    borrower.save()
    loan = _loan(funded, borrower, product, "100000")
    with use_tenant(funded):
        approve_loan(loan, actor=secretary, approve=True)
        loan.refresh_from_db()
        with pytest.raises(LoanError, match="held"):
            disburse_loan(loan, actor=secretary)


def test_releasing_a_held_loan_disburses_it(funded, stub, borrower, product,
                                            secretary, platform_admin):
    borrower.bank_changed_at = timezone.now()
    borrower.bank_changed_by = secretary
    borrower.save()
    loan = _loan(funded, borrower, product, "100000")
    with use_tenant(funded):
        approve_loan(loan, actor=secretary, approve=True)

    risk.release(RiskAlert.all_objects.get(status="held"),
                 actor=platform_admin)

    loan.refresh_from_db()
    from loans.models import RepaymentInstalment

    assert loan.status == Loan.Status.DISBURSED
    assert RepaymentInstalment.all_objects.filter(loan=loan).exists()


def test_blocking_a_held_loan_rejects_it(funded, stub, borrower, product,
                                         secretary, platform_admin):
    borrower.bank_changed_at = timezone.now()
    borrower.bank_changed_by = secretary
    borrower.save()
    loan = _loan(funded, borrower, product, "100000")
    with use_tenant(funded):
        approve_loan(loan, actor=secretary, approve=True)

    risk.block(RiskAlert.all_objects.get(status="held"), actor=platform_admin)

    loan.refresh_from_db()
    assert loan.status == Loan.Status.REJECTED
    assert wallet_balance(funded) == Decimal("5000000")


def test_a_member_changing_their_own_account_is_only_reported(
        funded, stub, borrower, product, secretary):
    borrower.bank_changed_at = timezone.now()
    borrower.bank_changed_by = borrower.user
    borrower.save()
    loan = _loan(funded, borrower, product, "100000")
    with use_tenant(funded):
        approve_loan(loan, actor=secretary, approve=True)

    assert Payout.all_objects.get().status == Payout.Status.PENDING
    assert RiskAlert.all_objects.get().status == RiskAlert.Status.OPEN


def test_an_account_shared_with_another_member_is_held(
        funded, stub, borrower, product, secretary):
    # An officer's own account on a member's record: the ghost-member pattern.
    _person(funded, "ghost@imole.coop", Role.TREASURER, account="1111111111")
    loan = _loan(funded, borrower, product, "100000")
    with use_tenant(funded):
        approve_loan(loan, actor=secretary, approve=True)

    alert = RiskAlert.all_objects.get()
    assert alert.status == RiskAlert.Status.HELD
    assert "(officer)" in alert.findings[0]["message"]


def test_a_large_loan_is_reported_but_not_held(funded, stub, borrower,
                                               product, secretary, treasurer,
                                               settings):
    settings.RISK = {**settings.RISK, "WITNESS_AMOUNT": "100000000"}
    loan = _loan(funded, borrower, product, "600000")
    with use_tenant(funded):
        req = ApprovalRequest.objects.create(
            action=ApprovalRequest.Action.LOAN_APPROVE, object_id=loan.id,
            requested_by=secretary)
        decide_request(req, actor=treasurer, approve=True)

    alert = RiskAlert.all_objects.get()
    assert alert.status == RiskAlert.Status.OPEN
    assert [f["rule"] for f in alert.findings] == ["large_amount"]


def test_one_officer_cannot_approve_a_large_loan_alone(
        funded, stub, borrower, product, secretary, settings):
    settings.RISK = {**settings.RISK, "WITNESS_AMOUNT": "100000000"}
    loan = _loan(funded, borrower, product, "600000")
    with use_tenant(funded), pytest.raises(LoanError, match="second officer"):
        approve_loan(loan, actor=secretary, approve=True)


def test_the_approve_button_sends_a_large_loan_to_approvals(
        funded, stub, borrower, product, secretary, treasurer, settings):
    settings.RISK = {**settings.RISK, "WITNESS_AMOUNT": "100000000"}
    loan = _loan(funded, borrower, product, "600000")

    resp = _client(secretary).post(f"/api/v1/loans/{loan.id}/approve/",
                                   **_h(funded))
    assert resp.status_code == 202, resp.content
    assert resp.json()["sent_to_approvals"] is True
    loan.refresh_from_db()
    assert loan.status == Loan.Status.PENDING
    # Pressing it twice does not queue it twice.
    _client(secretary).post(f"/api/v1/loans/{loan.id}/approve/", **_h(funded))
    req = ApprovalRequest.all_objects.get(
        action=ApprovalRequest.Action.LOAN_APPROVE, object_id=loan.id)

    with use_tenant(funded):
        decide_request(req, actor=treasurer, approve=True)
    loan.refresh_from_db()
    assert loan.status == Loan.Status.DISBURSED


def test_a_small_loan_is_still_approved_directly(funded, stub, borrower,
                                                 product, secretary):
    loan = _loan(funded, borrower, product, "100000")

    resp = _client(secretary).post(f"/api/v1/loans/{loan.id}/approve/",
                                   **_h(funded))
    assert resp.status_code == 200, resp.content
    loan.refresh_from_db()
    assert loan.status == Loan.Status.DISBURSED


def test_a_name_the_bank_does_not_recognise_is_held(
        funded, stub, borrower, product, secretary, monkeypatch):
    from payments import providers

    class _Resolver:
        def resolve_account(self, **kw):
            return "CHUKWUDI EZE"

    monkeypatch.setattr(providers, "get_provider", lambda n: _Resolver())
    loan = _loan(funded, borrower, product, "100000")
    with use_tenant(funded):
        approve_loan(loan, actor=secretary, approve=True)

    alert = RiskAlert.all_objects.get()
    assert alert.status == RiskAlert.Status.HELD
    assert "CHUKWUDI EZE" in alert.findings[0]["message"]


def test_a_sole_secretary_approving_their_own_large_request_is_held(
        funded, stub, borrower, product, settings):
    settings.RISK = {**settings.RISK, "WITNESS_AMOUNT": "100000000",
                     "LARGE_AMOUNT": "100000000"}
    sole = _person(funded, "only@imole.coop", Role.SECRETARY).user
    loan = _loan(funded, borrower, product, "300000")
    with use_tenant(funded):
        req = ApprovalRequest.objects.create(
            action=ApprovalRequest.Action.LOAN_APPROVE, object_id=loan.id,
            requested_by=sole)
        decide_request(req, actor=sole, approve=True)

    alert = RiskAlert.all_objects.get()
    assert alert.status == RiskAlert.Status.HELD
    assert "self_approved" in [f["rule"] for f in alert.findings]


# ── Savings withdrawals ────────────────────────────────────────────────────
@pytest.fixture
def saver(coop, borrower, member_funds):
    with use_tenant(coop):
        post_journal(cooperative=coop, reference="SAVE", memo="saved",
                     lines=[Line(account=_acct(coop, "1010", "Bank"),
                                 debit=Decimal("3000000")),
                            Line(account=member_funds, membership=borrower,
                                 credit=Decimal("3000000"))])
    return borrower


def test_a_very_large_withdrawal_is_held_and_not_posted(
        coop, saver, secretary, treasurer, settings):
    from savings.services import request_withdrawal

    settings.RISK = {**settings.RISK, "WITNESS_AMOUNT": "100000000"}
    with use_tenant(coop):
        withdrawal, req = request_withdrawal(
            cooperative=coop, membership=saver, amount="2500000",
            requested_by=secretary)
        decide_request(req, actor=treasurer, approve=True)

    withdrawal.refresh_from_db()
    assert not withdrawal.is_paid
    assert req.outcome["message"].startswith("Approved, but held")


def test_releasing_a_held_withdrawal_posts_it(coop, saver, secretary,
                                              treasurer, platform_admin,
                                              settings):
    from savings.services import request_withdrawal

    settings.RISK = {**settings.RISK, "WITNESS_AMOUNT": "100000000"}
    with use_tenant(coop):
        withdrawal, req = request_withdrawal(
            cooperative=coop, membership=saver, amount="2500000",
            requested_by=secretary)
        decide_request(req, actor=treasurer, approve=True)

    risk.release(RiskAlert.all_objects.get(), actor=platform_admin)

    withdrawal.refresh_from_db()
    assert withdrawal.is_paid


# ── Witnesses ───────────────────────────────────────────────────────────────
@pytest.fixture
def crowd(coop):
    return [_person(coop, f"m{i}@imole.coop") for i in range(8)]


def _request_large_withdrawal(coop, saver, secretary, capture):
    from savings.services import request_withdrawal

    with capture(execute=True):
        with use_tenant(coop):
            return request_withdrawal(cooperative=coop, membership=saver,
                                      amount="600000", requested_by=secretary)


def test_five_ordinary_members_are_asked(
        coop, saver, crowd, secretary, treasurer,
        django_capture_on_commit_callbacks):
    _request_large_withdrawal(coop, saver, secretary,
                              django_capture_on_commit_callbacks)

    picked = WitnessNotice.all_objects.select_related("membership__role")
    assert picked.count() == 5
    ids = {n.membership_id for n in picked}
    assert saver.pk not in ids  # never the person being paid
    assert all(not (n.membership.role and n.membership.role.is_officer)
               for n in picked)
    # They see a member number and initials, not a name or an account.
    assert picked[0].beneficiary_label.startswith(saver.member_no)
    assert "1111111111" not in picked[0].beneficiary_label


def test_witnesses_are_told_by_text(coop, saver, crowd, secretary,
                                    django_capture_on_commit_callbacks,
                                    _sms_outbox):
    for m in crowd:
        m.user.phone = f"+23480300000{crowd.index(m):02d}"
        m.user.save()
    _request_large_withdrawal(coop, saver, secretary,
                              django_capture_on_commit_callbacks)

    assert len(_sms_outbox) == 5


def test_it_cannot_be_approved_while_witnesses_may_object(
        coop, saver, crowd, secretary, treasurer,
        django_capture_on_commit_callbacks):
    _, req = _request_large_withdrawal(coop, saver, secretary,
                                       django_capture_on_commit_callbacks)

    with use_tenant(coop), pytest.raises(ApprovalError, match="raise a concern"):
        decide_request(req, actor=treasurer, approve=True)


def test_it_can_be_approved_once_the_window_closes(
        coop, saver, crowd, secretary, treasurer,
        django_capture_on_commit_callbacks):
    withdrawal, req = _request_large_withdrawal(
        coop, saver, secretary, django_capture_on_commit_callbacks)
    WitnessNotice.all_objects.update(
        window_ends_at=timezone.now() - timedelta(minutes=1))

    with use_tenant(coop):
        decide_request(req, actor=treasurer, approve=True)
    withdrawal.refresh_from_db()
    assert withdrawal.is_paid


def test_an_objection_holds_it_for_the_platform(
        coop, saver, crowd, secretary, treasurer, platform_admin,
        django_capture_on_commit_callbacks):
    withdrawal, req = _request_large_withdrawal(
        coop, saver, secretary, django_capture_on_commit_callbacks)
    notice = WitnessNotice.all_objects.first()

    resp = _client(notice.membership.user).post(
        f"/api/v1/me/witness-checks/{notice.id}/object/",
        {"note": "I have never heard of this member"}, format="json",
        **_h(coop))
    assert resp.status_code == 200, resp.content

    alert = RiskAlert.all_objects.get()
    assert alert.status == RiskAlert.Status.HELD
    assert alert.source == RiskAlert.Source.WITNESS
    # Even after the window, it waits for the platform.
    WitnessNotice.all_objects.update(
        window_ends_at=timezone.now() - timedelta(minutes=1))
    with use_tenant(coop), pytest.raises(ApprovalError, match="held"):
        decide_request(req, actor=treasurer, approve=True)

    risk.release(alert, actor=platform_admin)
    with use_tenant(coop):
        decide_request(req, actor=treasurer, approve=True)
    withdrawal.refresh_from_db()
    assert withdrawal.is_paid


def test_a_member_sees_only_their_own_checks(
        coop, saver, crowd, secretary, django_capture_on_commit_callbacks):
    _request_large_withdrawal(coop, saver, secretary,
                              django_capture_on_commit_callbacks)
    asked = {n.membership_id for n in WitnessNotice.all_objects.all()}
    outsider = next(m for m in crowd if m.pk not in asked)
    insider = next(m for m in crowd if m.pk in asked)

    assert _client(outsider.user).get(
        "/api/v1/me/witness-checks/", **_h(coop)).json() in ([], {
            "count": 0, "next": None, "previous": None, "results": []})
    mine = _client(insider.user).get("/api/v1/me/witness-checks/", **_h(coop))
    body = mine.json()
    rows = body["results"] if isinstance(body, dict) else body
    assert len(rows) == 1 and rows[0]["window_open"] is True


def test_a_large_loan_application_opens_a_window(
        coop, borrower, crowd, product, secretary,
        django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        loan = _loan(coop, borrower, product, "700000")

    assert WitnessNotice.all_objects.filter(subject_id=loan.id).count() == 5
    treasurer = _person(coop, "tre@imole.coop", Role.TREASURER).user
    with use_tenant(coop):
        req = ApprovalRequest.objects.create(
            action=ApprovalRequest.Action.LOAN_APPROVE, object_id=loan.id,
            requested_by=secretary)
        with pytest.raises(ApprovalError, match="raise a concern"):
            decide_request(req, actor=treasurer, approve=True)


# ── Member bank details ─────────────────────────────────────────────────────
def test_an_officer_replacing_an_account_needs_a_second_officer(
        coop, borrower, secretary):
    resp = _client(secretary).patch(
        f"/api/v1/members/{borrower.id}/",
        {"bank_account_no": "2222222222"}, format="json", **_h(coop))

    assert resp.status_code == 200, resp.content
    borrower.refresh_from_db()
    assert borrower.bank_account_no == "1111111111"
    assert resp.json()["pending_bank_change"]["bank_account_no"] == "2222222222"
    assert ApprovalRequest.all_objects.filter(
        action=ApprovalRequest.Action.MEMBER_BANK_UPDATE).exists()


def test_the_proposer_cannot_approve_their_own_change(coop, borrower,
                                                      secretary, treasurer):
    _client(secretary).patch(f"/api/v1/members/{borrower.id}/",
                             {"bank_account_no": "2222222222"},
                             format="json", **_h(coop))
    req = ApprovalRequest.all_objects.get(
        action=ApprovalRequest.Action.MEMBER_BANK_UPDATE)
    with use_tenant(coop), pytest.raises(ApprovalError):
        decide_request(req, actor=secretary, approve=True)


def test_an_approved_change_is_marked_and_the_member_told(
        coop, borrower, secretary, treasurer,
        django_capture_on_commit_callbacks, _sms_outbox):
    from communications.models import Notification

    _client(secretary).patch(f"/api/v1/members/{borrower.id}/",
                             {"bank_account_no": "2222222222"},
                             format="json", **_h(coop))
    req = ApprovalRequest.all_objects.get(
        action=ApprovalRequest.Action.MEMBER_BANK_UPDATE)
    with django_capture_on_commit_callbacks(execute=True):
        with use_tenant(coop):
            decide_request(req, actor=treasurer, approve=True)

    borrower.refresh_from_db()
    assert borrower.bank_account_no == "2222222222"
    # Whoever proposed it changed it — that is who the hold rule looks at.
    assert borrower.bank_changed_by == secretary
    assert borrower.bank_changed_at is not None
    assert Notification.all_objects.filter(
        membership=borrower, kind=Notification.Kind.SECURITY).exists()
    assert any("****2222" in s["body"] for s in _sms_outbox)


def test_filling_a_blank_account_applies_at_once(coop, member, secretary):
    resp = _client(secretary).patch(
        f"/api/v1/members/{member.id}/",
        {"bank_name": "Access Bank", "bank_code": "044",
         "bank_account_no": "3333333333"}, format="json", **_h(coop))

    assert resp.status_code == 200, resp.content
    member.refresh_from_db()
    assert member.bank_account_no == "3333333333"
    assert member.bank_changed_by == secretary


# ── The platform console ────────────────────────────────────────────────────
def test_only_platform_admins_see_alerts(funded, stub, secretary,
                                         platform_admin):
    with use_tenant(funded):
        withdraw_wallet(funded, amount="300000")

    assert _client(secretary).get("/api/v1/platform-risk-alerts/",
                                  **_h(funded)).status_code == 403
    resp = _client(platform_admin).get("/api/v1/platform-risk-alerts/"
                                       "?status=held")
    body = resp.json()
    rows = body["results"] if isinstance(body, dict) else body
    assert len(rows) == 1 and rows[0]["cooperative_name"] == funded.name


def test_the_platform_releases_through_the_api(funded, stub, platform_admin):
    with use_tenant(funded):
        payout = withdraw_wallet(funded, amount="300000")
    alert = RiskAlert.all_objects.get()

    resp = _client(platform_admin).post(
        f"/api/v1/platform-risk-alerts/{alert.id}/release/",
        {"note": "Confirmed with the chair by phone"}, format="json")

    assert resp.status_code == 200, resp.content
    assert resp.json()["status"] == "released"
    payout.refresh_from_db()
    assert payout.status == Payout.Status.PENDING


def test_a_held_payment_tops_the_command_center(funded, stub):
    from platform_admin.services import attention_items

    with use_tenant(funded):
        withdraw_wallet(funded, amount="300000")

    assert "held for fraud review" in attention_items()[0]["title"]
