"""
The society activity report: what happened in a cooperative over a period, as
a PDF an exco can table at a meeting or file with the regulator.

Two halves, kept apart so the figures can be tested without reading a PDF:

* :func:`build_activity_report` gathers the period's figures into a dict.
* :func:`render_activity_report_pdf` lays that dict out with reportlab.

Every figure derives from the ledger and the domain tables — nothing is stored —
so the report agrees with the console on the day it is generated. Money that
moved is dated by when it moved (journal ``occurred_at``, ``paid_at``,
``disbursed_at``), not by when a row happened to be written.
"""
from __future__ import annotations

import io
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.utils import timezone

ZERO = Decimal("0.00")
MAX_DAYS = 366


class ReportPeriodError(ValueError):
    pass


def parse_period(start: str | None, end: str | None) -> tuple[date, date]:
    """``YYYY-MM-DD`` strings to dates; this month when both are missing."""
    today = timezone.localdate()
    try:
        s = date.fromisoformat(start) if start else today.replace(day=1)
        e = date.fromisoformat(end) if end else today
    except ValueError as exc:
        raise ReportPeriodError("Dates must look like 2026-01-31.") from exc
    if s > e:
        raise ReportPeriodError("The start date is after the end date.")
    if (e - s).days > MAX_DAYS:
        raise ReportPeriodError("A report covers at most one year.")
    return s, e


def _bounds(start: date, end: date):
    tz = timezone.get_current_timezone()
    return (timezone.make_aware(datetime.combine(start, time.min), tz),
            timezone.make_aware(datetime.combine(end, time.max), tz))


def _sum(qs, field="amount") -> Decimal:
    return qs.aggregate(s=Sum(field))["s"] or ZERO


def _balance_at(coop, code, until) -> Decimal:
    """An account's natural-sign balance from entries dated up to ``until``."""
    from ledger.models import Account, LedgerEntry

    account = Account.all_objects.filter(cooperative=coop, code=code).first()
    if account is None:
        return ZERO
    agg = LedgerEntry.all_objects.filter(
        account=account, journal__occurred_at__lte=until).aggregate(
        d=Sum("debit"), c=Sum("credit"))
    d, c = agg["d"] or ZERO, agg["c"] or ZERO
    return (d - c) if account.is_debit_normal else (c - d)


def _member_funds_at(coop, until) -> Decimal:
    from ledger.models import Account, LedgerEntry

    agg = LedgerEntry.all_objects.filter(
        cooperative=coop, account__kind=Account.Kind.LIABILITY,
        journal__occurred_at__lte=until).aggregate(d=Sum("debit"),
                                                   c=Sum("credit"))
    return (agg["c"] or ZERO) - (agg["d"] or ZERO)


def build_activity_report(coop, start: date, end: date, *,
                          generated_by=None) -> dict:
    from accounts.models import MemberBankChange, Membership
    from approvals.models import ApprovalRequest
    from audit.models import AuditLog
    from contributions.models import Contribution
    from dividends.models import DividendDeclaration
    from governance.models import Meeting, Resolution
    from ledger.models import Account, LedgerEntry
    from loans.models import Loan, LoanRepayment, RepaymentInstalment
    from payments.models import Payout
    from risk.models import RiskAlert
    from savings.models import Withdrawal
    from tenants.models import BankDetailChange

    lo, hi = _bounds(start, end)
    before = lo - timedelta(microseconds=1)

    # ── Membership ──────────────────────────────────────────────────────────
    members = Membership.all_objects.filter(cooperative=coop)
    joined = (members.filter(Q(joined_at__range=(start, end))
                             | Q(joined_at__isnull=True,
                                 created_at__range=(lo, hi)))
              .select_related("user").order_by("member_no"))
    exited = members.filter(exited_at__range=(start, end)).select_related(
        "user")
    active_now = members.filter(status=Membership.Status.ACTIVE).count()

    # ── Contributions ───────────────────────────────────────────────────────
    contributions = Contribution.all_objects.filter(
        cooperative=coop, status=Contribution.Status.CONFIRMED,
        occurred_at__range=(lo, hi))
    contributed = _sum(contributions)
    contributors = contributions.values("membership").distinct().count()
    by_type = [
        {"name": r["contribution_type__name"] or "Other", "count": r["n"],
         "amount": r["s"] or ZERO}
        for r in contributions.values("contribution_type__name")
        .annotate(n=Count("id"), s=Sum("amount")).order_by("-s")
    ]
    reversed_contribs = Contribution.all_objects.filter(
        cooperative=coop, status=Contribution.Status.REVERSED,
        updated_at__range=(lo, hi))

    # ── Savings withdrawals ─────────────────────────────────────────────────
    withdrawals = (Withdrawal.all_objects
                   .filter(cooperative=coop, paid_at__range=(lo, hi))
                   .select_related("membership__user").order_by("-amount"))

    # ── Loans ───────────────────────────────────────────────────────────────
    loans = Loan.all_objects.filter(cooperative=coop)
    applied = loans.filter(created_at__range=(lo, hi))
    decided = loans.filter(decided_at__range=(lo, hi))
    disbursed = (loans.filter(disbursed_at__range=(lo, hi))
                 .select_related("membership__user").order_by("-principal"))
    repayments = LoanRepayment.all_objects.filter(
        loan__cooperative=coop, status=LoanRepayment.Status.CONFIRMED,
        journal__occurred_at__range=(lo, hi))
    as_at = min(end, timezone.localdate())
    overdue_rows = {}
    for inst in (RepaymentInstalment.all_objects
                 .filter(loan__cooperative=coop, loan__status=Loan.Status.DISBURSED,
                         due_date__lte=as_at)
                 .exclude(status=RepaymentInstalment.Status.PAID)
                 .select_related("loan__membership__user")):
        row = overdue_rows.setdefault(inst.loan_id, {
            "loan": inst.loan_id,
            "member_no": inst.loan.membership.member_no,
            "name": inst.loan.membership.user.full_name,
            "overdue": ZERO, "since": inst.due_date})
        row["overdue"] += inst.outstanding
        row["since"] = min(row["since"], inst.due_date)
    overdue = sorted(overdue_rows.values(), key=lambda r: -r["overdue"])

    # ── Dividends ───────────────────────────────────────────────────────────
    dividends = DividendDeclaration.all_objects.filter(
        cooperative=coop, posted_at__range=(lo, hi))

    # ── Income & expenditure in the period ──────────────────────────────────
    def by_kind(kind):
        rows = []
        for r in (LedgerEntry.all_objects
                  .filter(cooperative=coop, account__kind=kind,
                          journal__occurred_at__range=(lo, hi))
                  .values("account__code", "account__name")
                  .annotate(d=Sum("debit"), c=Sum("credit"))
                  .order_by("account__code")):
            d, c = r["d"] or ZERO, r["c"] or ZERO
            amount = (c - d) if kind == Account.Kind.INCOME else (d - c)
            if amount:
                rows.append({"code": r["account__code"],
                             "name": r["account__name"], "amount": amount})
        return rows, sum((r["amount"] for r in rows), ZERO)

    income, income_total = by_kind(Account.Kind.INCOME)
    expense, expense_total = by_kind(Account.Kind.EXPENSE)

    # ── Largest single movements out ────────────────────────────────────────
    movements = []
    for w in withdrawals[:20]:
        movements.append({"date": w.paid_at, "what": "Savings withdrawal",
                          "who": f"{w.membership.member_no} "
                                 f"{w.membership.user.full_name}",
                          "amount": w.amount})
    for loan in disbursed[:20]:
        movements.append({"date": loan.disbursed_at, "what": "Loan disbursed",
                          "who": f"{loan.membership.member_no} "
                                 f"{loan.membership.user.full_name}",
                          "amount": loan.amount_to_disburse})
    for p in Payout.all_objects.filter(
            cooperative=coop, kind=Payout.Kind.WALLET_WITHDRAWAL,
            created_at__range=(lo, hi)).exclude(
            status__in=[Payout.Status.FAILED, Payout.Status.REVERSED]):
        movements.append({"date": p.created_at, "what": "Wallet withdrawal",
                          "who": "Society's own bank account",
                          "amount": p.amount})
    movements.sort(key=lambda m: -m["amount"])

    # ── Controls & oversight ────────────────────────────────────────────────
    approvals = ApprovalRequest.all_objects.filter(
        cooperative=coop, decided_at__range=(lo, hi))
    alerts = RiskAlert.all_objects.filter(cooperative=coop,
                                          created_at__range=(lo, hi))
    controls = {
        "approvals_approved": approvals.filter(
            status=ApprovalRequest.Status.APPROVED).count(),
        "approvals_rejected": approvals.filter(
            status=ApprovalRequest.Status.REJECTED).count(),
        "self_approved": AuditLog.all_objects.filter(
            cooperative=coop, action="approval.self_decided",
            created_at__range=(lo, hi)).count(),
        "coop_bank_changes": BankDetailChange.all_objects.filter(
            cooperative=coop, applied_at__range=(lo, hi)).count(),
        "member_bank_changes": members.filter(
            bank_changed_at__range=(lo, hi)).count(),
        "member_bank_changes_by_officers": MemberBankChange.all_objects.filter(
            cooperative=coop, applied_at__range=(lo, hi)).count(),
        "alerts_flagged": alerts.count(),
        "alerts_held": alerts.filter(status__in=[
            RiskAlert.Status.HELD, RiskAlert.Status.RELEASED,
            RiskAlert.Status.BLOCKED]).count(),
        "alerts_blocked": alerts.filter(
            status=RiskAlert.Status.BLOCKED).count(),
        "witness_objections": alerts.filter(
            source=RiskAlert.Source.WITNESS).count(),
    }

    # ── Governance ──────────────────────────────────────────────────────────
    meetings = Meeting.all_objects.filter(cooperative=coop,
                                          scheduled_at__range=(lo, hi))
    resolutions = Resolution.all_objects.filter(
        cooperative=coop).filter(
        Q(meeting__scheduled_at__range=(lo, hi))
        | Q(meeting__isnull=True, created_at__range=(lo, hi)))

    savings_open = _member_funds_at(coop, before)
    savings_close = _member_funds_at(coop, hi)
    return {
        "cooperative": coop.name,
        "start": start, "end": end, "as_at": as_at,
        "generated_at": timezone.localtime(),
        "generated_by": getattr(generated_by, "full_name", "") or "",
        "summary": {
            "active_members": active_now,
            "members_joined": joined.count(),
            "members_exited": exited.count(),
            "contributions": contributed,
            "contribution_count": contributions.count(),
            "contributors": contributors,
            "participation": (round(contributors / active_now * 100, 1)
                              if active_now else 0.0),
            "withdrawals": _sum(withdrawals),
            "withdrawal_count": withdrawals.count(),
            "loans_disbursed": _sum(disbursed, "principal"),
            "loans_disbursed_count": disbursed.count(),
            "repayments": _sum(repayments),
            "dividends": _sum(dividends, "total_amount"),
            "savings_open": savings_open,
            "savings_close": savings_close,
            "loan_book_close": _balance_at(coop, "1200", hi),
            "wallet_close": _balance_at(coop, "1020", hi),
            "cash_close": _balance_at(coop, "1000", hi),
            "bank_close": _balance_at(coop, "1010", hi),
            "overdue_total": sum((r["overdue"] for r in overdue), ZERO),
            "overdue_loans": len(overdue),
            "surplus": income_total - expense_total,
        },
        "contributions_by_type": by_type,
        "contributions_reversed": {"count": reversed_contribs.count(),
                                   "amount": _sum(reversed_contribs)},
        "loans": {
            "applied": applied.count(),
            "approved": decided.exclude(status=Loan.Status.REJECTED).count(),
            "rejected": decided.filter(status=Loan.Status.REJECTED).count(),
            "disbursed": [
                {"date": l.disbursed_at, "member_no": l.membership.member_no,
                 "name": l.membership.user.full_name, "principal": l.principal,
                 "term": l.term_months}
                for l in disbursed[:25]],
            "overdue": overdue[:15],
        },
        "withdrawals": [
            {"date": w.paid_at, "member_no": w.membership.member_no,
             "name": w.membership.user.full_name, "amount": w.amount,
             "channel": w.get_channel_display()}
            for w in withdrawals[:25]],
        "new_members": [
            {"member_no": m.member_no, "name": m.user.full_name,
             "joined": m.joined_at or m.created_at.date()}
            for m in joined[:25]],
        "exited_members": [
            {"member_no": m.member_no, "name": m.user.full_name,
             "exited": m.exited_at} for m in exited[:25]],
        "income": income, "income_total": income_total,
        "expense": expense, "expense_total": expense_total,
        "dividends": [{"label": d.period_label, "amount": d.total_amount,
                       "posted": d.posted_at} for d in dividends],
        "largest_outflows": movements[:10],
        "controls": controls,
        "governance": {
            "meetings": [{"title": m.title, "date": m.scheduled_at,
                          "status": m.get_status_display()}
                         for m in meetings.order_by("scheduled_at")],
            "resolutions": [{"title": r.title,
                             "outcome": r.get_outcome_display()}
                            for r in resolutions.order_by("created_at")],
        },
    }


# ── PDF ─────────────────────────────────────────────────────────────────────
def render_activity_report_pdf(data: dict, coop=None) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (KeepTogether, Paragraph, SimpleDocTemplate,
                                    Spacer, Table, TableStyle)

    from reports.pdf import GOLD, GREEN, _ascii

    def money(v) -> str:
        v = Decimal(v)
        # Accounting style: a negative balance in brackets, not "N -5".
        return f"(N {-v:,.2f})" if v < 0 else f"N {v:,.2f}"

    def text(v: str) -> str:
        # The base font cannot draw dashes or curly quotes; _ascii would drop
        # them and run words together, so swap them for plain ones first.
        for fancy, plain in (("\u2014", "-"), ("\u2013", "-"), ("\u2018", "'"),
                             ("\u2019", "'"), ("\u201c", '"'), ("\u201d", '"')):
            v = v.replace(fancy, plain)
        return _ascii(v)

    def d(v) -> str:
        if not v:
            return "-"
        if isinstance(v, datetime):
            v = timezone.localtime(v)
        return v.strftime("%d %b %Y")

    styles = getSampleStyleSheet()
    h2 = ParagraphStyle("h2", parent=styles["Heading2"], textColor=GREEN,
                        fontSize=12, spaceBefore=10, spaceAfter=4)
    body = ParagraphStyle("body", parent=styles["BodyText"], fontSize=9,
                          leading=12)
    muted = ParagraphStyle("muted", parent=body, textColor=colors.grey,
                           fontSize=8)

    def table(rows, widths, *, header=True, right=()):
        t = Table([[text(c) if isinstance(c, str) else c for c in r]
                   for r in rows], colWidths=widths, repeatRows=1 if header
                  else 0)
        style = [
            ("FONT", (0, 0), (-1, -1), "Helvetica", 8.5),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#e2ddd0")),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]
        if header:
            style += [("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8.5),
                      ("TEXTCOLOR", (0, 0), (-1, 0), GREEN),
                      ("LINEBELOW", (0, 0), (-1, 0), 0.8, GOLD)]
        for col in right:
            style.append(("ALIGN", (col, 0), (col, -1), "RIGHT"))
        t.setStyle(TableStyle(style))
        return t

    def section(title, *flow):
        return KeepTogether([Paragraph(_ascii(title), h2), *flow])

    def none(text="Nothing in this period."):
        return Paragraph(text, muted)

    s = data["summary"]
    c = data["controls"]
    story = []

    story.append(Paragraph(
        f"{d(data['start'])} to {d(data['end'])}", body))
    story.append(Paragraph(
        f"Generated {timezone.localtime(data['generated_at']):%d %b %Y, %H:%M}"
        + (f" by {_ascii(data['generated_by'])}" if data["generated_by"]
           else ""), muted))
    story.append(Spacer(1, 4 * mm))

    # 1. At a glance
    glance = [
        ["Members (active today)", str(s["active_members"]),
         "Joined / exited", f"{s['members_joined']} / {s['members_exited']}"],
        ["Contributions collected", money(s["contributions"]),
         "Members who contributed",
         f"{s['contributors']} ({s['participation']}%)"],
        ["Savings withdrawals paid", money(s["withdrawals"]),
         "Loans disbursed",
         f"{money(s['loans_disbursed'])} ({s['loans_disbursed_count']})"],
        ["Loan repayments received", money(s["repayments"]),
         "Dividends posted", money(s["dividends"])],
        ["Member savings at start", money(s["savings_open"]),
         "Member savings at end", money(s["savings_close"])],
        ["Loan book at end", money(s["loan_book_close"]),
         "Overdue repayments", f"{money(s['overdue_total'])} "
                               f"({s['overdue_loans']} loans)"],
        ["Cash at end", money(s["cash_close"]),
         "Bank at end", money(s["bank_close"])],
        ["Disbursement wallet at end", money(s["wallet_close"]),
         "Surplus for the period", money(s["surplus"])],
    ]
    story.append(section("1. At a glance",
                         table(glance, [48 * mm, 38 * mm, 48 * mm, 40 * mm],
                               header=False, right=(1, 3))))

    # 2. Contributions
    rows = [["Contribution type", "Payments", "Amount"]] + [
        [r["name"], str(r["count"]), money(r["amount"])]
        for r in data["contributions_by_type"]]
    flow = [table(rows, [100 * mm, 30 * mm, 44 * mm], right=(1, 2))
            if len(rows) > 1 else none()]
    rev = data["contributions_reversed"]
    if rev["count"]:
        flow.append(Paragraph(
            f"{rev['count']} contribution(s) totalling {money(rev['amount'])} "
            f"were reversed in this period.", muted))
    story.append(section("2. Contributions", *flow))

    # 3. Loans
    L = data["loans"]
    flow = [Paragraph(
        f"Applications: {L['applied']} &nbsp;&nbsp; Approved: {L['approved']}"
        f" &nbsp;&nbsp; Rejected: {L['rejected']}", body)]
    if L["disbursed"]:
        flow.append(table(
            [["Date", "Member", "Principal", "Term"]] + [
                [d(r["date"]), f"{r['member_no']} {r['name']}"[:48],
                 money(r["principal"]), f"{r['term']} mo"]
                for r in L["disbursed"]],
            [26 * mm, 92 * mm, 36 * mm, 20 * mm], right=(2, 3)))
    else:
        flow.append(none("No loans were disbursed in this period."))
    story.append(section("3. Loans disbursed", *flow))

    rows = [["Member", "Overdue since", "Overdue amount"]] + [
        [f"{r['member_no']} {r['name']}"[:55], d(r["since"]),
         money(r["overdue"])] for r in L["overdue"]]
    story.append(section(
        f"4. Overdue loan repayments (as at {d(data['as_at'])})",
        table(rows, [100 * mm, 34 * mm, 40 * mm], right=(2,))
        if len(rows) > 1 else none("No repayments are overdue.")))

    # 5. Withdrawals
    rows = [["Date", "Member", "Paid by", "Amount"]] + [
        [d(r["date"]), f"{r['member_no']} {r['name']}"[:48], r["channel"],
         money(r["amount"])] for r in data["withdrawals"]]
    story.append(section("5. Savings withdrawals paid",
                         table(rows, [26 * mm, 84 * mm, 28 * mm, 36 * mm],
                               right=(3,)) if len(rows) > 1 else none()))

    # 6. Largest outflows
    rows = [["Date", "What", "To", "Amount"]] + [
        [d(m["date"]), m["what"], m["who"][:45], money(m["amount"])]
        for m in data["largest_outflows"]]
    story.append(section("6. Largest payments out",
                         table(rows, [26 * mm, 36 * mm, 76 * mm, 36 * mm],
                               right=(3,)) if len(rows) > 1 else none()))

    # 7. Income & expenditure
    rows = [["Income", "", "Amount"]] + [
        [r["code"], r["name"], money(r["amount"])] for r in data["income"]]
    rows.append(["", "Total income", money(data["income_total"])])
    rows.append(["Expenditure", "", ""])
    rows += [[r["code"], r["name"], money(r["amount"])]
             for r in data["expense"]]
    rows.append(["", "Total expenditure", money(data["expense_total"])])
    rows.append(["", "Surplus / (deficit)", money(s["surplus"])])
    t = table(rows, [26 * mm, 108 * mm, 40 * mm], right=(2,))
    t.setStyle(TableStyle([
        ("FONT", (0, len(data["income"]) + 1), (-1, len(data["income"]) + 2),
         "Helvetica-Bold", 8.5),
        ("FONT", (0, -2), (-1, -1), "Helvetica-Bold", 8.5),
        ("TEXTCOLOR", (0, len(data["income"]) + 2),
         (0, len(data["income"]) + 2), GREEN),
    ]))
    story.append(section("7. Income and expenditure for the period", t))

    # 8. Members
    flow = []
    if data["new_members"]:
        flow.append(table([["Member no", "Name", "Joined"]] + [
            [m["member_no"], m["name"], d(m["joined"])]
            for m in data["new_members"]],
            [30 * mm, 110 * mm, 34 * mm]))
    else:
        flow.append(none("No new members in this period."))
    if data["exited_members"]:
        flow.append(Spacer(1, 2 * mm))
        flow.append(table([["Member no", "Name", "Left"]] + [
            [m["member_no"], m["name"], d(m["exited"])]
            for m in data["exited_members"]],
            [30 * mm, 110 * mm, 34 * mm]))
    story.append(section("8. Membership changes", *flow))

    # 9. Governance
    g = data["governance"]
    flow = []
    if g["meetings"]:
        flow.append(table([["Meeting", "Date", "Status"]] + [
            [m["title"][:60], d(m["date"]), m["status"]]
            for m in g["meetings"]], [110 * mm, 34 * mm, 30 * mm]))
    if g["resolutions"]:
        flow.append(Spacer(1, 2 * mm))
        flow.append(table([["Resolution", "Outcome"]] + [
            [r["title"][:80], r["outcome"]] for r in g["resolutions"]],
            [144 * mm, 30 * mm]))
    if data["dividends"]:
        flow.append(Spacer(1, 2 * mm))
        flow.append(table([["Dividend", "Posted", "Amount"]] + [
            [x["label"], d(x["posted"]), money(x["amount"])]
            for x in data["dividends"]], [100 * mm, 34 * mm, 40 * mm],
            right=(2,)))
    story.append(section("9. Meetings, resolutions and dividends",
                         *(flow or [none()])))

    # 10. Controls
    controls = [
        ["Approvals granted / refused",
         f"{c['approvals_approved']} / {c['approvals_rejected']}"],
        ["Approved by the requester alone (sole officer)",
         str(c["self_approved"])],
        ["Changes to the society's collection account",
         str(c["coop_bank_changes"])],
        ["Member bank accounts changed (of which by officers)",
         f"{c['member_bank_changes']} ({c['member_bank_changes_by_officers']})"],
        ["Payments flagged by fraud checks",
         str(c["alerts_flagged"])],
        ["Payments held for platform review (of which blocked)",
         f"{c['alerts_held']} ({c['alerts_blocked']})"],
        ["Concerns raised by member witnesses",
         str(c["witness_objections"])],
    ]
    story.append(section("10. Controls and oversight",
                         table(controls, [140 * mm, 34 * mm], header=False,
                               right=(1,))))

    story.append(Spacer(1, 6 * mm))
    story.append(Paragraph(
        "Figures are derived from the society's double-entry ledger on the "
        "date generated. Overdue repayments reflect payments received up to "
        "that date.", muted))

    title = _ascii(data["cooperative"])

    def chrome(canvas, doc):
        width, height = A4
        canvas.saveState()
        canvas.setFillColor(GREEN)
        canvas.rect(0, height - 20 * mm, width, 20 * mm, fill=1, stroke=0)
        canvas.setFillColor(colors.white)
        canvas.setFont("Helvetica-Bold", 13)
        canvas.drawString(18 * mm, height - 13 * mm, title[:60])
        canvas.setFillColor(GOLD)
        canvas.setFont("Helvetica", 9)
        canvas.drawRightString(width - 18 * mm, height - 13 * mm,
                               "Activity Report")
        canvas.setFillColor(colors.grey)
        canvas.setFont("Helvetica", 7.5)
        canvas.drawRightString(width - 18 * mm, 10 * mm, f"Page {doc.page}")
        canvas.restoreState()

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=18 * mm,
                            rightMargin=18 * mm, topMargin=26 * mm,
                            bottomMargin=16 * mm,
                            title=f"{title} activity report")
    doc.build(story, onFirstPage=chrome, onLaterPages=chrome)
    return buffer.getvalue()
