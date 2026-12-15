"""Which website a tracked visit came from, and the link back to the page.

MarkHub tracks two sites into one journey store: the prototype site (this project's React site on GitHub Pages,
tracked by its own lib/intent.js) and the live www.solix.com (WordPress, tracked by the GTM tag in
integrations/solixcom/markhub-tag.js). Both send the page's host as `context.site` (the prototype from December
2026; older prototype beacons sent none). Every event and visitor is stamped with:

* `site`: "solix.com", "prototype" or "sandbox" (a test copy: an IP-address host, localhost, a staging name),
* `host`: the browser's host, e.g. www.solix.com, akshatsingh-solix.github.io,
* `origin`: where the site's pages live, e.g. https://www.solix.com or https://akshatsingh-solix.github.io/Website,
  so a journey step links to the page the visitor actually read, on the site they read it on.

An event without a site (recorded before this) is the prototype's: the solix.com tag has always sent its host.
"""
from __future__ import annotations

import os
import re
from typing import Optional

SOLIXCOM = "solix.com"
PROTOTYPE = "prototype"
SANDBOX = "sandbox"
SITES = (SOLIXCOM, PROTOTYPE, SANDBOX)
SITE_LABELS = {SOLIXCOM: "www.solix.com", PROTOTYPE: "Prototype site", SANDBOX: "Sandbox / test copy"}

SOLIXCOM_HOSTS = {"www.solix.com", "solix.com"}
SOLIXCOM_ORIGIN = "https://www.solix.com"
_HOST_RX = re.compile(r"^[a-z0-9.-]{1,253}$|^[0-9a-f:]{2,39}$")
_ORIGIN_RX = re.compile(r"^https?://[^\s/?#]+(/[^\s?#]*)?$", re.I)


def prototype_origin() -> str:
    """Where the prototype site is served (SITE_URL on the backend)."""
    return (os.environ.get("SITE_URL") or "https://akshatsingh-solix.github.io/Website").rstrip("/")


def normalize_host(value) -> Optional[str]:
    """A bare lower-case host from whatever the browser sent ("www.solix.com", "WWW.SOLIX.COM:443", a URL)."""
    if not value or not isinstance(value, str):
        return None
    import internal_traffic
    host = internal_traffic._host_of(value[:300])  # noqa: SLF001 - the same parsing the sandbox check uses
    return host if host and _HOST_RX.match(host) else None


def site_for(host: Optional[str]) -> str:
    """The site a host belongs to. No host means the prototype (its beacons sent none before December 2026)."""
    if not host:
        return PROTOTYPE
    if host in SOLIXCOM_HOSTS:
        return SOLIXCOM
    import internal_traffic
    if internal_traffic.sandbox_reason(host):
        return SANDBOX
    proto = normalize_host(prototype_origin())
    if proto and host == proto:
        return PROTOTYPE
    # Another live host (a renamed prototype, a new custom domain): not a test copy, and not www.solix.com.
    return PROTOTYPE


def origin_for(host: Optional[str], sent: Optional[str] = None) -> Optional[str]:
    """Where pages on this host live. Trusts the browser's own origin only when it is on that same host."""
    if sent and isinstance(sent, str) and _ORIGIN_RX.match(sent.strip()):
        o = sent.strip().rstrip("/")[:200]
        if host and normalize_host(o) == host:
            return o
    if host in SOLIXCOM_HOSTS:
        return SOLIXCOM_ORIGIN
    if host is None or host == normalize_host(prototype_origin()):
        return prototype_origin()
    return None


def stamp(ctx: dict) -> dict:
    """The site fields for one beacon's events, from its context."""
    host = normalize_host(ctx.get("site"))
    out = {"site": site_for(host), "host": host}
    origin = origin_for(host, ctx.get("origin"))
    if origin:
        out["origin"] = origin
    return out


def page_url(event: dict) -> Optional[str]:
    """The address of the page (or file) an event happened on, on the site it happened on."""
    path = event.get("path") or ""
    if not path.startswith("/"):
        return None
    origin = event.get("origin")
    if not origin:
        if event.get("site") == SOLIXCOM:
            origin = SOLIXCOM_ORIGIN
        else:
            origin = origin_for(event.get("host"))  # no host: an older prototype event
    return f"{origin}{path}" if origin else None


def site_of(event: dict) -> str:
    """The site of a stored event or touch (older ones carry none: the prototype's)."""
    s = event.get("site")
    return s if s in SITES else PROTOTYPE
