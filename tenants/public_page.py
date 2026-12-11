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
