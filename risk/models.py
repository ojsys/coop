"""
Fraud monitoring: what the platform noticed about money leaving a society, and
what a handful of ordinary members were asked to look at.

Two records live here.

* :class:`RiskAlert` — one per screening that found something. A screening runs
  whenever money is about to leave (a payout, a savings withdrawal) or has been
  moved inside the books (an internal transfer, a reversed contribution). Every
  rule that fired is kept in ``findings``; the alert's severity is the worst of
  them. A *high* alert on something that has not left yet **holds** it until a
  platform admin releases or blocks it.

* :class:`WitnessNotice` — one per member picked to witness a large loan or
  withdrawal. They can object within the window; an objection holds it too.

Both point at what they are about by ``subject_kind`` + ``subject_id`` rather
than a foreign key, the same soft link ApprovalRequest and Payout use, so this
app does not invert the dependency between payments, loans and savings.

The platform owns these, not the society: the threat being watched for is a
society's own officers, so nothing here is editable from the console.
"""
from __future__ import annotations

from django.conf import settings
from django.db import models

from core.models import TenantScopedModel, TimeStampedModel


class Subject(models.TextChoices):
    PAYOUT = "payout", "Payout"
    WITHDRAWAL = "withdrawal", "Savings withdrawal"
    LOAN = "loan", "Loan"
    TRANSFER = "transfer", "Internal transfer"
    CONTRIBUTION = "contribution", "Contribution reversal"
    MEMBER_BANK = "member_bank", "Member bank change"


class RiskAlert(TenantScopedModel, TimeStampedModel):
    class Severity(models.TextChoices):
        LOW = "low", "Low"
        MEDIUM = "medium", "Medium"
        HIGH = "high", "High"

    class Status(models.TextChoices):
        # Seen by the platform, nothing held: an admin acknowledges it.
        OPEN = "open", "Open"
        # Money is waiting on a platform decision.
        HELD = "held", "Held for review"
        RELEASED = "released", "Released"
        BLOCKED = "blocked", "Blocked"
        DISMISSED = "dismissed", "Dismissed"

    class Source(models.TextChoices):
        RULES = "rules", "Automatic rules"
        WITNESS = "witness", "Member witness"

    subject_kind = models.CharField(max_length=14, choices=Subject.choices)
    subject_id = models.PositiveIntegerField()
    amount = models.DecimalField(max_digits=16, decimal_places=2, default=0)
    summary = models.CharField(max_length=255)
    severity = models.CharField(max_length=6, choices=Severity.choices)
    # [{"rule": "...", "severity": "...", "message": "..."}], worst first.
    findings = models.JSONField(default=list)
    source = models.CharField(max_length=8, choices=Source.choices,
                              default=Source.RULES)
    status = models.CharField(max_length=10, choices=Status.choices,
                              default=Status.OPEN)

    # The officer whose action set this off, when there was one.
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+")
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["subject_kind", "subject_id"]),
                   models.Index(fields=["status"])]

    def __str__(self) -> str:
        return f"{self.get_severity_display()}: {self.summary}"

    @property
    def is_held(self) -> bool:
        return self.status == self.Status.HELD


class WitnessNotice(TenantScopedModel, TimeStampedModel):
    """One member asked to look at one large loan or withdrawal.

    The member sees the amount, the purpose and who asked for it — never the
    beneficiary's name or bank account, which they have no need for and the
    data-protection law gives them no right to. ``beneficiary_label`` is the
    member number and initials, enough to say "that is not a real member".
    """

    subject_kind = models.CharField(max_length=14, choices=Subject.choices)
    subject_id = models.PositiveIntegerField()
    membership = models.ForeignKey(
        "accounts.Membership", on_delete=models.CASCADE,
        related_name="witness_notices")
    amount = models.DecimalField(max_digits=16, decimal_places=2)
    purpose = models.CharField(max_length=255, blank=True)
    beneficiary_label = models.CharField(max_length=80)
    requested_by_name = models.CharField(max_length=200, blank=True)
    window_ends_at = models.DateTimeField()

    objected_at = models.DateTimeField(null=True, blank=True)
    objection_note = models.CharField(max_length=500, blank=True)
    alert = models.ForeignKey(RiskAlert, on_delete=models.SET_NULL, null=True,
                              blank=True, related_name="witness_notices")

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["subject_kind", "subject_id"])]
        constraints = [
            models.UniqueConstraint(
                fields=["subject_kind", "subject_id", "membership"],
                name="uniq_witness_per_subject_member"),
        ]

    def __str__(self) -> str:
        return f"{self.membership} witnesses {self.subject_kind} #{self.subject_id}"
