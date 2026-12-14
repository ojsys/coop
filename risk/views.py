from __future__ import annotations

from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from core.views import TenantScopedViewMixin
from platform_admin.views import IsPlatformAdmin
from risk.models import RiskAlert, WitnessNotice
from risk.serializers import RiskAlertSerializer, WitnessNoticeSerializer


class PlatformRiskAlertViewSet(mixins.ListModelMixin,
                               mixins.RetrieveModelMixin,
                               viewsets.GenericViewSet):
    """`/platform-risk-alerts/` — what the fraud checks found, for the
    platform team. ``?status=held`` is the queue that has money waiting."""

    serializer_class = RiskAlertSerializer
    permission_classes = [IsPlatformAdmin]

    def get_queryset(self):
        qs = (RiskAlert.all_objects
              .select_related("cooperative", "actor", "reviewed_by")
              .prefetch_related("witness_notices"))
        params = self.request.query_params
        if params.get("status"):
            qs = qs.filter(status__in=params["status"].split(","))
        if params.get("severity"):
            qs = qs.filter(severity=params["severity"])
        if params.get("cooperative"):
            qs = qs.filter(cooperative_id=params["cooperative"])
        return qs

    @action(detail=False, methods=["get"])
    def summary(self, request):
        qs = RiskAlert.all_objects
        return Response({
            "held": qs.filter(status=RiskAlert.Status.HELD).count(),
            "open": qs.filter(status=RiskAlert.Status.OPEN).count(),
        })

    def _decide(self, request, fn):
        from payments.providers import PaymentInitError
        from payments.services import PayoutError
        from risk.services import RiskError

        alert = self.get_object()
        try:
            fn(alert, actor=request.user, note=request.data.get("note", ""))
        except (RiskError, PayoutError, PaymentInitError) as exc:
            return Response({"detail": str(exc)}, status=400)
        alert.refresh_from_db()
        return Response(self.get_serializer(alert).data)

    @action(detail=True, methods=["post"])
    def release(self, request, pk=None):
        from risk.services import release
        return self._decide(request, release)

    @action(detail=True, methods=["post"])
    def block(self, request, pk=None):
        from risk.services import block
        return self._decide(request, block)

    @action(detail=True, methods=["post"])
    def dismiss(self, request, pk=None):
        from risk.services import dismiss
        return self._decide(request, dismiss)


class MemberWitnessViewSet(TenantScopedViewMixin, mixins.ListModelMixin,
                           mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """`/me/witness-checks/` — large payments this member was asked to look
    at, and ``POST .../{id}/object/`` to say one looks wrong."""

    serializer_class = WitnessNoticeSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        from accounts.member_views import _membership

        membership = _membership(self.request)
        if membership is None:
            return WitnessNotice.objects.none()
        return WitnessNotice.objects.filter(membership=membership)

    @action(detail=True, methods=["post"], url_path="object")
    def object_to(self, request, pk=None):
        from risk.witnesses import WitnessError, object_to

        notice = self.get_object()
        try:
            notice = object_to(notice, note=request.data.get("note", ""))
        except WitnessError as exc:
            return Response({"detail": str(exc)}, status=400)
        return Response(self.get_serializer(notice).data)
