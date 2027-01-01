from __future__ import annotations

from rest_framework import serializers

from accounts.identity import (
    IdentityError, find_or_create_user, find_user, normalize_email,
    normalize_phone, region_for,
)
from accounts.models import MemberDocument, Membership, Role, User


class MembershipSummarySerializer(serializers.ModelSerializer):
    """A user's membership in one cooperative — used to route the frontend to
    the correct surface and to power the cooperative switcher.
    """
    cooperative_id = serializers.IntegerField(source="cooperative.id")
    cooperative_name = serializers.CharField(source="cooperative.name")
    cooperative_slug = serializers.CharField(source="cooperative.slug")
    # The society's own branding, so each surface can wear it rather than the
    # CooperativeOS mark. Null until an officer uploads one.
    cooperative_logo = serializers.ImageField(source="cooperative.logo",
                                              read_only=True)
    cooperative_favicon = serializers.ImageField(source="cooperative.favicon",
                                                 read_only=True)
    cooperative_brand_color = serializers.CharField(
        source="cooperative.brand_color", read_only=True)
    role_slug = serializers.CharField(source="role.slug", default=None)
    role_name = serializers.CharField(source="role.name", default=None)
    is_privileged = serializers.SerializerMethodField()
    is_officer = serializers.SerializerMethodField()
    # What the society's plan includes, so each surface can offer only what
    # will work instead of letting an officer or member hit a refusal.
    plan = serializers.SerializerMethodField()
    # The society's KYC status (tenants.verification), for the same reason:
    # online payments wait on "verified".
    cooperative_verification = serializers.SerializerMethodField()

    class Meta:
        model = Membership
        fields = ["id", "cooperative_id", "cooperative_name",
                  "cooperative_slug", "cooperative_logo",
                  "cooperative_favicon", "cooperative_brand_color",
                  "member_no", "kind", "role_slug", "role_name",
                  "is_privileged", "is_officer", "status", "share_capital",
                  "plan", "cooperative_verification"]

    def get_cooperative_verification(self, obj) -> str:
        from tenants.models import CooperativeVerification

        verification = CooperativeVerification.objects.filter(
            cooperative=obj.cooperative).only("status").first()
        return (verification.status if verification
                else CooperativeVerification.Status.NOT_STARTED)

    def get_plan(self, obj) -> dict:
        """The society's subscription as the console shows it.

        The member band and count are the ones billing uses (active people on
        the register, members and non-members alike), so the console cannot
        show a different picture from the invoice.
        """
        from core.entitlements import features_for, in_grace, subscription_for
        from platform_admin.billing import (
            active_members, is_lapsed,
        )

        sub = subscription_for(obj.cooperative)
        plan = sub.plan if sub else None
        amount = sub.cycle_amount if sub else None
        return {
            "name": plan.name if plan else None,
            "features": sorted(features_for(obj.cooperative)),
            # Set while the society keeps every feature regardless of plan, so
            # the console can say when that ends.
            "grace_until": (sub.features_grace_until
                            if sub and in_grace(sub) else None),
            "band_label": plan.band_label if plan else None,
            "min_members": plan.min_members if plan else None,
            # 0 = no upper limit.
            "max_members": plan.max_members if plan else None,
            "members_counted": active_members(obj.cooperative),
            "billing_cycle": sub.billing_cycle if sub else None,
            "cycle_amount": str(amount) if amount is not None else None,
            "status": sub.status if sub else None,
            "renews_on": sub.current_period_end if sub else None,
            # The console locks down to renewing while this is true.
            "lapsed": is_lapsed(sub),
            "open_invoice": self._open_invoice(obj),
        }

    def _open_invoice(self, obj):
        from platform_admin.billing import outstanding_invoice

        invoice = outstanding_invoice(obj.cooperative)
        if invoice is None:
            return None
        privileged = bool(obj.role and obj.role.is_privileged)
        return {
            "number": invoice.number,
            "period_label": invoice.period_label,
            "amount": str(invoice.amount),
            "currency": invoice.currency,
            "status": invoice.status,
            "due_at": invoice.due_at,
            # The pay link opens checkout, so only those who can pay get it.
            "pay_token": invoice.pay_token if privileged else None,
        }

    def to_representation(self, instance):
        from core.entitlements import CUSTOM_BRANDING

        data = super().to_representation(instance)
        # Branding is a plan feature: without it every surface wears the
        # CooperativeOS look, whatever was uploaded while it was included.
        if CUSTOM_BRANDING not in data["plan"]["features"]:
            data["cooperative_logo"] = None
            data["cooperative_favicon"] = None
            data["cooperative_brand_color"] = "#0b4f3a"
        return data

    def get_is_privileged(self, obj) -> bool:
        return bool(obj.role and obj.role.is_privileged)

    def get_is_officer(self, obj) -> bool:
        """Holds an office of any kind — the console's own entry rule.

        Exposed so the frontend can stop inferring it from ``role_slug !==
        'member'``, which diverges from the backend the moment a cooperative
        adds a role of its own.
        """
        return bool(obj.role and obj.role.is_officer)


class UserSerializer(serializers.ModelSerializer):
    memberships = serializers.SerializerMethodField()
    email_verified = serializers.SerializerMethodField()
    # Refers cooperatives (referrals app). A referrer may belong to none.
    is_referrer = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ["id", "full_name", "email", "email_verified", "phone",
                  "national_id", "is_platform_admin", "two_factor_enabled",
                  "is_referrer", "memberships"]
        read_only_fields = ["is_platform_admin"]

    def get_email_verified(self, obj) -> bool:
        return obj.email_verified_at is not None

    def to_representation(self, instance):
        # "" rather than null for a phone-only account: app builds already
        # installed read email as a required string.
        data = super().to_representation(instance)
        data["email"] = data["email"] or ""
        data["phone"] = data["phone"] or ""
        return data

    def get_is_referrer(self, obj) -> bool:
        from referrals.models import Referrer
        return Referrer.objects.filter(user=obj).exists()

    def get_memberships(self, obj):
        # Unscoped: a user seeing their own memberships spans cooperatives and
        # runs before any tenant is bound (mirrors core.tenancy.resolve_cooperative).
        qs = (Membership.all_objects.filter(user=obj)
              .select_related("cooperative", "role"))
        return MembershipSummarySerializer(qs, many=True).data


class RoleSerializer(serializers.ModelSerializer):
    is_privileged = serializers.BooleanField(read_only=True)

    class Meta:
        model = Role
        fields = ["id", "slug", "name", "permissions", "is_privileged"]

    def validate(self, attrs):
        """Do not let a permission edit strip the last officers of privilege.

        Editing a role is how permissions are tuned — the point of the screen
        — but is_privileged is computed from this list, so clearing it demotes
        every holder at once and can empty a cooperative of officers.
        """
        from accounts.join_services import (
            LastOfficerError, check_role_keeps_officers,
        )

        if self.instance is None or "permissions" not in attrs:
            return attrs
        try:
            check_role_keeps_officers(self.instance, attrs["permissions"])
        except LastOfficerError as exc:
            raise serializers.ValidationError(
                {"permissions": [str(exc)]}) from exc
        return attrs


class MembershipSerializer(serializers.ModelSerializer):
    # Accept nested user details on create; expose read-only summary.
    full_name = serializers.CharField(source="user.full_name")
    # A phone number, an email address, or both: either signs in, so they
    # are checked together in _clean_identity.
    email = serializers.EmailField(source="user.email", required=False,
                                   allow_blank=True, allow_null=True)
    phone = serializers.CharField(source="user.phone", required=False,
                                  allow_blank=True, allow_null=True,
                                  max_length=20)
    role_name = serializers.CharField(source="role.name", read_only=True)
    savings_balance = serializers.DecimalField(
        max_digits=16, decimal_places=2, read_only=True,
    )
    document_count = serializers.SerializerMethodField()
    kind_display = serializers.CharField(source="get_kind_display",
                                         read_only=True)
    # The verified badge (see Membership.is_verified). All read-only: an
    # officer changes it through /members/{id}/verify/ and /unverify/, which
    # are audited, never by a profile PATCH.
    is_verified = serializers.BooleanField(read_only=True)
    verified_via = serializers.CharField(read_only=True)
    verification_status = serializers.CharField(read_only=True)
    verification_note = serializers.CharField(read_only=True)
    verification_missing = serializers.ListField(
        child=serializers.CharField(), read_only=True)
    verification_withdrawn = serializers.SerializerMethodField()
    pending_bank_change = serializers.SerializerMethodField()
    profile_percent = serializers.IntegerField(read_only=True)
    profile_steps = serializers.ListField(child=serializers.DictField(),
                                          read_only=True)
    verified_by_name = serializers.CharField(
        source="verified_by.full_name", read_only=True, default=None)
    # False until they have chosen a password: the console offers an access
    # code to someone with no email (accounts.access_codes).
    has_password = serializers.BooleanField(
        source="user.has_usable_password", read_only=True)

    class Meta:
        model = Membership
        fields = ["id", "member_no", "full_name", "email", "phone", "role",
                  "role_name", "kind", "kind_display", "status",
                  "share_capital", "joined_at",
                  "exited_at", "savings_balance",
                  # KYC / headshot
                  "photo", "date_of_birth", "gender", "address", "occupation",
                  "next_of_kin_name", "next_of_kin_phone", "bank_name",
                  "bank_code", "bank_account_no", "document_count",
                  "is_verified", "verified_via", "verification_status",
                  "verification_note", "verification_missing",
                  "verification_withdrawn", "profile_percent",
                  "profile_steps", "verified_by_name", "verified_at",
                  "has_password", "pending_bank_change", "bank_changed_at"]
        # Assigned by the platform when someone is added, never typed or
        # changed: see accounts.join_services.next_member_no.
        read_only_fields = ["verified_at", "member_no", "bank_changed_at"]

    def get_pending_bank_change(self, obj):
        """An officer's replacement awaiting a second officer, if any."""
        prefetched = getattr(obj, "pending_bank_changes", None)
        if prefetched is not None:
            change = prefetched[0] if prefetched else None
        else:
            from accounts.bank_changes import pending_change

            change = pending_change(obj)
        if change is None:
            return None
        return {"id": change.pk, "bank_name": change.bank_name,
                "bank_code": change.bank_code,
                "bank_account_no": change.bank_account_no,
                "requested_at": change.created_at}

    def get_verification_withdrawn(self, obj) -> bool:
        return obj.verification == Membership.Verification.REVOKED

    def get_document_count(self, obj) -> int:
        listed = getattr(obj, "listed_document_count", None)
        return listed if listed is not None else obj.documents.count()

    def to_representation(self, instance):
        """Hand out a signed, expiring URL for the member's photograph.

        ``photo`` stays *writable* so multipart upload keeps working — only the
        output is rewritten. Every client reads whatever string the API returns
        (``<img src={p.photo}>`` in the member app and console, ``NetworkImage``
        in the Flutter app), so this needs no client change.

        MemberSelfSerializer subclasses this, so /me/profile/ is covered too.

        The request is passed through so the URL stays absolute, matching what
        DRF's own FileField returned before — the Flutter client loads this via
        NetworkImage and cannot resolve a relative path.
        """
        from core.media import sign_private_urls

        data = super().to_representation(instance)
        # "" rather than null for a phone-only member (see UserSerializer).
        data["email"] = data.get("email") or ""
        data["phone"] = data.get("phone") or ""
        return sign_private_urls(data, "photo",
                                 request=self.context.get("request"))

    def create(self, validated_data):
        from django.db import transaction

        from accounts.join_services import next_member_no
        from core.context import get_current_cooperative

        user_data = validated_data.pop("user")
        user, _ = find_or_create_user(
            full_name=user_data.get("full_name", ""),
            email=user_data.get("email"), phone=user_data.get("phone"))
        with transaction.atomic():
            return Membership.objects.create(
                user=user, member_no=next_member_no(get_current_cooperative()),
                **validated_data)

    def validate(self, attrs):
        """Do not let the last officer be demoted or deactivated.

        Role changes are how admin is granted and revoked, which is the point
        — but revoking the only one leaves a cooperative nobody can manage.

        Also keeps a non-member a non-member in substance: no office, no
        shares. Kind is chosen when the person is added; turning a non-member
        into a member is the explicit convert action, not a field edit.
        """
        from accounts.join_services import LastOfficerError, check_officer_remains

        self._check_non_member(attrs)
        self._clean_identity(attrs.get("user", {}))
        if self.instance is None:
            return attrs
        if "role" not in attrs and "status" not in attrs:
            return attrs

        try:
            # Pass only what is actually being changed. Using .get() with a
            # fallback would turn an explicit "clear the role" into "no
            # change" and wave the demotion through.
            changes = {}
            if "role" in attrs:
                changes["new_role"] = attrs["role"]
            if "status" in attrs:
                changes["new_status"] = attrs["status"]
            check_officer_remains(self.instance, **changes)
        except LastOfficerError as exc:
            raise serializers.ValidationError({"role": [str(exc)]}) from exc
        return attrs

    # MemberSelfSerializer: a person may change their own phone and email.
    edits_own_record = False

    def _clean_identity(self, user_data):
        """Normalise the phone and email, and refuse ones that cannot be used.

        Both sign in, so on an existing account they are changed with care:
        the email only ever fills a blank (it was the login before phones
        were), and an officer may not change either for someone who also
        belongs to another society, whose account is not theirs to manage.
        """
        from core.context import get_current_cooperative

        if "phone" in user_data:
            try:
                user_data["phone"] = normalize_phone(
                    user_data["phone"], region_for(get_current_cooperative()))
            except IdentityError as exc:
                raise serializers.ValidationError(
                    {"phone": [str(exc)]}) from exc
        if "email" in user_data:
            user_data["email"] = normalize_email(user_data["email"])

        if self.instance is None:
            if not user_data.get("email") and not user_data.get("phone"):
                raise serializers.ValidationError({"phone": [
                    "Give a phone number or an email address."]})
            try:
                find_user(email=user_data.get("email"),
                          phone=user_data.get("phone"))
            except IdentityError as exc:
                raise serializers.ValidationError(
                    {"phone": [str(exc)]}) from exc
            return

        user = self.instance.user
        if "email" in user_data and (user.email or not user_data["email"]):
            user_data.pop("email")
        changing = [f for f in ("phone", "email")
                    if f in user_data and user_data[f] != getattr(user, f)]
        if not changing:
            return
        field = changing[0]
        if not self.edits_own_record and (
                user.is_platform_admin or user.is_staff
                or Membership.all_objects.filter(user=user).exclude(
                    cooperative_id=self.instance.cooperative_id).exists()):
            raise serializers.ValidationError({field: [
                "This person also uses CooperativeOS elsewhere, so only they "
                "can change the phone number or email they sign in with."]})
        new_phone = user_data.get("phone", user.phone)
        new_email = user_data.get("email", user.email)
        if not new_phone and not new_email:
            raise serializers.ValidationError({"phone": [
                "A phone number is needed: this person has no email to sign "
                "in with."]})
        value = user_data[field]
        if value and User.objects.filter(
                **{f"{field}__iexact" if field == "email" else field: value}
        ).exclude(pk=user.pk).exists():
            noun = "phone number" if field == "phone" else "email address"
            raise serializers.ValidationError({field: [
                f"That {noun} already belongs to another account."]})

    def _check_non_member(self, attrs):
        def current(field, default=None):
            if field in attrs:
                return attrs[field]
            return getattr(self.instance, field, default)

        if (self.instance is not None and "kind" in attrs
                and attrs["kind"] != self.instance.kind):
            raise serializers.ValidationError({"kind": [
                "A person's kind is set when they are added. To make a "
                "non-member a member, use Convert to member."]})
        if current("kind", Membership.Kind.MEMBER) != Membership.Kind.NON_MEMBER:
            return
        role = current("role")
        if role is not None and role.is_officer:
            raise serializers.ValidationError({"role": [
                "Offices are held by members. Convert this person to a "
                "member first."]})
        if (current("share_capital") or 0) > 0:
            raise serializers.ValidationError({"share_capital": [
                "Non-members hold no shares. Convert this person to a member "
                "to record share capital."]})

    def update(self, instance, validated_data):
        # Editable: the person's name/phone (on the shared User) plus the
        # membership's role, status and share_capital. An email is only ever
        # added where there was none (_clean_identity), never replaced.
        user_data = validated_data.pop("user", {})
        user = instance.user
        for field in ("full_name", "phone", "email"):
            if field in user_data:
                setattr(user, field, user_data[field])
        if user_data:
            user.save()

        from django.db import transaction

        from accounts.bank_changes import (BANK_FIELDS, mark_changed,
                                           needs_approval,
                                           propose_member_bank_change)
        from audit.services import record_action

        request = self.context.get("request")
        actor = getattr(request, "user", None)
        bank_changed = any(
            field in validated_data
            and (validated_data[field] or "") != (getattr(instance, field) or "")
            for field in BANK_FIELDS)
        proposed = None
        if (bank_changed and not self.edits_own_record
                and needs_approval(instance, validated_data)):
            # Replacing an account an officer did not set alone: held back for
            # a second officer, while everything else on the form saves.
            proposed = {f: validated_data.pop(f) for f in BANK_FIELDS
                        if f in validated_data}
            bank_changed = False
        bank_touched = any(field in validated_data for field in BANK_FIELDS)

        old_shares = instance.share_capital
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        # Together, so share capital can never change without its audit entry:
        # it decides the member's dividend, and a weighted vote.
        with transaction.atomic():
            instance.save()
            if instance.share_capital != old_shares:
                record_action(
                    cooperative=instance.cooperative, actor=actor,
                    action="member.share_capital_changed", entity=instance,
                    before={"share_capital": str(old_shares)},
                    after={"share_capital": str(instance.share_capital)})

        if proposed is not None:
            propose_member_bank_change(instance, actor=actor,
                                       proposed=proposed)
            # The list prefetch was taken before this existed; drop it so the
            # response shows the proposal just made.
            instance.__dict__.pop("pending_bank_changes", None)
        if bank_changed:
            mark_changed(instance, actor=actor)

        # An officer correcting bank details must refresh a pending loan's
        # destination exactly as the member's own edit does. Without this the
        # same change had different effects depending on who made it, and an
        # officer who fixed a missing bank code found the loan still unpayable.
        if bank_touched:
            from loans.services import refresh_pending_destinations

            refresh_pending_destinations(instance)
        return instance


class MemberBalancesSerializer(serializers.Serializer):
    """Platform staff setting a member's figures (accounts.balance_edits)."""

    share_capital = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=0, required=False)
    expected_share_capital = serializers.DecimalField(
        max_digits=14, decimal_places=2, required=False)
    savings_balance = serializers.DecimalField(
        max_digits=16, decimal_places=2, min_value=0, required=False)
    expected_savings_balance = serializers.DecimalField(
        max_digits=16, decimal_places=2, required=False)
    reason = serializers.CharField(max_length=255)

    def validate(self, attrs):
        for field in ("share_capital", "savings_balance"):
            if field in attrs and f"expected_{field}" not in attrs:
                raise serializers.ValidationError({f"expected_{field}": [
                    "Send the figure being replaced."]})
        return attrs


class MemberSelfSerializer(MembershipSerializer):
    """A member editing their *own* record. They may update their name/phone
    and KYC, but never officer-controlled fields (role, status, member no,
    share capital)."""

    # Statuses in which a payout is pending or has been decided, so the
    # destination must not move under it.
    LIVE_LOAN_STATUSES = ("pending", "approved", "disbursed")
    BANK_FIELDS = ("bank_name", "bank_code", "bank_account_no")

    edits_own_record = True

    class Meta(MembershipSerializer.Meta):
        read_only_fields = ["member_no", "role", "kind", "status",
                            "share_capital",
                            "joined_at", "exited_at", "savings_balance",
                            "document_count", "verified_at"]

    def validate(self, attrs):
        """Refuse a bank-detail *change* while the member has a live loan.

        The threat is narrow and real: approve a loan, then edit the account
        number, and the payout goes somewhere the officer never vetted. The
        snapshot on the loan already blocks that for approved loans, and this
        closes the same door one step earlier.

        **Filling a blank is allowed**, deliberately. Locking outright would
        trap a member who applied before adding their details: snapshot blank,
        edits refused, loan unpayable for ever. So an empty field can be
        completed, and an existing value cannot be replaced.

        Officers are not restricted here — a mistyped account number has to be
        correctable, and writes through /members/ are privileged and audited.
        """
        attrs = super().validate(attrs)
        if self.instance is None:
            return attrs

        changing = [
            field for field in self.BANK_FIELDS
            if field in attrs
            and (attrs[field] or "") != (getattr(self.instance, field) or "")
            # Filling a blank is a completion, not a redirect.
            and (getattr(self.instance, field) or "")
        ]
        if not changing:
            return attrs

        from loans.models import Loan

        live = (Loan.all_objects
                .filter(membership=self.instance,
                        status__in=self.LIVE_LOAN_STATUSES)
                .exists())
        if live:
            raise serializers.ValidationError({
                changing[0]: [
                    "Your bank details cannot be changed while you have a loan "
                    "application or an active loan, because a loan is paid to "
                    "the account recorded when you applied. Ask an officer of "
                    "your cooperative to correct them."
                ]
            })
        return attrs

    def update(self, instance, validated_data):
        """Keep a PENDING loan's destination tracking the member.

        Only reachable for a blank being filled (see ``validate``). Without
        this, a member who applied before supplying an account would be left
        with a permanently blank destination and an unpayable loan.
        """
        membership = super().update(instance, validated_data)

        if not any(field in validated_data for field in self.BANK_FIELDS):
            return membership

        from loans.services import refresh_pending_destinations

        refresh_pending_destinations(membership)
        return membership


class MemberDocumentSerializer(serializers.ModelSerializer):
    doc_type_display = serializers.CharField(source="get_doc_type_display",
                                             read_only=True)

    class Meta:
        model = MemberDocument
        fields = ["id", "membership", "doc_type", "doc_type_display", "label",
                  "file", "created_at"]

    def to_representation(self, instance):
        """Signed URL for the document, which is KYC material.

        As with the photograph, ``file`` remains writable for upload and only
        the representation changes — the console and member app both render
        ``<a href={d.file}>`` and keep working unmodified. The request keeps the
        URL absolute, as DRF's FileField had it.
        """
        from core.media import sign_private_urls

        return sign_private_urls(
            super().to_representation(instance), "file",
            request=self.context.get("request"),
        )
