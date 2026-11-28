from __future__ import annotations

import copy
import math
import os
import fnmatch
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

_SECRET_MARKERS = ("key", "token", "password", "secret")


class ConfigError(ValueError):
    """A configuration file or value cannot be used safely."""


PAYLOAD_SITE_ASSET_DIR = "public/assets/images"


def site_media_destination(config: Mapping[str, Any]) -> str:
    """Return the canonical public destination for owner-supplied site media.

    A Payload/Next tenant publishes selected media under Next's public asset
    boundary. The frozen visual evidence and the build materialization must
    agree on this path, or the plan points at files the build never writes.
    An explicit ``site.media.site_asset_dir`` always wins.
    """
    site = (config or {}).get("site") or {}
    media = site.get("media") or {}
    destination = str(media.get("site_asset_dir") or "").strip().replace("\\", "/").strip("/")
    if not destination and str(site.get("adapter") or "") == "payload_gateway":
        destination = PAYLOAD_SITE_ASSET_DIR
    return destination


def crawlseo_research_authority_selected(config: Mapping[str, Any] | None) -> bool:
    """Return true whenever CrawlSEO was selected, even if its connector is broken.

    Producer code uses this as a no-fallback fence. Connector readiness is
    validated separately; a malformed CrawlSEO configuration must never revive
    the local research engine.
    """
    root = config if isinstance(config, Mapping) else {}
    providers = root.get("providers") if isinstance(root.get("providers"), Mapping) else {}
    crawlseo = providers.get("crawlseo") if isinstance(providers.get("crawlseo"), Mapping) else {}
    return str(crawlseo.get("research_authority") or "local").strip().lower() == "crawlseo"


CRAWLSEO_DEFAULT_TOKEN_ENV = "CRAWLSEO_SERVICE_TOKEN"
CRAWLSEO_DEFAULT_TIMEOUT_SECONDS = 30.0
CRAWLSEO_DEFAULT_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
CRAWLSEO_MAX_TIMEOUT_SECONDS = 120.0
CRAWLSEO_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
R2_MAX_SIGNED_URL_TTL_SECONDS = 3600
R2_MAX_IMAGE_BYTES = 100 * 1024 * 1024
R2_MAX_PDF_BYTES = 200 * 1024 * 1024
R2_MAX_IMAGE_PIXELS = 200_000_000
R2_MAX_PDF_PAGES = 200


@dataclass(frozen=True)
class CrawlSEOSettings:
    """Validated, process-local settings for the project-scoped provider."""

    enabled: bool
    url: str
    token_env: str
    connector_token_env: str = ""
    connector_url: str = ""
    research_authority: str = "local"
    timeout_seconds: float = CRAWLSEO_DEFAULT_TIMEOUT_SECONDS
    max_response_bytes: int = CRAWLSEO_DEFAULT_MAX_RESPONSE_BYTES
    token: str = field(default="", repr=False)
    connector_token: str = field(default="", repr=False)

    @classmethod
    def from_config(
        cls,
        config: dict[str, Any],
        env: dict[str, str] | None = None,
    ) -> "CrawlSEOSettings":
        env = os.environ if env is None else env
        provider = (config.get("providers") or {}).get("crawlseo") or {}
        provider = provider if isinstance(provider, Mapping) else {}
        token_env = str(
            (config.get("env") or {}).get("crawlseo_service_token") or CRAWLSEO_DEFAULT_TOKEN_ENV
        ).strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token_env):
            raise ConfigError("env.crawlseo_service_token must be a valid environment variable name")
        token = str(env.get(token_env, "") or "")
        if not token:
            # The shell holds one CrawlSEO connection. A tenant is mapped by the
            # credential CrawlSEO issued for its project; without one the tenant
            # is simply unmapped, which is not a configuration error.
            return cls(
                enabled=False,
                url="",
                token_env=token_env,
                connector_token_env="",
                connector_url="",
                research_authority="local",
                timeout_seconds=CRAWLSEO_DEFAULT_TIMEOUT_SECONDS,
                max_response_bytes=CRAWLSEO_DEFAULT_MAX_RESPONSE_BYTES,
            )

        url = str(provider.get("url") or "").strip()
        parsed = urlsplit(url)
        if (
            not url
            or parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ConfigError("providers.crawlseo.url must be an HTTP(S) URL without credentials or query data")

        raw_connector_url = str(provider.get("connector_url") or "")
        connector_url = raw_connector_url.strip()
        connector_token_env = str(provider.get("connector_token_env") or "").strip() or token_env
        # CrawlSEO is the only research authority. A tenant is mapped to the one
        # shell connection by the credential CrawlSEO issued for its project,
        # exactly like `enabled` is derived rather than configured. There is no
        # per-tenant switch back to the local producers: that engine is retired,
        # and a key that could still select it is how a mapped tenant ended up
        # paying for legacy discovery alongside the canonical path.
        configured_authority = str(provider.get("research_authority") or "").strip().lower()
        if configured_authority not in {"", "local", "crawlseo"}:
            raise ConfigError("providers.crawlseo.research_authority must be local or crawlseo")
        # CrawlSEO is the only research authority. A tenant is mapped to the one
        # shell connection by the credential CrawlSEO issued for its project,
        # exactly like `enabled` is derived rather than configured. There is no
        # per-tenant switch back to the retired local engine.
        research_authority = "crawlseo"
        if not connector_url and str(env.get(connector_token_env, "") or ""):
            # A mapped tenant must reach the connector; an unmapped one may be
            # configured before provisioning has delivered its credential.
            raise ConfigError("CrawlSEO research authority requires providers.crawlseo.connector_url")
        if connector_url:
            connector = urlsplit(connector_url)
            try:
                hostname, port = connector.hostname, connector.port
            except ValueError:
                hostname, port = None, None
            path_parts = connector.path.split("/")
            prefix_parts = path_parts[1:-3] if len(path_parts) >= 4 else []
            if (raw_connector_url != connector_url
                or connector.scheme not in {"http", "https"} or not hostname or connector.netloc.endswith(":")
                or (port is not None and not 1 <= port <= 65535)
                or connector.username is not None or connector.password is not None
                or connector.query or connector.fragment
                or any(ord(char) < 33 or ord(char) > 126 for char in connector_url)
                or "%" in connector.path or "\\" in connector.path or "//" in connector.path
                or any(part in {".", ".."} for part in path_parts)
                or any(not re.fullmatch(r"[A-Za-z0-9_-]+", part) for part in prefix_parts)
                or path_parts[-3:] != ["api", "connector", "v1"]
                or not connector.path.startswith("/") or connector.path.endswith("/")):
                raise ConfigError("providers.crawlseo.connector_url must be the versioned /api/connector/v1 HTTP(S) endpoint, optionally under a safe mount prefix")

        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", connector_token_env):
            raise ConfigError("providers.crawlseo.connector_token_env must be a valid environment variable name")

        raw_timeout = provider.get("timeout_seconds", CRAWLSEO_DEFAULT_TIMEOUT_SECONDS)
        if isinstance(raw_timeout, bool):
            raise ConfigError("providers.crawlseo.timeout_seconds must be a positive number")
        try:
            timeout_seconds = float(raw_timeout)
        except (TypeError, ValueError) as exc:
            raise ConfigError("providers.crawlseo.timeout_seconds must be a positive number") from exc
        if not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= CRAWLSEO_MAX_TIMEOUT_SECONDS:
            raise ConfigError(
                f"providers.crawlseo.timeout_seconds must be between 0 and {CRAWLSEO_MAX_TIMEOUT_SECONDS:g}"
            )

        raw_limit = provider.get("max_response_bytes", CRAWLSEO_DEFAULT_MAX_RESPONSE_BYTES)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            raise ConfigError("providers.crawlseo.max_response_bytes must be a positive integer")
        if not 0 < raw_limit <= CRAWLSEO_MAX_RESPONSE_BYTES:
            raise ConfigError(
                f"providers.crawlseo.max_response_bytes must be between 1 and {CRAWLSEO_MAX_RESPONSE_BYTES}"
            )

        connector_token = str(env.get(connector_token_env, "") or "")
        if not connector_token:
            # Authority is derived from the mapping, so an unmapped tenant is
            # simply not CrawlSEO-backed yet; requiring the connector credential
            # here would make registration depend on an integration the tenant
            # has not been mapped to. Provisioning delivers it before any
            # research work runs.
            research_authority = "crawlseo"

        return cls(
            enabled=True,
            url=url,
            token_env=token_env,
            connector_token_env=connector_token_env,
            connector_url=connector_url,
            research_authority=research_authority,
            timeout_seconds=timeout_seconds,
            max_response_bytes=raw_limit,
            token=token,
            connector_token=connector_token or token,
        )


def crawlseo_configured(config: dict[str, Any], env: dict[str, str] | None = None) -> bool:
    """Return whether this tenant is mapped to the shell's CrawlSEO connection."""
    source = os.environ if env is None else env
    token_env = str(
        (config.get("env") or {}).get("crawlseo_service_token") or CRAWLSEO_DEFAULT_TOKEN_ENV
    ).strip()
    return bool(str(source.get(token_env, "") or "").strip())


def apply_crawlseo_mapping(config: dict[str, Any], env: Mapping[str, str]) -> bool:
    """Record whether the tenant is mapped to the shell's CrawlSEO connection.

    ``enabled`` is derived, never configured: the connection belongs to the
    shell and a tenant is mapped by the credential CrawlSEO issued for it.
    """
    providers = config.setdefault("providers", {})
    provider = providers.setdefault("crawlseo", {})
    provider["enabled"] = crawlseo_configured(config, dict(env))
    return provider["enabled"]


def validate_media_config(config: dict[str, Any], env: dict[str, str] | None = None) -> None:
    """Validate private, customer-scoped R2 settings without contacting Cloudflare."""
    env = os.environ if env is None else env
    media = ((config.get("site") or {}).get("media") or {})
    if not isinstance(media, dict):
        raise ConfigError("site.media must be an object")
    if not media.get("enabled", False):
        return
    account_id = str(media.get("account_id") or "").strip().lower()
    if not re.fullmatch(r"[a-f0-9]{32}", account_id):
        raise ConfigError("site.media.account_id must be a 32-character Cloudflare account ID")
    bucket = str(media.get("bucket") or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}[a-z0-9]", bucket):
        raise ConfigError("site.media.bucket must contain 3-64 lowercase letters, numbers, or hyphens")
    if media.get("private", True) is not True:
        raise ConfigError("site.media.private must be true")

    def positive_int(name: str, default: int, maximum: int) -> None:
        value = media.get(name, default)
        if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= maximum:
            raise ConfigError(f"site.media.{name} must be between 1 and {maximum}")

    positive_int("signed_url_ttl_seconds", 900, R2_MAX_SIGNED_URL_TTL_SECONDS)
    positive_int("max_image_bytes", 25 * 1024 * 1024, R2_MAX_IMAGE_BYTES)
    positive_int("max_pdf_bytes", 50 * 1024 * 1024, R2_MAX_PDF_BYTES)
    positive_int("max_image_pixels", 80_000_000, R2_MAX_IMAGE_PIXELS)
    positive_int("max_pdf_pages", 30, R2_MAX_PDF_PAGES)
    positive_int("vision_pages_per_call", 12, 30)
    positive_int("pdf_render_dpi", 220, 600)
    positive_int("image_max_edge", 3200, 10_000)
    positive_int("webp_quality", 84, 100)
    positive_int("vision_image_max_edge", 1600, 10_000)
    positive_int("vision_image_quality", 70, 100)
    positive_int("max_chat_attachments", 12, 12)
    asset_dir = str(media.get("site_asset_dir") or "").strip()
    if asset_dir:
        path = Path(asset_dir)
        if path.is_absolute() or ".." in path.parts or any(ord(ch) < 32 for ch in asset_dir):
            raise ConfigError("site.media.site_asset_dir must be a safe relative path")
    if (config.get("builder") or {}).get("enabled") and asset_dir:
        patterns = [str(item) for item in ((config.get("site") or {}).get("writable_patterns") or [])]
        probe = asset_dir.rstrip("/") + "/ada-media.webp"
        if not any(fnmatch.fnmatch(probe, pattern) or fnmatch.fnmatch(asset_dir, pattern) for pattern in patterns):
            raise ConfigError("site.writable_patterns must permit site.media.site_asset_dir")
    for name in ("r2_access_key_id", "r2_secret_access_key"):
        mapped = str((config.get("env") or {}).get(name) or "").strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", mapped):
            raise ConfigError(f"env.{name} must be a valid environment variable name")
        if not str(env.get(mapped, "") or "").strip():
            raise ConfigError(f"R2 media is enabled but {mapped} is not set")


def validate_design_config(config: dict[str, Any]) -> None:
    """Validate the opt-in design-engine controls without inspecting a site."""
    engine = config.get("design_engine") or {}
    if not isinstance(engine, dict):
        raise ConfigError("design_engine must be an object")
    profile = str(engine.get("build_profile") or "").strip().lower()
    if profile and profile != "next_react":
        raise ConfigError("design_engine.build_profile must be next_react")
    if engine.get("enabled", False) is True and profile != "next_react":
        raise ConfigError("design_engine.build_profile must be next_react when design_engine is enabled")
    version = engine.get("intake_schema_version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise ConfigError("design_engine.intake_schema_version must be 1")
    manifest = str(engine.get("manifest_path") or "").strip().replace("\\", "/")
    if manifest and (Path(manifest).is_absolute() or ".." in Path(manifest).parts or "" in Path(manifest).parts):
        raise ConfigError("design_engine.manifest_path must be a safe relative path")
    orchestration = str(engine.get("orchestration", "legacy") or "legacy").strip().lower()
    if orchestration not in {"legacy", "native", "specialist", "creative"}:
        raise ConfigError("design_engine.orchestration must be legacy, native, specialist, or creative")
    # A fidelity specialist inspects and repairs a real Next/Payload worktree.
    # Ten minutes could not outlast the primary build turn it follows, so it
    # timed out mid-repair and discarded a candidate that had already built.
    specialist_timeout = engine.get("specialist_timeout_seconds", 1_800)
    if (
        isinstance(specialist_timeout, bool)
        or not isinstance(specialist_timeout, int)
        or not 30 <= specialist_timeout <= 3_600
    ):
        raise ConfigError("design_engine.specialist_timeout_seconds must be between 30 and 3600")
    attempts = engine.get("repair_attempts", 0)
    if isinstance(attempts, bool) or not isinstance(attempts, int) or not 0 <= attempts <= 10:
        raise ConfigError("design_engine.repair_attempts must be between 0 and 10")
    max_tokens = engine.get("max_tokens")
    if max_tokens is not None and (
        isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or not 1 <= max_tokens <= 32_768
    ):
        raise ConfigError("design_engine.max_tokens must be between 1 and 32768")
    viewports = engine.get("required_viewports") or []
    if not isinstance(viewports, list) or not viewports:
        raise ConfigError("design_engine.required_viewports must be a non-empty list")
    for index, viewport in enumerate(viewports):
        if not isinstance(viewport, dict):
            raise ConfigError(f"design_engine.required_viewports[{index}] must be an object")
        for dimension in ("width", "height"):
            value = viewport.get(dimension)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ConfigError(f"design_engine.required_viewports[{index}].{dimension} must be positive")
    libraries = engine.get("libraries") or {}
    if not isinstance(libraries, dict):
        raise ConfigError("design_engine.libraries must be an object")
    for name, setting in libraries.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name):
            raise ConfigError("design_engine.libraries names must be safe identifiers")
        if isinstance(setting, dict):
            enabled = setting.get("enabled", True)
            required = setting.get("required", False)
        elif isinstance(setting, bool):
            enabled = setting
            required = False
        else:
            raise ConfigError(f"design_engine.libraries.{name} must be a boolean or object")
        if not isinstance(enabled, bool):
            raise ConfigError(f"design_engine.libraries.{name}.enabled must be boolean")
        if not isinstance(required, bool):
            raise ConfigError(f"design_engine.libraries.{name}.required must be boolean")
        if required and not enabled:
            raise ConfigError(f"design_engine.libraries.{name}.required requires enabled=true")
    quality = engine.get("quality") or {}
    if not isinstance(quality, dict):
        raise ConfigError("design_engine.quality must be an object")
    if "build_command" in quality:
        raise ConfigError("design_engine.quality.build_command is unsupported; builds use the canonical host toolchain")
    for name in (
        "browser",
        "accessibility",
        "visual_critic",
        "native_source_required",
        "originality_required",
    ):
        if name in quality and not isinstance(quality[name], bool):
            raise ConfigError(f"design_engine.quality.{name} must be boolean")
    required_pages = quality.get("required_pages") or []
    if isinstance(required_pages, str) or not isinstance(required_pages, list):
        raise ConfigError("design_engine.quality.required_pages must be a list")
    for index, page in enumerate(required_pages):
        value = str(page or "").strip().replace("\\", "/")
        if not value or Path(value).is_absolute() or ".." in Path(value).parts or "" in Path(value).parts:
            raise ConfigError(f"design_engine.quality.required_pages[{index}] must be a safe relative path")
    required_content = quality.get("required_content") or []
    if isinstance(required_content, str) or not isinstance(required_content, list):
        raise ConfigError("design_engine.quality.required_content must be a list")
    for index, item in enumerate(required_content):
        if not isinstance(item, str) or not item.strip() or len(item.strip()) > 20_000:
            raise ConfigError(f"design_engine.quality.required_content[{index}] must be non-empty text")
        if any(ord(character) < 32 and character not in "\t\n\r" for character in item):
            raise ConfigError(f"design_engine.quality.required_content[{index}] must be non-empty text")
    output_dir = str(quality.get("output_dir") or "output").strip().replace("\\", "/")
    if Path(output_dir).is_absolute() or ".." in Path(output_dir).parts or "" in Path(output_dir).parts:
        raise ConfigError("design_engine.quality.output_dir must be a safe relative path")

    required_fonts = quality.get("required_font_families") or quality.get("required_fonts") or []
    if isinstance(required_fonts, str) or not isinstance(required_fonts, list):
        raise ConfigError("design_engine.quality.required_font_families must be a list")
    for index, family in enumerate(required_fonts):
        if not isinstance(family, str) or not family.strip() or len(family.strip()) > 200:
            raise ConfigError(f"design_engine.quality.required_font_families[{index}] must be non-empty text")

    approved_fonts = quality.get("approved_font_files") or quality.get("approved_fonts") or []
    if not isinstance(approved_fonts, list):
        raise ConfigError("design_engine.quality.approved_font_files must be a list")
    for index, item in enumerate(approved_fonts):
        if not isinstance(item, dict):
            raise ConfigError(f"design_engine.quality.approved_font_files[{index}] must be an object")
        relative = str(item.get("path") or item.get("destination") or "").strip().replace("\\", "/")
        if not relative or Path(relative).is_absolute() or ".." in Path(relative).parts or not relative.lower().endswith(".woff2"):
            raise ConfigError(f"design_engine.quality.approved_font_files[{index}].path must be a safe WOFF2 path")
        digest = str(item.get("sha256") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ConfigError(f"design_engine.quality.approved_font_files[{index}].sha256 must be a SHA-256")

    configured_fonts = engine.get("fonts") or []
    if not isinstance(configured_fonts, list):
        raise ConfigError("design_engine.fonts must be a list")
    for index, item in enumerate(configured_fonts):
        if not isinstance(item, dict):
            raise ConfigError(f"design_engine.fonts[{index}] must be an object")
        source = str(item.get("source_path") or item.get("source") or "").strip()
        destination = str(item.get("destination") or item.get("path") or "").strip().replace("\\", "/")
        if not source:
            raise ConfigError(f"design_engine.fonts[{index}].source_path is required")
        if not destination or Path(destination).is_absolute() or ".." in Path(destination).parts or not destination.lower().endswith(".woff2"):
            raise ConfigError(f"design_engine.fonts[{index}].destination must be a safe WOFF2 path")
        if not destination.startswith("public/"):
            raise ConfigError(f"design_engine.fonts[{index}].destination must be under public/")
        digest = str(item.get("sha256") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ConfigError(f"design_engine.fonts[{index}].sha256 must be a SHA-256")
        family = item.get("family")
        if family is not None and (not isinstance(family, str) or not family.strip() or len(family.strip()) > 200):
            raise ConfigError(f"design_engine.fonts[{index}].family must be non-empty text")


def validate_credentials_config(config: dict[str, Any]) -> None:
    """Validate host credential wiring without requiring secrets to be present."""
    credentials = config.get("credentials") or {}
    if not isinstance(credentials, dict):
        raise ConfigError("credentials must be an object")
    profile_file = credentials.get("profile_file")
    if profile_file is not None and not isinstance(profile_file, str):
        raise ConfigError("credentials.profile_file must be text")
    for name in ("github", "cloudflare"):
        profile = credentials.get(name) or {}
        if not isinstance(profile, dict):
            raise ConfigError(f"credentials.{name} must be an object")
        for key in ("env_file", "ssh_key_path", "key_path", "ssh_command"):
            value = profile.get(key)
            if value is not None and not isinstance(value, str):
                raise ConfigError(f"credentials.{name}.{key} must be text")
        environment_names = []
        if name in {"github", "cloudflare"}:
            environment_names.append(("api_token_env", "CLOUDFLARE_API_TOKEN" if name == "cloudflare" else "GITHUB_TOKEN"))
        if name == "cloudflare":
            environment_names.append(("account_id_env", "CLOUDFLARE_ACCOUNT_ID"))
        for key, fallback in environment_names:
            if key not in profile:
                continue
            value = str(profile.get(key) or fallback).strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
                raise ConfigError(f"credentials.{name}.{key} must be a valid environment variable name")
        command = str(profile.get("ssh_command") or "")
        if any(character in command for character in "\r\n") or len(command) > 500:
            raise ConfigError("credentials.github.ssh_command is invalid")


def validate_research_config(config: dict[str, Any]) -> None:
    """Validate the small customer-owned language and market intake surface."""
    research = ((config.get("seo") or {}).get("research") or {})
    if not research.get("enabled", False):
        return

    timezone = str(research.get("timezone") or "UTC").strip()
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError("seo.research.timezone must be a valid IANA timezone")

    languages = research.get("languages")
    if not isinstance(languages, list) or not languages:
        raise ConfigError("seo.research.languages must contain at least one language")
    primary_count = 0
    language_codes: set[str] = set()
    for index, item in enumerate(languages):
        if not isinstance(item, dict):
            raise ConfigError(f"seo.research.languages[{index}] must be an object")
        code = str(item.get("code") or "").strip().lower()
        if not re.fullmatch(r"[a-z]{2,3}(?:-[a-z]{2,4})?", code):
            raise ConfigError(f"seo.research.languages[{index}].code is invalid")
        if code in language_codes:
            raise ConfigError("seo.research.languages must not contain duplicate codes")
        language_codes.add(code)
        if item.get("primary", False):
            primary_count += 1
        markets = item.get("markets")
        if not isinstance(markets, list) or not markets:
            raise ConfigError(f"seo.research.languages[{index}].markets must contain at least one country")
        normalized_markets = [str(market).strip().upper() for market in markets]
        if any(not re.fullmatch(r"[A-Z]{2}", market) for market in normalized_markets):
            raise ConfigError(f"seo.research.languages[{index}].markets contains an invalid country")
        if len(set(normalized_markets)) != len(normalized_markets):
            raise ConfigError(f"seo.research.languages[{index}].markets must not contain duplicates")
    if primary_count != 1:
        raise ConfigError("seo.research.languages must contain exactly one primary language")

    existing_locales = research.get("existing_locales") or []
    if not isinstance(existing_locales, list):
        raise ConfigError("seo.research.existing_locales must be a list")
    normalized_existing = {str(locale).strip().lower() for locale in existing_locales if str(locale).strip()}
    if not normalized_existing or not normalized_existing.intersection(language_codes):
        raise ConfigError("seo.research.existing_locales must include a configured language")

    for field_name in ("business_goals", "priority_services", "anchor_topics"):
        value = research.get(field_name) or []
        if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
            raise ConfigError(f"seo.research.{field_name} must be a list of non-empty text")

    for field_name in ("competitors", "competitor_candidates"):
        candidates = research.get(field_name) or []
        if not isinstance(candidates, list):
            raise ConfigError(f"seo.research.{field_name} must be a list")
        for index, candidate in enumerate(candidates):
            if not isinstance(candidate, dict) or not str(candidate.get("domain") or candidate.get("url") or "").strip():
                raise ConfigError(f"seo.research.{field_name}[{index}] must include a domain")
            markets = candidate.get("markets")
            if markets is not None and (
                not isinstance(markets, list)
                or any(not isinstance(market, str) or not re.fullmatch(r"[A-Z]{2}", market.strip().upper()) for market in markets)
            ):
                raise ConfigError(f"seo.research.{field_name}[{index}].markets contains an invalid country")


def primary_research_locale(config: dict[str, Any]) -> tuple[str, str]:
    """Return the (language, market) implied by the primary seo.research locale.

    The reader-led article pipeline follows this locale unless it sets its own,
    so an always-on pipeline speaks the site's language instead of assuming
    English. Returns empty strings when no research locale is configured.
    """
    research = ((config.get("seo") or {}).get("research") or {})
    languages = research.get("languages") if isinstance(research, dict) else None
    primary: dict[str, Any] | None = None
    if isinstance(languages, list):
        primary = next((item for item in languages if isinstance(item, dict) and item.get("primary")), None)
        if primary is None:
            primary = next((item for item in languages if isinstance(item, dict)), None)
    if not isinstance(primary, dict):
        return "", ""
    code = str(primary.get("code") or "").strip().lower()
    markets = primary.get("markets") if isinstance(primary.get("markets"), list) else []
    market = str(markets[0]).strip().upper() if markets else ""
    return code, market


def validate_seo_workflow_config(config: dict[str, Any]) -> None:
    """Validate the small, separate monthly-report and article-research controls."""
    seo = config.get("seo") or {}
    site_report = seo.get("site_report") or {}
    if not isinstance(site_report, dict):
        raise ConfigError("seo.site_report must be an object")
    if site_report.get("enabled", False):
        timezone = str(site_report.get("timezone") or "UTC").strip()
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ConfigError("seo.site_report.timezone must be a valid IANA timezone")
        max_pages = site_report.get("max_crawl_pages", 200)
        if isinstance(max_pages, bool) or not isinstance(max_pages, int) or not 1 <= max_pages <= 2000:
            raise ConfigError("seo.site_report.max_crawl_pages must be between 1 and 2000")

    article_research = seo.get("article_research") or {}
    if not isinstance(article_research, dict):
        raise ConfigError("seo.article_research must be an object")
    if article_research.get("enabled", False):
        timezone = str(article_research.get("timezone") or site_report.get("timezone") or "UTC").strip()
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ConfigError("seo.article_research.timezone must be a valid IANA timezone")
        language = str(article_research.get("language") or "").strip().lower()
        market = str(article_research.get("market") or "").strip().upper()
        if not language or not market:
            # Empty values follow the primary research locale; require one.
            derived_language, derived_market = primary_research_locale(config)
            language = language or derived_language
            market = market or derived_market
        if not re.fullmatch(r"[a-z]{2,3}(?:-[a-z]{2,4})?", language):
            raise ConfigError("seo.article_research.language is invalid")
        if not re.fullmatch(r"[A-Z]{2}", market):
            raise ConfigError("seo.article_research.market is invalid")


def _resolved_config_path(value: Any, name: str) -> Path | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser().resolve()
    if path == Path(path.anchor):
        raise ConfigError(f"{name} must not be the filesystem root")
    return path


def _paths_overlap(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def _defaults_path() -> Path:
    return Path(files("site_agent").joinpath("defaults.yaml"))


def instance_path(env: dict[str, str] | None = None) -> Path | None:
    env = os.environ if env is None else env
    raw = env.get("SITE_AGENT_CONFIG", "")
    if raw:
        return Path(raw)
    local = Path.cwd() / "config.yaml"
    return local if local.exists() else None


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def shell_defaults() -> dict[str, Any]:
    """Return the shell configuration every tenant inherits."""
    return yaml.safe_load(_defaults_path().read_text()) or {}


def effective_config(override: Mapping[str, Any]) -> dict[str, Any]:
    """Merge one tenant's own configuration over the shell defaults.

    Tenant files hold only what is genuinely theirs - identity, isolation and
    the mappings an external app issued. Everything else comes from here.
    """
    return deep_merge(shell_defaults(), dict(override))


def apply_vision_defaults(config: dict[str, Any]) -> dict[str, Any]:
    """Let every tenant analyze owner images with its own conversation model.

    Vision is a package capability, not per-tenant wiring: when a tenant leaves
    the provider fields empty the conversation model is used, so a release
    reaches every registered tenant without hand-edited configuration.
    """
    vision = config.get("vision")
    if not isinstance(vision, dict):
        vision = {}
        config["vision"] = vision
    if not (bool(vision.get("enabled")) or bool(vision.get("media_analysis"))):
        return config
    llm = config.get("llm") or {}
    if not str(vision.get("base_url") or "").strip():
        vision["base_url"] = str(llm.get("base_url") or "").strip()
    if not str(vision.get("model") or "").strip():
        vision["model"] = str(llm.get("model") or "").strip()
    return config


def load(
    config_path: str | Path | None = None,
    env: dict[str, str] | None = None,
    *,
    validate_integrations: bool = True,
):
    env = os.environ if env is None else env
    defaults = shell_defaults()
    if config_path is not None:
        path = Path(config_path)
        if not path.is_file():
            raise ConfigError(f"configuration file not found: {path}")
    else:
        path = instance_path(env)
        if env.get("SITE_AGENT_CONFIG") and (path is None or not path.is_file()):
            raise ConfigError(f"configuration file not found: {path}")
    sources = [Path("<package>/defaults.yaml"), path] if path else [Path("<package>/defaults.yaml")]
    override = (yaml.safe_load(path.read_text()) or {}) if path else {}
    if not isinstance(override, dict):
        raise ConfigError(f"configuration root must be a mapping: {path}")
    merged = deep_merge(defaults, override)
    apply_vision_defaults(merged)
    validate_research_config(merged)
    validate_seo_workflow_config(merged)
    validate_credentials_config(merged)
    if validate_integrations:
        # The long-running tenant worker and the API both use this loader.
        # Validate against the same shared credential resolution they use at
        # runtime; otherwise enabling Payload/R2 can make the worker fail on
        # restart even though the host profile is correctly configured.
        from .credentials import credential_environment

        validate_media_config(merged, credential_environment(merged, env))
    validate_design_config(merged)
    return merged, sources


def resolve_secret(
    config: dict[str, Any],
    name: str,
    env: dict[str, str] | None = None,
) -> str:
    """Resolve an instance secret without coupling core code to an adapter."""
    from .credentials import cloudflare_api_token, credential_environment, github_api_token

    env = credential_environment(config, os.environ if env is None else env)
    if name == "github_token":
        return github_api_token(config, env)
    if name == "cloudflare_api_token":
        return cloudflare_api_token(config, env)
    var = str((config.get("env") or {}).get(name, ""))
    return env.get(var, "") if var else ""


def load_env_file(path: str | Path, base: dict[str, str] | None = None) -> dict[str, str]:
    """Load a small dotenv file, keeping existing process values authoritative."""
    values = dict(base or {})
    env_path = Path(path)
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or key in values:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def resolve_env(config: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any]:
    env = os.environ if env is None else env
    mapping = config.get("env") or {}
    resolved = {}
    for name, var in mapping.items():
        value = env.get(str(var), "")
        resolved[name] = {"var": str(var), "set": bool(value)}
    return resolved


def timing_enabled(config: dict[str, Any], env: dict[str, str] | None = None) -> bool:
    """Return whether detailed operation timing is enabled for this runtime.

    The environment override is intentionally global and wins over tenant
    configuration so an operator can turn the instrumentation off without a
    code or database change.
    """
    env = os.environ if env is None else env
    override = str(env.get("SITE_AGENT_TIMING_ENABLED", "")).strip().lower()
    if override:
        return override in {"1", "true", "yes", "on"}
    observability = config.get("observability") or {}
    return bool(observability.get("timing_enabled", False)) if isinstance(observability, dict) else False


def data_dir(config: dict[str, Any], env: dict[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    raw = env.get("SITE_AGENT_DATA", "")
    if raw:
        return Path(raw)
    return Path(str(config.get("data_dir", "data")))


def mask_secrets(config: dict[str, Any]) -> dict[str, Any]:
    masked = copy.deepcopy(config)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(value, str) and any(m in key.lower() for m in _SECRET_MARKERS) and value:
                    node[key] = "***"
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(masked)
    masked.pop("env", None)
    return masked
