"""
Admin for platform-level (Startup Ripple) operations.

Nothing here is tenant-scoped — these tables describe the business of running
the platform and aggregate across every cooperative — so they use plain
``ModelAdmin`` with the standard manager.
"""
from __future__ import annotations

from django import forms
from django.contrib import admin, messages
from django.db import models
from django.utils.html import format_html

from platform_admin.models import (AppDownloadTally, FeaturedPackage,
                                   FeaturedPlacement, Domain, Incident,
                                   PlatformEmail, PlatformEmailRecipient,
                                   Invoice, LegalDocument,
                                   NotificationTemplate, OnboardingItem, Plan,
                                   PlatformProfile, PlatformTeamMember,
                                   ProviderCheck, ProviderStatus, SiteContent,
                                   SiteFeature, SiteGalleryImage, SiteShowcase,
                                   SiteStep, SiteTrustBadge, Subscription,
                                   SupportTicket)


@admin.register(LegalDocument)
class LegalDocumentAdmin(admin.ModelAdmin):
    """Where a lawyer's drafted policy gets pasted.

    Deliberately plain: the whole point is that publishing a policy is an admin
    task rather than a code change, so there is nothing clever here to get in
    the way. The body gets a large textarea because these documents are long.
    """

    list_display = ("title", "slug", "published", "effective_date", "order",
                    "updated_at")
    list_editable = ("published", "order")
    list_filter = ("published",)
    search_fields = ("title", "slug", "body")
    prepopulated_fields = {"slug": ("title",)}
    readonly_fields = ("created_at", "updated_at")
    formfield_overrides = {
        models.TextField: {
            "widget": forms.Textarea(attrs={"rows": 34, "cols": 100,
                                            "style": "font-family:monospace"}),
        },
    }
    fieldsets = (
        (None, {
            "fields": ("title", "slug", "published", "effective_date", "order"),
            "description": (
                "A page served at /&lt;slug&gt;. Leave <b>published</b> off "
                "until the text is complete — an unpublished document is "
                "invisible to visitors.<br><br>"
                "<b>/privacy</b> is registered with Google Play. Until a "
                "document with that slug is published, the site serves a "
                "built-in notice, so the store link never breaks."
            ),
        }),
        ("The document", {"fields": ("body",)}),
        ("Record", {"fields": ("created_at", "updated_at"),
                    "classes": ("collapse",)}),
    )


# ── Billing ────────────────────────────────────────────────────────────────
@admin.register(Plan)
class PlanAdmin(admin.ModelAdmin):
    list_display = ("name", "tier", "price_monthly", "currency", "min_members",
                    "max_members", "active")
    list_filter = ("tier", "active", "currency")
    search_fields = ("name", "description")
    ordering = ("price_monthly", "name")
    readonly_fields = ("created_at", "updated_at")


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = ("cooperative", "plan", "status", "started_at",
                    "current_period_start", "current_period_end")
    list_filter = ("status", "plan")
    search_fields = ("cooperative__name", "plan__name")
    ordering = ("-created_at",)
    autocomplete_fields = ("cooperative", "plan")
    list_select_related = ("cooperative", "plan")
    readonly_fields = ("created_at", "updated_at")


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display = ("number", "cooperative", "period_label", "amount",
                    "currency", "status", "issued_at", "due_at", "paid_at")
    list_filter = ("status", "currency", "issued_at", "due_at")
    search_fields = ("number", "period_label", "cooperative__name")
    date_hierarchy = "issued_at"
    ordering = ("-issued_at", "-created_at")
    autocomplete_fields = ("cooperative", "subscription")
    list_select_related = ("cooperative", "subscription")
    readonly_fields = ("created_at", "updated_at")


# ── Onboarding pipeline ─────────────────────────────────────────────────────
@admin.register(OnboardingItem)
class OnboardingItemAdmin(admin.ModelAdmin):
    list_display = ("display_name", "stage", "owner", "target_go_live",
                    "cooperative", "golive_email_sent_at")
    list_filter = ("stage", "owner", "target_go_live")
    search_fields = ("prospect_name", "cooperative__name", "notes")
    ordering = ("stage", "-created_at")
    autocomplete_fields = ("cooperative", "owner")
    list_select_related = ("cooperative", "owner")
    readonly_fields = ("golive_email_sent_at", "created_at", "updated_at")
    actions = ("advance_stage", "resend_go_live_email")

    @admin.display(description="Cooperative / prospect")
    def display_name(self, obj):
        return obj.display_name

    @admin.action(description="Advance to the next pipeline stage")
    def advance_stage(self, request, queryset):
        """Reaching go-live activates the linked cooperative (and is audited)."""
        for item in queryset:
            item.advance(actor=request.user)
        self.message_user(
            request, f"Advanced {queryset.count()} onboarding item(s).",
            messages.SUCCESS,
        )

    @admin.action(description="Resend the go-live email")
    def resend_go_live_email(self, request, queryset):
        """Send it again — for when it went out but never arrived.

        Forced, so the "already sent" guard does not silently do nothing: an
        admin reaching for this has been told the mail did not turn up.
        """
        from platform_admin.services import notify_go_live

        sent, failed = [], []
        for item in queryset:
            (sent if notify_go_live(item, force=True) else failed).append(
                item.display_name)

        if sent:
            self.message_user(
                request, f"Go-live email sent to: {', '.join(sent)}.",
                messages.SUCCESS,
            )
        if failed:
            self.message_user(
                request,
                f"Could not send to: {', '.join(failed)}. Either the "
                f"cooperative has no contact address and no privileged "
                f"officer, or the relay rejected it — check logs/app.log.",
                messages.WARNING,
            )


# ── White-label domains ─────────────────────────────────────────────────────
@admin.register(Domain)
class DomainAdmin(admin.ModelAdmin):
    list_display = ("domain", "cooperative", "is_primary", "dns_status",
                    "ssl_status", "verified_at")
    list_filter = ("dns_status", "ssl_status", "is_primary")
    search_fields = ("domain", "cooperative__name")
    ordering = ("domain",)
    autocomplete_fields = ("cooperative",)
    list_select_related = ("cooperative",)
    readonly_fields = ("created_at", "updated_at")


# ── Provider / system health ────────────────────────────────────────────────
class ProviderCheckInline(admin.TabularInline):
    model = ProviderCheck
    extra = 0
    fields = ("status", "latency_ms", "checked_at")
    readonly_fields = fields
    ordering = ("-checked_at",)

    def has_add_permission(self, request, obj=None):
        # Samples are written by the health poller.
        return False


@admin.register(ProviderStatus)
class ProviderStatusAdmin(admin.ModelAdmin):
    list_display = ("name", "kind", "status", "latency_ms", "checked_at")
    list_filter = ("kind", "status")
    search_fields = ("name",)
    ordering = ("kind", "name")
    readonly_fields = ("created_at", "updated_at")
    inlines = (ProviderCheckInline,)


@admin.register(ProviderCheck)
class ProviderCheckAdmin(admin.ModelAdmin):
    list_display = ("provider", "status", "latency_ms", "checked_at")
    list_filter = ("status", "provider")
    search_fields = ("provider__name",)
    date_hierarchy = "checked_at"
    ordering = ("-checked_at",)
    autocomplete_fields = ("provider",)
    list_select_related = ("provider",)


@admin.register(Incident)
class IncidentAdmin(admin.ModelAdmin):
    list_display = ("title", "severity", "status", "started_at", "resolved_at")
    list_filter = ("severity", "status", "started_at")
    search_fields = ("title", "note")
    date_hierarchy = "started_at"
    ordering = ("-started_at",)
    readonly_fields = ("created_at", "updated_at")


# ── Support tickets ─────────────────────────────────────────────────────────
@admin.register(SupportTicket)
class SupportTicketAdmin(admin.ModelAdmin):
    list_display = ("subject", "cooperative", "priority", "status",
                    "created_by", "created_at", "closed_at")
    list_filter = ("status", "priority", "created_at")
    search_fields = ("subject", "body", "cooperative__name")
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
    autocomplete_fields = ("cooperative", "created_by")
    list_select_related = ("cooperative", "created_by")
    readonly_fields = ("created_at", "updated_at")


# ── Platform profile & notification templates ───────────────────────────────
class PlatformProfileAdminForm(forms.ModelForm):
    """Lets an admin paste the whole Google tag, not just the ID.

    The field is redeclared without ``max_length`` on purpose: generated from
    the model it would cap input at 32 characters, and a pasted gtag snippet is
    a few hundred — so the paste was rejected for length before
    ``clean_ga_measurement_id`` could lift the ID out of it. Only the short ID
    is ever stored.
    """

    ga_measurement_id = forms.CharField(
        required=False,
        label="Google Analytics tag",
        widget=forms.Textarea(attrs={"rows": 3, "style": "font-family:monospace"}),
        help_text='Paste the measurement ID ("G-XXXXXXXXXX") or the whole '
                  "Google tag snippet — the ID is taken from it. Blank switches "
                  "tracking off everywhere.",
    )

    class Meta:
        model = PlatformProfile
        # The directory's top list and paid slots are set on the platform's
        # Featured page, which checks one against the other.
        exclude = ["directory_top_size", "featured_slots"]

    def clean_ga_measurement_id(self):
        from platform_admin.analytics import extract_measurement_id

        try:
            return extract_measurement_id(self.cleaned_data["ga_measurement_id"])
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc


@admin.register(PlatformProfile)
class PlatformProfileAdmin(admin.ModelAdmin):
    form = PlatformProfileAdminForm

    list_display = ("name", "support_email", "default_currency",
                    "default_timezone", "brand_color")
    readonly_fields = ("logo_preview", "favicon_preview", "created_at",
                       "updated_at")

    fieldsets = (
        (None, {"fields": ("name", "support_email", "support_phone")}),
        ("Branding", {
            "fields": ("brand_color", "logo", "logo_preview",
                       "favicon", "favicon_preview"),
        }),
        ("Defaults applied to new cooperatives", {
            "fields": ("default_currency", "default_timezone"),
        }),
        # Without this the field exists on the model and in the console but is
        # invisible here, because fieldsets render only what they list.
        ("Analytics", {
            "fields": ("ga_measurement_id",),
            "description": (
                "Paste the GA4 measurement ID (G-XXXXXXXXXX) or the whole "
                "Google tag snippet — the ID is taken from it. Leave blank to "
                "switch tracking off everywhere."
            ),
        }),
        ("Timestamps", {
            "classes": ("collapse",),
            "fields": ("created_at", "updated_at"),
        }),
    )

    @admin.display(description="Logo preview")
    def logo_preview(self, obj):
        if not obj.logo:
            return "—"
        return format_html(
            '<img src="{}" alt="" style="max-height:72px;border-radius:6px;'
            'background:#f4f1ea;padding:4px">', obj.logo.url,
        )

    @admin.display(description="Favicon preview")
    def favicon_preview(self, obj):
        if not obj.favicon:
            return "—"
        return format_html(
            '<img src="{}" alt="" style="height:32px;width:32px;'
            'border-radius:6px">', obj.favicon.url,
        )

    def has_add_permission(self, request):
        # Singleton — one platform profile, loaded via PlatformProfile.load().
        return not PlatformProfile.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(NotificationTemplate)
class NotificationTemplateAdmin(admin.ModelAdmin):
    list_display = ("name", "key", "channel", "subject", "active")
    list_filter = ("channel", "active")
    search_fields = ("key", "name", "subject", "body")
    ordering = ("name",)
    prepopulated_fields = {"key": ("name",)}
    readonly_fields = ("created_at", "updated_at")


# ── Public site content (the CMS) ───────────────────────────────────────────
# These screens are used by non-technical staff, so they are organised by
# where things appear on the page rather than by model structure, and every
# field carries help text written for someone who has never seen the code.
def _preview(image_field, empty_message: str, height: int = 160):
    """Render an uploaded image, or say plainly that there isn't one."""
    if not image_field:
        return empty_message
    return format_html(
        '<img src="{}" alt="" style="max-height:{}px;max-width:100%;'
        'border-radius:8px">', image_field.url, height,
    )
@admin.register(SiteContent)
class SiteContentAdmin(admin.ModelAdmin):
    list_display = ("__str__", "hero_title", "updated_at")
    readonly_fields = ("hero_image_preview", "app_screenshot_preview",
                       "cta_image_preview", "created_at", "updated_at")

    # A store link pasted without a scheme becomes https, not http. Declared
    # on the field rather than via FORMS_URLFIELD_ASSUME_HTTPS: that setting
    # silences Django 5's warning only by raising its own deprecation warning,
    # whereas this argument is what replaces it and survives into Django 6.
    formfield_overrides = {models.URLField: {"assume_scheme": "https"}}

    fieldsets = (
        ("Top of the page (hero)", {
            "description": "The first thing a visitor reads.",
            "fields": ("hero_eyebrow", "hero_title", "hero_subtitle",
                       "hero_primary_cta", "hero_secondary_cta",
                       "hero_image", "hero_image_preview", "hero_image_alt"),
        }),
        ("The green band", {
            "fields": ("principle_eyebrow", "principle_title",
                       "principle_body"),
        }),
        ("Section headings", {
            "description": "Headings only — the cards, steps, deep-dives and "
                           "photos themselves are edited on their own screens.",
            "fields": ("features_title", "features_intro",
                       "showcase_title", "showcase_intro",
                       "steps_title", "steps_intro",
                       "gallery_title", "gallery_intro"),
        }),
        ("Mobile apps", {
            "description": "Buttons appear only for the links you fill in, so "
                           "an unreleased iOS app simply shows nothing.",
            "fields": ("apps_title", "apps_body",
                       "android_store_url", "android_apk", "ios_store_url",
                       "apps_note", "app_screenshot", "app_screenshot_preview",
                       "app_screenshot_alt"),
        }),
        ("Closing call to action", {
            "fields": ("cta_title", "cta_body", "cta_button",
                       "cta_image", "cta_image_preview", "cta_image_alt"),
        }),
        ("Pricing", {
            "description": "Prices come from the Plans table and are never "
                           "typed here, so published pricing cannot drift "
                           "from what societies are actually billed.",
            "fields": ("pricing_title", "pricing_intro", "pricing_fallback"),
        }),
        ("Footer", {"fields": ("footer_tagline", "footer_disclaimer")}),
        ("Search engines & link previews", {
            "classes": ("collapse",),
            "fields": ("meta_title", "meta_description"),
        }),
        ("Timestamps", {
            "classes": ("collapse",),
            "fields": ("created_at", "updated_at"),
        }),
    )

    @admin.display(description="Current hero image")
    def hero_image_preview(self, obj):
        return _preview(obj.hero_image,
                        "No image — the page shows a plain panel instead.")

    @admin.display(description="Current screenshot")
    def app_screenshot_preview(self, obj):
        return _preview(obj.app_screenshot, "No screenshot uploaded.")

    @admin.display(description="Current banner image")
    def cta_image_preview(self, obj):
        return _preview(obj.cta_image,
                        "No image — the banner uses a plain green panel.")

    def has_add_permission(self, request):
        # Singleton — one public site, loaded via SiteContent.load().
        return not SiteContent.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(SiteFeature)
class SiteFeatureAdmin(admin.ModelAdmin):
    list_display = ("title", "icon", "order", "visible")
    list_editable = ("order", "visible")
    list_filter = ("visible",)
    search_fields = ("title", "body")
    ordering = ("order", "id")
    readonly_fields = ("created_at", "updated_at")


@admin.register(SiteShowcase)
class SiteShowcaseAdmin(admin.ModelAdmin):
    list_display = ("title", "has_image", "order", "visible")
    list_editable = ("order", "visible")
    list_filter = ("visible",)
    search_fields = ("title", "body", "bullets")
    ordering = ("order", "id")
    readonly_fields = ("preview", "created_at", "updated_at")

    fieldsets = (
        (None, {
            "description": "A photograph and a few sentences, alternating "
                           "sides down the page. Upload images you hold the "
                           "rights to — see the gallery screen for sources.",
            "fields": ("title", "body", "bullets", "image", "preview",
                       "image_alt", "order", "visible"),
        }),
        ("Timestamps", {
            "classes": ("collapse",),
            "fields": ("created_at", "updated_at"),
        }),
    )

    @admin.display(description="Image", boolean=True)
    def has_image(self, obj):
        return bool(obj.image)

    @admin.display(description="Preview")
    def preview(self, obj):
        return _preview(obj.image, "No image yet — a plain panel is shown.",
                        height=220)


@admin.register(SiteStep)
class SiteStepAdmin(admin.ModelAdmin):
    list_display = ("number", "title", "icon", "order", "visible")
    list_editable = ("order", "visible")
    list_filter = ("visible",)
    search_fields = ("title", "body")
    ordering = ("order", "id")
    readonly_fields = ("created_at", "updated_at")


@admin.register(SiteTrustBadge)
class SiteTrustBadgeAdmin(admin.ModelAdmin):
    list_display = ("text", "icon", "order", "visible")
    list_editable = ("order", "visible")
    list_filter = ("visible",)
    search_fields = ("text",)
    ordering = ("order", "id")
    readonly_fields = ("created_at", "updated_at")


@admin.register(SiteGalleryImage)
class SiteGalleryImageAdmin(admin.ModelAdmin):
    list_display = ("thumbnail", "alt_text", "caption", "order", "visible")
    list_display_links = ("thumbnail", "alt_text")
    list_editable = ("order", "visible")
    list_filter = ("visible",)
    search_fields = ("alt_text", "caption")
    ordering = ("order", "id")
    readonly_fields = ("preview", "created_at", "updated_at")

    fieldsets = (
        (None, {
            "description": "Upload photographs you hold the rights to. Free "
                           "options with clear licences include Pexels, "
                           "Unsplash and Nappy — check each licence before "
                           "publishing.",
            "fields": ("image", "preview", "alt_text", "caption",
                       "order", "visible"),
        }),
        ("Timestamps", {
            "classes": ("collapse",),
            "fields": ("created_at", "updated_at"),
        }),
    )

    @admin.display(description="")
    def thumbnail(self, obj):
        if not obj.image:
            return "—"
        return format_html(
            '<img src="{}" alt="" style="height:44px;width:70px;'
            'object-fit:cover;border-radius:4px">', obj.image.url,
        )

    @admin.display(description="Preview")
    def preview(self, obj):
        if not obj.image:
            return "—"
        return format_html(
            '<img src="{}" alt="" style="max-height:220px;max-width:100%;'
            'border-radius:8px">', obj.image.url,
        )


# ── Platform team ───────────────────────────────────────────────────────────
@admin.register(PlatformTeamMember)
class PlatformTeamMemberAdmin(admin.ModelAdmin):
    list_display = ("user", "role", "active")
    list_filter = ("role", "active")
    search_fields = ("user__full_name", "user__email")
    ordering = ("role", "user__full_name")
    autocomplete_fields = ("user",)
    list_select_related = ("user",)
    readonly_fields = ("created_at", "updated_at")


@admin.register(AppDownloadTally)
class AppDownloadTallyAdmin(admin.ModelAdmin):
    """How often the app is being downloaded, by day.

    Read-only: the rows are counted by the public download endpoint, and a
    hand-edited figure would be worse than no figure. Deleting is allowed —
    these are statistics, not records of anything, and an operator may want to
    discard a day skewed by their own testing.

    Holds no personal data: a date and a count, nothing about who downloaded.
    """

    list_display = ("date", "platform", "count")
    list_filter = ("platform", "date")
    date_hierarchy = "date"
    ordering = ("-date", "platform")
    readonly_fields = ("platform", "date", "count")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        """Show the running totals, which is the number anyone actually wants."""
        from platform_admin.models import AppDownloadTally as T

        android, ios = T.total(T.Platform.ANDROID), T.total(T.Platform.IOS)
        self.message_user(
            request,
            f"Total downloads so far — Android: {android:,} · iOS: {ios:,}. "
            f"A download is a click on the link, not an install: bots and link "
            f"previews are counted too.",
            messages.INFO)
        return super().changelist_view(request, extra_context)


class PlatformEmailRecipientInline(admin.TabularInline):
    model = PlatformEmailRecipient
    extra = 0
    can_delete = False
    fields = ("address", "name", "capacity", "cooperative", "status",
              "sent_at")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(PlatformEmailRecipient)
class PlatformEmailRecipientAdmin(admin.ModelAdmin):
    list_display = ("address", "email", "cooperative", "status", "sent_at")
    list_filter = ("status",)
    search_fields = ("address", "email__subject")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(PlatformEmail)
class PlatformEmailAdmin(admin.ModelAdmin):
    """Read-only record: messages are written and sent from the platform's
    Email page, which keeps the per-recipient log honest."""

    list_display = ("subject", "audience", "status", "sent_by", "sent_at")
    list_filter = ("status", "audience")
    search_fields = ("subject",)
    inlines = [PlatformEmailRecipientInline]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(FeaturedPackage)
class FeaturedPackageAdmin(admin.ModelAdmin):
    list_display = ("name", "days", "price", "active")
    list_editable = ("active",)


@admin.register(FeaturedPlacement)
class FeaturedPlacementAdmin(admin.ModelAdmin):
    """Read-mostly: sell, grant and cancel from the platform's Featured page,
    which keeps the slot rules and the audit trail."""

    list_display = ("cooperative", "days", "amount", "status", "source",
                    "starts_at", "ends_at", "page_views")
    list_filter = ("status", "source")
    search_fields = ("cooperative__name", "psp_reference")
    readonly_fields = [f.name for f in FeaturedPlacement._meta.fields]

    def has_add_permission(self, request):
        return False
