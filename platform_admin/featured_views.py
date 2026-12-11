"""
Featured placement endpoints (platform_admin.featured).

Console, for a society's privileged officers:

* ``GET  /featured/``           — eligibility, packages with start dates, history
* ``POST /featured/purchase/``  — start a checkout for a package
* ``POST /featured/verify/``    — settle after returning from Paystack

Platform, for platform admins:

* ``/featured-packages/``                    — package CRUD
* ``/featured-placements/``                  — every placement; ``grant/``,
  ``<id>/cancel/``, ``<id>/recheck/``
* ``GET/PATCH /featured-settings/``          — list size, slot count, totals
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Sum
from django.utils import timezone
from rest_framework import permissions, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from core.context import get_current_cooperative
from core.permissions import can_write, is_privileged_officer
from core.views import TenantScopedViewMixin
from platform_admin import featured
from platform_admin.models import (FeaturedPackage, FeaturedPlacement,
                                   PlatformProfile)
from platform_admin.views import IsPlatformAdmin


# ── Serializers ─────────────────────────────────────────────────────────────
class FeaturedPackageSerializer(serializers.ModelSerializer):
    class Meta:
        model = FeaturedPackage
        fields = ["id", "name", "days", "price", "active"]

    def validate_days(self, value):
        if not 1 <= value <= 366:
            raise serializers.ValidationError("Between 1 and 366 days.")
        return value

    def validate_price(self, value):
        if value <= 0:
            raise serializers.ValidationError("Set a price above zero.")
        return value


class FeaturedPlacementSerializer(serializers.ModelSerializer):
    cooperative_name = serializers.CharField(source="cooperative.name",
                                             read_only=True)
    cooperative_slug = serializers.CharField(source="cooperative.slug",
                                             read_only=True)
    package_name = serializers.CharField(source="package.name", default=None,
                                         read_only=True)
    phase = serializers.CharField(read_only=True)
    join_requests = serializers.SerializerMethodField()
    created_by_name = serializers.CharField(source="created_by.full_name",
                                            default=None, read_only=True)

    class Meta:
        model = FeaturedPlacement
        fields = ["id", "cooperative", "cooperative_name", "cooperative_slug",
                  "package_name", "days", "amount", "currency", "status",
                  "source", "phase", "starts_at", "ends_at", "paid_at",
                  "page_views", "join_requests", "note", "created_by_name",
                  "created_at"]
        read_only_fields = fields

    def get_join_requests(self, obj):
        return featured.join_requests_during(obj)


# ── Console ─────────────────────────────────────────────────────────────────
class IsPrivilegedOfficer(permissions.BasePermission):
    def has_permission(self, request, view):
        if request.method in permissions.SAFE_METHODS:
            return is_privileged_officer(request.user, request)
        return can_write(request.user, request)


class _ConsoleBase(TenantScopedViewMixin, APIView):
    permission_classes = [IsPrivilegedOfficer]


class FeaturedOverviewView(_ConsoleBase):
    def get(self, request):
        coop = get_current_cooperative()
        profile = PlatformProfile.load()
        packages = []
        for p in FeaturedPackage.objects.filter(active=True):
            q = featured.quote(coop, p)
            packages.append({**FeaturedPackageSerializer(p).data, **q})
        placements = (FeaturedPlacement.objects.filter(cooperative=coop)
                      .exclude(status=FeaturedPlacement.Status.PENDING)
                      .select_related("cooperative", "package", "created_by"))
        live_ids = featured.featured_cooperative_ids()
        return Response({
            "ineligible_reason": featured.ineligible_reason(coop),
            "featured_now": coop.pk in live_ids,
            "slots": profile.featured_slots,
            "slots_taken": len(live_ids),
            "top_size": profile.directory_top_size,
            "packages": packages,
            "placements": FeaturedPlacementSerializer(placements,
                                                      many=True).data,
        })


class FeaturedPurchaseView(_ConsoleBase):
    def post(self, request):
        from communications.email import _absolute
        from payments.providers import PaymentInitError
        from payments.services import provider_is_simulated

        coop = get_current_cooperative()
        package = FeaturedPackage.objects.filter(
            pk=request.data.get("package"), active=True).first()
        if package is None:
            return Response({"detail": "Choose a package."}, status=400)
        try:
            placement = featured.start_purchase(coop, package,
                                                actor=request.user)
        except featured.FeaturedError as exc:
            return Response({"detail": str(exc)}, status=400)

        email = (request.user.email or coop.contact_email or "").strip()
        if not email:
            return Response({"detail": "Add an email address to your account "
                                       "or the society profile for the "
                                       "receipt."}, status=400)
        payload = {
            "placement": placement.pk,
            "reference": placement.psp_reference,
            "amount": str(placement.amount),
            "currency": placement.currency,
            "payer_email": email,
            "paystack_public_key": settings.PAYSTACK_PUBLIC_KEY or None,
            "simulated": provider_is_simulated(),
            "authorization_url": None,
        }
        try:
            payload["authorization_url"] = featured.initialize_checkout(
                placement, email=email,
                # Built here, never taken from the request.
                callback_url=_absolute("/console/featured"))
        except PaymentInitError as exc:
            payload["payment_error"] = str(exc)
        return Response(payload, status=201)


class FeaturedVerifyView(_ConsoleBase):
    def post(self, request):
        coop = get_current_cooperative()
        reference = (request.data.get("reference") or "").strip()
        exists = FeaturedPlacement.objects.filter(
            cooperative=coop, psp_reference=reference).exists()
        if not reference or not exists:
            return Response({"detail": "No payment with that reference."},
                            status=404)
        placement = featured.verify(reference)
        return Response({
            "paid": placement.status == FeaturedPlacement.Status.PAID,
            "placement": FeaturedPlacementSerializer(placement).data,
        })


# ── Platform ────────────────────────────────────────────────────────────────
class FeaturedPackageViewSet(viewsets.ModelViewSet):
    permission_classes = [IsPlatformAdmin]
    serializer_class = FeaturedPackageSerializer
    queryset = FeaturedPackage.objects.all()
    pagination_class = None


class FeaturedPlacementViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsPlatformAdmin]
    serializer_class = FeaturedPlacementSerializer
    pagination_class = None

    def get_queryset(self):
        qs = FeaturedPlacement.objects.select_related(
            "cooperative", "package", "created_by")
        coop = self.request.query_params.get("cooperative")
        if coop:
            qs = qs.filter(cooperative_id=coop)
        if self.request.query_params.get("include_pending") != "1":
            qs = qs.exclude(status=FeaturedPlacement.Status.PENDING)
        return qs[:300]

    @action(detail=False, methods=["post"])
    def grant(self, request):
        from tenants.models import Cooperative

        coop = Cooperative.objects.filter(
            pk=request.data.get("cooperative")).first()
        if coop is None:
            return Response({"detail": "Choose a cooperative."}, status=400)
        try:
            days = int(request.data.get("days") or 0)
            placement = featured.grant(coop, days=days, actor=request.user,
                                       note=str(request.data.get("note", "")))
        except (ValueError, featured.FeaturedError) as exc:
            return Response({"detail": str(exc) or "Give a number of days."},
                            status=400)
        return Response(FeaturedPlacementSerializer(placement).data,
                        status=201)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        placement = FeaturedPlacement.objects.get(pk=pk)
        featured.cancel(placement, actor=request.user,
                        note=str(request.data.get("note", "")))
        return Response(FeaturedPlacementSerializer(placement).data)

    @action(detail=True, methods=["post"])
    def recheck(self, request, pk=None):
        placement = FeaturedPlacement.objects.get(pk=pk)
        if placement.psp_reference:
            placement = featured.verify(placement.psp_reference)
        return Response(FeaturedPlacementSerializer(placement).data)


class FeaturedSettingsView(APIView):
    permission_classes = [IsPlatformAdmin]

    def _payload(self):
        profile = PlatformProfile.load()
        bought = FeaturedPlacement.objects.filter(
            status=FeaturedPlacement.Status.PAID,
            source=FeaturedPlacement.Source.PURCHASE)
        since = timezone.now() - timedelta(days=30)
        return {
            "directory_top_size": profile.directory_top_size,
            "featured_slots": profile.featured_slots,
            "live": len(featured.featured_cooperative_ids()),
            "scheduled": featured._paid().filter(
                starts_at__gt=timezone.now()).count(),
            "revenue_30d": str(bought.filter(paid_at__gte=since).aggregate(
                s=Sum("amount"))["s"] or Decimal("0")),
            "revenue_total": str(bought.aggregate(s=Sum("amount"))["s"]
                                 or Decimal("0")),
            "currency": profile.default_currency,
        }

    def get(self, request):
        return Response(self._payload())

    def patch(self, request):
        profile = PlatformProfile.load()
        errors = {}
        for field, low, high in (("directory_top_size", 3, 50),
                                 ("featured_slots", 0, 50)):
            if field in request.data:
                try:
                    value = int(request.data[field])
                except (TypeError, ValueError):
                    errors[field] = ["Give a whole number."]
                    continue
                if not low <= value <= high:
                    errors[field] = [f"Between {low} and {high}."]
                    continue
                setattr(profile, field, value)
        top = profile.directory_top_size
        if not errors and profile.featured_slots > top:
            errors["featured_slots"] = [
                f"Can't be more than the list's {top} places."]
        if errors:
            return Response(errors, status=400)
        profile.save(update_fields=["directory_top_size", "featured_slots",
                                    "updated_at"])
        return Response(self._payload())
