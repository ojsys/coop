from __future__ import annotations

from rest_framework import serializers

from risk.models import RiskAlert, WitnessNotice


class RiskAlertSerializer(serializers.ModelSerializer):
    cooperative_name = serializers.CharField(source="cooperative.name",
                                             read_only=True)
    cooperative_id = serializers.IntegerField(read_only=True)
    subject_display = serializers.CharField(source="get_subject_kind_display",
                                            read_only=True)
    actor_name = serializers.CharField(source="actor.full_name", default=None,
                                       read_only=True)
    reviewed_by_name = serializers.CharField(source="reviewed_by.full_name",
                                             default=None, read_only=True)
    objections = serializers.SerializerMethodField()

    class Meta:
        model = RiskAlert
        fields = ["id", "cooperative_id", "cooperative_name", "subject_kind",
                  "subject_display", "subject_id", "amount", "summary",
                  "severity", "findings", "source", "status", "actor_name",
                  "reviewed_by_name", "reviewed_at", "review_note",
                  "objections", "created_at"]
        read_only_fields = fields

    def get_objections(self, obj) -> list:
        # The note only: who objected stays private, even from the platform
        # list, so a witness is never exposed to an officer looking over an
        # admin's shoulder. The record itself keeps it, for an investigation.
        return [{"note": n.objection_note, "at": n.objected_at}
                for n in obj.witness_notices.all() if n.objected_at]


class WitnessNoticeSerializer(serializers.ModelSerializer):
    subject_display = serializers.CharField(source="get_subject_kind_display",
                                            read_only=True)
    window_open = serializers.SerializerMethodField()

    class Meta:
        model = WitnessNotice
        fields = ["id", "subject_kind", "subject_display", "amount", "purpose",
                  "beneficiary_label", "requested_by_name", "window_ends_at",
                  "window_open", "objected_at", "objection_note", "created_at"]
        read_only_fields = fields

    def get_window_open(self, obj) -> bool:
        from django.utils import timezone

        return obj.window_ends_at > timezone.now()
