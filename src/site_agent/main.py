from __future__ import annotations

import argparse
import copy
import json
import os
import ipaddress
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import yaml

from . import __version__
from .config import (
    ConfigError,
    data_dir,
    load,
    load_env_file,
    mask_secrets,
    resolve_env,
    resolve_secret,
)
from .credentials import cloudflare_api_token, credential_environment, credential_status
from .application.mailbox_identity import PLATFORM_EMAIL_DOMAIN, mailbox_identity_source
from .hands.cloudflare_email import CloudflareEmailError
from .core.jobs import register_builtin
from .core.memory import Memory
from .core.reflect import effective_persona
from .core.scheduler import Scheduler
from .core.growth_contracts import growth_timezone
from .application.growth_workflow import ensure_default_goal
from .application.designs import DesignServiceError
from .application.design_lab import DesignLabError, DesignLabService
from .hands.builder import BuilderError, OperationRoutingBuilder
from .hands.crawlseo import CrawlSEOError
from .hands.design_experiment import DesignExperimentError
from .hands.site_build import SiteOutputArtifactStore
from .runtime import Runtime
from .site_scaffold import initialize_payload_site


class AdminProcessLock:
    """Exclusive per-instance lock for the long-lived admin process."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._file = None

    def acquire(self) -> bool:
        import fcntl

        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return False
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        self._file = handle
        return True

    def release(self) -> None:
        if self._file is None:
            return
        import fcntl

        try:
            fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        finally:
            self._file.close()
            self._file = None


def _cmd_check(args: argparse.Namespace) -> int:
    config, sources = load(args.config)
    print(f"site-agent {__version__}")
    print("config sources:")
    for source in sources:
        print(f"  - {source}")
    resolved_env = credential_environment(config)
    env_state = resolve_env(config, resolved_env)
    credentials_state = credential_status(config, resolved_env)
    profile_backed = {
        "github_token": bool(credentials_state.get("github", {}).get("api_token_configured")),
        "cloudflare_api_token": bool(credentials_state.get("cloudflare", {}).get("api_token_configured")),
    }
    missing = [
        name
        for name, info in env_state.items()
        if not info["set"] and not profile_backed.get(name, False)
    ]
    print(f"env: set={[n for n in env_state if env_state[n]['set']]} missing={missing}")
    print(yaml.safe_dump({"credentials": credentials_state}, sort_keys=False).rstrip())
    print(yaml.safe_dump(mask_secrets(config), sort_keys=False))
    return 0


def _cmd_provision_seo(args: argparse.Namespace) -> int:
    """Provision GA4, Search Console, and a CrawlSEO project for one tenant."""
    from .application.seo_provisioning import SeoProvisioningError, SeoProvisioningService, write_token_env

    config, _sources = load(args.config)
    service = SeoProvisioningService(config)
    if not service.platform_available:
        print("[site-agent] platform Google/CrawlSEO wiring is not configured in this host profile", file=sys.stderr)
        return 1
    if args.verify_only:
        identifier = args.site_url or f"https://{args.domain}/"
        try:
            receipt = service.verify_gsc(
                identifier=identifier,
                property_url=args.gsc_property or identifier,
            )
        except (SeoProvisioningError, ValueError) as exc:
            print(f"[site-agent] Search Console verification failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(receipt, indent=2, ensure_ascii=False, default=str))
        return 0
    try:
        receipt = service.provision(
            tenant_id=args.tenant,
            domain=args.domain,
            project_name=args.project_name or args.tenant,
            organization_id=args.organization or "helloada",
            site_url=args.site_url or "",
            gsc_property=args.gsc_property or "",
            ga4_property_id=args.ga4_property_id or "",
            time_zone=args.time_zone,
            currency_code=args.currency,
            verify_gsc=not args.no_verify_gsc,
            verification_method=args.verification_method,
            domain_verification_method=args.domain_verification_method,
            ensure_host_resolves=args.ensure_host,
            idempotency_key=args.idempotency_key or "",
        )
    except (SeoProvisioningError, ValueError) as exc:
        print(f"[site-agent] SEO provisioning failed: {exc}", file=sys.stderr)
        return 1
    token = receipt.pop("credential_token", "")
    if token:
        directory = Path(args.persist_token_dir).expanduser() if args.persist_token_dir else (
            Path(args.config).expanduser().resolve().parent if args.config else Path.cwd()
        )
        path = write_token_env(directory, receipt["token_env"], token)
        receipt["token_file"] = str(path)
    else:
        receipt["token_file"] = ""
    print(json.dumps(receipt, indent=2, ensure_ascii=False, default=str))
    return 0


def _tenant_mailbox_database(declared_spec: Mapping[str, Any]) -> str:
    """The tenant's registered mailbox D1 id, from the canonical tenant record."""
    return str(declared_spec.get("mailflareD1DatabaseId") or "").strip()


def _load_mailflare_databases(manifest_path: Path) -> dict[str, str]:
    """Tenant -> its mailbox D1 database id, from the canonical fleet manifest.

    A tenant record does not carry it directly: the fleet manifest is the
    surface that names per-tenant Cloudflare resources, nested under
    ``customers``. Reading the wrong shape here silently disabled alias lookup,
    so the shape is checked rather than defaulted.
    """
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return {}
    customers = payload.get("customers") if isinstance(payload, dict) else None
    if not isinstance(customers, dict):
        return {}
    databases: dict[str, str] = {}
    for tenant_id, record in customers.items():
        if not isinstance(record, dict):
            continue
        database = str(record.get("mailflareD1DatabaseId") or "").strip()
        if database:
            databases[str(tenant_id).strip().lower()] = database
    return databases


def _registered_mailbox_address(config: Mapping[str, Any], tenant_id: str) -> str:
    """The address this tenant's mailbox is registered at, from its own config.

    Same fields the provisioning planner reads, so the routing table and the
    mailbox agree on what the tenant's address is.
    """
    messages = config.get("messages") if isinstance(config.get("messages"), dict) else {}
    email = messages.get("email") if isinstance(messages.get("email"), dict) else {}
    site = config.get("site") if isinstance(config.get("site"), dict) else {}
    domain = str(email.get("domain") or site.get("custom_domain") or "").strip().lower().rstrip(".")
    if not domain:
        return ""
    local_part = str(email.get("local_part") or "").strip().lower()
    if not local_part:
        from .application.mailbox_identity import PLATFORM_EMAIL_DOMAIN

        if domain != PLATFORM_EMAIL_DOMAIN:
            return ""
        local_part = tenant_id
    return f"{local_part}@{domain}"


def _zone_id_for(client: Any, hostname: str) -> str:
    """Resolve a hostname to a zone id this credential can manage."""
    try:
        zone = client.zone(hostname)
    except Exception:
        return ""
    return str(zone.get("id") or "").strip()


def _cmd_reconcile_email_routing(args: argparse.Namespace) -> int:
    """Plan or apply email routing reconciliation for the registered fleet.

    Runs through the same credentials and tenant registry as provisioning: it
    never reads a checkout, never invents a tenant, and every mutation is named
    in the plan before it is made.
    """
    from .application.email_routing_fleet import collect_tenant_routing_identity, reconcile_fleet_email_routing
    from .application.email_routing_reconcile import RoutingReconcileError
    from .application.seo_bootstrap import load_tenant_environment
    from .application.tenant_registration import load_provisioned_tenants
    from .credentials import (
        cloudflare_api_token,
        cloudflare_dns_api_token,
        cloudflare_email_api_token,
        credential_environment,
    )
    from .hands.cloudflare_email import CloudflareEmailClient

    host_config, _sources = load(args.config)
    host_env = credential_environment(host_config, os.environ)
    declared, tenant_env = load_provisioned_tenants(host_config, host_env)
    account_id = str(host_env.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    resources_token = cloudflare_api_token(host_config, {**host_env, **tenant_env})
    dns_token = cloudflare_dns_api_token(host_config, {**host_env, **tenant_env})
    email_token = cloudflare_email_api_token(host_config, {**host_env, **tenant_env})
    if not account_id or not resources_token or not dns_token or not email_token:
        print("[site-agent] Reconcile stopped without changes: the account and email credentials are required", file=sys.stderr)
        return 1
    client = CloudflareEmailClient(email_token, dns_token)

    only = str(getattr(args, "tenant", "") or "").strip().lower()
    if only and only not in declared:
        raise ConfigError(f"tenant {only!r} is not present in the canonical provisioned tenant registry")
    mailbox_databases = _load_mailflare_databases(
        Path(__file__).resolve().parents[2] / "deploy" / "payload-customers.json"
    )

    identities: list[dict[str, Any]] = []
    action_required: list[dict[str, Any]] = []
    known_workers: set[str] = set()
    for tenant_id in sorted(declared):
        if only and tenant_id != only:
            continue
        spec = declared[tenant_id]
        config_path = Path(str(spec.get("config_path") or "")).expanduser().resolve()
        raw_tenant = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw_tenant, dict):
            raise ConfigError("registered tenant configuration must be a mapping")
        config, _ = load(config_path, {**host_env, **tenant_env}, validate_integrations=False)
        resolved_env = load_tenant_environment(config, {**host_env, **tenant_env})
        # The Worker identity is a config fact, not an environment variable: it
        # is what the release actually deployed for this tenant.
        site_section = config.get("site") if isinstance(config.get("site"), dict) else {}
        deployment_section = (
            site_section.get("source_deployment")
            if isinstance(site_section.get("source_deployment"), dict)
            else {}
        )
        worker = str(deployment_section.get("worker_name") or "").strip().lower()
        if not worker:
            action_required.append({"tenantId": tenant_id, "reason": "worker_not_registered"})
            continue
        known_workers.add(worker)
        identity, problem = collect_tenant_routing_identity(
            tenant_id=tenant_id,
            worker=worker,
            tenant_env={
                # The registered address is config, not an environment value: the
                # same source provisioning plans from. Environment delivery is
                # release state, and a release that has not run yet must not look
                # like the tenant has no mailbox.
                "MAILFLARE_ADDRESS": _registered_mailbox_address(config, tenant_id),
                "MAILFLARE_DB_ID": _tenant_mailbox_database(spec) or mailbox_databases.get(tenant_id, ""),
            },
            account_id=account_id,
            api_token=resources_token,
            zone_lookup=lambda host: _zone_id_for(client, host),
        )
        if problem:
            action_required.append(problem)
            continue
        identities.append(identity)

    zones = sorted({zone for identity in identities for zone in identity["domains"].values()})
    rules_by_zone = {zone: client.routing_rules(zone) for zone in zones}
    try:
        result = reconcile_fleet_email_routing(
            tenants=identities,
            rules_by_zone=rules_by_zone,
            client=client,
            known_workers=known_workers,
            remove_orphans=bool(getattr(args, "remove_orphans", False)),
            apply=bool(args.apply),
        )
    except RoutingReconcileError as exc:
        print(f"[site-agent] Reconcile stopped without changes: {exc}", file=sys.stderr)
        return 1
    result["actionRequired"] = action_required
    result["tenants"] = len(identities)
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True))
    else:
        plan = result["plan"]
        for action in plan["actions"]:
            print(f"  {action['kind']:9s} {action['address']:55s} -> {action['worker'] or '(delete)'}  [{action['reason']}]")
        for item in plan["unnamed"]:
            print(f"  unnamed   {item['address']:55s} {item['reason']}")
        for item in plan["orphans"]:
            state = "delete" if args.remove_orphans else "report"
            print(f"  orphan    {item['address']:55s} -> {','.join(item['workers']) or '(forward)'}  [{state}]")
        for item in action_required:
            print(f"  required  {item['tenantId']:55s} {item['reason']}")
        print(f"[site-agent] {result['state']}: {len(plan['actions'])} change(s), "
              f"{plan['unchanged']} rule(s) already correct, {len(action_required)} tenant(s) need attention")
        if not args.apply:
            print("Read-only plan only; pass --apply to reconcile the registered fleet.")
    return 0 if result["state"] != "failed" else 1


def _cmd_provision_assistant_key(args: argparse.Namespace) -> int:
    """Plan or apply the visitor assistant's spend-limited provider key."""
    from .application import assistant_key
    from .application.tenant_registration import load_provisioned_tenants, provisioned_root
    from .credentials import credential_environment, openrouter_api_token

    host_config, _sources = load(args.config)
    host_env = credential_environment(host_config, os.environ)
    declared, _tenant_env = load_provisioned_tenants(host_config, host_env)
    tenant_id = str(args.tenant or "").strip().lower()
    if tenant_id not in declared:
        raise ConfigError(f"tenant {tenant_id!r} is not present in the canonical provisioned tenant registry")
    token = openrouter_api_token(host_config, host_env)
    if not token:
        raise ConfigError("the OpenRouter management credential is not configured for this host")
    token_env = str(declared[tenant_id].get("api_token_env") or "").strip()
    tenant_dir = (provisioned_root(host_config) / tenant_id).resolve()
    env_path = tenant_dir / "tenant.env"
    runner = assistant_key.apply if args.apply else assistant_key.plan
    try:
        summary = runner(tenant_id, env_path, limit_usd=args.limit_usd, token=token, token_env=token_env)
    except assistant_key.AssistantKeyError as exc:
        print(f"[site-agent] assistant key provisioning stopped without changes: {exc}", file=sys.stderr)
        return 1
    if not args.apply:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        print("Read-only preflight only; pass --apply to create the key and stage it for the next release.")
        return 0
    receipt = assistant_key.write_receipt(tenant_dir, tenant_id, summary)
    print(json.dumps({**summary, "receipt": str(receipt)}, indent=2, ensure_ascii=False))
    if summary.get("staged"):
        print("Key staged in the tenant environment; the canonical release queue delivers it to the Worker.")
    else:
        print("Provider key already exists; the ceiling lives on the provider and no release is required.")
    return 0


def _cmd_provision_email(args: argparse.Namespace) -> int:
    """Plan or apply email provisioning for one canonical registered tenant."""
    import datetime
    import secrets
    import tempfile

    from .application.email_bootstrap import auto_provision_email, prepare_email_plan
    from .application.email_provisioning import EmailProvisioningError
    from .application.seo_bootstrap import load_tenant_environment
    from .application.tenant_registration import load_provisioned_tenants
    from .config import deep_merge
    from .credentials import credential_environment

    host_config, _sources = load(args.config)
    host_env = credential_environment(host_config, os.environ)
    declared, tenant_env = load_provisioned_tenants(host_config, host_env)
    tenant_id = str(args.tenant or "").strip().lower()
    spec = declared.get(tenant_id)
    if not isinstance(spec, dict):
        raise ConfigError(f"tenant {tenant_id!r} is not present in the canonical provisioned tenant registry")

    config_path = Path(str(spec.get("config_path") or "")).expanduser().resolve()
    raw_tenant = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw_tenant, dict):
        raise ConfigError("registered tenant configuration must be a mapping")
    config, _ = load(config_path, {**host_env, **tenant_env}, validate_integrations=False)
    section = host_config.get("workspace_api") if isinstance(host_config.get("workspace_api"), dict) else {}
    root_credentials = host_config.get("credentials") if isinstance(host_config.get("credentials"), dict) else {}
    section_credentials = section.get("credentials") if isinstance(section.get("credentials"), dict) else {}
    tenant_credentials = raw_tenant.get("credentials") if isinstance(raw_tenant.get("credentials"), dict) else {}
    config["credentials"] = deep_merge(deep_merge(root_credentials, section_credentials), tenant_credentials)
    config["observability"] = deep_merge(
        host_config.get("observability") if isinstance(host_config.get("observability"), dict) else {},
        raw_tenant.get("observability") if isinstance(raw_tenant.get("observability"), dict) else {},
    )
    config["source_deployment"] = deep_merge(
        config.get("source_deployment") if isinstance(config.get("source_deployment"), dict) else {},
        host_config.get("source_deployment") if isinstance(host_config.get("source_deployment"), dict) else {},
    )
    config["instance_name"] = tenant_id
    resolved_env = load_tenant_environment(config, {**host_env, **tenant_env})

    policy_overrides: dict[str, object] = {}
    if args.approve_mailgun_cutover:
        policy_overrides.update({
            "approvedLegacyMx": ["mxa.mailgun.org", "mxb.mailgun.org"],
            "approvedLegacySpf": "v=spf1 include:mailgun.org ~all",
            "allowLegacyMailgunCutover": True,
        })
    if args.allow_forwarding_cutover:
        policy_overrides["allowForwardingCutover"] = True
    email_domain_override = str(getattr(args, "email_domain", "") or "").strip()
    local_part_override = str(getattr(args, "local_part", "") or "").strip()
    if email_domain_override:
        policy_overrides["emailDomain"] = email_domain_override
    if local_part_override:
        policy_overrides["localPart"] = local_part_override
    raw_messages = raw_tenant.get("messages") if isinstance(raw_tenant.get("messages"), dict) else {}
    raw_email = raw_messages.get("email") if isinstance(raw_messages.get("email"), dict) else {}
    raw_site = raw_tenant.get("site") if isinstance(raw_tenant.get("site"), dict) else {}
    effective_email_domain = str(
        email_domain_override or raw_email.get("domain") or raw_site.get("custom_domain") or ""
    ).strip().lower().rstrip(".")
    if not local_part_override and not str(raw_email.get("local_part") or "").strip() and (
        effective_email_domain == PLATFORM_EMAIL_DOMAIN or not effective_email_domain
    ):
        policy_overrides["localPart"] = tenant_id

    try:
        plan, _policy, _ = prepare_email_plan(
            config,
            tenant_id=tenant_id,
            env=resolved_env,
            policy_overrides=policy_overrides,
        )
    except EmailProvisioningError as exc:
        print(f"[site-agent] Email preflight stopped without changes: {exc}", file=sys.stderr)
        return 1
    except CloudflareEmailError as exc:
        # A host credential that cannot see this tenant's zone is the most
        # common reason a custom-domain mailbox never provisions; say so
        # instead of printing a traceback the operator has to decode.
        from .application.email_bootstrap import email_permission_action, is_email_permission_error

        detail = (
            email_permission_action(str(exc), effective_email_domain)
            if is_email_permission_error(exc)
            else str(exc)
        )
        print(f"[site-agent] Email preflight stopped without changes: {detail}", file=sys.stderr)
        return 1

    summary = {
        "state": "ready_to_apply",
        "tenant": tenant_id,
        "domain": plan["domain"],
        "address": plan["address"],
        "worker": plan["worker"],
        "preflightSha256": plan["snapshotSha256"],
        "operations": plan["operations"],
        "mode": "apply" if args.apply else "plan_only",
    }
    if not args.apply:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        print("Read-only preflight only; pass --apply to configure the registered tenant and Cloudflare.")
        return 0

    if isinstance(config.get("messages"), dict) and config["messages"].get("enabled") is False:
        raise ConfigError("messages.enabled is false for this tenant; enable the Messages capability before provisioning email")

    now = datetime.datetime.now(datetime.timezone.utc)
    run_id = now.strftime("%Y%m%dT%H%M%SZ-") + secrets.token_hex(4)
    data_dir = Path(str(config.get("data_dir") or "")).expanduser().resolve()
    if data_dir == Path(data_dir.anchor) or not str(config.get("data_dir") or "").strip():
        raise ConfigError("registered tenant has no dedicated data_dir for a protected provisioning receipt")
    receipt_root = data_dir / "email-provisioning"
    receipt_runs = receipt_root / "runs"
    receipt_dir = receipt_runs / run_id
    receipt_path = receipt_dir / "receipt.json"

    def write_receipt(value: dict[str, object]) -> None:
        for directory in (receipt_root, receipt_runs, receipt_dir):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                directory.chmod(0o700)
            except OSError:
                pass
        fd, temporary_name = tempfile.mkstemp(prefix=".receipt-", suffix=".tmp", dir=receipt_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, indent=2, ensure_ascii=False, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary_name, 0o600)
            os.replace(temporary_name, receipt_path)
        finally:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass

    # Record the exact read-only preflight before any config or provider write.
    receipt: dict[str, object] = {
        "schema": 1,
        **summary,
        "state": "preflight_complete",
        "runId": run_id,
        "approvedMailgunCutover": bool(args.approve_mailgun_cutover),
        "approvedForwardingCutover": bool(args.allow_forwarding_cutover),
        "startedAt": now.isoformat(timespec="seconds"),
        # May include a personal forwarding destination; this exact before
        # state is stored only in this mode-0600 tenant receipt, never stdout.
        "preflightSnapshot": plan["snapshot"],
    }
    write_receipt(receipt)

    messages = raw_tenant.get("messages") if isinstance(raw_tenant.get("messages"), dict) else {}
    messages = dict(messages)
    email = messages.get("email") if isinstance(messages.get("email"), dict) else {}
    email = dict(email)
    email["enabled"] = True
    if email_domain_override:
        email["domain"] = email_domain_override.lower().rstrip(".")
    configured_email_domain = str(email.get("domain") or summary["domain"] or "").strip().lower().rstrip(".")
    email["domain"] = configured_email_domain
    if configured_email_domain == PLATFORM_EMAIL_DOMAIN:
        if not email.get("local_part") or str(email.get("local_part")).strip().lower() == "hello":
            email["local_part"] = str(policy_overrides.get("localPart") or tenant_id).lower()
    else:
        email.setdefault("local_part", "hello")
    # A mailbox domain that is not the registered site origin's is the
    # operator's or owner's choice; a later domain change must keep it.
    site_custom_domain = str(
        ((raw_tenant.get("site") if isinstance(raw_tenant.get("site"), dict) else {}).get("custom_domain") or "")
    ).strip().lower().rstrip(".")
    email["domain_source"] = mailbox_identity_source(
        tenant_id, configured_email_domain, site_custom_domain
    )
    if local_part_override:
        email["local_part"] = local_part_override.lower()
    provisioning = email.get("provisioning") if isinstance(email.get("provisioning"), dict) else {}
    email["provisioning"] = {**dict(provisioning), "auto": True}
    messages["email"] = email
    raw_tenant["messages"] = messages
    from .application.tenant_registration import TenantRegistrationService

    TenantRegistrationService._replace_config(config_path, raw_tenant)
    config, _ = load(config_path, {**host_env, **tenant_env}, validate_integrations=False)
    config["credentials"] = deep_merge(deep_merge(root_credentials, section_credentials), tenant_credentials)
    config["observability"] = deep_merge(
        host_config.get("observability") if isinstance(host_config.get("observability"), dict) else {},
        raw_tenant.get("observability") if isinstance(raw_tenant.get("observability"), dict) else {},
    )
    config["source_deployment"] = deep_merge(
        config.get("source_deployment") if isinstance(config.get("source_deployment"), dict) else {},
        host_config.get("source_deployment") if isinstance(host_config.get("source_deployment"), dict) else {},
    )
    config["instance_name"] = tenant_id
    resolved_env = load_tenant_environment(config, {**host_env, **tenant_env})
    receipt["state"] = "applying"
    write_receipt(receipt)

    memory = Memory(data_dir / "memory.db")
    try:
        state, _resolved = auto_provision_email(
            config,
            tenant_id=tenant_id,
            tenant_config_path=config_path,
            memory=memory,
            env=resolved_env,
            policy_overrides=policy_overrides,
            expected_snapshot_sha256=str(plan["snapshotSha256"]),
        )
    finally:
        memory.close()
    receipt.update(state)
    receipt["runId"] = run_id
    receipt["receiptPath"] = str(receipt_path)
    write_receipt(receipt)
    print(json.dumps({
        key: receipt.get(key)
        for key in (
            "state", "tenant", "domain", "address", "worker", "runId",
            "preflightSha256", "operations", "error", "completedAt", "receiptPath",
        )
        if key in receipt
    }, indent=2, ensure_ascii=False, default=str))
    return 0 if receipt.get("state") == "active" else 1


def _cmd_prepare_build(args: argparse.Namespace) -> int:
    """Materialize one tenant revision into a tree that builds like its release."""
    from .application.prepare_build import PrepareBuildError, prepare_build

    config, _sources = load(args.config)
    settings = config.get("source_deployment") if isinstance(config.get("source_deployment"), dict) else {}
    try:
        result = prepare_build(
            checkout=args.directory,
            ref=args.ref,
            settings=settings,
            env=dict(os.environ),
        )
    except PrepareBuildError as exc:
        print(f"[site-agent] prepare-build stopped: {exc}", file=sys.stderr)
        return 1
    print(f"prepared {result['commit'][:12]} at {result['directory']}")
    print(f"shared runtime {result['sharedRuntimeFingerprint'][:12]} "
          f"(copied {result['overlayCopied']}, removed {result['overlayRemoved']})")
    print(f"dependencies {'installed' if result['dependenciesInstalled'] else 'already exact'}")
    if result["uncommitted"]:
        print(
            f"note: {len(result['uncommitted'])} uncommitted path(s) are not in this build "
            "(it is one commit, exactly as a release ships it):"
        )
        for path in result["uncommitted"][:10]:
            print(f"  {path}")
        if len(result["uncommitted"]) > 10:
            print(f"  … and {len(result['uncommitted']) - 10} more")
    print("run typecheck and build there: npm run typecheck && npm run build")
    return 0


def _cmd_init_site(args: argparse.Namespace) -> int:
    root = initialize_payload_site(args.directory, args.name, args.url)
    print(f"initialized canonical Payload site: {root}")
    print("created: Next.js/React/Payload customer template with the HelloAda admin package")
    return 0


def _cmd_provision_r2(args: argparse.Namespace) -> int:
    from .hands.cloudflare_r2 import CloudflareR2Provisioner, R2ProvisioningError, write_instance_r2_config

    config_path = Path(args.config or "config.yaml")
    config, _ = load(config_path)
    bootstrap_env_path = Path(args.bootstrap_env_file or ".env")
    bootstrap_env = credential_environment(config, load_env_file(bootstrap_env_path, dict(os.environ)))
    token = cloudflare_api_token(config, bootstrap_env) or resolve_secret(config, "cloudflare_api_token", bootstrap_env)
    if not token:
        raise ConfigError("Cloudflare API token is not set for R2 provisioning")
    bucket = args.bucket or f"helloada-{args.instance}-media"
    provisioner = CloudflareR2Provisioner(args.account_id, token)
    env_path = Path(args.env_file or config_path.with_name(".env"))
    existing: dict[str, str] = {}
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                existing[key.strip()] = value.strip()
    try:
        result = provisioner.provision(
            bucket,
            token_name=args.token_name,
            existing_credentials=(existing.get("R2_ACCESS_KEY_ID", ""), existing.get("R2_SECRET_ACCESS_KEY", "")),
        )
        write_instance_r2_config(config_path, env_path, result)
    except R2ProvisioningError as exc:
        raise ConfigError(str(exc)) from exc
    print(f"R2 ready: bucket={result.bucket} account={result.account_id} created={result.bucket_created}")
    print(f"R2 credentials {'reused' if not result.token_created else 'written'} in {env_path}")
    return 0


def _cmd_design_experiment(args: argparse.Namespace) -> int:
    from .application.designs import DesignService
    from .core.design_contracts import BuildTarget, SiteIntake
    from .hands.builder import OperationRoutingBuilder
    from .hands.design_experiment import clone_public_repository, head_sha, remote_heads

    raw_env = load_env_file(args.env_file or ".env", dict(os.environ))
    experiment_env = DesignService.experiment_environment(raw_env)
    # Config validation needs to see that enabled instance integrations are
    # configured. The raw values stay in this parent process; all experiment
    # children and providers receive only the sanitized environment below.
    # The experiment child receives only the model credential. Optional
    # instance integrations remain disabled in the child, so their credentials
    # must not prevent an isolated design run from starting.
    config, _ = load(args.config, raw_env, validate_integrations=False)
    try:
        intake = (
            SiteIntake.from_dict(json.loads(Path(args.intake).read_text(encoding="utf-8")))
            if args.intake else None
        )
    except (OSError, TypeError, ValueError) as exc:
        raise DesignExperimentError(f"invalid design intake: {exc}") from exc
    lab_root = Path(args.data_dir).expanduser().resolve()
    clone_root = Path(args.experiment_root or (lab_root / "clone")).expanduser().resolve()
    config = copy.deepcopy(config)
    config["data_dir"] = str(lab_root / "data")
    llm = dict(config.get("llm") or {})
    engine = dict(config.get("design_engine") or {})
    design_model = str(engine.get("model") or llm.get("model") or "").strip()
    if not design_model:
        raise DesignExperimentError(
            "Design model is not configured; set design_engine.model or llm.model before running the experiment."
        )
    design_provider = str(engine.get("provider") or llm.get("provider") or "openrouter").strip()
    config["llm"] = {**llm, "model": design_model}
    engine["enabled"] = True
    engine["model"] = design_model
    engine["provider"] = design_provider
    engine["repair_attempts"] = int(engine.get("repair_attempts", 0))
    quality = dict(engine.get("quality") or {})
    quality["allowed_patterns"] = ["index.html", "styles.css", "app.js", "images/**", "design/**"]
    quality["required_pages"] = ["index.html", "articles.html"]
    quality["browser"] = True
    engine["quality"] = quality
    config["design_engine"] = engine
    config["builder"] = {
        **dict(config.get("builder") or {}),
        "enabled": True,
        "validation_repair_attempts": engine["repair_attempts"],
    }
    memory = Memory(Path(config["data_dir"]) / "design.db")
    run_id = ""
    try:
        service = DesignService(
            memory,
            config=config,
            output_artifact_store=SiteOutputArtifactStore(lab_root / "output-artifacts"),
        )
        service.validate_experiment_root(clone_root)
        clone = clone_public_repository(
            str((config.get("site") or {}).get("repository") or ""),
            clone_root,
            branch=str((config.get("site") or {}).get("branch") or "main"),
            progress=lambda message: print(f"[design-experiment] {message}"),
        )
        before_refs = remote_heads(clone)
        baseline_sha = head_sha(clone, str((config.get("site") or {}).get("branch") or "main"))
        run = service.create_experiment(
            intake,
            experiment_root=clone,
            base_sha=baseline_sha,
        )
        run_id = run["run_id"]
        request = service.prepare_initial_request(run["run_id"])
        target = BuildTarget.from_dict({
            "mode": "local_experiment",
            "repository": str((config.get("site") or {}).get("repository") or ""),
            "clone_path": str(clone),
            "base_sha": baseline_sha,
            "candidate_ref": run["candidate_ref"],
            "push_mode": "none",
            "publishable": False,
            "allowed_paths": quality["allowed_patterns"],
        })
        from .hands.playwright_quality import PlaywrightQualityAdapter

        browser = PlaywrightQualityAdapter(
            lab_root / "screenshots" / run["run_id"],
            variant="deepseek",
            routes=quality["required_pages"],
        )
        builder = NativeOpenCodeBuilder({
            "config": config,
            "memory": memory,
            "env": experiment_env,
            "browser_quality": browser,
        })
        service.builder = builder
        service.execute_build(run["run_id"], request, target, progress=lambda message: print(f"[design-experiment] {message}"))
        report = service.validate_run(run["run_id"], clone, browser=browser)
        visual_critique = None
        if report.state == "passed" and quality.get("visual_critic"):
            visual_critique = service.visual_review_run(run["run_id"], env=experiment_env)
        after_refs = remote_heads(clone)
        result = {
            "run": service.get_run(run["run_id"]),
            "quality_report": report.to_dict(),
            "visual_critique": visual_critique.to_dict() if visual_critique is not None else None,
            "baseline_sha": baseline_sha,
            "remote_refs_unchanged": before_refs == after_refs,
            "production_approval": False,
            "publishable": False,
            "push_mode": "none",
            "design_url": f"/ada/?design_run_id={run['run_id']}",
        }
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if report.state == "passed" and (visual_critique is None or visual_critique.state == "passed") and before_refs == after_refs else 1
    except (DesignServiceError, DesignExperimentError) as exc:
        diagnostic: dict[str, object] = {"error": str(exc)}
        if run_id:
            diagnostic["run_id"] = run_id
            try:
                diagnostic["run"] = service.get_run(run_id)
            except Exception:
                pass
        print(json.dumps(diagnostic, indent=2, sort_keys=True, default=str), file=sys.stderr)
        return 1
    finally:
        memory.close()


def _cmd_design_lab_generate(args: argparse.Namespace) -> int:
    from .core.design_contracts import SiteIntake

    raw_env = load_env_file(args.env_file or ".env", dict(os.environ))
    config, _ = load(args.config, raw_env)
    if args.model:
        config = copy.deepcopy(config)
        config["llm"] = {**dict(config.get("llm") or {}), "model": args.model}
    try:
        intake = SiteIntake.from_dict(json.loads(Path(args.intake).read_text(encoding="utf-8")))
    except (OSError, TypeError, ValueError) as exc:
        raise DesignLabError(f"invalid design intake: {exc}") from exc
    service = DesignLabService(
        config,
        args.workspace,
        env=raw_env,
        timeout_seconds=args.timeout,
    )
    result = service.generate(intake, browser=not args.no_browser, run_id=args.run_id)
    if not result["ok"]:
        print(f"[site-agent] design-lab failed: {result.get('error') or 'quality gates did not pass'}", file=sys.stderr)
        print(f"[site-agent] run={result['run_id']} report={result['artifacts']['reports']}", file=sys.stderr)
        return 1
    comparison_url = "(not started; use site-agent design-lab serve to reopen)"
    if not args.no_serve:
        comparison_url = f"http://{args.host}:{args.port}/?run={result['run_id']}"
    print(f"run_id: {result['run_id']}")
    print(f"baseline_sha: {result['baseline_sha']}")
    print(f"candidate_sha: {result['candidate_sha']}")
    print(f"model: {str((config.get('llm') or {}).get('model') or '')}")
    print(f"comparison_url: {comparison_url}")
    print("quality: passed")
    baseline_state = (result.get("quality") or {}).get("baseline_state")
    if baseline_state and baseline_state != "passed":
        print(f"baseline_quality: {baseline_state} (findings retained as non-blocking evidence)")
    print(f"workspace: {result['workspace']}")
    if not args.no_serve:
        from .web.design_lab import serve_design_lab

        try:
            serve_design_lab(args.workspace, result["run_id"], host=args.host, port=args.port)
        except KeyboardInterrupt:
            print("[site-agent] design-lab comparison server stopped")
    return 0


def _cmd_design_lab_serve(args: argparse.Namespace) -> int:
    from .web.design_lab import serve_design_lab

    DesignLabService.load_retained(args.workspace, args.run)
    print(f"comparison_url: http://{args.host}:{args.port}/?run={args.run}")
    try:
        serve_design_lab(args.workspace, args.run, host=args.host, port=args.port)
    except KeyboardInterrupt:
        print("[site-agent] design-lab comparison server stopped")
    return 0


def _cmd_design_lab_compare(args: argparse.Namespace) -> int:
    from .web.design_lab import serve_model_comparison

    print(f"comparison_url: http://{args.host}:{args.port}/")
    try:
        serve_model_comparison(args.manifest, host=args.host, port=args.port)
    except KeyboardInterrupt:
        print("[site-agent] model comparison server stopped")
    return 0


def _build_runtime(args: argparse.Namespace):
    from .core.llm import Client

    raw_env = dict(os.environ)
    config, _ = load(args.config, raw_env)
    # Tenant credentials are intentionally kept in the shared host profile.
    # Resolve them once after loading the tenant config and pass the resolved
    # environment to every trusted runtime adapter, including Payload.
    from .application.seo_bootstrap import load_tenant_environment

    raw_env = load_tenant_environment(config, raw_env)
    memory = Memory(data_dir(config) / "memory.db")
    ensure_default_goal(memory)
    llm = Client(config, memory, env=raw_env)
    scheduler = Scheduler(
        memory,
        lock_path=data_dir(config) / "scheduler.lock",
        timezone_name=growth_timezone(config),
    )
    runtime = Runtime(config, memory, scheduler, llm, effective_persona(config, memory))
    context = runtime.context()
    from .hands.payload_gateway import PayloadGatewayClient

    payload_gateway = PayloadGatewayClient.from_config(config, raw_env)
    if payload_gateway is not None:
        context["payload_gateway"] = payload_gateway
    site = config.get("site") or {}
    engine = config.get("design_engine") or {}
    builder_config = config.get("builder") or {}
    if (
        bool(engine.get("enabled"))
        and bool(builder_config.get("enabled"))
        and str(site.get("clone_path") or "").strip()
    ):
        from .core.design_contracts import SiteIntake
        from .hands.playwright_quality import PlaywrightQualityAdapter

        build_env = DesignService.experiment_environment(raw_env)
        context.update({
            "env": build_env,
            "build_env": build_env,
            "review_environment": build_env,
        })
        design_service = context.get("design_service")
        if design_service is not None:
            context["design_service"].builder = OperationRoutingBuilder(context)

            def browser_factory(run_id, run):
                try:
                    routes = design_service.quality_policy_for_run(run_id).required_pages
                except Exception:
                    intake = SiteIntake.from_dict(run.get("intake_json") or {})
                    routes = intake.site.get("required_pages") or ()
                return PlaywrightQualityAdapter(
                    data_dir(config) / "screenshots" / str(run_id),
                    variant="candidate",
                    routes=routes,
                    env=build_env,
                )

            context["browser_quality_factory"] = browser_factory
    if bool((config.get("activation") or {}).get("enabled", True)):
        register_builtin(scheduler, config, context)
    return config, memory, scheduler, context


def _cmd_once(args: argparse.Namespace) -> int:
    config, memory, scheduler, context = _build_runtime(args)
    runtime = context.get("runtime")
    try:
        if not scheduler.acquire_lock():
            print("[site-agent] another cycle is already running; skipping", file=sys.stderr)
            return 1
        try:
            if runtime is not None:
                runtime.start()
            ran = scheduler.run_once()
            print(f"[site-agent] instance={config['instance_name']} jobs ran: {ran or '(none due)'}")
            spend = memory.llm_spend()
            print(
                f"[site-agent] 24h llm spend: ${spend['cost_usd']:.4f} "
                f"({spend['prompt_tokens']} in / {spend['completion_tokens']} out)"
            )
        finally:
            scheduler.release_lock()
    finally:
        if runtime is not None:
            runtime.close()
        memory.close()
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    config, memory, scheduler, context = _build_runtime(args)
    runtime = context.get("runtime")
    poll = int(config.get("poll_seconds", 300))
    print(f"[site-agent] instance={config['instance_name']} polling every {poll}s")
    try:
        if not scheduler.acquire_lock():
            print("[site-agent] another cycle is already running", file=sys.stderr)
            return 1
        try:
            if runtime is not None:
                runtime.start()
            import time

            while True:
                scheduler.run_once()
                time.sleep(poll)
        finally:
            scheduler.release_lock()
    except KeyboardInterrupt:
        print("[site-agent] shutting down")
    finally:
        if runtime is not None:
            runtime.close()
        memory.close()
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    print("[site-agent] the human-facing FastAPI admin is retired; open the customer Payload /admin workspace instead", file=sys.stderr)
    return 2


def _cmd_api(args: argparse.Namespace) -> int:
    """Serve the shared tenant-aware Ada API without a customer admin process."""
    import uvicorn

    from .application.tenant_registration import TenantRegistrationService
    from .application.bootstrap import WebsiteBootstrapService
    from .application.workspace import TenantRegistry
    from .web.workspace import create_workspace_api_app

    raw_env = dict(os.environ)
    config, _ = load(args.config, raw_env)
    raw_env = credential_environment(config, raw_env)
    from .web.diagnostics import StartupTimings

    timing = StartupTimings()
    timing.mark("config")
    registry = TenantRegistry.from_config(config, raw_env)
    timing.mark("registry")
    registration = TenantRegistrationService(config, raw_env, registry=registry)
    bootstrap = WebsiteBootstrapService(config, raw_env, registration=registration, registry=registry)
    api = config.get("workspace_api") or {}
    app = create_workspace_api_app(
        registry,
        config=config,
        env=raw_env,
        prefix=str(api.get("prefix") or "/v1/workspace"),
        control_token=raw_env.get("HELLOADA_CONTROL_PLANE_TOKEN"),
        registration=registration,
        bootstrap=bootstrap,
        startup_timings=timing,
    )
    timing.mark("app")
    host = str(api.get("host") or "127.0.0.1")
    port = int(api.get("port") or 3014)
    from .web.diagnostics import install_stall_diagnostics

    diagnostics = install_stall_diagnostics(
        app,
        Path(str(config.get("data_dir") or ".")).expanduser().resolve() / "logs" / "api-stalls.log",
    )
    print(f"[site-agent] shared Ada API on http://{host}:{port}")
    try:
        uvicorn.run(app, host=host, port=port, log_level="warning")
    finally:
        diagnostics.stop()
        bootstrap.close()
        registry.close()
    return 0


def _adoption_verifier_command(verifier: Path, args: argparse.Namespace) -> list[str]:
    """Build the exact read-only verifier command for one explicit release contract."""
    return [
        sys.executable,
        str(verifier),
        "--tenant",
        args.tenant,
        "--ref",
        args.source_sha,
        "--release-id",
        args.release_id,
        "--release-purpose",
        args.release_purpose,
        "--verify-only",
    ]


def _cmd_adopt_release_readiness(args: argparse.Namespace) -> int:
    """Record the explicit adoption of an existing, exactly verified tenant release."""
    from .application.bootstrap import BootstrapError, WebsiteBootstrapService
    from .application.tenant_registration import TenantRegistrationService
    from .application.workspace import TenantRegistry

    raw_env = dict(os.environ)
    config, _ = load(args.config, raw_env)
    raw_env = credential_environment(config, raw_env)
    registry = TenantRegistry.from_config(config, raw_env)
    registration = TenantRegistrationService(config, raw_env, registry=registry)
    bootstrap = WebsiteBootstrapService(config, raw_env, registration=registration, registry=registry)
    try:
        repository_root = Path(__file__).resolve().parents[2]
        verifier = repository_root / "scripts" / "deploy-payload-customer.py"
        if not verifier.is_file():
            print("[site-agent] canonical customer release verifier is unavailable; adoption stopped", file=sys.stderr)
            return 1
        try:
            verification = subprocess.run(
                _adoption_verifier_command(verifier, args),
                cwd=repository_root,
                env=os.environ.copy(),
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            print("[site-agent] current Worker verification did not complete; adoption was not written", file=sys.stderr)
            return 1
        if verification.returncode != 0:
            print("[site-agent] current Worker verification failed; adoption was not written", file=sys.stderr)
            return 1
        result = bootstrap.adopt_verified_release(
            args.tenant,
            release_id=args.release_id,
            source_sha=args.source_sha,
        )
        print(json.dumps({
            "tenant": args.tenant,
            "releaseId": args.release_id,
            "sourceSha": args.source_sha,
            "workspaceReady": result["workspace_ready"],
            "status": result["status"],
        }, indent=2))
        return 0
    except BootstrapError as exc:
        print(f"[site-agent] release adoption stopped: {exc}", file=sys.stderr)
        return 1
    finally:
        bootstrap.close()
        registry.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="site-agent", description="Portable AI website content manager")
    parser.add_argument("--version", action="version", version=f"site-agent {__version__}")
    parser.add_argument("--config", help="path to instance config.yaml")
    common = argparse.ArgumentParser(add_help=False)
    # Do not let a subcommand's absent option overwrite a global option that
    # appeared before the subcommand: both CLI forms are documented.
    common.add_argument("--config", default=argparse.SUPPRESS, help="path to instance config.yaml")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("check", parents=[common], help="print resolved merged config with secrets masked")
    sub.add_parser("once", parents=[common], help="run all due jobs and exit")
    sub.add_parser("run", parents=[common], help="run the scheduler loop (long-lived)")
    sub.add_parser("serve", parents=[common], help="retired legacy admin command; use the customer Payload /admin workspace")
    sub.add_parser("api", parents=[common], help="run the shared tenant-aware Ada API")
    adopt_parser = sub.add_parser(
        "adopt-release-readiness",
        parents=[common],
        help="explicitly adopt an already deployed registered tenant into HelloAda admin readiness",
    )
    adopt_parser.add_argument("--tenant", required=True, help="registered tenant ID")
    adopt_parser.add_argument("--release-id", required=True, help="exact canonical VPS release ID")
    adopt_parser.add_argument("--source-sha", required=True, help="exact full 40-character customer source SHA")
    adopt_parser.add_argument(
        "--release-purpose",
        choices=("workspace-bootstrap", "website"),
        required=True,
        help="exact release contract recorded by the canonical customer release",
    )
    init_parser = sub.add_parser("init-site", help="create the canonical Next.js/Payload site in an empty site directory")
    init_parser.add_argument("--directory", required=True, help="empty customer website directory")
    init_parser.add_argument("--name", default="New Website", help="customer website name")
    init_parser.add_argument("--url", default="", help="public website URL")
    prepare_parser = sub.add_parser(
        "prepare-build",
        parents=[common],
        help="materialize one tenant revision into a tree that builds like its release",
    )
    prepare_parser.add_argument("--directory", required=True, help="tenant repository checkout")
    prepare_parser.add_argument("--ref", default="HEAD", help="revision to prepare; defaults to HEAD")
    r2_parser = sub.add_parser("provision-r2", parents=[common], help="create a private customer-scoped Cloudflare R2 bucket and credential")
    r2_parser.add_argument("--instance", required=True, help="stable lowercase customer instance slug")
    r2_parser.add_argument("--account-id", required=True, help="Cloudflare account ID")
    r2_parser.add_argument("--bucket", help="R2 bucket name; defaults to helloada-<instance>-media")
    r2_parser.add_argument("--token-name", help="Cloudflare R2 token display name")
    r2_parser.add_argument("--env-file", help="instance env file; defaults beside config.yaml")
    r2_parser.add_argument("--bootstrap-env-file", help="global provisioning env file; defaults to .env in the current directory")
    seo_parser = sub.add_parser(
        "provision-seo",
        parents=[common],
        help="provision GA4, Search Console, and a CrawlSEO project for one tenant",
    )
    seo_parser.add_argument("--tenant", required=True, help="tenant slug; also the CrawlSEO external project id")
    seo_parser.add_argument("--domain", required=True, help="bare domain to verify and track")
    seo_parser.add_argument("--project-name", default="", help="display name for the GA4 property and project")
    seo_parser.add_argument("--organization", default="helloada", help="external organization id")
    seo_parser.add_argument("--site-url", default="", help="public site URL for the GA4 web stream")
    seo_parser.add_argument("--gsc-property", default="", help="Search Console property; defaults to sc-domain:<domain>")
    seo_parser.add_argument("--ga4-property-id", default="", help="reuse an existing GA4 property instead of creating one")
    seo_parser.add_argument("--time-zone", default="UTC")
    seo_parser.add_argument("--currency", default="EUR")
    seo_parser.add_argument("--no-verify-gsc", action="store_true", help="skip verification and property creation")
    seo_parser.add_argument("--verification-method", choices=("dns_txt", "meta"), default="dns_txt",
                            help="dns_txt for zones we control, meta for pages we serve (workers.dev)")
    seo_parser.add_argument("--verify-only", action="store_true",
                            help="complete a deferred meta verification; does not touch GA4 or CrawlSEO")
    seo_parser.add_argument("--domain-verification-method", default="verified_gsc")
    seo_parser.add_argument("--ensure-host", action="store_true", help="add a proxied placeholder A record when the host does not resolve")
    seo_parser.add_argument("--idempotency-key", default="", help="stable credential key; defaults to site-agent:<tenant>:v1")
    seo_parser.add_argument("--persist-token-dir", default="", help="directory for the 0600 crawlseo.env token file")
    email_parser = sub.add_parser(
        "provision-email",
        parents=[common],
        help="preflight or provision Cloudflare domain email for one registered tenant",
    )
    email_parser.add_argument("--tenant", required=True, help="stable tenant ID from the canonical tenants.json registry")
    email_parser.add_argument("--apply", action="store_true", help="enable the tenant email setting and apply the reviewed Cloudflare plan")
    email_parser.add_argument("--email-domain", default="", help="explicit Cloudflare-managed email domain; required for a workers.dev site without an existing email.domain setting")
    email_parser.add_argument("--local-part", default="", help="unique registered mailbox local part; persisted only with --apply")
    email_parser.add_argument(
        "--approve-mailgun-cutover",
        action="store_true",
        help="authorize replacing only apex mxa/mxb.mailgun.org MX and the exact standard Mailgun SPF record",
    )
    email_parser.add_argument(
        "--allow-forwarding-cutover",
        action="store_true",
        help="authorize replacing an exact-address Cloudflare forward rule with the tenant Worker rule",
    )
    routing_parser = sub.add_parser(
        "reconcile-email-routing",
        parents=[common],
        help="plan or apply email routing-rule reconciliation for every registered tenant",
    )
    routing_parser.add_argument("--tenant", default="", help="limit to one registered tenant (default: the whole fleet)")
    routing_parser.add_argument("--apply", action="store_true", help="apply the reviewed plan to Cloudflare")
    routing_parser.add_argument(
        "--remove-orphans",
        action="store_true",
        help="also delete rules whose address belongs to no registered tenant",
    )
    routing_parser.add_argument("--json", action="store_true", help="print the full plan or receipt as JSON")
    assistant_parser = sub.add_parser(
        "provision-assistant-key",
        parents=[common],
        help="preflight or provision the spend-limited visitor assistant key for one registered tenant",
    )
    assistant_parser.add_argument("--tenant", required=True, help="stable tenant ID from the canonical tenants.json registry")
    assistant_parser.add_argument("--limit-usd", type=float, default=5.0,
                                  help="monthly provider spend ceiling enforced on this tenant's own key")
    assistant_parser.add_argument("--apply", action="store_true",
                                  help="create the provider key and stage it in the tenant environment for the next release")
    experiment_parser = sub.add_parser("design-experiment", parents=[common], help="run a local-only immutable design experiment")
    experiment_parser.add_argument("--intake", required=True, help="sanitized design-intake JSON")
    experiment_parser.add_argument("--data-dir", required=True, help="dedicated experiment data directory")
    experiment_parser.add_argument("--experiment-root", help="dedicated clone path; defaults below --data-dir/clone")
    experiment_parser.add_argument("--env-file", help="optional environment file for model access")
    design_lab = sub.add_parser("design-lab", help="run the disposable local design lab")
    design_lab_sub = design_lab.add_subparsers(dest="design_lab_command")
    generate_parser = design_lab_sub.add_parser("generate", parents=[common], help="generate and retain a local Next/React/Payload candidate")
    generate_parser.add_argument("--intake", required=True, help="sanitized design-intake JSON")
    generate_parser.add_argument("--workspace", required=True, help="disposable retained design-lab workspace")
    generate_parser.add_argument("--env-file", help="optional environment file for model access")
    generate_parser.add_argument("--model", help="per-run LLM model override; does not modify the instance config")
    generate_parser.add_argument("--run-id", help="optional retained run ID; must be unique within the workspace")
    generate_parser.add_argument("--no-browser", action="store_true", help="skip Chromium evidence (quality is still deterministic)")
    generate_parser.add_argument("--no-serve", action="store_true", help="retain artifacts without starting the comparison server")
    generate_parser.add_argument("--host", default="127.0.0.1", help="comparison server host")
    generate_parser.add_argument("--port", type=int, default=8765, help="comparison server port")
    generate_parser.add_argument("--timeout", type=int, default=900, help="per-build timeout in seconds")
    serve_parser = design_lab_sub.add_parser("serve", help="serve a retained design-lab run")
    serve_parser.add_argument("--workspace", required=True, help="retained design-lab workspace")
    serve_parser.add_argument("--run", required=True, help="retained run ID")
    serve_parser.add_argument("--host", default="127.0.0.1", help="comparison server host")
    serve_parser.add_argument("--port", type=int, default=8765, help="comparison server port")
    compare_parser = design_lab_sub.add_parser("compare", help="serve a read-only comparison of retained model candidates")
    compare_parser.add_argument("--manifest", required=True, help="model-comparison.json generated by the model matrix script")
    compare_parser.add_argument("--host", default="127.0.0.1", help="comparison server host")
    compare_parser.add_argument("--port", type=int, default=8765, help="comparison server port")

    mcp_parser = sub.add_parser("mcp", help="serve a workspace tool surface over MCP")
    mcp_sub = mcp_parser.add_subparsers(dest="mcp_command", required=True)
    mcp_workspace = mcp_sub.add_parser("workspace", help="stdio MCP server for one chat turn")
    mcp_workspace.add_argument("--config", required=True, help="registered tenant configuration")
    mcp_workspace.add_argument("--env", required=True, help="registered tenant environment file")
    mcp_workspace.add_argument("--job", required=True, type=int, help="chat job this turn belongs to")

    args, unknown = parser.parse_known_args(argv)
    if unknown:
        parser.error(f"unrecognized arguments: {' '.join(unknown)}")
    if getattr(args, "config", None) is None:
        args.config = None
    handlers = {"check": _cmd_check, "once": _cmd_once, "run": _cmd_run, "serve": _cmd_serve, "api": _cmd_api,
                "adopt-release-readiness": _cmd_adopt_release_readiness,
                "init-site": _cmd_init_site,
                "prepare-build": _cmd_prepare_build,
                "provision-r2": _cmd_provision_r2, "provision-seo": _cmd_provision_seo,
                "provision-email": _cmd_provision_email,
                "reconcile-email-routing": _cmd_reconcile_email_routing,
                "provision-assistant-key": _cmd_provision_assistant_key,
                "design-experiment": _cmd_design_experiment}
    if args.command == "design-lab":
        handlers = {
            "design-lab-generate": _cmd_design_lab_generate,
            "design-lab-serve": _cmd_design_lab_serve,
            "design-lab-compare": _cmd_design_lab_compare,
        }
        if args.design_lab_command == "generate":
            args.command = "design-lab-generate"
        elif args.design_lab_command == "serve":
            args.command = "design-lab-serve"
        elif args.design_lab_command == "compare":
            args.command = "design-lab-compare"
        else:
            parser.error("design-lab requires generate or serve")
    if args.command == "mcp" and args.mcp_command == "workspace":
        from .hands.workspace_mcp import main as workspace_mcp_main

        return workspace_mcp_main(["--config", args.config, "--env", args.env, "--job", str(args.job)])
    handler = handlers.get(args.command)
    if handler is None:
        parser.print_help()
        return 2
    try:
        return handler(args)
    except ConfigError as exc:
        print(f"[site-agent] configuration error: {exc}", file=sys.stderr)
        return 2
    except CrawlSEOError as exc:
        print(f"[site-agent] CrawlSEO provider error: {exc}", file=sys.stderr)
        return 1
    except (BuilderError, DesignExperimentError, DesignServiceError, DesignLabError) as exc:
        print(f"[site-agent] design error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
