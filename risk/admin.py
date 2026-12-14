"""Read-only: alerts are decided from the platform console, where releasing or
blocking also moves (or returns) the money. Editing a status here would leave
the money and the record disagreeing."""
from django.contrib import admin

from core.admin import TenantScopedModelAdmin, TwoFactorRequiredMixin
from risk.models import RiskAlert, WitnessNotice


class _ReadOnly(TwoFactorRequiredMixin, TenantScopedModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RiskAlert)
class RiskAlertAdmin(_ReadOnly):
    list_display = ("created_at", "cooperative", "severity", "status",
                    "amount", "summary")
    list_filter = ("status", "severity", "source")
    search_fields = ("summary", "cooperative__name")
    list_select_related = ("cooperative",)


@admin.register(WitnessNotice)
class WitnessNoticeAdmin(_ReadOnly):
    list_display = ("created_at", "cooperative", "subject_kind", "subject_id",
                    "membership", "objected_at")
    list_select_related = ("cooperative", "membership")
