"""The public portfolio projection served to the marketing site.

The Worker never reads CrawlSEO. It asks this module for one cached, public-safe
view: percentages and dated series, plus the package each site is on. Package is
declared here, not inferred from feature flags, and a site that is not declared
visible never appears in the payload or in the totals.
"""

from __future__ import annotations

import datetime
import json
import threading
import urllib.parse
import urllib.request
from typing import Any, Callable, Mapping

# A package decides which live widgets a card is allowed to show. Keep this in
# one place: the Worker localises labels, it does not re-derive the rule.
PACKAGE_FEATURES: dict[str, tuple[str, ...]] = {
    "website": ("health", "speed"),
    "upgrade": ("health", "speed"),
    "new_site": ("health", "speed"),
    "quarter": ("health", "speed", "growth", "fixes"),
    "growth": ("health", "speed", "growth", "fixes"),
    "growth_content": ("health", "speed", "growth", "fixes"),
    "automation": ("health", "speed", "growth", "fixes"),
}

_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[datetime.datetime, dict[str, Any]]] = {}


class PortfolioError(Exception):
    """The projection could not be built."""


def _domain_key(value: str) -> str:
    text = str(value or "").strip().lower()
    for prefix in ("https://", "http://"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    if text.startswith("www."):
        text = text[4:]
    text = text.split("/", 1)[0].rstrip(".")
    return text


def _round(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 1)


def _visible_sites(config: Mapping[str, Any]) -> list[dict[str, Any]]:
    section = config.get("portfolio") if isinstance(config.get("portfolio"), Mapping) else {}
    raw = section.get("sites")
    if not isinstance(raw, list):
        return []
    sites: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        domain = _domain_key(str(entry.get("domain") or ""))
        package = str(entry.get("package") or "").strip().lower()
        if not domain or package not in PACKAGE_FEATURES:
            continue
        if entry.get("visible") is not True:
            continue
        sites.append({
            "key": str(entry.get("key") or domain).strip(),
            "name": str(entry.get("name") or domain).strip(),
            "domain": domain,
            "url": str(entry.get("url") or f"https://{domain}").strip(),
            "package": package,
            "features": list(PACKAGE_FEATURES[package]),
            "launched_at": str(entry.get("launched_at") or "").strip() or None,
        })
    return sites


def _fetch_source(section: Mapping[str, Any], env: Mapping[str, str], domains: list[str]) -> dict[str, Any]:
    url = str(section.get("source_url") or "").strip()
    token_env = str(section.get("token_env") or "HELLOADA_PROVISIONING_TOKEN").strip()
    token = str(env.get(token_env) or "").strip()
    if not url:
        raise PortfolioError("portfolio.source_url is not configured")
    if not token:
        raise PortfolioError(f"portfolio token {token_env} is not configured")
    query = urllib.parse.urlencode({"domains": ",".join(domains)})
    request = urllib.request.Request(
        f"{url}{'&' if '?' in url else '?'}{query}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            # The edge in front of CrawlSEO rejects the default Python agent as
            # a bot. Name the caller so the request is attributable, not hidden.
            "User-Agent": "SiteAgent/1.0 (+https://weareheadless.com)",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - the public route answers a neutral failure
        raise PortfolioError("the portfolio source is unavailable") from exc
    if not isinstance(payload, Mapping):
        raise PortfolioError("the portfolio source returned an invalid payload")
    return dict(payload)


def _public_site(declared: Mapping[str, Any], measured: Mapping[str, Any]) -> dict[str, Any]:
    health = measured.get("health") if isinstance(measured.get("health"), Mapping) else None
    speed = measured.get("speed") if isinstance(measured.get("speed"), Mapping) else None
    growth = measured.get("growth") if isinstance(measured.get("growth"), Mapping) else None
    opportunities = measured.get("opportunities") if isinstance(measured.get("opportunities"), Mapping) else None

    site: dict[str, Any] = {
        "key": declared["key"],
        "name": declared["name"],
        "domain": declared["domain"],
        "url": declared["url"],
        "package": declared["package"],
        "features": declared["features"],
        "state": measured.get("state") if measured.get("state") in {"live", "new"} else "new",
        "launchedAt": declared["launched_at"] or measured.get("launchedAt"),
        "health": None,
        "speed": None,
        "growth": None,
        "fixes": None,
    }
    if health:
        site["health"] = {
            "score": health.get("score"),
            "previous": health.get("previous"),
            "series": health.get("series") or [],
            "measuredAt": health.get("measuredAt"),
        }
    if speed:
        site["speed"] = {
            "score": speed.get("score"),
            "series": speed.get("series") or [],
            "measuredAt": speed.get("measuredAt"),
        }
    if growth:
        site["growth"] = {
            "changePct": _round(growth.get("changePct")),
            "index": growth.get("index") or [],
            "windowDays": growth.get("windowDays") or 28,
            "measuredAt": growth.get("measuredAt"),
        }
    if opportunities:
        accepted = int(opportunities.get("accepted") or 0)
        delivered = int(opportunities.get("delivered") or 0)
        site["fixes"] = {
            "deliveredPct": (
                round(delivered / accepted * 100)
                if accepted
                else opportunities.get("deliveredPct")
            ),
        }
    for feature in ("health", "speed", "growth", "fixes"):
        if feature not in declared["features"]:
            site[feature] = None
    return site


def _totals(sites: list[dict[str, Any]], source_sites: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    health = [site["health"]["score"] for site in sites if site["health"] and isinstance(site["health"]["score"], (int, float))]
    speed = [site["speed"]["score"] for site in sites if site["speed"] and isinstance(site["speed"]["score"], (int, float))]
    accepted = delivered = 0
    for site in sites:
        if "fixes" not in site["features"]:
            continue
        measured = source_sites.get(site["domain"]) or {}
        opportunities = measured.get("opportunities") if isinstance(measured.get("opportunities"), Mapping) else {}
        accepted += int(opportunities.get("accepted") or 0)
        delivered += int(opportunities.get("delivered") or 0)
    return {
        "sites": len(sites),
        "health": round(sum(health) / len(health)) if health else None,
        "speed": round(sum(speed) / len(speed)) if speed else None,
        "fixes": round(delivered / accepted * 100) if accepted else None,
    }


def build_portfolio(
    config: Mapping[str, Any],
    env: Mapping[str, str],
    *,
    fetch: Callable[[Mapping[str, Any], Mapping[str, str], list[str]], dict[str, Any]] = _fetch_source,
) -> dict[str, Any]:
    """Build the public payload from the declared sites and one source read."""
    section = config.get("portfolio") if isinstance(config.get("portfolio"), Mapping) else {}
    if not section or section.get("enabled") is not True:
        raise PortfolioError("the public portfolio is not enabled")

    declared = _visible_sites(config)
    if not declared:
        raise PortfolioError("no site is declared visible")

    source = fetch(section, env, [site["domain"] for site in declared])
    measured_sites = source.get("sites") if isinstance(source.get("sites"), list) else []
    by_domain = {
        _domain_key(str(row.get("domain") or "")): row
        for row in measured_sites
        if isinstance(row, Mapping)
    }

    sites = [
        _public_site(site, by_domain.get(site["domain"]) or {"state": "new"})
        for site in declared
    ]
    return {
        "schemaVersion": "1.0",
        "generatedAt": source.get("generatedAt") or datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "cadence": {
            "health": "weekly",
            "speed": "daily",
            "growth": "daily",
        },
        "totals": _totals(sites, by_domain),
        "sites": sites,
    }


def public_portfolio(config: Mapping[str, Any], env: Mapping[str, str]) -> dict[str, Any]:
    """Return the cached projection, or the last good copy when the source fails."""
    section = config.get("portfolio") if isinstance(config.get("portfolio"), Mapping) else {}
    cache_seconds = section.get("cache_seconds") if isinstance(section.get("cache_seconds"), int) else 300
    key = "public-portfolio"
    now = datetime.datetime.now(datetime.timezone.utc)

    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached and now < cached[0]:
            return cached[1]

    try:
        payload = build_portfolio(config, env)
    except PortfolioError:
        if cached:
            return cached[1]
        raise

    with _CACHE_LOCK:
        _CACHE[key] = (now + datetime.timedelta(seconds=max(30, cache_seconds)), payload)
    return payload


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()
