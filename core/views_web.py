"""
Serving the built React SPA from Django.

On a single-origin deployment (one cPanel domain) Django is the only thing
listening, so it must hand out the SPA's ``index.html`` for every non-API route.
The client's axios ``baseURL`` is a relative ``/api/v1``, so the app and the API
*must* share an origin — see frontend/src/api/client.ts.

Static assets (``/assets/*``, ``/sw.js``, ``/manifest.webmanifest``) are served
by WhiteNoise straight from the Vite build directory; only unmatched routes
reach this view.
"""
from __future__ import annotations

import re
from html import escape
from pathlib import Path

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.http import Http404, HttpResponse
from django.views.decorators.cache import never_cache


@never_cache
def spa_index(request):
    """Return the SPA shell so client-side routing can take over.

    Never cached: the HTML references content-hashed bundles, so a stale shell
    would pin browsers to a bundle that no longer exists after a redeploy.
    """
    index = Path(settings.FRONTEND_DIST) / "index.html"
    if not index.is_file():
        raise Http404(
            "The frontend build is missing. Run `npm run build` in frontend/ "
            "and upload frontend/dist/ alongside the backend."
        )
    html = index.read_text(encoding="utf-8")
    # Link previews show the card built from the uploaded logo, at a URL
    # that changes with it so chat apps fetch the new one (core.share_card).
    from core.share_card import CARD_PATH, card_version
    card = request.build_absolute_uri(f"{CARD_PATH}?v={card_version()}")
    html = html.replace(STATIC_CARD, card)
    html = _society_preview(request, html)
    return HttpResponse(html, content_type="text/html")


_SOCIETY_PAGE = re.compile(r"^/c/([a-z0-9-]+)/?$", re.IGNORECASE)
# The tags a link preview reads, with the attribute that names each.
_PREVIEW_TAGS = {
    "title": ("og:title", "twitter:title"),
    "description": ("description", "og:description", "twitter:description"),
    "url": ("og:url",),
}


def _society_preview(request, html: str) -> str:
    """The public cooperative pages share as themselves, not as the platform.

    Chat apps read the served HTML and never run the SPA, so the page's own
    title and summary have to be in the head the server sends.
    """
    if request.path.rstrip("/") == "/cooperatives":
        return _set_preview(html, title="Find a cooperative", description=(
            "Browse cooperatives, see how active they are and who can join, "
            "and ask to become a member."), url=request.build_absolute_uri(
                request.path))
    match = _SOCIETY_PAGE.match(request.path)
    if not match:
        return html
    from tenants.public_page import find_public_society, summary

    society = find_public_society(match.group(1))
    if society is None:
        return html
    return _set_preview(html, title=society.name,
                        description=summary(society),
                        url=request.build_absolute_uri(request.path))


def _set_preview(html: str, *, title: str, description: str, url: str) -> str:
    values = {"title": title, "description": description, "url": url}
    for key, names in _PREVIEW_TAGS.items():
        value = escape(values[key], quote=True)
        for name in names:
            html = re.sub(
                r'(<meta\s+(?:name|property)="' + re.escape(name)
                + r'"\s+content=")[^"]*(")',
                lambda m, v=value: m.group(1) + v + m.group(2), html, count=1)
    return re.sub(r"<title>[^<]*</title>",
                  lambda m: f"<title>{escape(title)}</title>", html, count=1)


# What the build's index.html names as the preview image; replaced per request.
STATIC_CARD = "https://www.mycooperativeos.com/share-card.jpg"


def share_card(request):
    """`GET /share/card.jpg` — the link-preview picture (core.share_card).

    Cached by browsers and apps for a day; the version in the URL changes
    when the logo does, so a new logo is never stuck behind an old copy.
    """
    from core.share_card import card_bytes

    response = HttpResponse(card_bytes(), content_type="image/jpeg")
    response["Cache-Control"] = "public, max-age=86400"
    return response


# The developer guide: an onboarding handbook for engineers, kept beside the
# code it describes. It explains the security controls and fraud thresholds,
# so it is not public: any active staff account may read it. Staff is a lower
# bar than the admin itself, which also needs is_platform_admin (see
# core.admin_site). That lets a new developer be given a staff account with no
# permissions — enough to read this page, not enough to enter the admin.
#
# Served as a raw file, not rendered as a template: the page holds code samples
# whose braces Django's template engine would try to parse. It lives under
# templates/, which nothing serves directly, never under a static directory.
DEV_DOCS = Path(settings.BASE_DIR) / "templates" / "dev_docs" / "index.html"


@never_cache
@staff_member_required
def dev_docs(request):
    """The developer guide, for logged-in active staff only."""
    response = HttpResponse(DEV_DOCS.read_text(encoding="utf-8"),
                            content_type="text/html")
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response
