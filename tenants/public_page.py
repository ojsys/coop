"""
A society's public page, /c/<slug>.

What someone thinking of joining reads first: who the society is, where it
is, who may join and what members get, written by its officers. Shown only for
a live society that the platform has not unlisted and whose officers have not
switched the page off — the same society the signup search would find.

Nothing here is private: it is the profile the officers wrote for strangers,
plus facts they chose to show (member count, product names). Officers' own
details and anything financial stay out.
"""
from __future__ import annotations

from tenants.models import Cooperative


def public_societies():
    return Cooperative.objects.filter(
        status=Cooperative.Status.ACTIVE, publicly_listed=True,
        public_page_enabled=True)


def find_public_society(slug: str) -> Cooperative | None:
    return public_societies().filter(slug=(slug or "").strip().lower()).first()


def public_page_path(cooperative: Cooperative) -> str:
    return f"/c/{cooperative.slug}"


def public_page_url(cooperative: Cooperative) -> str:
    from django.conf import settings

    return settings.SITE_URL.rstrip("/") + public_page_path(cooperative)


def summary(cooperative: Cooperative) -> str:
    """One or two sentences for link previews and the page's description."""
    if cooperative.tagline.strip():
        return cooperative.tagline.strip()
    about = " ".join(cooperative.about.split())
    if about:
        return about if len(about) <= 200 else about[:197].rstrip() + "…"
    kind = cooperative.coop_type.strip() or "cooperative"
    where = ", ".join(p for p in (cooperative.lga, cooperative.state) if p)
    return (f"A {kind.lower()} society{f' in {where}' if where else ''}. "
            f"See who can join and ask to become a member.")


def member_count(cooperative: Cooperative) -> int:
    from accounts.models import Membership

    return Membership.all_objects.filter(
        cooperative=cooperative, status=Membership.Status.ACTIVE,
        kind=Membership.Kind.MEMBER).count()


def products(cooperative: Cooperative) -> dict:
    from loans.models import LoanProduct
    from savings.models import SavingsProduct

    loans = LoanProduct.all_objects.filter(
        cooperative=cooperative, active=True).order_by("name")
    savings = SavingsProduct.all_objects.filter(
        cooperative=cooperative, active=True).order_by("name")
    return {
        "loans": [{"name": p.name,
                   "interest_rate": str(p.interest_rate),
                   "max_term_months": p.max_term_months}
                  for p in loans],
        "savings": [{"name": p.name, "description": p.description}
                    for p in savings],
    }


# ── The directory, /cooperatives ────────────────────────────────────────────
# A society shows in the directory once it has this many active members: an
# empty shell (a test signup, a society still setting up) is no use to someone
# choosing what to join. It still has its page; it is just not listed yet.
DIRECTORY_MIN_MEMBERS = 3
# "Active" means a member has had a confirmed contribution this recently.
ACTIVE_WINDOW_DAYS = 90
SORTS = ("active", "largest", "newest", "name")


def directory_societies():
    return public_societies().filter(public_directory=True)


def _annotated(qs):
    """Each society's size and activity, as subqueries so the two counts
    never multiply each other's rows."""
    from datetime import timedelta

    from django.db.models import Count, Exists, IntegerField, OuterRef, Subquery
    from django.db.models.functions import Coalesce
    from django.utils import timezone

    from accounts.models import Membership
    from contributions.models import Contribution
    from tenants.models import CooperativeVerification

    def count(subquery):
        return Coalesce(Subquery(subquery, output_field=IntegerField()), 0)

    members = (Membership.all_objects
               .filter(cooperative=OuterRef("pk"),
                       status=Membership.Status.ACTIVE,
                       kind=Membership.Kind.MEMBER)
               .order_by().values("cooperative")
               .annotate(n=Count("pk")).values("n"))
    since = timezone.now() - timedelta(days=ACTIVE_WINDOW_DAYS)
    active = (Contribution.all_objects
              .filter(cooperative=OuterRef("pk"),
                      status=Contribution.Status.CONFIRMED,
                      occurred_at__gte=since,
                      membership__status=Membership.Status.ACTIVE)
              .order_by().values("cooperative")
              .annotate(n=Count("membership", distinct=True)).values("n"))
    return qs.annotate(
        n_members=count(members),
        n_active=count(active),
        is_verified=Exists(CooperativeVerification.objects.filter(
            cooperative=OuterRef("pk"),
            status=CooperativeVerification.Status.VERIFIED)),
    )


def activity_label(n_members: int, n_active: int) -> str:
    """A word for how busy a society is, without publishing its numbers."""
    if not n_members:
        return ""
    rate = n_active / n_members
    if rate >= 0.6:
        return "Very active"
    if rate >= 0.3:
        return "Active"
    return ""


def directory(*, q="", state="", coop_type="", sort="active"):
    """The listed societies, filtered and ranked. Returns a queryset."""
    from tenants.models import fold

    qs = _annotated(directory_societies()).filter(
        n_members__gte=DIRECTORY_MIN_MEMBERS)
    q = fold(q.strip())
    if q:
        qs = qs.filter(search_name__icontains=q)
    if state:
        qs = qs.filter(state__iexact=state)
    if coop_type:
        qs = qs.filter(coop_type__iexact=coop_type)
    order = {
        # Most members paying in recently, then the bigger society; verified
        # societies first among equals.
        "active": ("-n_active", "-n_members", "-is_verified", "name"),
        "largest": ("-n_members", "-n_active", "name"),
        "newest": ("-created_at", "name"),
        "name": ("search_name",),
    }[sort if sort in SORTS else "active"]
    return qs.order_by(*order)


def directory_facets() -> dict:
    """The states and types worth offering as filters: those with a listing."""
    qs = _annotated(directory_societies()).filter(
        n_members__gte=DIRECTORY_MIN_MEMBERS)
    states = sorted({s for s in qs.values_list("state", flat=True) if s})
    types = sorted({t.strip().lower()
                    for t in qs.values_list("coop_type", flat=True)
                    if t and t.strip()})
    return {"states": states, "types": types}


def top_list() -> list:
    """The directory's top list: featured societies first, then the most
    active, ``PlatformProfile.directory_top_size`` in all.

    A featured society still has to be one the directory would show (live,
    listed, page and directory both on) but not the minimum member count: it
    paid for the place. Each society carries ``featured`` for the badge.
    """
    from platform_admin.featured import featured_cooperative_ids
    from platform_admin.models import PlatformProfile

    size = PlatformProfile.load().directory_top_size
    featured_ids = featured_cooperative_ids()
    by_id = {c.pk: c for c in _annotated(directory_societies())
             .filter(pk__in=featured_ids)}
    featured = [by_id[i] for i in featured_ids if i in by_id][:size]
    for c in featured:
        c.featured = True
    rest = list(directory().exclude(pk__in=[c.pk for c in featured])
                [:max(0, size - len(featured))])
    for c in rest:
        c.featured = False
    return featured + rest
