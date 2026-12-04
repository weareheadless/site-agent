#!/usr/bin/env python3
"""Release a registered Payload Worker from a fresh checkout of an exact SHA."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import signal
import re
import random
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
if TYPE_CHECKING:
    from site_agent.hands.cloudflare_resources import CloudflareResourceProvisioner

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

# A promoted version may be rechecked read-only after any post-promotion gate.
# The preview gate runs on the promoted Worker, so its failure must remain
# resumable instead of stranding a live version behind a failed receipt.
RESUMABLE_RELEASE_STAGES = (
    "verify-deployment", "verify-cron-triggers", "verify-queue-consumers",
    "verify-mailflare-migrations", "verify-preview", "verify-connection",
    "awaiting-browser-verification", "verified",
)
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
D1_SYSTEM_TABLES = frozenset({"_cf_KV"})
MAILFLARE_D1_RETRYABLE_HTTP_CODES = frozenset({429, 500, 502, 503, 504})
MAILFLARE_D1_QUERY_MAX_ATTEMPTS = 8
MAILFLARE_D1_QUERY_MAX_RETRY_DELAY_SECONDS = 60.0
MINIMUM_BUILD_FREE_BYTES = 8 * 1024 ** 3
NPM_INSTALL_ARGUMENTS = ("ci", "--ignore-scripts", "--no-audit", "--no-fund", "--prefer-offline", "--maxsockets=1")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def ensure_build_capacity(path: Path) -> None:
    free_bytes = shutil.disk_usage(path).free
    if free_bytes < MINIMUM_BUILD_FREE_BYTES:
        free_gib = free_bytes / (1024 ** 3)
        minimum_gib = MINIMUM_BUILD_FREE_BYTES // (1024 ** 3)
        raise RuntimeError(
            f"Payload build requires at least {minimum_gib} GiB free; "
            f"only {free_gib:.1f} GiB is available"
        )


# A content-only release changes public/ and the presentation inventory; the
# compiled Next application is identical, so the previous compile is reused
# instead of paid for again. Everything that can affect the compile is hashed.
BUILD_CACHE_EXCLUDED = frozenset({
    ".git", "node_modules", ".next", ".open-next", ".wrangler", ".mailflare", "public",
})
# Release metadata, not application source: the presentation inventory lists the
# public files (excluded anyway), carries the imported source identity and is
# validated and shipped fresh by every release, so an owner's page import does
# not pay for a compile.
BUILD_CACHE_IGNORED_FILES = frozenset({"helloada-frontend.json"})


def build_cache_key(
    checkout: Path,
    *,
    fingerprint: str,
    identities: Mapping[str, Any],
) -> str:
    """One key for the exact app bytes this release would compile."""
    digest = hashlib.sha256()
    digest.update(b"helloada-build-cache-v1\0")
    digest.update(str(fingerprint or "").encode("utf-8") + b"\0")
    for path in sorted(checkout.rglob("*")):
        relative = path.relative_to(checkout)
        if relative.parts and relative.parts[0] in BUILD_CACHE_EXCLUDED:
            continue
        if str(relative) in BUILD_CACHE_IGNORED_FILES:
            continue
        if path.is_symlink():
            # A linked source still changes the build; hash where it points
            # instead of failing a release over a layout choice.
            digest.update(str(relative).encode("utf-8") + b"\0symlink\0")
            digest.update(os.readlink(path).encode("utf-8") + b"\0")
            continue
        if not path.is_file():
            continue
        digest.update(str(relative).encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    digest.update(
        json.dumps(dict(identities), sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    return digest.hexdigest()


def tree_digest(root: Path) -> str:
    """One digest over every file and path below `root`."""
    digest = hashlib.sha256()
    for relative, value in sorted(file_hashes(root).items()):
        digest.update(relative.encode("utf-8") + b"\0" + value.encode("ascii") + b"\0")
    return digest.hexdigest()


def _public_paths(root: Path) -> list[str]:
    public = root / "public"
    if not public.is_dir():
        return []
    return sorted(
        str(path.relative_to(public)) for path in public.rglob("*")
        if path.is_file() and not path.is_symlink()
    )


def store_build_cache(entry: Path, checkout: Path, *, key: str, source_sha: str) -> None:
    """Keep exactly one compiled application per tenant.

    The next content-only release is the only reader, so an older key has no
    use and is pruned rather than accumulated.
    """
    cache_root = entry.parent
    cache_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    for existing in cache_root.iterdir():
        if existing.name != entry.name:
            shutil.rmtree(existing, ignore_errors=True)
    staging = cache_root / f".{key}.staging"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    shutil.copytree(checkout / ".open-next", staging / "open-next")
    # The release reads the compiled route manifest; keep it with the artifact
    # so a reused build can still be inspected without a compile.
    manifest = checkout / ".next" / "server" / "app-paths-manifest.json"
    if not manifest.is_file():
        raise RuntimeError("compiled route manifest is missing")
    (staging / "next").mkdir()
    shutil.copyfile(manifest, staging / "next" / "app-paths-manifest.json")
    (staging / "meta.json").write_text(json.dumps({
        "key": key,
        "sourceSha": source_sha,
        # A compile embeds the workspace it was built in (OpenNext writes
        # absolute module paths), so a restore into a different workspace must
        # rehost those paths or wrangler cannot read the files it collects.
        "sourceRoot": str(checkout.resolve()),
        "publicPaths": _public_paths(checkout),
        # The restore proves the copied tree still is the stored tree, so a
        # damaged cache falls back to a build instead of shipping a broken app.
        "artifactDigest": tree_digest(staging / "open-next"),
        "storedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }, indent=2) + "\n", encoding="utf-8")
    shutil.rmtree(entry, ignore_errors=True)
    staging.rename(entry)


def restore_build_cache(entry: Path, checkout: Path) -> dict[str, Any]:
    """Put one stored compile back, prove it, and return its stored receipt."""
    cached = json.loads((entry / "meta.json").read_text(encoding="utf-8"))
    if not (entry / "open-next").is_dir():
        raise RuntimeError("cached build has no compiled application")
    target = checkout / ".open-next"
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(entry / "open-next", target)
    if tree_digest(target) != cached.get("artifactDigest"):
        raise RuntimeError("cached build differs from what was stored")
    cached["rehosted"] = rehost_compiled_output(target, cached.get("sourceRoot"), str(checkout.resolve()))
    # The release reads the compiled route manifest; keep it with the artifact
    # so a reused build can still be inspected without a compile.
    route_manifest = entry / "next" / "app-paths-manifest.json"
    if not route_manifest.is_file():
        raise RuntimeError("cached build has no route manifest")
    (checkout / ".next" / "server").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(route_manifest, checkout / ".next" / "server" / "app-paths-manifest.json")
    reconcile_public_assets(checkout, list(cached.get("publicPaths") or []))
    verify_public_assets(checkout)
    return cached


def rehost_compiled_output(root: Path, source_root: Any, target_root: str) -> bool:
    """Point a restored compile at the workspace it now lives in.

    OpenNext writes the build workspace as an absolute path into the compiled
    handler and module list. A cache hit in a fresh workspace therefore
    referenced a directory the release had already removed, and the build
    failed reading its own wasm and font modules. Every text artifact that
    names the old workspace is rewritten; binary assets are never touched.
    """
    previous = str(source_root or "")
    if not previous or previous == target_root:
        return False
    old = previous.encode("utf-8")
    new = target_root.encode("utf-8")
    rewritten = False
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        if path.suffix not in {".mjs", ".js", ".json", ".cjs", ".txt"}:
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if old not in data:
            continue
        path.write_bytes(data.replace(old, new))
        rewritten = True
    return rewritten


def reconcile_public_assets(checkout: Path, previous_public_paths: list[str]) -> None:
    """Put this release's public files into the restored compiled assets.

    The compile keeps `_next` and the worker bundle; only the files that came
    from `public/` move. Removing the previous list first means a deleted page
    cannot linger inside the artifact.
    """
    assets = checkout / ".open-next" / "assets"
    if not assets.is_dir():
        raise RuntimeError("the cached build has no compiled asset tree")
    for relative in previous_public_paths:
        target = (assets / relative).resolve()
        if assets.resolve() not in target.parents:
            raise RuntimeError("cached public asset path escapes the asset tree")
        if target.is_symlink() or target.is_file():
            target.unlink()
    public = checkout / "public"
    if not public.is_dir():
        return
    for path in public.rglob("*"):
        if path.is_symlink():
            raise RuntimeError(f"public asset must be a regular file: {path}")
        if not path.is_file():
            continue
        target = assets / path.relative_to(public)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)


def verify_public_assets(checkout: Path) -> None:
    """Every public file must be in the artifact with its exact bytes."""
    assets = checkout / ".open-next" / "assets"
    for relative in _public_paths(checkout):
        shipped = assets / relative
        if not shipped.is_file() or shipped.is_symlink():
            raise RuntimeError(f"compiled artifact is missing a public file: {relative}")
        if hashlib.sha256(shipped.read_bytes()).digest() != hashlib.sha256(
            (checkout / "public" / relative).read_bytes()
        ).digest():
            raise RuntimeError(f"compiled artifact differs from its public source: {relative}")


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    temporary.chmod(0o600)
    temporary.replace(path)


def payload_migration_command(manifest: dict[str, Any]) -> list[str]:
    """Run migrations through the site's pinned, package-managed Payload entrypoint."""
    return [str(Path(manifest["npmBin"]) / "npm"), "run", "payload", "--", "migrate"]


def payload_remote_bindings_config_file(temporary_directory: Path, customer: dict[str, Any],
                                  worker_config: dict[str, Any]) -> Path:
    """Build a private Wrangler config that explicitly targets this tenant's remote bindings."""
    compatibility_date = str(worker_config.get("compatibilityDate") or "")
    try:
        datetime.strptime(compatibility_date, "%Y-%m-%d")
    except ValueError as error:
        raise ValueError("Payload migration requires the exact Worker compatibility date") from error
    flags = worker_config.get("compatibilityFlags")
    if not isinstance(flags, list) or any(not isinstance(flag, str) or not flag for flag in flags):
        raise ValueError("Payload migration requires the exact Worker compatibility flags")
    config = {
        "name": customer["worker"],
        "compatibility_date": compatibility_date,
        "compatibility_flags": flags,
        "d1_databases": [{
            "binding": "D1",
            "database_id": customer["d1DatabaseId"],
            "database_name": customer["d1DatabaseName"],
            "remote": True,
        }],
        "r2_buckets": [{
            "binding": "R2",
            "bucket_name": customer["r2BucketName"],
            "remote": True,
        }],
    }
    temporary_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, filename = tempfile.mkstemp(
        prefix=".helloada-payload-migration-", suffix=".jsonc", dir=temporary_directory,
    )
    path = Path(filename)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(config, stream, indent=2, sort_keys=True)
            stream.write("\n")
        return path
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def require_release_purpose(
    release_purpose: str,
    initialization_head: str | None,
) -> None:
    """Bind the verifier contract to the exact operation recorded in GitHub."""
    expected_purpose = "workspace-bootstrap" if initialization_head is not None else "website"
    if release_purpose != expected_purpose:
        raise ValueError("release purpose does not match the exact queued operation")
    if initialization_head is not None and not SHA256_RE.fullmatch(initialization_head):
        raise ValueError("workspace bootstrap requires the exact committed Payload migration head")


def verify_workspace_bootstrap_contract(
    checkout: Path,
    receipt: dict[str, Any],
    customer: dict[str, Any],
    initialization_head: str | None,
) -> None:
    """Require the exact initialized schema before making a new admin available."""
    manifest = json.loads((checkout / "template-manifest.json").read_text(encoding="utf-8"))
    expected_migrations = [str(item["name"]) for item in manifest["migrations"]]
    if (
        initialization_head != customer["migrationHead"]
        or manifest.get("migrationHead") != customer["migrationHead"]
        or receipt.get("verifiedMigrationHead") != customer["migrationHead"]
        or receipt.get("appliedMigrations") != expected_migrations
    ):
        raise RuntimeError("workspace bootstrap does not match the exact registered Payload schema and migration chain")


def validate_payload_verifier(checkout: Path) -> None:
    """Require the exact site-agent verifier before any build or tenant D1 mutation."""
    template = ROOT / "src/site_agent/templates/next-payload"
    package_path = checkout / "package.json"
    lock_path = checkout / "package-lock.json"
    tsconfig_path = checkout / "tsconfig.json"
    verifier_path = checkout / "scripts/verify-payload-contract.ts"
    if not package_path.is_file() or not lock_path.is_file() or not tsconfig_path.is_file():
        raise RuntimeError("tenant source must include its package manifest, lockfile, and tsconfig")
    package = json.loads(package_path.read_text(encoding="utf-8"))
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    tsconfig = json.loads(tsconfig_path.read_text(encoding="utf-8"))
    config_targets = tsconfig.get("compilerOptions", {}).get("paths", {}).get("@payload-config")
    if not isinstance(config_targets, list) or len(config_targets) != 1 or not isinstance(config_targets[0], str):
        raise RuntimeError("tenant tsconfig must map @payload-config to one existing Payload config")
    config_path = checkout / config_targets[0]
    try:
        config_path.resolve().relative_to(checkout.resolve())
    except ValueError as error:
        raise RuntimeError("tenant @payload-config target must stay inside the source checkout") from error
    if not config_path.is_file():
        raise RuntimeError("tenant tsconfig @payload-config target does not exist")
    expected_package = json.loads((template / "package.json").read_text(encoding="utf-8"))
    expected_script = expected_package["scripts"]["verify:payload"]
    expected_tsx = expected_package["devDependencies"]["tsx"]
    if package.get("scripts", {}).get("verify:payload") != expected_script:
        raise RuntimeError("tenant Payload verifier command must match the site-agent template")
    if package.get("devDependencies", {}).get("tsx") != expected_tsx:
        raise RuntimeError("tenant Payload verifier must declare the template's exact tsx version")
    if lock.get("packages", {}).get("", {}).get("devDependencies", {}).get("tsx") != expected_tsx:
        raise RuntimeError("tenant lockfile does not pin the template's exact Payload verifier runtime")
    expected_source = (template / "scripts/verify-payload-contract.ts").read_bytes()
    if not verifier_path.is_file() or verifier_path.read_bytes() != expected_source:
        raise RuntimeError("tenant Payload verifier source must match the site-agent template exactly")


def run(command: list[str], cwd: Path, env: dict[str, str], *, timeout_seconds: int | None = None) -> str:
    print("[release] " + " ".join(command), flush=True)
    output: list[str] = []
    with subprocess.Popen(command, cwd=cwd, env=env, text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, start_new_session=timeout_seconds is not None) as process:
        assert process.stdout is not None
        if timeout_seconds is not None:
            try:
                captured, _ = process.communicate(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                # Wrangler's remote-binding bridge can block the child JS
                # thread. A timer inside that process is not a failure bound.
                os.killpg(process.pid, signal.SIGKILL)
                captured, _ = process.communicate()
                print(captured, end="", flush=True)
                raise RuntimeError(f"read-only Payload verification exceeded {timeout_seconds}s; no promotion permitted") from None
            print(captured, end="", flush=True)
            if process.returncode:
                raise RuntimeError(f"command failed ({process.returncode}): {command[0]}")
            return captured
        for line in process.stdout:
            print(line, end="", flush=True)
            output.append(line)
        if process.wait():
            raise RuntimeError(f"command failed ({process.returncode}): {command[0]}")
    return "".join(output)


def file_hashes(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def worker_artifact_hashes(checkout: Path, custom_worker_bundle: Path | None = None) -> dict[str, str]:
    """Hash the generated app plus every source/config input OpenNext uploads."""
    generated = {f".open-next/{path}": digest for path, digest in file_hashes(checkout / ".open-next").items()}
    for relative in ("worker.ts", "wrangler.jsonc", "package.json", "package-lock.json"):
        path = checkout / relative
        if not path.is_file():
            raise RuntimeError(f"custom Worker release input is missing: {relative}")
        generated[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    mailflare_output = checkout / ".mailflare"
    if not (mailflare_output / "provenance.json").is_file():
        raise RuntimeError("Mailflare Worker output is missing its source receipt")
    generated.update({
        f".mailflare/{path}": digest
        for path, digest in file_hashes(mailflare_output).items()
    })
    if custom_worker_bundle is not None:
        if not (custom_worker_bundle / "worker.js").is_file():
            raise RuntimeError("Wrangler dry-run produced no compiled custom Worker")
        generated.update({
            f"custom-worker/{path}": digest
            for path, digest in file_hashes(custom_worker_bundle).items()
        })
    return generated


def worker_handlers(source: str) -> set[str]:
    handlers = {name for name, pattern in {
        "fetch": r"\bfetch\s*:", "email": r"\basync\s+email\s*\(",
        "queue": r"\basync\s+queue\s*\(", "scheduled": r"\bscheduled\s*\(",
    }.items() if re.search(pattern, source)}
    if "composeTenantWorker({" in source and all(token in source for token in (
        "site: siteAgentHandlers", "mailflare,", "mailflareQueueNames:", "basePath: \"/mail\"",
    )):
        return {"fetch", "email", "queue", "scheduled"}
    return handlers


def migration_ledger_head(applied: list[str]) -> str:
    """Stable identity for one ordered Payload migration ledger."""
    return hashlib.sha256(json.dumps(applied, separators=(",", ":")).encode()).hexdigest()


def uploaded_version_id(output: str) -> str:
    versions = re.findall(r"Worker Version ID:\s*([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})", output)
    if len(versions) != 1:
        raise RuntimeError("upload did not identify exactly one immutable Worker version")
    return versions[0]


def durable_object_migration_identity(migrations: Any) -> str | None:
    if not isinstance(migrations, list):
        raise RuntimeError("Worker Durable Object migrations are not an ordered list")
    if not migrations:
        return None
    if any(not isinstance(item, dict) or not isinstance(item.get("tag"), str) or not item["tag"]
           for item in migrations):
        raise RuntimeError("Worker Durable Object migrations have no exact tags")
    canonical = json.dumps(migrations, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def proven_worker_rollout_mode(
    rollout_mode: str,
    applied_release: str | None,
    migration_identity: str | None,
    proven: Any,
) -> tuple[str, str | None]:
    """Let the platform's activation receipt stand in for a runner's history.

    A runner starts with an empty release root, so the local scan cannot tell a
    first release from an ordinary one. Only an exact matching identity counts,
    and only when the local scan found no proof either way.
    """
    if (
        rollout_mode == "atomic"
        and isinstance(proven, Mapping)
        and migration_identity is not None
        and proven.get("identity") == migration_identity
        and isinstance(proven.get("releaseId"), str)
        and proven["releaseId"]
    ):
        return "versioned", proven["releaseId"]
    return rollout_mode, applied_release


def select_worker_rollout_mode(tenant_runs: Path,
                               migration_identity: str | None) -> tuple[str, str | None]:
    if migration_identity is None:
        return "versioned", None
    proven_release = None
    for path in sorted(tenant_runs.glob("*/receipt.json")):
        try:
            prior = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(f"cannot establish Durable Object lifecycle history from {path.parent.name}") from error
        lifecycle = prior.get("durableObjectLifecycle")
        if lifecycle is None:
            continue
        if not isinstance(lifecycle, dict):
            raise RuntimeError(f"invalid Durable Object lifecycle receipt: {path.parent.name}")
        if lifecycle.get("identity") != migration_identity:
            continue
        state = lifecycle.get("state")
        if state in {"applying", "outcome-unknown"}:
            if prior.get("releaseId") != path.parent.name:
                raise RuntimeError(f"Durable Object receipt identity is invalid: {path.parent.name}")
            from site_agent.application.durable_object_reconciliation import (
                LifecycleReconciliationError,
                read_lifecycle_reconciliation,
            )
            try:
                evidence = read_lifecycle_reconciliation(
                    tenant_runs.parent.parent, tenant_runs.name, prior,
                )
            except LifecycleReconciliationError as error:
                raise RuntimeError(
                    f"Durable Object lifecycle evidence is invalid in release {path.parent.name}"
                ) from error
            if evidence is None:
                raise RuntimeError(
                    f"Durable Object lifecycle outcome is unresolved in release {prior.get('releaseId')}; "
                    "the coordinator must prove the exact live deployment before queueing another release"
                )
            if evidence["migrationIdentity"] != migration_identity:
                raise RuntimeError(f"Durable Object reconciliation identity changed: {path.parent.name}")
            if evidence.get("outcome") == "no-deployment":
                # Reconciled to an exact "nothing was deployed" state: the
                # migration is still unapplied, so the next release is atomic.
                continue
            proven_release = prior["releaseId"]
            continue
        if state == "planned":
            continue
        if state == "applied":
            if lifecycle.get("strategy") != "atomic" or not prior.get("releaseId"):
                raise RuntimeError(f"Durable Object lifecycle proof is incomplete: {path.parent.name}")
            proven_release = prior["releaseId"]
            continue
        if state == "reused":
            source_release = lifecycle.get("appliedByReleaseId")
            if not isinstance(source_release, str) or not source_release:
                raise RuntimeError(f"Durable Object lifecycle reuse proof is incomplete: {path.parent.name}")
            proven_release = source_release
            continue
        raise RuntimeError(f"unknown Durable Object lifecycle state in receipt: {path.parent.name}")
    if proven_release:
        return "versioned", proven_release
    return "atomic", None


def deployed_worker_version_id(deployment: Any, previous_deployment: Any) -> str:
    if not isinstance(deployment, dict) or not deployment.get("id"):
        raise RuntimeError("atomic Worker deploy created no Cloudflare deployment identity")
    if isinstance(previous_deployment, dict) and deployment.get("id") == previous_deployment.get("id"):
        raise RuntimeError("atomic Worker deploy did not create a new Cloudflare deployment")
    versions = deployment.get("versions")
    if (not isinstance(versions, list) or len(versions) != 1
            or versions[0].get("percentage") != 100):
        raise RuntimeError("atomic Durable Object lifecycle deploy is not serving one version at 100%")
    version_id = versions[0].get("version_id")
    if not isinstance(version_id, str) or not UUID_RE.fullmatch(version_id):
        raise RuntimeError("atomic Worker deployment has no exact immutable version identity")
    return version_id




def wait_for_atomic_worker_version(customer: dict[str, Any], env: dict[str, str],
                                  previous_deployment: dict[str, Any]) -> tuple[dict[str, Any], str]:
    last_error: Exception = RuntimeError("Cloudflare has not recorded the atomic deployment yet")
    for attempt in range(12):
        try:
            deployment = cloudflare_deployment(customer, env)
        except OSError as error:
            last_error = error
        else:
            if deployment and deployment.get("id") != previous_deployment.get("id"):
                try:
                    version_id = deployed_worker_version_id(deployment, previous_deployment)
                except RuntimeError as error:
                    last_error = error
                else:
                    return deployment, version_id
        if attempt < 11:
            time.sleep(5)
    raise RuntimeError("Cloudflare did not expose the exact atomic 100% Worker deployment after 12 checks") from last_error


def read_proven_worker_deployment(customer: dict[str, Any], env: dict[str, str],
                                  proven: dict[str, Any] | None) -> dict[str, Any]:
    """Read production back, insisting it is the deployment this release proved.

    A promotion is read back from a fleet of readers: the first read after it
    can still answer with the deployment it replaced, which failed a live
    release as though it were running somebody else's version. Ask again while
    the answer is still the older deployment.
    """
    proven_id = proven.get("id") if isinstance(proven, dict) else None
    deployment: dict[str, Any] = {}
    for attempt in range(8):
        deployment = cloudflare_deployment(customer, env)
        if not proven_id or deployment.get("id") == proven_id:
            return deployment
        if attempt < 7:
            time.sleep(0.25)
    return deployment


def wait_for_versioned_worker_deployment(customer: dict[str, Any], env: dict[str, str],
                                          previous_deployment: dict[str, Any],
                                          expected_version: str) -> dict[str, Any]:
    """Wait for Cloudflare's read API to expose the already-promoted version."""
    if not isinstance(expected_version, str) or not expected_version:
        raise RuntimeError("versioned Worker release has no exact uploaded version identity")
    last_error: Exception = RuntimeError("Cloudflare has not recorded the versioned deployment yet")
    previous_id = previous_deployment.get("id") if isinstance(previous_deployment, dict) else None
    for attempt in range(12):
        try:
            deployment = cloudflare_deployment(customer, env)
        except OSError as error:
            last_error = error
        else:
            if deployment and deployment.get("id") != previous_id:
                versions = deployment.get("versions")
                if (not isinstance(versions, list) or len(versions) != 1
                        or not isinstance(versions[0], dict)
                        or versions[0].get("percentage") != 100
                        or versions[0].get("version_id") != expected_version):
                    raise RuntimeError(
                        "Cloudflare deployment does not route the exact uploaded Worker version at 100%"
                    )
                return deployment
        if attempt < 11:
            time.sleep(5)
    raise RuntimeError(
        "Cloudflare did not expose the exact versioned 100% Worker deployment after 12 checks"
    ) from last_error


def wait_for_uploaded_worker_version(customer: dict[str, Any], env: dict[str, str],
                                     expected_version: str) -> None:
    """Wait until Cloudflare's read API exposes the version that was just uploaded.

    `wrangler versions upload` returns as soon as the new version is accepted,
    while its asset set is still being committed. A promotion issued immediately
    afterwards can be answered with "the requested Worker version could not be
    found" for a version that is already listed, which turns a good release into
    a failed receipt. Promotion waits for the exact version to be readable.
    """
    if not isinstance(expected_version, str) or not expected_version:
        raise RuntimeError("versioned Worker release has no exact uploaded version identity")
    last_error: Exception = RuntimeError("Cloudflare has not exposed the uploaded Worker version yet")
    for attempt in range(24):
        try:
            cloudflare_worker_version_identity(customer, expected_version, env)
        except (OSError, RuntimeError) as error:
            last_error = error
        else:
            return
        if attempt < 23:
            time.sleep(5)
    raise RuntimeError(
        "Cloudflare did not expose the uploaded Worker version after 24 checks"
    ) from last_error


def promote_worker_version(checkout: Path, customer: dict[str, Any], version_id: str,
                           env: dict[str, str]) -> None:
    """Point 100% of traffic at the exact uploaded version.

    Cloudflare accepts the version and lists it before it will let a deployment
    reference it. The refusal is `100146`, "the requested Worker version could
    not be found", for a version that exists, so a promotion issued seconds
    after the upload fails a release that is otherwise complete. Only that
    exact refusal is retried; every other failure is reported immediately.
    """
    command = [str(checkout / "node_modules/.bin/wrangler"), "versions", "deploy",
               f"{version_id}@100%", "--name", customer["worker"], "--yes"]
    output = ""
    for attempt in range(8):
        print("[release] " + " ".join(command), flush=True)
        completed = subprocess.run(command, cwd=checkout, env=env, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = completed.stdout or ""
        print(output, end="", flush=True)
        if completed.returncode == 0:
            return
        if "100146" not in output and "could not be found" not in output:
            break
        if attempt < 7:
            time.sleep(15)
    raise RuntimeError(f"command failed ({completed.returncode}): {command[0]}")


def validate_target(customer: dict[str, Any], tenant: str, sha: str, release_id: str) -> None:
    if not SHA_RE.fullmatch(sha) or not ID_RE.fullmatch(release_id):
        raise ValueError("release requires a full commit SHA and a safe release ID")
    if not ID_RE.fullmatch(tenant) or customer["adminPath"] != "/api/helloada":
        raise ValueError("invalid tenant or noncanonical workspace API")
    if not re.fullmatch(r"https://github\.com/weareheadless/[a-zA-Z0-9_.-]+\.git", customer["repository"]):
        raise ValueError("customer repository must be in the official weareheadless account")
    if not re.fullmatch(r"\d+\.\d+\.\d+", str(customer.get("payloadCore") or "")):
        raise ValueError("registered customer has no exact payloadCore version")
    if not re.fullmatch(r"helloada-content-v\d+", str(customer.get("contentContract") or "")):
        raise ValueError("registered customer has no exact content contract")
    if not isinstance(customer.get("schemaRevision"), int) or customer["schemaRevision"] < 1:
        raise ValueError("registered customer has no exact Payload schema revision")
    if not re.fullmatch(r"[0-9a-f]{64}", str(customer.get("schemaIdentity") or "")):
        raise ValueError("registered customer has no normalized Payload schema identity")
    if not SHA256_RE.fullmatch(str(customer.get("migrationHead") or "")):
        raise ValueError("registered customer has no verified Payload migration-chain identity")
    if not UUID_RE.fullmatch(str(customer.get("d1DatabaseId") or "")):
        raise ValueError("registered customer has no exact tenant D1 identity")
    if customer["d1DatabaseId"].replace("-", "") == "0" * 32:
        raise ValueError("registered customer cannot use the template D1 identity")
    if not re.fullmatch(r"[a-z0-9-]{1,63}", str(customer.get("d1DatabaseName") or "")):
        raise ValueError("registered customer has no exact tenant D1 name")
    if not UUID_RE.fullmatch(str(customer.get("mailflareD1DatabaseId") or "")) or customer["mailflareD1DatabaseId"].replace("-", "") == "0" * 32:
        raise ValueError("registered customer has no exact Mailflare D1 identity")
    if not re.fullmatch(r"[a-z0-9-]{1,63}", str(customer.get("mailflareD1DatabaseName") or "")):
        raise ValueError("registered customer has no exact Mailflare D1 name")
    if not re.fullmatch(r"[a-z0-9-]{3,63}", str(customer.get("r2BucketName") or "")):
        raise ValueError("registered customer has no exact tenant R2 bucket")
    for field in ("privateEmailR2BucketName", "mailflareR2BucketName", "mailflareInboundQueueName",
                  "mailflareOutboundQueueName", "mailflareAgentQueueName"):
        if not re.fullmatch(r"[a-z0-9-]{3,63}", str(customer.get(field) or "")):
            raise ValueError(f"registered customer has no exact {field} resource name")
    if len({customer["d1DatabaseName"], customer["mailflareD1DatabaseName"]}) != 2:
        raise ValueError("Payload and Mailflare databases must be tenant-isolated")
    if len({customer["r2BucketName"], customer["privateEmailR2BucketName"], customer["mailflareR2BucketName"]}) != 3:
        raise ValueError("public media, private email, and Mailflare files must use separate tenant buckets")


def synchronize_customer_payload_contract(
    customer: dict[str, Any],
    template_manifest: Mapping[str, Any],
    content_contract: Mapping[str, Any],
) -> None:
    """Adopt the checked-out Payload contract, keeping the tenant's own history.

    The migration chain belongs to the repository being released, and this
    function's job is to record it: the head it derives below is what the
    release is verified against and what the receipt names. Comparing it first
    against the value the registry stored at an earlier release compared a
    field with its own stale copy, so any commit that added a migration failed
    here before it could be built, and the only way past was hand-editing the
    registry to match a repository nobody had released yet.

    Whether the chain is *applicable* to this tenant is a different question
    and it is answered against the live database, not against a stored hash:
    ``enforce_payload_migrations`` requires the tenant's applied ledger to be a
    strict prefix of this chain and refuses unless the release names that exact
    prior ledger. An ordinary release still cannot change a schema silently; it
    just no longer fails before that check runs.
    """
    migration_head = str(template_manifest.get("migrationHead") or "")
    if not SHA256_RE.fullmatch(migration_head):
        raise RuntimeError("generated Payload migration chain has no exact identity")
    shared_runtime = str(template_manifest.get("sharedRuntimeFingerprint") or "")
    payload_core = str(template_manifest.get("payloadCore") or "")
    content_version = str(template_manifest.get("contentContract") or "")
    schema_revision = template_manifest.get("schemaRevision")
    schema_identity = str(template_manifest.get("schemaIdentity") or "")
    configuration_identity = str(template_manifest.get("configurationIdentity") or "")
    locales = template_manifest.get("locales")
    default_locale = template_manifest.get("defaultLocale")
    if (
        not SHA256_RE.fullmatch(shared_runtime)
        or not re.fullmatch(r"\d+\.\d+\.\d+", payload_core)
        or not re.fullmatch(r"helloada-content-v\d+", content_version)
        or content_contract.get("coreVersion") != payload_core
        or content_contract.get("contract") != content_version
        or content_contract.get("schemaRevision") != schema_revision
        or not isinstance(schema_revision, int)
        or schema_revision < 1
        or not SHA256_RE.fullmatch(schema_identity)
        or (configuration_identity and not SHA256_RE.fullmatch(configuration_identity))
        or (configuration_identity and (not isinstance(locales, list) or not locales
            or any(not isinstance(locale, str) for locale in locales)
            or len(set(locales)) != len(locales) or default_locale not in locales))
    ):
        raise RuntimeError("generated Payload package, schema and manifest identities do not agree")
    customer.update({
        "sharedRuntimeFingerprint": shared_runtime,
        "payloadCore": payload_core,
        "contentContract": content_version,
        "schemaRevision": schema_revision,
        "schemaIdentity": schema_identity,
        "migrationHead": migration_head,
    })
    if configuration_identity:
        customer.update(configurationIdentity=configuration_identity, locales=locales, defaultLocale=default_locale)


def validate_toolchain_manifest(manifest: dict[str, Any]) -> None:
    for field in ("nodeBin", "npmBin"):
        value = str(manifest.get(field) or "")
        if not value or not Path(value).is_absolute():
            raise ValueError(f"release toolchain requires an absolute {field}")
    for field in ("nodeVersion", "npmVersion"):
        if not re.fullmatch(r"\d+\.\d+\.\d+", str(manifest.get(field) or "")):
            raise ValueError(f"release toolchain requires an exact {field}")



def validate_worker_contract(worker_config: dict[str, Any], customer: dict[str, Any], tenant: str) -> None:
    if worker_config.get("d1Count") != 2:
        raise RuntimeError("Worker must have isolated Payload and Mailflare D1 databases")
    if worker_config.get("r2Count") != 3:
        raise RuntimeError("Worker must have exactly three canonical R2 bindings")
    if worker_config.get("d1Binding") != "D1":
        raise RuntimeError("Worker must use the canonical D1 binding name")
    d1_bindings = worker_config.get("d1Bindings")
    if (not isinstance(d1_bindings, list) or len(d1_bindings) != 2
            or {item.get("binding") for item in d1_bindings if isinstance(item, dict)} != {"D1", "MAILFLARE_DB"}):
        raise RuntimeError("Worker must declare separate Payload and Mailflare D1 bindings")
    if (worker_config.get("mailflareD1DatabaseId") != customer["mailflareD1DatabaseId"]
            or worker_config.get("mailflareD1DatabaseName") != customer["mailflareD1DatabaseName"]):
        raise RuntimeError("Worker Mailflare D1 identity differs from the exact registered tenant database")
    if worker_config.get("mailflareMigrationsDir") != ".mailflare/migrations":
        raise RuntimeError("Worker Mailflare D1 migration directory differs from the canonical source path")
    r2_bindings = worker_config.get("r2Bindings")
    if not isinstance(r2_bindings, list) or len(r2_bindings) != 3:
        raise RuntimeError("Worker must declare exactly the public, private-email and Mailflare R2 bindings")
    buckets = {
        str(item.get("binding") or ""): str(item.get("bucketName") or "")
        for item in r2_bindings if isinstance(item, dict)
    }
    if buckets != {"R2": customer["r2BucketName"], "PRIVATE_EMAIL": customer["privateEmailR2BucketName"],
                   "MAILFLARE_BUCKET": customer["mailflareR2BucketName"]}:
        raise RuntimeError("Worker R2 bindings differ from the exact registered tenant buckets")
    if worker_config.get("r2Binding") != "R2" or worker_config.get("r2BucketName") != customer["r2BucketName"]:
        raise RuntimeError("Worker must use the canonical public R2 binding")
    try:
        datetime.strptime(str(worker_config.get("compatibilityDate") or ""), "%Y-%m-%d")
    except ValueError as error:
        raise RuntimeError("Worker compatibility date is missing or invalid") from error
    flags = worker_config.get("compatibilityFlags")
    if not isinstance(flags, list) or any(not isinstance(flag, str) or not flag for flag in flags):
        raise RuntimeError("Worker compatibility flags are missing or invalid")
    if worker_config.get("name") != customer["worker"] or worker_config.get("tenant") != tenant:
        raise RuntimeError("Worker name or tenant binding does not match the registry")
    if worker_config.get("sharedRuntimeFingerprint") != customer["sharedRuntimeFingerprint"]:
        raise RuntimeError("Worker shared runtime fingerprint does not match the release")
    if (worker_config.get("core") != customer["payloadCore"]
            or worker_config.get("contract") != customer["contentContract"]
            or worker_config.get("schemaRevision") != customer["schemaRevision"]
            or worker_config.get("schemaIdentity") != customer["schemaIdentity"]):
        raise RuntimeError("Worker shared Payload contract does not match the registry")
    if (worker_config.get("migrationHead") != customer["migrationHead"]
            or worker_config.get("d1DatabaseId") != customer["d1DatabaseId"]
            or worker_config.get("d1DatabaseName") != customer["d1DatabaseName"]):
        raise RuntimeError("Worker migration chain or tenant D1 identity does not match the registry")
    queues = worker_config.get("queues")
    consumers = queues.get("consumers") if isinstance(queues, dict) else None
    if not isinstance(consumers, list) or len(consumers) != 3 or any(not isinstance(item, dict) for item in consumers):
        raise RuntimeError("Worker must declare exactly the three Mailflare Queue consumers")
    by_queue = {item.get("queue"): item for item in consumers}
    expected_queue_names = {
        "MAILFLARE_INBOUND_QUEUE": customer["mailflareInboundQueueName"],
        "MAILFLARE_OUTBOUND_QUEUE": customer["mailflareOutboundQueueName"],
        "MAILFLARE_AGENT_QUEUE": customer["mailflareAgentQueueName"],
    }
    expected_queues = set(expected_queue_names.values())
    if set(by_queue) != expected_queues or any(item.get("dead_letter_queue") for item in consumers):
        raise RuntimeError("Worker Queue consumers must match the three registered Mailflare queues exactly")
    if worker_config.get("queueProducerCount") != 3 or worker_config.get("queueConsumerCount") != 3:
        raise RuntimeError("Worker must bind exactly three Mailflare queue producers and consumers")
    if worker_config.get("mailflareQueueNames") != expected_queue_names:
        raise RuntimeError("Worker Mailflare producer names differ from the registered tenant Queues")
    for config in consumers:
        worker_queue_consumer_settings(config)
    if (worker_config.get("main") != "worker.ts" or worker_config.get("sendEmailBinding") is not True
            or worker_config.get("sendEmailBindingCount") != 1):
        raise RuntimeError("Worker must upload the canonical custom entrypoint and exactly one Cloudflare email binding")
    if worker_config.get("turnstileSiteKey"):
        raise RuntimeError("Turnstile sitekeys must be provisioned by the release pipeline, not committed in tenant source")
    if worker_config.get("turnstileSecretInVars"):
        raise RuntimeError("Turnstile secrets must be supplied through the protected Worker secret file")
    limits = worker_config.get("rateLimitBindings")
    expected_limits = {"HELLOADA_FORM_RATE_LIMIT", "HELLOADA_ASSISTANT_RATE_LIMIT",
                       "MAILFLARE_BOOKING_RATE_LIMIT", "MAILFLARE_LOGIN_RATE_LIMIT",
                       "MAILFLARE_AGENT_RATE_LIMIT"}
    if not isinstance(limits, list) or len(limits) != len(expected_limits):
        raise RuntimeError("Worker must define every canonical site, assistant and Mailflare rate-limit binding")
    limits_by_name = {str(item.get("name") or ""): str(item.get("namespaceId") or "")
                      for item in limits if isinstance(item, dict)}
    if set(limits_by_name) != expected_limits:
        raise RuntimeError("Worker rate-limit binding names do not match the site-agent and Mailflare contracts")
    namespace_ids = list(limits_by_name.values())
    if (any(not value.isdigit() or int(value) < 1 for value in namespace_ids)
            or len(set(namespace_ids)) != len(expected_limits)):
        raise RuntimeError("Worker rate-limit namespaces must be distinct positive Cloudflare account identifiers")
    required_handlers = {"fetch", "email", "queue", "scheduled"}
    if not required_handlers.issubset(set(worker_config.get("handlers") or [])):
        raise RuntimeError("Worker custom entrypoint is missing a required event handler")
    crons = worker_config.get("crons")
    if crons != ["*/5 * * * *", "0 2 * * *"]:
        raise RuntimeError("Worker must declare Mailflare's canonical maintenance schedules")
    if worker_config.get("durableObjectBindings") != [{"name": "MAILFLARE_REALTIME", "className": "RealtimeHub"}]:
        raise RuntimeError("Worker must bind Mailflare RealtimeHub exactly once")
    if worker_config.get("durableObjectMigrations") != [{"tag": "v1", "newSqliteClasses": ["RealtimeHub"]}]:
        raise RuntimeError("Worker must declare Mailflare RealtimeHub's SQLite migration exactly once")
    if worker_config.get("aiBinding") != "MAILFLARE_AI":
        raise RuntimeError("Worker must bind Mailflare to tenant Workers AI")


def worker_cron_schedules(customer: dict[str, Any], env: dict[str, str]) -> list[str]:
    """Read the exact active Cloudflare schedules for this registered Worker."""
    url = (
        "https://api.cloudflare.com/client/v4/accounts/"
        + urllib.parse.quote(env["CLOUDFLARE_ACCOUNT_ID"], safe="")
        + "/workers/scripts/"
        + urllib.parse.quote(customer["worker"], safe="")
        + "/schedules"
    )
    request = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + env["CLOUDFLARE_API_TOKEN"],
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Cloudflare Worker schedule inspection failed with HTTP {error.code}") from error
    except (OSError, ValueError, json.JSONDecodeError) as error:
        raise RuntimeError("Cloudflare Worker schedule inspection returned no valid response") from error
    if payload.get("success") is not True:
        raise RuntimeError("Cloudflare Worker schedule inspection failed")
    result = payload.get("result")
    schedules = result.get("schedules") if isinstance(result, dict) else None
    if not isinstance(schedules, list):
        raise RuntimeError("Cloudflare Worker schedule response has no schedules list")
    crons = [item.get("cron") for item in schedules if isinstance(item, dict)]
    if len(crons) != len(schedules) or any(not isinstance(cron, str) or not cron.strip() for cron in crons):
        raise RuntimeError("Cloudflare Worker schedule response contains an invalid schedule")
    if len(crons) != len(set(crons)):
        raise RuntimeError("Cloudflare Worker schedule response contains duplicate cron expressions")
    return sorted(crons)


def reconcile_worker_cron_schedules(
    customer: dict[str, Any], desired: list[str], env: dict[str, str],
) -> dict[str, Any]:
    """Reconcile schedules to the committed Wrangler contract and verify Cloudflare's result."""
    if desired != ["*/5 * * * *", "0 2 * * *"]:
        raise ValueError("release requires the exact canonical Mailflare schedules")
    before = worker_cron_schedules(customer, env)
    changed = before != desired
    if changed:
        url = (
            "https://api.cloudflare.com/client/v4/accounts/"
            + urllib.parse.quote(env["CLOUDFLARE_ACCOUNT_ID"], safe="")
            + "/workers/scripts/"
            + urllib.parse.quote(customer["worker"], safe="")
            + "/schedules"
        )
        request = urllib.request.Request(
            url,
            data=json.dumps([{"cron": cron} for cron in desired]).encode("utf-8"),
            method="PUT",
            headers={
                "Authorization": "Bearer " + env["CLOUDFLARE_API_TOKEN"],
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"Cloudflare Worker schedule update failed with HTTP {error.code}") from error
        except (OSError, ValueError, json.JSONDecodeError) as error:
            raise RuntimeError("Cloudflare Worker schedule update returned no valid response") from error
        if payload.get("success") is not True:
            raise RuntimeError("Cloudflare Worker schedule update failed")
    after = worker_cron_schedules(customer, env)
    if after != desired:
        raise RuntimeError("Cloudflare Worker schedules differ from the committed deployment contract")
    return {"before": before, "desired": desired, "after": after, "changed": changed, "verifiedAt": utc_now()}


def worker_queue_consumer_detail(
    queue_id: str, consumer_id: str, env: dict[str, str],
) -> dict[str, Any]:
    """Read one consumer's authoritative Worker identity and normalize its API field."""
    url = (
        "https://api.cloudflare.com/client/v4/accounts/"
        + urllib.parse.quote(env["CLOUDFLARE_ACCOUNT_ID"], safe="")
        + "/queues/" + urllib.parse.quote(queue_id, safe="") + "/consumers"
        + "/" + urllib.parse.quote(consumer_id, safe="")
    )
    request = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + env["CLOUDFLARE_API_TOKEN"],
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Cloudflare Queue consumer inspection failed with HTTP {error.code}") from error
    except (OSError, ValueError, json.JSONDecodeError) as error:
        raise RuntimeError("Cloudflare Queue consumer inspection returned no valid response") from error
    consumer = payload.get("result")
    if (payload.get("success") is not True or not isinstance(consumer, dict)
            or consumer.get("consumer_id") != consumer_id):
        raise RuntimeError("Cloudflare Queue consumer detail did not match the requested identity")
    # Cloudflare's list endpoint currently returns script_name as null while
    # the detail endpoint returns the actual Worker under `script`. Normalize
    # that provider response to one internal contract before comparing it.
    if consumer.get("script_name") is None and isinstance(consumer.get("script"), str):
        consumer["script_name"] = consumer["script"]
    return consumer


def worker_queue_consumers(queue_id: str, env: dict[str, str]) -> list[dict[str, Any]]:
    """Read the live consumer registrations for one provisioned Cloudflare Queue."""
    url = (
        "https://api.cloudflare.com/client/v4/accounts/"
        + urllib.parse.quote(env["CLOUDFLARE_ACCOUNT_ID"], safe="")
        + "/queues/" + urllib.parse.quote(queue_id, safe="") + "/consumers"
    )
    request = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + env["CLOUDFLARE_API_TOKEN"],
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Cloudflare Queue consumer inspection failed with HTTP {error.code}") from error
    except (OSError, ValueError, json.JSONDecodeError) as error:
        raise RuntimeError("Cloudflare Queue consumer inspection returned no valid response") from error
    consumers = payload.get("result")
    if payload.get("success") is not True or not isinstance(consumers, list):
        raise RuntimeError("Cloudflare Queue consumer inspection failed")
    if any(not isinstance(item, dict) or not isinstance(item.get("consumer_id"), str)
           or not item["consumer_id"] for item in consumers):
        raise RuntimeError("Cloudflare Queue consumer response contains an invalid consumer")
    return [worker_queue_consumer_detail(queue_id, item["consumer_id"], env) for item in consumers]


def worker_queue_consumer_settings(config: dict[str, Any]) -> dict[str, Any]:
    """Translate the committed Wrangler consumer settings to Cloudflare's API shape."""
    settings = {
        "batch_size": config.get("max_batch_size"),
        "max_concurrency": config.get("max_concurrency"),
        "max_retries": config.get("max_retries"),
        "max_wait_time_ms": config.get("max_batch_timeout", 5) * 1000,
        "retry_delay": config.get("retry_delay", 0),
    }
    if any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in settings.values()):
        raise RuntimeError("committed Worker Queue consumer settings are invalid")
    if settings["batch_size"] < 1 or settings["max_concurrency"] < 1:
        raise RuntimeError("committed Worker Queue consumer limits must be positive")
    return settings


def worker_queue_consumer_matches(actual: dict[str, Any], desired: dict[str, Any]) -> bool:
    settings = actual.get("settings")
    if not isinstance(settings, dict):
        return False
    return (
        actual.get("type") == desired["type"]
        and actual.get("script_name") == desired["script_name"]
        and (actual.get("dead_letter_queue") or "") == desired.get("dead_letter_queue", "")
        and all(settings.get(key) == value for key, value in desired["settings"].items())
    )


def reconcile_worker_queue_consumer(
    queue_id: str, queue_name: str, desired: dict[str, Any], env: dict[str, str],
) -> dict[str, Any]:
    """Idempotently attach one registered Worker and fail closed on competing consumers."""
    before = worker_queue_consumers(queue_id, env)
    if len(before) > 1:
        raise RuntimeError(f"Cloudflare Queue {queue_name} has multiple consumers; refusing ambiguous ownership")
    if before:
        existing = before[0]
        if existing.get("type") != "worker" or existing.get("script_name") != desired["script_name"]:
            raise RuntimeError(f"Cloudflare Queue {queue_name} is attached to an unexpected consumer")
        changed = not worker_queue_consumer_matches(existing, desired)
        method = "PUT"
        url = (
            "https://api.cloudflare.com/client/v4/accounts/"
            + urllib.parse.quote(env["CLOUDFLARE_ACCOUNT_ID"], safe="")
            + "/queues/" + urllib.parse.quote(queue_id, safe="")
            + "/consumers/" + urllib.parse.quote(existing["consumer_id"], safe="")
        )
    else:
        changed = True
        method = "POST"
        url = (
            "https://api.cloudflare.com/client/v4/accounts/"
            + urllib.parse.quote(env["CLOUDFLARE_ACCOUNT_ID"], safe="")
            + "/queues/" + urllib.parse.quote(queue_id, safe="") + "/consumers"
        )
    if changed:
        request = urllib.request.Request(
            url,
            data=json.dumps(desired).encode("utf-8"),
            method=method,
            headers={
                "Authorization": "Bearer " + env["CLOUDFLARE_API_TOKEN"],
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"Cloudflare Queue consumer reconciliation failed with HTTP {error.code}") from error
        except (OSError, ValueError, json.JSONDecodeError) as error:
            raise RuntimeError("Cloudflare Queue consumer reconciliation returned no valid response") from error
        if payload.get("success") is not True:
            raise RuntimeError("Cloudflare Queue consumer reconciliation failed")
    after = worker_queue_consumers(queue_id, env)
    if len(after) != 1 or not worker_queue_consumer_matches(after[0], desired):
        raise RuntimeError(f"Cloudflare Queue {queue_name} differs from the committed consumer contract")
    return {
        "queue": queue_name,
        "queueId": queue_id,
        "consumerId": after[0]["consumer_id"],
        "desired": desired,
        "verified": True,
        "changed": changed,
        "verifiedAt": utc_now(),
    }


def reconcile_worker_queue_consumers(
    customer: dict[str, Any], worker_config: dict[str, Any], resources: dict[str, Any],
    env: dict[str, str],
) -> dict[str, Any]:
    """Apply and verify all three Mailflare Queue consumers for one tenant."""
    queue_config = worker_config.get("queues")
    configured = queue_config.get("consumers") if isinstance(queue_config, dict) else None
    expected_names = {
        customer["mailflareInboundQueueName"], customer["mailflareOutboundQueueName"],
        customer["mailflareAgentQueueName"],
    }
    if not isinstance(configured, list) or len(configured) != len(expected_names):
        raise RuntimeError("committed Worker must define all three Mailflare Queue consumers")
    if any(not isinstance(item, dict) for item in configured):
        raise RuntimeError("committed Worker Queue consumer contract is invalid")
    if {item.get("queue") for item in configured} != expected_names:
        raise RuntimeError("committed Worker Queue consumers do not match the registered tenant Queues")
    by_name = {item["queue"]: item for item in configured}
    if any(item.get("dead_letter_queue") for item in configured):
        raise RuntimeError("Mailflare Queue consumers must not reference a second legacy dead-letter path")
    mailflare_queues = resources.get("mailflareQueues")
    mailflare_queues = mailflare_queues if isinstance(mailflare_queues, dict) else {}
    provisioned = {
        customer["mailflareInboundQueueName"]: mailflare_queues.get("inbound", {}),
        customer["mailflareOutboundQueueName"]: mailflare_queues.get("outbound", {}),
        customer["mailflareAgentQueueName"]: mailflare_queues.get("agent", {}),
    }
    queue_ids = {name: item.get("queue_id") for name, item in provisioned.items() if isinstance(item, dict)}
    if (set(queue_ids) != expected_names
            or any(not isinstance(queue_id, str) or not queue_id for queue_id in queue_ids.values())
            or len(set(queue_ids.values())) != len(expected_names)):
        raise RuntimeError("all three isolated tenant Mailflare Queue IDs are required before consumer reconciliation")
    results = []
    for config in configured:
        queue_name = config["queue"]
        desired = {
            "script_name": customer["worker"],
            "type": "worker",
            "settings": worker_queue_consumer_settings(config),
        }
        if config.get("dead_letter_queue"):
            desired["dead_letter_queue"] = config["dead_letter_queue"]
        results.append(reconcile_worker_queue_consumer(
            queue_ids[queue_name], queue_name, desired, env,
        ))
    return {"consumers": results, "verified": all(item["verified"] for item in results)}

def d1_query(
    customer: dict[str, Any], sql: str, env: dict[str, str], params: tuple[Any, ...] = (),
) -> list[dict[str, Any]]:
    url = ("https://api.cloudflare.com/client/v4/accounts/" + urllib.parse.quote(env["CLOUDFLARE_ACCOUNT_ID"], safe="")
           + "/d1/database/" + urllib.parse.quote(customer["d1DatabaseId"], safe="") + "/query")
    request = urllib.request.Request(
        url,
        data=json.dumps({"sql": sql, "params": list(params)}).encode(),
        method="POST",
        headers={"Authorization": "Bearer " + env["CLOUDFLARE_API_TOKEN"],
                 "Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.load(response)
    except (OSError, urllib.error.URLError, TimeoutError) as error:
        raise RuntimeError(f"tenant D1 schema inspection failed: {type(error).__name__}") from error
    if body.get("success") is not True or not isinstance(body.get("result"), list) or len(body["result"]) != 1:
        raise RuntimeError("Cloudflare did not return one successful tenant D1 query result")
    result = body["result"][0]
    if result.get("success") is not True or not isinstance(result.get("results"), list):
        raise RuntimeError("Cloudflare tenant D1 query did not complete successfully")
    return result["results"]


def mailflare_d1_retry_delay(error: urllib.error.HTTPError, retry_number: int) -> float:
    retry_after = (error.headers or {}).get("Retry-After")
    if retry_after is not None:
        try:
            return min(max(float(retry_after), 0.0), MAILFLARE_D1_QUERY_MAX_RETRY_DELAY_SECONDS)
        except (TypeError, ValueError):
            pass
    delay = min(3.0 * (2 ** (retry_number - 1)), 45.0)
    return min(
        MAILFLARE_D1_QUERY_MAX_RETRY_DELAY_SECONDS,
        delay + random.uniform(0.0, delay * 0.25),
    )


def mailflare_d1_query(customer: dict[str, Any], sql: str, env: dict[str, str],
                       params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    url = ("https://api.cloudflare.com/client/v4/accounts/" + urllib.parse.quote(env["CLOUDFLARE_ACCOUNT_ID"], safe="")
           + "/d1/database/" + urllib.parse.quote(customer["mailflareD1DatabaseId"], safe="") + "/query")
    request = urllib.request.Request(
        url,
        data=json.dumps({"sql": sql, "params": list(params)}).encode(),
        method="POST",
        headers={"Authorization": "Bearer " + env["CLOUDFLARE_API_TOKEN"],
                 "Content-Type": "application/json", "Accept": "application/json"},
    )
    for attempt in range(1, MAILFLARE_D1_QUERY_MAX_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = json.load(response)
            break
        except urllib.error.HTTPError as error:
            if error.code not in MAILFLARE_D1_RETRYABLE_HTTP_CODES or attempt == MAILFLARE_D1_QUERY_MAX_ATTEMPTS:
                ray_id = (error.headers or {}).get("cf-ray")
                suffix = f"; Cloudflare Ray ID {ray_id}" if ray_id else ""
                raise RuntimeError(
                    f"Cloudflare Mailflare D1 query returned HTTP {error.code}{suffix}"
                ) from error
            delay = mailflare_d1_retry_delay(error, attempt)
            ray_id = (error.headers or {}).get("cf-ray")
            ray_suffix = f" cfRay={ray_id}" if ray_id else ""
            print(
                f"[release] retrying transient Cloudflare D1 HTTP {error.code}; "
                f"attempt={attempt + 1}/{MAILFLARE_D1_QUERY_MAX_ATTEMPTS} "
                f"delay={delay:.1f}s{ray_suffix}",
                flush=True,
            )
            error.close()
            time.sleep(delay)
        except (OSError, urllib.error.URLError, TimeoutError) as error:
            raise RuntimeError(f"Mailflare D1 schema inspection failed: {type(error).__name__}") from error
    if body.get("success") is not True or not isinstance(body.get("result"), list) or len(body["result"]) != 1:
        raise RuntimeError("Cloudflare did not return one successful Mailflare D1 query result")
    result = body["result"][0]
    if result.get("success") is not True or not isinstance(result.get("results"), list):
        raise RuntimeError("Cloudflare Mailflare D1 query did not complete successfully")
    return result["results"]


def applied_mailflare_migrations(customer: dict[str, Any], env: dict[str, str]) -> tuple[list[str], list[str]]:
    rows = mailflare_d1_query(
        customer,
        "SELECT name FROM sqlite_master WHERE type = ? AND name NOT LIKE ? ORDER BY name",
        env,
        ("table", "sqlite_%"),
    )
    tables = [str(row.get("name") or "") for row in rows
              if str(row.get("name") or "") not in D1_SYSTEM_TABLES]
    if "d1_migrations" not in tables:
        return tables, []
    applied_rows = mailflare_d1_query(customer, "SELECT name FROM d1_migrations ORDER BY id ASC", env)
    return tables, [str(row.get("name") or "") for row in applied_rows]


def mailflare_migration_head(names: list[str]) -> str:
    return hashlib.sha256(json.dumps(names, separators=(",", ":")).encode()).hexdigest()


def reconcile_mailflare_migrations(checkout: Path, customer: dict[str, Any],
                                   env: dict[str, str], base: dict[str, str],
                                   *, read_only: bool = False) -> dict[str, Any]:
    """Apply the pinned SQL chain using Wrangler's rollback-aware D1 migration system."""
    migration_dir = checkout / ".mailflare/migrations"
    provenance = json.loads((checkout / ".mailflare/provenance.json").read_text())
    expected = provenance.get("migrationNames")
    files = sorted(path.name for path in migration_dir.glob("*.sql") if path.is_file())
    if not isinstance(expected, list) or not expected or files != expected:
        raise RuntimeError("Mailflare migration files do not match their pinned build receipt")
    if len(set(expected)) != len(expected) or any(not re.fullmatch(r"\d{4}_[a-z0-9_-]+\.sql", name) for name in expected):
        raise RuntimeError("Mailflare migration filenames are not a unique canonical sequence")

    tables, applied = applied_mailflare_migrations(customer, env)
    if "d1_migrations" not in tables and any(name not in D1_SYSTEM_TABLES for name in tables):
        raise RuntimeError("Mailflare D1 contains application tables without its migration ledger")
    if len(set(applied)) != len(applied) or expected[:len(applied)] != applied:
        raise RuntimeError("Mailflare D1 migration ledger is not a prefix of the pinned schema")
    changed = applied != expected
    if changed and read_only:
        raise RuntimeError(
            "the candidate changes the Mailflare schema; a content deploy cannot migrate it"
        )
    if changed:
        command = [str(checkout / "node_modules/.bin/wrangler"), "d1", "migrations", "apply",
                   "MAILFLARE_DB", "--remote", "--config", "wrangler.jsonc"]
        run(command, checkout, {**base, **env, "CI": "1"})
        tables, applied = applied_mailflare_migrations(customer, env)
    if "d1_migrations" not in tables or applied != expected:
        raise RuntimeError("Mailflare D1 migration ledger differs from the pinned schema after Wrangler apply")
    return {
        "names": expected,
        "head": mailflare_migration_head(expected),
        "sourceSha256": provenance["migrationsSha256"],
        "changed": changed,
        "verifiedAt": utc_now(),
    }


def mailflare_migration_receipt(receipt: dict[str, Any]) -> tuple[list[str], str]:
    contract = receipt.get("mailflareMigrations")
    names = contract.get("names") if isinstance(contract, dict) else None
    package = receipt.get("mailflare")
    if (not isinstance(names, list) or not names
            or any(not isinstance(name, str) or not re.fullmatch(r"\d{4}_[a-z0-9_-]+\.sql", name) for name in names)
            or len(set(names)) != len(names)
            or contract.get("head") != mailflare_migration_head(names)
            or not SHA256_RE.fullmatch(str(contract.get("sourceSha256") or ""))
            or not isinstance(package, dict)
            or package.get("migrationNames") != names
            or package.get("migrationsSha256") != contract.get("sourceSha256")):
        raise RuntimeError("release receipt does not identify an exact Mailflare migration chain")
    return names, str(contract["sourceSha256"])


def verify_mailflare_migrations(receipt: dict[str, Any], customer: dict[str, Any],
                                env: dict[str, str]) -> None:
    names, _source_sha256 = mailflare_migration_receipt(receipt)
    tables, applied = applied_mailflare_migrations(customer, env)
    if "d1_migrations" not in tables or applied != names:
        raise RuntimeError("live Mailflare D1 migration ledger differs from the exact deployed release")


def applied_payload_migrations(customer: dict[str, Any], env: dict[str, str]) -> tuple[list[str], list[str]]:
    tables = d1_query(
        customer,
        "SELECT name FROM sqlite_master WHERE type = ? AND name NOT LIKE ? ORDER BY name",
        env,
        ("table", "sqlite_%"),
    )
    # Cloudflare creates _cf_KV in every D1 database; it is provider-owned,
    # reserved, and not application data. Ignore this exact system table only.
    table_names = []
    for row in tables:
        name = str(row.get("name") or "")
        if name not in D1_SYSTEM_TABLES:
            table_names.append(name)
    if "payload_migrations" not in table_names:
        return table_names, []
    rows = d1_query(customer, "SELECT name FROM payload_migrations ORDER BY batch ASC, id ASC", env)
    return table_names, [str(row.get("name") or "") for row in rows]


def run_payload_migration(checkout: Path, customer: dict[str, Any], worker_config: dict[str, Any],
                          env: dict[str, str], base: dict[str, str], manifest: dict[str, Any],
                          tenant: str, temporary_directory: Path) -> str:
    config_path = payload_remote_bindings_config_file(temporary_directory, customer, worker_config)
    try:
        runtime = tenant_runtime_secrets(manifest, tenant)
        migration_env = {
            **base, **env, **runtime,
            "NODE_ENV": "production",
            "PAYLOAD_CLI": "1",
            "HELLOADA_CLOUDFLARE_CONFIG_PATH": str(config_path),
        }
        return run(payload_migration_command(manifest), checkout, migration_env)
    finally:
        config_path.unlink(missing_ok=True)


def validate_presentation_inventory(customer: dict[str, Any], inventory: Any) -> dict[str, Any]:
    """Prove the built site has an owner-visible route list and preview mount.

    The workspace is the owner's only way into a site. A release that ships
    without routes or without a rendering preview would produce an account, a
    Worker and no website, so the generated inventory is a release fact, not a
    UI detail.
    """
    if not isinstance(inventory, dict):
        raise RuntimeError("release has no generated presentation inventory")
    mount = inventory.get("previewMount")
    if not isinstance(mount, str) or not mount.startswith("/") or mount == "/" or mount.endswith("/"):
        raise RuntimeError("generated presentation inventory has no valid workspace preview mount")
    declared = inventory.get("routes")
    if not isinstance(declared, list):
        raise RuntimeError("generated presentation inventory has no route list")
    routes: list[str] = []
    for entry in declared:
        value = entry.get("path") if isinstance(entry, dict) else entry
        if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
            raise RuntimeError("generated presentation inventory contains an invalid route")
        normalized = "/" + "/".join(part for part in value.split("/") if part) if value != "/" else "/"
        if normalized not in routes:
            routes.append(normalized)
    profile = customer.get("presentationProfile", "payload")
    if profile == "payload" and customer.get("websitePresent") is not True and "/" not in routes:
        raise RuntimeError(
            "a Payload-profile site without published Payload content must declare committed "
            "presentation routes including its home page")
    return {"profile": profile, "previewMount": mount, "routes": routes}


def preview_page_status(url: str, redirects: int = 5) -> int:
    request = urllib.request.Request(
        url,
        headers={"Accept": "text/html", "Cache-Control": "no-cache", "User-Agent": "HelloAda-Release/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            return int(getattr(response, "status", 200))
    except urllib.error.HTTPError as error:
        # Python follows 301/302/303/307 itself but 3.10 still raises on 308.
        # A permanent redirect is a valid owner-visible route (a retired URL
        # pointing at the page that replaced it), so follow it and require the
        # destination to render. A broken redirect still fails.
        location = error.headers.get("Location")
        if error.code == 308 and location and redirects > 0:
            return preview_page_status(urllib.parse.urljoin(url, location), redirects - 1)
        return int(error.code)


def verify_preview_routes(customer: dict[str, Any], presentation: dict[str, Any], sha: str) -> list[str]:
    """Prove the promoted Worker serves the owner-visible site and its pages."""
    health = urllib.parse.urlsplit(customer["health"])
    origin = f"{health.scheme}://{health.netloc}"
    mount = str(presentation.get("previewMount") or "")
    routes = [route for route in presentation.get("routes") or [] if isinstance(route, str)]
    checked: list[str] = []
    failures: list[str] = []
    for route in ["/"] + [route for route in routes if route != "/"]:
        # The mounted home is the mount itself; a trailing slash is a 308
        # canonical redirect and is not the rendering proof.
        suffix = "" if route == "/" else route
        url = f"{origin}{mount}{suffix}?release={sha}"
        status = preview_page_status(url)
        checked.append(url)
        if status != 200:
            failures.append(f"{route} returned HTTP {status}")
    if failures:
        raise RuntimeError("workspace preview does not render the owner site: " + "; ".join(failures))
    return checked


def registered_import_source_sha(manifest: dict[str, Any], customer: dict[str, Any], tenant: str) -> str:
    """The source the platform imported for this static tenant, from its own record.

    A runner receives it with the rest of the run's deploy material; the VPS
    lane reads the tenant's durable bootstrap receipt. The committed
    ``helloada-frontend.json`` is regenerated with the site's own files, so it
    cannot be where an import identity that predates them lives.
    """
    supplied = str(customer.get("importedSourceSha") or "").strip().lower()
    if supplied:
        if not SHA_RE.fullmatch(supplied):
            raise ValueError("registered import identity is invalid")
        return supplied
    from site_agent.application.tenant_registration import recorded_import_source_sha

    return recorded_import_source_sha(tenant_environment_path(manifest, tenant).parent)


def validate_presentation_source(checkout: Path, customer: dict[str, Any], worker_config: dict[str, Any],
                                  *, imported_source_sha: str = "") -> dict[str, Any]:
    """Source admission is mandatory for bootstrap as well as ordinary releases."""
    profile = customer.get("presentationProfile", "payload")
    if profile == "static":
        from site_agent.application.github_site_import import validate_static_declaration
        if customer.get("websitePresent") is not True:
            raise RuntimeError("static presentation requires explicit websitePresent")
        declaration = validate_static_declaration(
            checkout, worker_config, imported_source_sha=imported_source_sha)
        return {"profile": "static",
                "importedSourceSha": str(imported_source_sha or declaration.get("sourceSha") or "").lower(),
                "pages": len(declaration["routes"]), "files": len(declaration["files"]),
                "manifestHash": hashlib.sha256((checkout / "helloada-frontend.json").read_bytes()).hexdigest()}
    if profile != "payload" or worker_config.get("vars", {}).get("HELLOADA_PRESENTATION_PROFILE") not in (None, "", "payload"):
        raise RuntimeError("registered presentation profile differs from Worker source")
    return {"profile": "payload"}


def run_payload_contract_verifier(checkout: Path, customer: dict[str, Any],
                                   worker_config: dict[str, Any], env: dict[str, str],
                                   base: dict[str, str], temporary_directory: Path,
                                   *, imported_source_sha: str = "") -> str:
    config_path = payload_remote_bindings_config_file(temporary_directory, customer, worker_config)
    try:
        website_present = customer.get("websitePresent")
        if not isinstance(website_present, bool):
            raise RuntimeError("release manifest must explicitly declare websitePresent")
        profile = customer.get("presentationProfile", "payload")
        validate_presentation_source(checkout, customer, worker_config,
                                     imported_source_sha=imported_source_sha)
        verifier_env = {
            **base, **env,
            "HELLOADA_CLOUDFLARE_CONFIG_PATH": str(config_path),
            "HELLOADA_WEBSITE_PRESENT": "true" if website_present else "false",
            "HELLOADA_PRESENTATION_PROFILE": profile,
        }
        return run(["npm", "run", "verify:payload"], checkout, verifier_env, timeout_seconds=600)
    finally:
        config_path.unlink(missing_ok=True)


def enforce_payload_migrations(checkout: Path, customer: dict[str, Any], env: dict[str, str],
                               initialization_head: str | None, migration_from_ledger: str | None,
                               base: dict[str, str],
                               manifest: dict[str, Any], tenant: str, stage: Any,
                               worker_config: dict[str, Any], temporary_directory: Path) -> list[str]:
    from site_agent.payload_contract import PayloadContractError, validate_payload_migrations

    try:
        template = validate_payload_migrations(checkout)
    except PayloadContractError as error:
        raise RuntimeError(str(error)) from error
    # The migration chain is platform-owned: it is materialized from the
    # control checkout by the shared-runtime overlay, and the registry's stored
    # head is only the value a previous release observed. Comparing the two
    # compares a live chain with its own stale copy, so a platform migration
    # could never reach a tenant. The applicable question is answered against
    # the live database below, not against a stored hash.
    expected = [str(entry["name"]) for entry in template["migrations"]]
    if initialization_head is not None and migration_from_ledger is not None:
        raise RuntimeError("schema initialization and an existing-tenant migration are mutually exclusive")
    tables, applied = applied_payload_migrations(customer, env)
    if not tables:
        if migration_from_ledger is not None:
            raise RuntimeError("an existing-tenant migration cannot initialize an empty D1")
        if initialization_head != template["migrationHead"]:
            raise RuntimeError("empty tenant D1 requires the explicit bootstrap initialization receipt")
        stage("initialize-schema")
        run_payload_migration(checkout, customer, worker_config, env, base, manifest, tenant, temporary_directory)
        tables, applied = applied_payload_migrations(customer, env)
    elif "payload_migrations" not in tables:
        raise RuntimeError("non-empty tenant D1 has no Payload migration ledger")
    elif initialization_head is not None and applied != expected:
        raise RuntimeError("bootstrap retry found a non-empty D1 without the exact completed initial migration chain")
    elif applied != expected:
        is_prefix = bool(applied) and len(applied) < len(expected) and expected[:len(applied)] == applied
        if not is_prefix:
            raise RuntimeError(
                "existing tenant D1 is not a prefix of the committed migration chain; "
                "this is a divergent ledger and needs an operator, not a release"
            )
        if migration_from_ledger is not None and migration_ledger_head(applied) != migration_from_ledger:
            raise RuntimeError("tenant D1 migration ledger changed after the schema-migration request was approved")
        # A tenant whose ledger is a strict prefix is simply behind the platform
        # chain, which is the normal state after the platform adds a migration.
        # The chain is platform-owned, so catching that tenant up is part of the
        # ordinary release: requiring a hand-written queue entry here is what
        # left every site frozen at the schema of its own creation date.
        stage("migrate-schema")
        run_payload_migration(checkout, customer, worker_config, env, base, manifest, tenant, temporary_directory)
        tables, applied = applied_payload_migrations(customer, env)
    elif migration_from_ledger is not None:
        prefix_heads = {
            migration_ledger_head(expected[:length])
            for length in range(1, len(expected))
        }
        if migration_from_ledger not in prefix_heads:
            raise RuntimeError("schema-migration request does not identify a strict prefix of the committed chain")
    if "payload_migrations" not in tables or applied != expected:
        raise RuntimeError("applied Payload migration ledger differs from the exact committed migration chain")
    return applied


def cloudflare_deployment(customer: dict[str, Any], env: dict[str, str]) -> dict[str, Any]:
    from site_agent.hands import cloudflare_worker_verification as verifier
    return verifier.cloudflare_deployment(customer, env)


def worker_version_identity(version: Any) -> dict[str, str]:
    from site_agent.hands import cloudflare_worker_verification as verifier
    return verifier.worker_version_identity(version)


def cloudflare_worker_version_identity(customer: dict[str, Any], version_id: str, env: dict[str, str]) -> dict[str, str]:
    from site_agent.hands import cloudflare_worker_verification as verifier
    return verifier.cloudflare_worker_version_identity(customer, version_id, env)


def require_active_worker_snapshot(customer: dict[str, Any], deploy_env: dict[str, str], deployment_id: str, version_id: str) -> None:
    from site_agent.hands import cloudflare_worker_verification as verifier
    return verifier.require_active_worker_snapshot(customer, deploy_env, deployment_id, version_id, inspect_deployment=cloudflare_deployment)


def resolve_verified_active_worker(customer: dict[str, Any], deploy_env: dict[str, str], uploaded_version: str):
    from site_agent.hands import cloudflare_worker_verification as verifier
    return verifier.resolve_verified_active_worker(customer, deploy_env, uploaded_version, inspect_deployment=cloudflare_deployment, inspect_version=cloudflare_worker_version_identity, require_snapshot=require_active_worker_snapshot, sleep=time.sleep)


def record_current_verification(
    receipt: dict[str, Any], deployment: dict[str, Any], active_version: str,
    uploaded_identity: dict[str, str], active_identity: dict[str, str],
) -> None:
    receipt["currentVerification"] = {
        "releaseId": receipt["releaseId"],
        "sourceSha": receipt["sourceSha"],
        "uploadedVersion": receipt["uploadedVersion"],
        "workerVersion": active_version,
        "deploymentId": deployment["id"],
        "trafficPercentage": 100,
        "uploadedScriptEtag": uploaded_identity["script_etag"],
        "activeScriptEtag": active_identity["script_etag"],
        "uploadedBindingIdentity": uploaded_identity["binding_identity"],
        "activeBindingIdentity": active_identity["binding_identity"],
        "mode": "exact" if active_version == receipt["uploadedVersion"] else "secret_rotation",
        "verifiedAt": utc_now(),
    }



def tenant_environment_path(manifest: dict[str, Any], tenant: str) -> Path:
    """Resolve the exact registered tenant environment file on the protected VPS.

    A runner manifest may name the file explicitly: the workflow writes the
    tenant's protected values to a short-lived 0600 file and this release reads
    only that file. The canonical VPS manifest never carries the override, so
    the registry path remains the only way a queued release resolves it.
    """
    declared = str(manifest.get("tenantEnvFile") or "").strip()
    if declared:
        path = Path(declared).expanduser().resolve()
        if not path.is_file():
            raise ValueError("declared runner tenant environment file is missing")
        return path
    import yaml
    from site_agent.application.tenant_registration import provisioned_root

    config_path = Path(manifest["connectionGate"]["config"]).resolve()
    host_config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(host_config, dict):
        raise ValueError("host API config root is invalid")
    root = provisioned_root(host_config).resolve()
    index = json.loads((root / "tenants.json").read_text(encoding="utf-8"))
    entry = index.get(tenant)
    if not isinstance(entry, dict):
        raise ValueError("tenant is not registered on this VPS")
    registered_config = Path(str(entry.get("config_path") or "")).resolve()
    expected_config = (root / tenant / "config.yaml").resolve()
    env_path = (root / tenant / "tenant.env").resolve()
    if (registered_config != expected_config or root not in registered_config.parents
            or env_path.parent != expected_config.parent or root not in env_path.parents
            or not env_path.is_file()):
        raise ValueError("registered tenant environment path is inconsistent")
    return env_path


def read_tenant_environment(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if "=" not in line:
            raise ValueError("tenant secret file contains a malformed line")
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or key in values:
            raise ValueError("tenant secret file contains an invalid or duplicate name")
        values[key] = value.strip()
    return values


def write_tenant_environment(manifest: dict[str, Any], tenant: str, updates: dict[str, str]) -> None:
    """Atomically persist only the pipeline-owned Turnstile pair in the registered tenant env."""
    allowed = {"HELLOADA_TURNSTILE_SITE_KEY", "HELLOADA_TURNSTILE_SECRET_KEY"}
    if set(updates) != allowed or any(not value or "\n" in value or "\r" in value for value in updates.values()):
        raise ValueError("Turnstile provisioning returned an invalid tenant credential pair")
    path = tenant_environment_path(manifest, tenant)
    lock_path = path.parent / ".tenant-env.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    temporary: Path | None = None
    try:
        os.fchmod(lock_fd, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        values = read_tenant_environment(path)
        values.update(updates)
        descriptor, filename = tempfile.mkstemp(prefix=".tenant-env-", suffix=".tmp", dir=path.parent)
        temporary = Path(filename)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                for key, value in sorted(values.items()):
                    stream.write(f"{key}={value}\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def provision_tenant_mail_resources(customer: dict[str, Any], env: dict[str, str]) -> dict[str, Any]:
    """Ensure exact tenant D1, R2 and Queue resources required by Mailflare and forms."""
    from site_agent.hands.cloudflare_resources import CloudflareResourceProvisioner
    from site_agent.hands.cloudflare_r2 import CloudflareR2Provisioner

    account_id = env["CLOUDFLARE_ACCOUNT_ID"]
    token = env["CLOUDFLARE_API_TOKEN"]
    resources = CloudflareResourceProvisioner(account_id, token)
    buckets = CloudflareR2Provisioner(account_id, token)
    mailflare_database = resources.ensure_d1(customer["mailflareD1DatabaseName"])
    if mailflare_database.database_id.lower() != customer["mailflareD1DatabaseId"].lower():
        raise RuntimeError("provisioned Mailflare D1 ID differs from the registered tenant identity")
    private_bucket_created = buckets.ensure_bucket(customer["privateEmailR2BucketName"])
    mailflare_bucket_created = buckets.ensure_bucket(customer["mailflareR2BucketName"])
    inbound = resources.ensure_queue(customer["mailflareInboundQueueName"])
    outbound = resources.ensure_queue(customer["mailflareOutboundQueueName"])
    agent = resources.ensure_queue(customer["mailflareAgentQueueName"])
    return {
        "mailflareD1": mailflare_database.to_dict(),
        "privateEmailR2": {"bucket": customer["privateEmailR2BucketName"], "created": bool(private_bucket_created)},
        "mailflareR2": {"bucket": customer["mailflareR2BucketName"], "created": bool(mailflare_bucket_created)},
        "mailflareQueues": {
            "inbound": inbound.to_dict(),
            "outbound": outbound.to_dict(),
            "agent": agent.to_dict(),
        },
    }


def provision_turnstile_for_tenant(
    tenant: str,
    customer: dict[str, Any],
    worker_config: dict[str, Any],
    manifest: dict[str, Any],
    env: dict[str, str],
) -> dict[str, Any]:
    """Ensure the per-tenant Turnstile widget exactly matches registered production hostnames."""
    from site_agent.hands.cloudflare_turnstile import CloudflareTurnstileProvisioner

    domains = {str(domain).strip().lower().rstrip(".") for domain in worker_config.get("publicDomains", []) if str(domain).strip()}
    health = urllib.parse.urlsplit(str(customer.get("health") or ""))
    if health.scheme != "https" or not health.hostname:
        raise RuntimeError("registered tenant health URL cannot establish a verified Turnstile hostname")
    domains.add(health.hostname.lower().rstrip("."))
    if not domains:
        raise RuntimeError("tenant source and registry contain no production Turnstile hostname")
    tenant_env_path = tenant_environment_path(manifest, tenant)
    stored = read_tenant_environment(tenant_env_path)
    provisioner = CloudflareTurnstileProvisioner(env["CLOUDFLARE_ACCOUNT_ID"], env["CLOUDFLARE_API_TOKEN"])
    receipt = provisioner.ensure_widget(
        tenant, sorted(domains),
        sitekey=stored.get("HELLOADA_TURNSTILE_SITE_KEY"),
        secret=stored.get("HELLOADA_TURNSTILE_SECRET_KEY"),
    )
    write_tenant_environment(manifest, tenant, {
        "HELLOADA_TURNSTILE_SITE_KEY": receipt.sitekey,
        "HELLOADA_TURNSTILE_SECRET_KEY": receipt.secret,
    })
    return {"sitekey": receipt.sitekey, "domains": list(receipt.domains), "created": receipt.created}




def _registered_scheduler_memory(manifest: dict[str, Any], tenant: str):
    import yaml
    environment_path = tenant_environment_path(manifest, tenant)
    config_path = environment_path.with_name("config.yaml")
    tenant_config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(tenant_config, dict) or tenant_config.get("instance_name") != tenant:
        raise RuntimeError("registered tenant configuration identity does not match the release")
    data_dir_value = str(tenant_config.get("data_dir") or "").strip()
    configured_data_dir = Path(data_dir_value).expanduser() if data_dir_value else Path("/")
    if not configured_data_dir.is_absolute():
        raise RuntimeError("registered tenant memory path must be absolute")
    data_dir = configured_data_dir.resolve()
    if data_dir == Path(data_dir.anchor) or data_dir.name != "data" or data_dir.parent.name != tenant:
        raise RuntimeError("registered tenant memory path is not canonical")
    memory_path = data_dir / "memory.db"
    if not memory_path.is_file():
        raise RuntimeError("registered tenant scheduler state is unavailable")
    return tenant_config, memory_path


def trigger_seo_provisioning_after_worker_release(manifest: dict[str, Any], tenant: str) -> dict[str, str]:
    from site_agent.core.memory import Memory
    config, path = _registered_scheduler_memory(manifest, tenant)
    seo = config.get("seo") or {}
    if seo.get("enabled") is False or (seo.get("provisioning") or {}).get("auto") is False:
        return {"state": "manual"}
    memory = Memory(path)
    try:
        memory.kv_set("next_run:seo_provisioning", round(time.time(), 3))
        return {"state": "scheduled"}
    finally:
        memory.close()


def trigger_email_provisioning_after_worker_release(
    manifest: dict[str, Any],
    tenant: str,
) -> dict[str, str]:
    """Wake the canonical tenant scheduler after its exact Worker passes health gates."""
    import yaml
    from site_agent.core.memory import Memory

    customer = (manifest.get("customers") or {}).get(tenant)
    if not isinstance(customer, dict) or not customer.get("mailflareD1DatabaseId"):
        return {"state": "not-configured"}
    environment_path = tenant_environment_path(manifest, tenant)
    from site_agent.application.tenant_environment import auto_email_provisioning_enabled
    if not auto_email_provisioning_enabled(environment_path.with_name("config.yaml")):
        return {"state": "manual"}
    runtime_names = ("MAILFLARE_ADDRESS", "MAILFLARE_ZONE_ID", "MAILFLARE_ROUTING_STATUS")
    runtime_values = {name: str(value or "").strip() for name, value in read_tenant_environment(environment_path).items()
                      if name in runtime_names}
    present = [bool(runtime_values.get(name)) for name in runtime_names]
    if any(present) and not all(present):
        raise RuntimeError("registered tenant Mailflare runtime settings are incomplete")

    _config, memory_path = _registered_scheduler_memory(manifest, tenant)

    memory = Memory(memory_path)
    try:
        previous = memory.kv_get("email_provisioning_state", {})
        previous = previous if isinstance(previous, dict) else {}
        if all(present) and previous.get("state") == "active":
            return {"state": "active"}
        memory.kv_set("next_run:email_provisioning", round(time.time(), 3))
        previous_state = str(previous.get("state") or "uninitialized")
        return {"state": "scheduled", "previousState": previous_state}
    finally:
        memory.close()


def tenant_runtime_secrets(manifest: dict[str, Any], tenant: str) -> dict[str, str]:
    """Load only this registered tenant's explicit Worker secrets from its protected env."""
    try:
        from site_agent.application.tenant_environment import (
            auto_email_provisioning_enabled,
            worker_runtime_secrets,
        )
        from site_agent.application.tenant_registration import WORKER_SITE_AGENT_TOKEN_ENV

        worker_manifest_path = ROOT / "src/site_agent/templates/next-payload/template-manifest.json"
        worker_manifest = json.loads(worker_manifest_path.read_text(encoding="utf-8"))
        if str(worker_manifest.get("workerTokenEnv") or "").strip() != WORKER_SITE_AGENT_TOKEN_ENV:
            raise ValueError("canonical Worker token binding differs from the tenant registration contract")
        registered_customers = manifest.get("customers")
        customer = registered_customers.get(tenant) if isinstance(registered_customers, dict) else None
        if not isinstance(customer, dict):
            raise ValueError("registered tenant release manifest entry is unavailable")
        environment_path = tenant_environment_path(manifest, tenant)
        values = read_tenant_environment(environment_path)
        if manifest.get("tenantEnvFile"):
            # The platform already selected this tenant's Worker secrets and the
            # runner wrote them verbatim; the file carries exactly what may be
            # bound into the Worker, under the names the Worker reads.
            from site_agent.application.tenant_environment import WORKER_SECRET_NAMES

            selected = {name: values[name] for name in WORKER_SECRET_NAMES if values.get(name)}
            if not selected.get("PAYLOAD_SECRET") or not selected.get(WORKER_SITE_AGENT_TOKEN_ENV):
                raise ValueError("the runner's tenant runtime secrets are incomplete")
            return selected
        # A runner manifest carries the tenant's values but no registry config,
        # and a content deploy never bootstraps email; the first Mailflare
        # release stays in the platform lane.
        auto_email_setup = (
            False if manifest.get("tenantEnvFile")
            else auto_email_provisioning_enabled(environment_path.with_name("config.yaml"))
        )
        return worker_runtime_secrets(
            values, tenant, customer, auto_email_setup=auto_email_setup,
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError(f"tenant runtime secrets are unavailable: {str(error)[:240]}") from error


def worker_secrets_file(directory: Path, values: dict[str, str]) -> Path:
    """Create a private, short-lived file for one immutable Worker upload."""
    descriptor, filename = tempfile.mkstemp(prefix=".worker-secrets-", suffix=".json", dir=directory)
    path = Path(filename)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(values, stream, sort_keys=True)
            stream.write("\n")
        return path
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        path.unlink(missing_ok=True)
        raise



def worker_deployment_command(checkout: Path, action: str, secrets_path: Path,
                               sha: str, release_id: str,
                               variables: dict[str, str]) -> list[str]:
    if action not in {"upload", "deploy"}:
        raise ValueError("Worker release action must be upload or deploy")
    if set(variables) != {"HELLOADA_TURNSTILE_SITE_KEY"}:
        raise ValueError("Worker release requires the one pipeline-provisioned Turnstile sitekey")
    if any(not value or "\n" in value or "\r" in value for value in variables.values()):
        raise ValueError("Worker release variables contain an invalid value")
    command = [
        str(checkout / "node_modules/.bin/opennextjs-cloudflare"), action,
        "--secrets-file", str(secrets_path),
    ]
    for name, value in sorted(variables.items()):
        command.extend(["--var", f"{name}:{value}"])
    command.extend(["--var", f"HELLOADA_RELEASE_SHA:{sha}", "--tag", release_id])
    return command


def run_worker_deployment(checkout: Path, action: str, sha: str, release_id: str,
                          directory: Path, secrets: dict[str, str], env: dict[str, str],
                          variables: dict[str, str]) -> str:
    secrets_path = worker_secrets_file(directory, secrets)
    try:
        command = worker_deployment_command(
            checkout, action, secrets_path, sha, release_id, variables,
        )
        return run(command, checkout, env)
    finally:
        secrets_path.unlink(missing_ok=True)


def upload_worker_version(checkout: Path, sha: str, release_id: str, directory: Path,
                          secrets: dict[str, str], env: dict[str, str],
                          variables: dict[str, str]) -> str:
    return uploaded_version_id(run_worker_deployment(
        checkout, "upload", sha, release_id, directory, secrets, env, variables,
    ))


def deploy_worker_with_lifecycle(checkout: Path, sha: str, release_id: str,
                                 directory: Path, secrets: dict[str, str],
                                 env: dict[str, str],
                                 variables: dict[str, str]) -> None:
    run_worker_deployment(
        checkout, "deploy", sha, release_id, directory, secrets, env, variables,
    )

def check_health(url: str, tenant: str, customer: dict[str, Any], sha: str,
                 *, require_locale_identity: bool = False) -> dict[str, Any]:
    separator = "&" if "?" in url else "?"
    request = urllib.request.Request(url + separator + urllib.parse.urlencode({"release": sha}),
                                     headers={"Accept": "application/json", "Cache-Control": "no-cache",
                                              "User-Agent": "HelloAda-Release/1.0"})
    with urllib.request.urlopen(request, timeout=25) as response:
        body = json.load(response)
    if body.get("ok") is not True or body.get("tenant") != tenant:
        raise RuntimeError("live tenant health mismatch")
    expected = {
        "sharedRuntimeFingerprint": customer["sharedRuntimeFingerprint"],
        "payloadCore": customer["payloadCore"],
        "contentContract": customer["contentContract"],
        "schemaRevision": customer["schemaRevision"],
        "schemaIdentity": customer["schemaIdentity"],
        "migrationHead": customer["migrationHead"],
        "releaseSha": sha,
    }
    locale_fields = ("configurationIdentity", "locales", "defaultLocale")
    configured = [field in customer for field in locale_fields]
    reported = [field in body for field in locale_fields]
    # Legacy receipts and Workers are accepted only as the complete absence of
    # the new tuple. A new candidate must report the tuple atomically.
    if any(reported) and not all(reported):
        raise RuntimeError("live release has a partial locale configuration identity")
    if any(configured) and not all(configured):
        raise RuntimeError("release candidate has a partial locale configuration identity")
    if all(configured):
        expected.update({field: customer[field] for field in locale_fields})
    elif all(reported):
        locales = body.get("locales")
        if (not isinstance(body.get("configurationIdentity"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", body["configurationIdentity"])
                or not isinstance(locales, list) or not locales
                or any(not isinstance(locale, str) for locale in locales)
                or len(set(locales)) != len(locales)
                or body.get("defaultLocale") not in locales):
            raise RuntimeError("live release has an invalid locale configuration identity")
    elif require_locale_identity:
        raise RuntimeError("new release candidate has no locale configuration identity")
    if any(body.get(key) != value for key, value in expected.items()):
        raise RuntimeError("live release SHA or shared Payload contract version does not match the release")
    return body


def control_plane_token(env_file: str | Path, base: dict[str, str]) -> str:
    """Load the server-only activation credential from the declared API env file."""
    from site_agent.config import load_env_file

    token = str(load_env_file(env_file, base).get("HELLOADA_CONTROL_PLANE_TOKEN") or "").strip()
    if not token:
        raise RuntimeError("the declared HelloAda control-plane credential is missing")
    return token


def activate_tenant_runtime(
    api_url: str,
    tenant: str,
    release_id: str,
    source_sha: str,
    token: str,
    verification: Mapping[str, Any] | None = None,
) -> None:
    """Mount the pending tenant after Worker health and before connection auth."""
    endpoint = (
        api_url.rstrip("/")
        + "/control-plane/websites/"
        + urllib.parse.quote(tenant, safe="")
        + "/activate-runtime"
    )
    body: dict[str, Any] = {"release_id": release_id, "source_sha": source_sha}
    if verification is not None:
        body["verification"] = dict(verification)
    payload = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "HelloAda-Release/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = str(exc.read().decode("utf-8", "replace")).strip()[:300]
        except Exception:  # noqa: BLE001 - the status code is the primary signal
            detail = ""
        raise RuntimeError(
            f"tenant runtime activation returned HTTP {exc.code}" + (f": {detail}" if detail else "")
        ) from None
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("tenant runtime activation did not return a valid response") from exc
    if (
        not isinstance(result, dict)
        or result.get("tenant_id") != tenant
        or result.get("release_id") != release_id
        or result.get("source_sha") != source_sha
        or result.get("runtime_active") is not True
    ):
        raise RuntimeError("tenant runtime activation identity did not match the release")


def workers_dev_provisioner(
    customer: dict[str, Any], deploy_env: dict[str, str],
) -> CloudflareResourceProvisioner | None:
    """Resolve and validate the account-qualified workers.dev health origin."""
    health = str(customer.get("health") or "")
    hostname = urllib.parse.urlsplit(health).hostname or ""
    if not hostname.endswith(".workers.dev"):
        return None
    token = str(deploy_env.get("CLOUDFLARE_API_TOKEN") or "").strip()
    account_id = str(deploy_env.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    if not token or not account_id:
        raise RuntimeError("Cloudflare credentials are required to validate the workers.dev origin")
    from site_agent.hands.cloudflare_resources import CloudflareResourceProvisioner

    provisioner = CloudflareResourceProvisioner(account_id, token)
    expected = provisioner.workers_dev_url(str(customer.get("worker") or "")) + "/api/health"
    if health != expected:
        raise RuntimeError("registered workers.dev health endpoint does not match the Cloudflare account subdomain")
    return provisioner


def verify_worker_queue_consumers(
    receipt: dict[str, Any], customer: dict[str, Any], env: dict[str, str],
) -> None:
    """Read back all three Mailflare queue consumers and enforce exact identity/settings."""
    contract = receipt.get("queueConsumers")
    consumers = contract.get("consumers") if isinstance(contract, dict) else None
    expected_names = {
        customer["mailflareInboundQueueName"], customer["mailflareOutboundQueueName"],
        customer["mailflareAgentQueueName"],
    }
    if (not isinstance(contract, dict) or contract.get("verified") is not True or not isinstance(consumers, list)
            or len(consumers) != len(expected_names)
            or {item.get("queue") for item in consumers if isinstance(item, dict)} != expected_names):
        raise RuntimeError("release receipt has no exact Mailflare consumer contract")
    for item in consumers:
        queue_id = item.get("queueId")
        desired = item.get("desired")
        if not isinstance(queue_id, str) or not queue_id or not isinstance(desired, dict):
            raise RuntimeError("release receipt has an invalid Queue consumer identity")
        active = worker_queue_consumers(queue_id, env)
        if len(active) != 1 or not worker_queue_consumer_matches(active[0], desired):
            raise RuntimeError(f"Cloudflare Queue {item['queue']} differs from the committed consumer contract")
        item["verifiedAt"] = utc_now()

def verify_live(receipt: dict[str, Any], customer: dict[str, Any], manifest: dict[str, Any],
                deploy_env: dict[str, str], base: dict[str, str], stage: Any, *,
                verify_only: bool = False, runner: bool = False) -> None:
    rollout_mode = receipt.get("rolloutMode")
    if rollout_mode not in (None, "versioned", "atomic"):
        raise RuntimeError("release receipt has an unknown Worker rollout mode")
    if rollout_mode == "atomic":
        lifecycle = receipt.get("durableObjectLifecycle")
        deployment_proof = receipt.get("deployment")
        if (not isinstance(lifecycle, dict) or lifecycle.get("state") != "applied"
                or lifecycle.get("strategy") != "atomic"
                or lifecycle.get("versionId") != receipt.get("uploadedVersion")
                or not isinstance(deployment_proof, dict)
                or lifecycle.get("deploymentId") != deployment_proof.get("id")):
            raise RuntimeError("atomic Durable Object rollout receipt has no exact applied lifecycle proof")
    elif rollout_mode == "versioned":
        lifecycle = receipt.get("durableObjectLifecycle")
        if not isinstance(lifecycle, dict) or lifecycle.get("state") not in ("reused", "not-required"):
            raise RuntimeError("versioned rollout has no prior Durable Object lifecycle proof")
    stage("verify-deployment")
    if verify_only:
        deployment, active_version, uploaded_identity, active_identity = resolve_verified_active_worker(
            customer, deploy_env, receipt["uploadedVersion"],
        )
        record_current_verification(receipt, deployment, active_version, uploaded_identity, active_identity)
    else:
        deployment = read_proven_worker_deployment(customer, deploy_env, receipt.get("deployment"))
        versions = deployment["versions"]
        if len(versions) != 1 or versions[0].get("percentage") != 100:
            raise RuntimeError("the exact uploaded Worker version does not receive 100% of production traffic")
        active_version = versions[0].get("version_id")
        if not isinstance(active_version, str) or not active_version:
            raise RuntimeError("Cloudflare production deployment has no active Worker version")
        if active_version != receipt["uploadedVersion"]:
            raise RuntimeError("the exact uploaded Worker version does not receive 100% of production traffic")
        receipt["deployment"] = deployment
        if runner:
            # A runner's receipt is the only evidence the platform will see, so
            # it records the same verified version identity a read-only
            # re-verification would produce.
            deployment, active_version, uploaded_identity, active_identity = (
                resolve_verified_active_worker(customer, deploy_env, receipt["uploadedVersion"])
            )
            record_current_verification(
                receipt, deployment, active_version, uploaded_identity, active_identity,
            )
    cron_contract = receipt.get("cronTriggers")
    if not isinstance(cron_contract, dict) or cron_contract.get("desired") != ["*/5 * * * *", "0 2 * * *"]:
        raise RuntimeError("release receipt has no exact message and Mailflare schedule contract")
    stage("verify-cron-triggers")
    active_crons = worker_cron_schedules(customer, deploy_env)
    if active_crons != cron_contract["desired"]:
        raise RuntimeError("active Cloudflare Worker schedules differ from the exact release contract")
    cron_contract["verifiedAt"] = utc_now()
    stage("verify-queue-consumers")
    verify_worker_queue_consumers(receipt, customer, deploy_env)
    stage("verify-mailflare-migrations")
    verify_mailflare_migrations(receipt, customer, deploy_env)
    workers_dev = workers_dev_provisioner(customer, deploy_env)
    if workers_dev is not None and not verify_only:
        stage("enable-workers-dev")
        workers_dev.ensure_workers_dev_route(str(customer["worker"]))
        stage("verify-deployment")
    gate = manifest["connectionGate"]
    # Every verified Worker version crosses the same control-plane boundary:
    # the API synchronizes its runtime contract before the authenticated
    # connection gate. Bootstrap and ordinary tenant releases differ only in
    # schema initialization policy, not in runtime activation.
    # Edge rollout is asynchronous. Repeat the same strict read-only gates;
    # never change the version, identity, endpoint or success criteria.
    for attempt in range(12):
        try:
            health_identity = dict(customer)
            if verify_only:
                for field in ("configurationIdentity", "locales", "defaultLocale"):
                    health_identity.pop(field, None)
            for field in ("configurationIdentity", "locales", "defaultLocale"):
                if field in receipt:
                    health_identity[field] = receipt[field]
            receipt["health"] = check_health(
                customer["health"], receipt["tenant"], health_identity, receipt["sourceSha"],
                require_locale_identity=not verify_only,
            )
            locale_fields = ("configurationIdentity", "locales", "defaultLocale")
            health_present = [field in receipt["health"] for field in locale_fields]
            if any(health_present) and not all(health_present):
                raise RuntimeError("live release has a partial locale configuration identity")
            expected_present = [field in health_identity for field in locale_fields]
            if any(expected_present) and not all(expected_present):
                raise RuntimeError("release receipt has a partial locale configuration identity")
            if all(expected_present):
                if not all(health_present) or any(receipt["health"].get(field) != health_identity[field] for field in locale_fields):
                    raise RuntimeError("live release locale configuration differs from the built candidate")
            elif all(health_present) or not verify_only:
                raise RuntimeError("release and health locale configuration identities are not a coherent tuple")
            if all(health_present):
                for field in locale_fields:
                    receipt[field] = receipt["health"][field]
            presentation = receipt.get("presentationInventory")
            if isinstance(presentation, dict):
                stage("verify-preview")
                receipt["preview"] = {
                    "mount": presentation.get("previewMount"),
                    "routes": presentation.get("routes"),
                    "checked": verify_preview_routes(customer, presentation, receipt["sourceSha"]),
                }
            if runner:
                # The platform owns activation: it holds the control-plane
                # credential, observes this deployment, and mounts the tenant
                # itself. A runner never receives that credential.
                stage("verify-connection")
                receipt["activation"] = {"state": "deferred", "owner": "platform"}
            else:
                stage("verify-connection")
                activation_token = control_plane_token(gate["envFile"], base)
                activation = (
                    gate["apiUrl"], receipt["tenant"], receipt["releaseId"],
                    receipt["sourceSha"], activation_token,
                )
                if verify_only:
                    activate_tenant_runtime(*activation, receipt["currentVerification"])
                else:
                    activate_tenant_runtime(*activation)
                run([sys.executable, str(ROOT / "scripts/check-helloada-connections.py"),
                     "--config", gate["config"], "--env-file", gate["envFile"],
                     "--api-url", gate["apiUrl"], "--tenant", receipt["tenant"]], ROOT,
                    {**base, "PYTHONPATH": str(ROOT / "src")})
        except (OSError, ValueError, RuntimeError) as error:
            receipt.setdefault("gateAttempts", []).append({"at": utc_now(), "error": str(error)})
            stage(receipt["stage"])
            if attempt == 11:
                raise
            time.sleep(5)
            continue
        if verify_only:
            current_deployment, current_version, current_uploaded_identity, current_active_identity = (
                resolve_verified_active_worker(customer, deploy_env, receipt["uploadedVersion"])
            )
            if current_deployment["id"] != deployment["id"] or current_version != active_version:
                deployment = current_deployment
                active_version = current_version
                uploaded_identity = current_uploaded_identity
                active_identity = current_active_identity
                record_current_verification(
                    receipt, deployment, active_version, uploaded_identity, active_identity,
                )
                stage("verify-deployment")
                if attempt == 11:
                    raise RuntimeError("Cloudflare production deployment kept changing during readiness verification")
                continue
            record_current_verification(
                receipt, current_deployment, current_version,
                current_uploaded_identity, current_active_identity,
            )
        receipt["connectionVerifiedAt"] = utc_now()
        return


def verification_receipt(directory: Path, tenant: str, sha: str, release_id: str,
                         customer: dict[str, Any], release_purpose: str,
                         approval_id: int | None = None,
                         initialization_head: str | None = None) -> dict[str, Any]:
    receipt = json.loads((directory / "receipt.json").read_text())
    require_release_purpose(release_purpose, initialization_head)
    recorded_purpose = "workspace-bootstrap" if receipt.get("initialSchemaHead") is not None else "website"
    if recorded_purpose != release_purpose:
        raise ValueError("verification purpose differs from the exact queued release operation")
    # Normal builds resolve the schema from the generated Payload manifest,
    # not the registry's older schema metadata. Verify that same recorded
    # contract; verify_live still requires its exact current Worker health.
    resolved_customer = dict(customer)
    try:
        synchronize_customer_payload_contract(resolved_customer, receipt, {
            "coreVersion": receipt.get("payloadCore"),
            "contract": receipt.get("contentContract"),
            "schemaRevision": receipt.get("schemaRevision"),
        })
    except RuntimeError as error:
        raise ValueError("recorded release Payload contract is invalid") from error
    # The runtime fingerprint and Payload contract belong to the build that
    # produced the promoted version, not to the template on main today. Use the
    # receipt's recorded identity so a read-only recheck still works after the
    # shared runtime advanced, while the tenant/resource identity stays
    # authoritative from the registry.
    expected = {"tenant": tenant, "sourceSha": sha, "releaseId": release_id,
                "worker": resolved_customer["worker"], "repository": resolved_customer["repository"],
                "sharedRuntimeFingerprint": resolved_customer["sharedRuntimeFingerprint"],
                "payloadCore": customer["payloadCore"],
                "migrationHead": customer["migrationHead"],
                "websitePresent": resolved_customer["websitePresent"],
                "privateEmailR2BucketName": resolved_customer["privateEmailR2BucketName"],
                "mailflareD1DatabaseId": resolved_customer["mailflareD1DatabaseId"],
                "mailflareD1DatabaseName": resolved_customer["mailflareD1DatabaseName"],
                "mailflareR2BucketName": resolved_customer["mailflareR2BucketName"],
                "mailflareInboundQueueName": resolved_customer["mailflareInboundQueueName"],
                "mailflareOutboundQueueName": resolved_customer["mailflareOutboundQueueName"],
                "mailflareAgentQueueName": resolved_customer["mailflareAgentQueueName"]}
    if approval_id is not None:
        expected["approvalId"] = approval_id
    if initialization_head is not None:
        expected["initialSchemaHead"] = initialization_head
    if any(receipt.get(key) != value for key, value in expected.items()):
        raise ValueError("verification target differs from the recorded release")
    try:
        mailflare_migration_receipt(receipt)
    except RuntimeError as error:
        raise ValueError("release has no exact Mailflare migration provenance") from error
    if receipt.get("status") not in ("failed", "deployed", "verified") or receipt.get("stage") not in RESUMABLE_RELEASE_STAGES:
        raise ValueError("only a promoted release may resume read-only verification")
    if receipt.get("cronTriggers", {}).get("desired") != ["*/5 * * * *", "0 2 * * *"]:
        raise ValueError("release has no verified message and Mailflare schedule contract")
    queue_contract = receipt.get("queueConsumers")
    queue_consumers = queue_contract.get("consumers") if isinstance(queue_contract, dict) else None
    if (not isinstance(queue_contract, dict) or queue_contract.get("verified") is not True
            or not isinstance(queue_consumers, list) or len(queue_consumers) != 3):
        raise ValueError("release has no verified Mailflare consumer contract")
    if not receipt.get("uploadedVersion") or not receipt.get("deployment"):
        raise ValueError("release has no recorded immutable production promotion")
    artifact_hashes = receipt.get("artifactHashes")
    if (not isinstance(artifact_hashes, dict) or not artifact_hashes
            or any(not isinstance(path, str) or not path or Path(path).is_absolute()
                   or ".." in Path(path).parts or not isinstance(digest, str)
                   or not SHA256_RE.fullmatch(digest)
                   for path, digest in artifact_hashes.items())):
        raise ValueError("release has no valid verified artifact manifest")
    receipt.setdefault("verificationHistory", []).append({key: receipt.get(key) for key in
        ("status", "stage", "error", "finishedAt")})
    receipt.pop("error", None)
    receipt.update({"status": "running", "browserVerification": "pending"})
    customer.update(resolved_customer)
    return receipt


MINIMUM_FREE_GIB = 15


def require_free_space(path: Path, minimum_gib: int | None = None) -> None:
    """A release that fills the disk breaks the next one, so stop before building."""
    minimum_gib = MINIMUM_FREE_GIB if minimum_gib is None else minimum_gib
    free = shutil.disk_usage(path).free
    if free < minimum_gib * 1024**3:
        raise RuntimeError(
            f"release requires {minimum_gib} GiB free under {path}, "
            f"only {free / 1024**3:.1f} GiB available"
        )


def discard_artifact_bundle(bundle: Path) -> str:
    """Remove a dry-run bundle that only existed to be hashed into the receipt."""
    try:
        shutil.rmtree(bundle, ignore_errors=True)
        return "failed: still present" if bundle.exists() else "complete"
    except OSError as error:
        return f"failed: {type(error).__name__}"


def inspect_artifact(checkout: Path, customer: dict[str, Any], sha: str,
                     custom_worker_bundle: Path | None = None,
                     shared_runtime_fingerprint: str | None = None) -> dict[str, str]:
    artifact = checkout / ".open-next"
    if not (artifact / "worker.js").is_file():
        raise RuntimeError("OpenNext produced no Worker")
    worker_source = (checkout / "worker.ts").read_text(encoding="utf-8")
    wrangler_source = (checkout / "wrangler.jsonc").read_text(encoding="utf-8")
    if not re.search(r'"main"\s*:\s*"worker\.ts"', wrangler_source):
        raise RuntimeError("Wrangler is not configured to upload the canonical custom Worker entrypoint")
    if not {"fetch", "email", "queue", "scheduled"}.issubset(worker_handlers(worker_source)):
        raise RuntimeError("custom Worker artifact is missing an HTTP, email, Queue or scheduled handler")
    mailflare_source = json.loads((ROOT / "packages/helloada-mailflare/UPSTREAM.json").read_text())
    provenance_path = checkout / ".mailflare/provenance.json"
    if not provenance_path.is_file():
        raise RuntimeError("Mailflare Worker output is missing its source receipt")
    provenance = json.loads(provenance_path.read_text())
    for key in ("repository", "commit", "packageVersion", "packageLockSha256", "integrationPatchSet", "basePath"):
        if provenance.get(key) != mailflare_source[key]:
            raise RuntimeError(f"Mailflare Worker source provenance mismatch: {key}")
    if provenance.get("namespacedApiReferences", 0) < 1:
        raise RuntimeError("Mailflare API paths were not namespaced")
    migration_dir = checkout / ".mailflare/migrations"
    migration_files = sorted(path for path in migration_dir.glob("*.sql") if path.is_file())
    migration_digest = hashlib.sha256()
    for migration_path in migration_files:
        migration_digest.update(migration_path.name.encode())
        migration_digest.update(b"\0")
        migration_digest.update(migration_path.read_bytes())
        migration_digest.update(b"\0")
    migration_names = [path.name for path in migration_files]
    if (not migration_names or migration_names != provenance.get("migrationNames")
            or migration_digest.hexdigest() != provenance.get("migrationsSha256")):
        raise RuntimeError("Mailflare SQL migrations differ from the pinned build provenance")
    if not all((checkout / item).exists() for item in (".mailflare/server/index.js", ".mailflare/server/ssr/index.js", ".open-next/assets/mail/_next/static")):
        raise RuntimeError("Mailflare Worker or namespaced client assets are missing")
    if "composeTenantWorker" not in worker_source or ".mailflare/server/index.js" not in worker_source:
        raise RuntimeError("tenant Worker does not compose the pinned Mailflare handler")
    schema_configs = [path for path in (checkout / "payload.config.ts", checkout / "src/payload.config.ts") if path.is_file()]
    if len(schema_configs) != 1:
        raise RuntimeError("site must have exactly one canonical Payload configuration")
    schema_source = schema_configs[0].read_text(encoding="utf-8")
    if (not re.search(r"from\s+['\"]@weareheadless/helloada-payload-core/schema['\"]", schema_source)
            or not re.search(r"\bcreateHelloAdaSchema\s*\(", schema_source)):
        raise RuntimeError("Payload collections and globals must be instantiated from the shared site-agent schema factory")
    routes = json.loads((checkout / ".next/server/app-paths-manifest.json").read_text())
    required = {
        "/api/helloada/[...path]/route",
        "/api/workspace/content/route",
        "/api/workspace/global/route",
        "/api/workspace/growth/[...path]/route",
        "/api/workspace/media/route",
        "/api/health/route",
    }
    if not required.issubset(routes):
        raise RuntimeError("artifact is missing a canonical workspace, service content or release health route")
    if any("/api/atelier" in route for route in routes):
        raise RuntimeError("artifact still contains the obsolete Atelier API")
    core_package = json.loads((checkout / "node_modules/@weareheadless/helloada-payload-core/package.json").read_text())
    if core_package["version"] != customer["payloadCore"]:
        raise RuntimeError("installed Payload core version does not match the registry")
    content_contract = json.loads((checkout / "helloada-content-contract.json").read_text())
    if content_contract.get("contract") != customer["contentContract"]:
        raise RuntimeError("source content contract does not match the registry")
    template_manifest = json.loads((checkout / "template-manifest.json").read_text())
    sys.path.insert(0, str(ROOT / "src"))
    from site_agent.payload_contract import PayloadContractError, validate_payload_migrations
    try:
        template_manifest = validate_payload_migrations(checkout, template_manifest)
    except PayloadContractError as error:
        raise RuntimeError(str(error)) from error
    if (template_manifest.get("schemaRevision") != customer["schemaRevision"]
            or template_manifest.get("schemaIdentity") != customer["schemaIdentity"]
            or template_manifest.get("contentContract") != customer["contentContract"]
            or template_manifest.get("migrationHead") != customer["migrationHead"]):
        raise RuntimeError("source Payload schema identity does not match the registry")
    javascript = list((artifact / "server-functions").rglob("*.mjs")) + list((artifact / "server-functions").rglob("*.js"))
    if not any("/growth/contract" in path.read_text(errors="replace") for path in javascript):
        raise RuntimeError("compiled server is missing the Growth contract")
    marker = json.loads((artifact / "assets/helloada-release.json").read_text())
    if shared_runtime_fingerprint is not None and not SHA256_RE.fullmatch(shared_runtime_fingerprint):
        raise RuntimeError("shared runtime fingerprint is invalid")
    expected_marker = {
        "sourceSha": sha,
        "payloadCore": customer["payloadCore"],
        "contentContract": customer["contentContract"],
        "schemaRevision": customer["schemaRevision"],
        "schemaIdentity": customer["schemaIdentity"],
        "migrationHead": customer["migrationHead"],
        **({"sharedRuntimeFingerprint": shared_runtime_fingerprint}
           if shared_runtime_fingerprint is not None else {}),
        "mailflareCommit": mailflare_source["commit"],
        "mailflarePatchSet": mailflare_source["integrationPatchSet"],
    }
    if any(marker.get(key) != value for key, value in expected_marker.items()):
        raise RuntimeError("built release marker does not match the pinned source")
    return worker_artifact_hashes(checkout, custom_worker_bundle)


def tracked_changes_outside_runtime_overlay(
    checkout: Path,
    allowed_paths: list[str],
    environment: dict[str, str],
    generated_untracked_roots: tuple[str, ...] = (),
) -> list[str]:
    """Reject source mutations except the declared overlay and known build outputs."""
    output = run(["git", "status", "--porcelain", "--untracked-files=all"], checkout, environment)
    allowed = set(allowed_paths)
    generated_roots = tuple(path.rstrip("/") for path in generated_untracked_roots)

    def is_generated_output(path: str) -> bool:
        return any(path == root or path.startswith(root + "/") for root in generated_roots)

    unexpected = set()
    for line in output.splitlines():
        if len(line) < 4:
            continue
        status, path = line[:2], line[3:].strip()
        if path in allowed:
            continue
        if status == "??" and is_generated_output(path):
            continue
        unexpected.add(path)
    return sorted(unexpected)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--release-id", required=True)
    parser.add_argument("--approval-id", type=int)
    parser.add_argument("--initialize-schema-head", help="hash of the exact Payload migration chain for an empty new tenant")
    parser.add_argument("--release-purpose", choices=("workspace-bootstrap", "website"), required=True,
                        help="explicit release contract selected by the canonical release queue")
    parser.add_argument("--shared-runtime-fingerprint",
                        help="exact central runtime fingerprint authorized by the release queue")
    parser.add_argument("--schema-migration-from-ledger-identity", help="exact identity of the current Payload ledger for an approved tenant schema migration")
    parser.add_argument("--verify-only", action="store_true",
                        help="Recheck an already promoted version; never build, upload or promote")
    parser.add_argument("--manifest", type=Path, default=ROOT / "deploy/payload-customers.json")
    parser.add_argument("--release-root", type=Path,
                        help="receipt root override for a runner that has no canonical VPS release tree")
    parser.add_argument("--source-dir", type=Path,
                        help="build this exact clean checkout instead of cloning the registered repository")
    parser.add_argument("--build-only", action="store_true",
                        help="rehearse the release build here and stop before any Cloudflare mutation")
    parser.add_argument("--public-url",
                        help="canonical public origin the site is compiled for; defaults to the checkout")
    parser.add_argument("--site-name", help="display name compiled into the site identity")
    parser.add_argument(
        "--booking-time-zone",
        help="the owner's registered IANA time zone; booking availability is computed in it",
    )
    parser.add_argument("--preview-only", action="store_true",
                        help="compile one preview candidate and stop before any release-only step")
    parser.add_argument("--runner", action="store_true",
                        help="deploy from this runner: schema, Turnstile, activation and schedulers stay platform-owned")
    parser.add_argument("--expected-contract", type=Path,
                        help="registered Payload contract a runner deploy must not change")
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text())
    validate_toolchain_manifest(manifest)
    registered_customer = manifest["customers"].get(args.tenant)
    if registered_customer is None:
        parser.error("tenant is not registered")
    customer = dict(registered_customer)
    from site_agent.application.shared_runtime import shared_package_versions
    package_versions = shared_package_versions(ROOT)
    customer["payloadCore"] = package_versions["@weareheadless/helloada-payload-core"]
    imported_source_sha = registered_import_source_sha(manifest, customer, args.tenant)
    validate_target(customer, args.tenant, args.ref, args.release_id)
    try:
        require_release_purpose(args.release_purpose, args.initialize_schema_head)
    except ValueError as error:
        parser.error(str(error))
    release_root = Path(args.release_root or manifest["releaseRoot"])
    if args.build_only and args.verify_only:
        parser.error("--build-only cannot recheck an already promoted release")
    if args.runner and args.build_only:
        parser.error("--runner deploys; it cannot be combined with --build-only")
    if args.preview_only and (args.runner or args.verify_only or args.build_only):
        parser.error("--preview-only cannot be combined with a release mode")
    if not args.verify_only:
        # A rehearsal keeps no release history, and a runner is an ephemeral
        # host with nothing queued behind it, so both need the build's own floor
        # rather than the VPS headroom that protects the next queued run.
        floor = MINIMUM_BUILD_FREE_BYTES // (1024 ** 3) if (args.build_only or args.preview_only or args.runner) else None
        require_free_space(release_root, floor)
    directory = release_root / "runs" / args.tenant / args.release_id
    workspace = None
    workspace_path = None
    # Serialize read-only continuation with the queue, which owns this lock
    # during normal releases. Keep the handle alive until main returns.
    #
    # A normal release deliberately does not take this lock: the queue holds it
    # while it invokes this script, so a second claim would deadlock against
    # the parent. What protects a build's workspace from the reconciler is
    # `cleanup_stale_release_workspaces` refusing to remove a directory that
    # was touched recently, not this lock.
    verification_lock = None
    if args.verify_only:
        verification_lock = (Path(manifest["releaseRoot"]) / "reconcile.lock").open("a+")
        fcntl.flock(verification_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        directory.mkdir(parents=True, exist_ok=False)
    receipt_path = directory / "receipt.json"
    checkout = directory / "source"
    receipt: dict[str, Any] = {"schema": 2, "tenant": args.tenant, "releaseId": args.release_id,
        "sourceSha": args.ref, "pipelineSha": os.environ.get("HELLOADA_PIPELINE_SHA"),
        "sharedRuntimeFingerprint": None,
        "sharedRuntimeSourceSha": os.environ.get("HELLOADA_PIPELINE_SHA"),
        "nodeVersion": manifest["nodeVersion"], "npmVersion": manifest["npmVersion"],
        "worker": customer["worker"], "repository": customer["repository"],
        "payloadCore": customer["payloadCore"],
        "contentContract": customer["contentContract"], "schemaRevision": customer["schemaRevision"],
        "schemaIdentity": customer["schemaIdentity"], "migrationHead": customer["migrationHead"],
        "websitePresent": customer["websitePresent"],
        "d1DatabaseId": customer["d1DatabaseId"], "d1DatabaseName": customer["d1DatabaseName"],
        "r2BucketName": customer["r2BucketName"],
        "privateEmailR2BucketName": customer["privateEmailR2BucketName"],
        "mailflareD1DatabaseId": customer["mailflareD1DatabaseId"],
        "mailflareD1DatabaseName": customer["mailflareD1DatabaseName"],
        "mailflareR2BucketName": customer["mailflareR2BucketName"],
        "mailflareInboundQueueName": customer["mailflareInboundQueueName"],
        "mailflareOutboundQueueName": customer["mailflareOutboundQueueName"],
        "mailflareAgentQueueName": customer["mailflareAgentQueueName"],
        "startedAt": utc_now(), "status": "running", "stage": "preflight",
        "browserVerification": "pending"}
    if args.approval_id is not None:
        if args.approval_id < 1:
            parser.error("approval identity must be a positive integer")
        receipt["approvalId"] = args.approval_id
    if args.initialize_schema_head is not None:
        if (args.initialize_schema_head != customer["migrationHead"] or args.approval_id is not None
                or args.schema_migration_from_ledger_identity is not None):
            parser.error("schema initialization must match the registered migration chain and cannot be an owner approval")
        receipt["initialSchemaHead"] = args.initialize_schema_head
    if args.schema_migration_from_ledger_identity is not None:
        if (not SHA256_RE.fullmatch(args.schema_migration_from_ledger_identity)
                or args.approval_id is not None or args.initialize_schema_head is not None):
            parser.error("schema migration requires one exact ledger identity and cannot be an owner approval or initialization")
        receipt["schemaMigrationFromLedgerIdentity"] = args.schema_migration_from_ledger_identity
        receipt["schemaMigrationTargetHead"] = customer["migrationHead"]
    if args.verify_only:
        receipt = verification_receipt(directory, args.tenant, args.ref, args.release_id, customer,
                                       args.release_purpose, args.approval_id, args.initialize_schema_head)

    def stage(name: str) -> None:
        receipt["stage"] = name
        receipt["updatedAt"] = utc_now()
        if not args.verify_only:
            atomic_json(receipt_path, receipt)
        print(f"[release] stage={name} tenant={args.tenant}", flush=True)

    try:
        stage("credentials")
        sys.path.insert(0, str(ROOT / "src"))
        from site_agent.credentials import credential_environment, credential_profile, github_remote, github_ssh_command, github_api_token
        profile = {"credentials": {"profile_file": manifest["credentialProfile"]}}
        cloudflare = dict(credential_profile(profile, "cloudflare"))
        if args.build_only or args.preview_only:
            # A rehearsal and a preview candidate must both prove the build
            # without any deploy credential; nothing below may reach Cloudflare.
            cloudflare = {}
        elif not cloudflare.get("env_file") or not Path(cloudflare["env_file"]).is_file():
            raise RuntimeError("declared Cloudflare credential file is missing")
        base = {k: os.environ[k] for k in ("HOME", "USER", "LANG", "TZ", "TMPDIR") if k in os.environ}
        base.update({"PATH": manifest["npmBin"] + ":" + manifest["nodeBin"] + ":/usr/local/bin:/usr/bin:/bin",
                     "CI": "1"})
        if not args.verify_only:
            ensure_build_capacity(release_root)
            work_root = release_root / "work"
            work_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            work_root.chmod(0o700)
            workspace = tempfile.TemporaryDirectory(
                prefix=f"{args.tenant}-{args.release_id}-", dir=str(work_root),
            )
            workspace_path = Path(workspace.name)
            checkout = workspace_path / "source"
            temporary_root = workspace_path / "temporary"
            temporary_root.mkdir(mode=0o700)
            # The package cache is content-addressed by npm and verified against
            # the lockfile integrity on every install, so it survives the
            # disposable workspace. A cold install was a minute per release.
            npm_cache = release_root / "npm-cache"
            npm_cache.mkdir(parents=True, exist_ok=True, mode=0o700)
            base["npm_config_cache"] = str(npm_cache)
            base["TMPDIR"] = str(temporary_root)
        deploy_env = credential_environment({"credentials": {"cloudflare": cloudflare}}, base)
        if not (args.build_only or args.preview_only):
            if not deploy_env.get("CLOUDFLARE_API_TOKEN") or not deploy_env.get("CLOUDFLARE_ACCOUNT_ID"):
                raise RuntimeError("declared Cloudflare profile is incomplete")
            workers_dev_provisioner(customer, deploy_env)
        if args.verify_only:
            verify_live(
                receipt, customer, manifest, deploy_env, base, stage,
                verify_only=True,
            )
            receipt.update({"status": "deployed", "stage": "awaiting-browser-verification", "finishedAt": utc_now()})
            atomic_json(receipt_path, receipt)
            print(f"[release] REVERIFIED receipt={receipt_path}", flush=True)
            return 0
        for executable in (Path(manifest["nodeBin"], "node"), Path(manifest["npmBin"], "npm")):
            if not executable.is_file() or not os.access(executable, os.X_OK):
                raise RuntimeError(f"configured release executable is missing or not executable: {executable.name}")
        if run(["node", "--version"], directory, base).strip().removeprefix("v") != manifest["nodeVersion"]:
            raise RuntimeError(f"release requires Node {manifest['nodeVersion']}")
        if run([str(Path(manifest["npmBin"], "npm")), "--version"], directory, base).strip() != manifest["npmVersion"]:
            raise RuntimeError(f"release requires npm {manifest['npmVersion']}")
        offline_build = args.build_only or args.preview_only
        receipt["previousDeployment"] = None if offline_build else cloudflare_deployment(customer, deploy_env)

        stage("checkout")
        git_env = {**base, "GIT_SSH_COMMAND": github_ssh_command(profile, base)}
        # Only a release that clones its own source needs the host SSH identity;
        # a runner builds the checkout it was given and fetches a public
        # repository over HTTPS.
        needs_ssh = args.source_dir is None
        if needs_ssh and not git_env["GIT_SSH_COMMAND"]:
            raise RuntimeError("declared GitHub SSH identity is missing")
        if args.source_dir is not None:
            # A runner that already checked the repository out must not clone it
            # again: the checked-out tree is the build input, verified against
            # the exact source revision the caller asserted.
            checkout = args.source_dir.expanduser().resolve()
            if not (checkout / ".git").exists():
                raise RuntimeError("source directory is not a git checkout")
            if run(["git", "rev-parse", "HEAD"], checkout, base).strip() != args.ref:
                raise RuntimeError("source directory HEAD differs from the requested revision")
            dirty = run(["git", "status", "--porcelain"], checkout, base).strip()
            if dirty:
                raise RuntimeError("source directory is dirty before the build: " + dirty[:240])
            if not offline_build:
                remote = github_remote(customer["repository"], profile, base)
                run(["git", "fetch", "--no-tags", remote, "+refs/heads/main:refs/remotes/origin/main"], checkout, git_env)
                run(["git", "merge-base", "--is-ancestor", args.ref, "origin/main"], checkout, git_env)
        else:
            remote = github_remote(customer["repository"], profile, base)
            run(["git", "clone", "--no-checkout", remote, str(checkout)], directory, git_env)
            run(["git", "merge-base", "--is-ancestor", args.ref, "origin/main"], checkout, git_env)
            run(["git", "checkout", "--detach", args.ref], checkout, git_env)
            if run(["git", "rev-parse", "HEAD"], checkout, base).strip() != args.ref:
                raise RuntimeError("checkout SHA mismatch")
            if run(["git", "status", "--porcelain"], checkout, base).strip():
                raise RuntimeError("fresh release checkout is dirty")
        stage("shared-runtime-overlay")
        host_runtime_values = read_tenant_environment(Path(manifest["connectionGate"]["envFile"]))
        from site_agent.application.shared_runtime import apply_shared_runtime_overlay
        runtime_provenance = apply_shared_runtime_overlay(
            ROOT,
            checkout,
            {**customer, "tenantId": args.tenant},
            shared_vars={
                "HELLOADA_HANDOFF_PUBLIC_KEY": host_runtime_values.get("HELLOADA_HANDOFF_PUBLIC_KEY", ""),
                **({"HELLOADA_PUBLIC_SITE_URL": args.public_url} if args.public_url else {}),
                **({"HELLOADA_SITE_NAME": args.site_name} if args.site_name else {}),
                **({
                    "HELLOADA_BOOKING_TIME_ZONE":
                        args.booking_time_zone or str(customer.get("bookingTimeZone") or "").strip()
                } if (args.booking_time_zone or customer.get("bookingTimeZone")) else {}),
            },
            expected_fingerprint=args.shared_runtime_fingerprint,
        )
        if (args.shared_runtime_fingerprint is not None and not SHA256_RE.fullmatch(args.shared_runtime_fingerprint)):
            raise RuntimeError("queued shared-runtime fingerprint is invalid")
        if (args.shared_runtime_fingerprint is not None
                and runtime_provenance["fingerprint"] != args.shared_runtime_fingerprint):
            raise RuntimeError("materialized shared runtime differs from the immutable queued fingerprint")
        if runtime_provenance["payloadCore"] != customer["payloadCore"]:
            raise RuntimeError("materialized shared package versions differ from the release contract")
        receipt["sharedRuntime"] = runtime_provenance
        receipt["sharedRuntimeFingerprint"] = runtime_provenance["fingerprint"]
        if args.shared_runtime_fingerprint is not None:
            receipt["expectedSharedRuntimeFingerprint"] = args.shared_runtime_fingerprint
        atomic_json(receipt_path, receipt)
        validate_payload_verifier(checkout)
        source = list((checkout / "src").rglob("*.ts")) + list((checkout / "src").rglob("*.tsx"))
        if any("/api/atelier" in p.read_text() for p in source):
            raise RuntimeError("obsolete /api/atelier source must be removed")
        receipt["lockfileSha256"] = hashlib.sha256((checkout / "package-lock.json").read_bytes()).hexdigest()

        stage("dependencies")
        npm = str(Path(manifest["npmBin"], "npm"))
        from site_agent.application.release_dependencies import prepare_release_dependencies
        receipt["sharedPackageAssets"] = prepare_release_dependencies(
            checkout,
            github_api_token(profile, base),
            npm,
            Path(base["TMPDIR"]),
            lambda command, directory: run(command, directory, base),
            package_names=("@weareheadless/helloada-payload-core",),
        )
        run([npm, *NPM_INSTALL_ARGUMENTS], checkout, base)
        stage("generate-payload-contract")
        contract_generator = ROOT / "src/site_agent/templates/next-payload/scripts/generate-payload-contract.mjs"
        contract_env = {**base, "HELLOADA_SHARED_RUNTIME_FINGERPRINT": runtime_provenance["fingerprint"]}
        run(["node", "--import", "tsx", str(contract_generator), f"--site-root={checkout}"], checkout, contract_env)
        generated_manifest = json.loads((checkout / "template-manifest.json").read_text(encoding="utf-8"))
        generated_contract = json.loads((checkout / "helloada-content-contract.json").read_text(encoding="utf-8"))
        generated_presentation = json.loads(
            (checkout / "src/generated/helloada-presentation.json").read_text(encoding="utf-8"))
        receipt["presentationInventory"] = validate_presentation_inventory(customer, generated_presentation)
        synchronize_customer_payload_contract(customer, generated_manifest, generated_contract)
        if args.expected_contract is not None:
            try:
                expected = json.loads(args.expected_contract.read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                raise RuntimeError("the expected Payload contract is unreadable") from error
            if not isinstance(expected, dict) or not expected:
                raise RuntimeError("the expected Payload contract is empty")
            actual = {name: customer.get(name) for name in expected}
            if actual != expected:
                changed = sorted(name for name in expected if actual.get(name) != expected[name])
                raise RuntimeError(
                    "this change moves the registered Payload contract ("
                    + ", ".join(changed) + "); the contract lane owns that"
                )
        if not all(field in customer for field in ("configurationIdentity", "locales", "defaultLocale")):
            raise RuntimeError("generated candidate has no complete locale configuration identity")
        runtime_provenance["wranglerSha256"] = hashlib.sha256(
            (checkout / "wrangler.jsonc").read_bytes()
        ).hexdigest()
        receipt.update({
            "payloadCore": customer["payloadCore"],
            "contentContract": customer["contentContract"],
            "schemaRevision": customer["schemaRevision"],
            "schemaIdentity": customer["schemaIdentity"],
            "configurationIdentity": customer["configurationIdentity"],
            "locales": customer["locales"],
            "defaultLocale": customer["defaultLocale"],
            "migrationHead": customer["migrationHead"],
        })
        receipt["sharedRuntime"] = runtime_provenance
        atomic_json(receipt_path, receipt)
        # TypeScript's pinned JSONC parser accepts comments and trailing commas.
        parsed = run(["node", "-e", "const fs=require('node:fs');const ts=require('typescript');"
                      "const r=ts.parseConfigFileTextToJson('wrangler.jsonc',fs.readFileSync('wrangler.jsonc','utf8'));"
                      "if(r.error)throw Error('Invalid Wrangler JSONC');const c=r.config;"
                      "process.stdout.write(JSON.stringify({name:c.name,tenant:c.vars?.HELLOADA_TENANT_ID,"
                      "main:c.main,"
                      "sharedRuntimeFingerprint:c.vars?.HELLOADA_SHARED_RUNTIME_FINGERPRINT,core:c.vars?.HELLOADA_PAYLOAD_CORE_VERSION,"
                      "contract:c.vars?.HELLOADA_CONTENT_CONTRACT_VERSION,"
                      "schemaRevision:Number(c.vars?.HELLOADA_PAYLOAD_SCHEMA_REVISION||0),"
                      "schemaIdentity:c.vars?.HELLOADA_SCHEMA_IDENTITY,"
                      "migrationHead:c.vars?.HELLOADA_PAYLOAD_MIGRATION_HEAD,"
                      "d1Count:Array.isArray(c.d1_databases)?c.d1_databases.length:0,"
                      "d1DatabaseId:c.d1_databases?.[0]?.database_id,"
                      "d1DatabaseName:c.d1_databases?.find(d=>d.binding==='D1')?.database_name,"
                      "d1Bindings:(c.d1_databases||[]).map(d=>({binding:d.binding,databaseId:d.database_id,databaseName:d.database_name})),"
                      "mailflareD1DatabaseId:c.d1_databases?.find(d=>d.binding==='MAILFLARE_DB')?.database_id,"
                      "mailflareD1DatabaseName:c.d1_databases?.find(d=>d.binding==='MAILFLARE_DB')?.database_name,"
                      "mailflareMigrationsDir:c.d1_databases?.find(d=>d.binding==='MAILFLARE_DB')?.migrations_dir,"
                      "r2Count:Array.isArray(c.r2_buckets)?c.r2_buckets.length:0,"
                      "r2Bindings:(c.r2_buckets||[]).map(b=>({binding:b.binding,bucketName:b.bucket_name})),"
                      "r2BucketName:c.r2_buckets?.find(b=>b.binding==='R2')?.bucket_name,"
                      "privateEmailR2BucketName:c.r2_buckets?.find(b=>b.binding==='PRIVATE_EMAIL')?.bucket_name,"
                      "mailflareR2BucketName:c.r2_buckets?.find(b=>b.binding==='MAILFLARE_BUCKET')?.bucket_name,"
                      "queueProducerCount:Array.isArray(c.queues?.producers)?c.queues.producers.length:0,"
                      "queueConsumerCount:Array.isArray(c.queues?.consumers)?c.queues.consumers.length:0,"
                      "mailflareQueueNames:Object.fromEntries((c.queues?.producers||[]).filter(q=>String(q.binding||'').startsWith('MAILFLARE_')).map(q=>[q.binding,q.queue])),"
                      "queues:c.queues||{},"
                      "crons:c.triggers?.crons||[],"
                      "durableObjectBindings:(c.durable_objects?.bindings||[]).map(b=>({name:b.name,className:b.class_name})),"
                      "durableObjectMigrations:(c.migrations||[]).map(m=>({tag:m.tag,newSqliteClasses:m.new_sqlite_classes||[]})),"
                      "aiBinding:c.ai?.binding,"
                      "sendEmailBinding:(c.send_email||[]).some(b=>b.name==='EMAIL'),"
                      "sendEmailBindingCount:Array.isArray(c.send_email)?c.send_email.length:0,"
                      "rateLimitBindings:(c.ratelimits||[]).map(r=>({name:r.name,namespaceId:String(r.namespace_id||'')})),"
                      "turnstileSiteKey:c.vars?.HELLOADA_TURNSTILE_SITE_KEY||null,"
                      "turnstileSecretInVars:Object.prototype.hasOwnProperty.call(c.vars||{},'HELLOADA_TURNSTILE_SECRET_KEY'),"
                      "publicDomains:(()=>{const d=new Set();const addUrl=v=>{try{const u=new URL(v);if(u.protocol==='https:'||u.protocol==='http:')d.add(u.hostname.toLowerCase())}catch{}};"
                      "addUrl(c.vars?.NEXT_PUBLIC_SITE_URL);for(const r of c.routes||[]){const p=typeof r==='string'?r:r?.pattern;if(typeof p!=='string')continue;"
                      "const h=p.split('/')[0].toLowerCase().replace(/^\\*\\./,'');if(h&&!h.includes('*'))d.add(h)}return [...d].sort()})(),"
                      "vars:{HELLOADA_PRESENTATION_PROFILE:c.vars?.HELLOADA_PRESENTATION_PROFILE},"
                      "staticManifestBinding:Object.prototype.hasOwnProperty.call(c.vars||{},'HELLOADA_STATIC_MANIFEST'),"
                      "assets:{run_worker_first:c.assets?.run_worker_first,html_handling:c.assets?.html_handling},"
                      "compatibilityDate:c.compatibility_date,compatibilityFlags:c.compatibility_flags||[],"
                      "d1Binding:c.d1_databases?.[0]?.binding,r2Binding:c.r2_buckets?.find(b=>b.binding==='R2')?.binding}));"], checkout, base)
        wrangler = json.loads(parsed)
        worker_entry = (checkout / "worker.ts").read_text(encoding="utf-8")
        wrangler["handlers"] = worker_handlers(worker_entry)
        validate_worker_contract(wrangler, customer, args.tenant)
        receipt["presentation"] = validate_presentation_source(
            checkout, customer, wrangler, imported_source_sha=imported_source_sha)
        lifecycle_identity = durable_object_migration_identity(wrangler["durableObjectMigrations"])
        rollout_mode, applied_lifecycle_release = select_worker_rollout_mode(
            directory.parent, lifecycle_identity,
        )
        rollout_mode, applied_lifecycle_release = proven_worker_rollout_mode(
            rollout_mode, applied_lifecycle_release, lifecycle_identity,
            manifest.get("durableObjectLifecycle"),
        )
        receipt["rolloutMode"] = rollout_mode
        if lifecycle_identity is None:
            receipt["durableObjectLifecycle"] = {"identity": None, "state": "not-required"}
        elif rollout_mode == "atomic":
            receipt["durableObjectLifecycle"] = {
                "identity": lifecycle_identity, "state": "planned", "strategy": "atomic",
            }
        else:
            receipt["durableObjectLifecycle"] = {
                "identity": lifecycle_identity, "state": "reused",
                "appliedByReleaseId": applied_lifecycle_release,
            }
        atomic_json(receipt_path, receipt)
        stage("typecheck")
        run(["npm", "run", "typecheck"], checkout, base)
        unexpected_changes = tracked_changes_outside_runtime_overlay(
            checkout, runtime_provenance["changedPaths"], base,
        )
        if unexpected_changes:
            raise RuntimeError("dependency/type checks changed non-runtime source: " + ", ".join(unexpected_changes))

        stage("build")
        mailflare_source = json.loads((ROOT / "packages/helloada-mailflare/UPSTREAM.json").read_text())
        marker = {"sourceSha": args.ref, "pipelineSha": receipt["pipelineSha"],
                  "tenant": args.tenant,
                  "payloadCore": customer["payloadCore"], "contentContract": customer["contentContract"],
                  "schemaRevision": customer["schemaRevision"], "schemaIdentity": customer["schemaIdentity"],
                  "migrationHead": customer["migrationHead"],
                  "sharedRuntimeFingerprint": receipt["sharedRuntimeFingerprint"],
                  "mailflareCommit": mailflare_source["commit"],
                  "mailflarePatchSet": mailflare_source["integrationPatchSet"]}
        atomic_json(checkout / "public/helloada-release.json", marker)
        node = str(Path(manifest["nodeBin"], "node"))
        npm = str(Path(manifest["npmBin"], "npm"))
        mailflare_builder = ROOT / "packages/helloada-mailflare/scripts/build.mjs"
        build_path = os.pathsep.join((manifest["nodeBin"], str(Path(npm).parent), base.get("PATH", "")))
        build_env = {**base, "PATH": build_path, "PAYLOAD_LOCAL_BUILD": "1", "HELLOADA_RELEASE_SHA": args.ref}
        run([node, str(mailflare_builder), "--tenant-root", str(checkout), "--npm-bin", npm],
            checkout, build_env)
        mailflare_provenance = json.loads((checkout / ".mailflare/provenance.json").read_text())
        # A release that only changed public files changes no compiled byte:
        # reuse the previous compile, reconcile this release's public files into
        # it, and prove every one of them. Anything the key cannot explain falls
        # back to the full build.
        build_cache_entry: Path | None = None
        reused_build = False
        cacheable = not (args.preview_only or os.environ.get("HELLOADA_NO_BUILD_CACHE"))
        build_key = ""
        if cacheable:
            try:
                build_key = build_cache_key(
                    checkout,
                    fingerprint=runtime_provenance["fingerprint"],
                    identities={
                        "node": manifest["nodeVersion"], "npm": manifest["npmVersion"],
                        "payloadCore": customer["payloadCore"],
                        "contentContract": customer["contentContract"],
                        "schemaRevision": customer["schemaRevision"],
                        "schemaIdentity": customer["schemaIdentity"],
                        "migrationHead": customer["migrationHead"],
                        "mailflareCommit": mailflare_source["commit"],
                        "mailflarePatchSet": mailflare_source["integrationPatchSet"],
                        "publicUrl": args.public_url or "",
                        "siteName": args.site_name or "",
                    },
                )
            except (OSError, RuntimeError, ValueError) as error:  # noqa: BLE001 - a cache is never a release gate
                build_key = ""
                receipt["buildCache"] = {"hit": False, "refused": type(error).__name__}
                print(f"[release] build-cache disabled ({type(error).__name__})", flush=True)
            if build_key:
                build_cache_entry = release_root / "build-cache" / args.tenant / build_key
            if (build_cache_entry is not None and (build_cache_entry / "meta.json").is_file()
                    and (build_cache_entry / "open-next").is_dir()):
                try:
                    cached = restore_build_cache(build_cache_entry, checkout)
                    reused_build = True
                    receipt["buildCache"] = {
                        "hit": True, "key": build_key, "fromSourceSha": cached.get("sourceSha"),
                    }
                    print(f"[release] build-cache hit tenant={args.tenant} key={build_key[:12]}", flush=True)
                except (OSError, ValueError, RuntimeError) as error:
                    shutil.rmtree(checkout / ".open-next", ignore_errors=True)
                    receipt["buildCache"] = {"hit": False, "key": build_key,
                                             "refused": type(error).__name__}
                    print(f"[release] build-cache refused ({type(error).__name__}); rebuilding", flush=True)
        if not reused_build:
            run([str(checkout / "node_modules/.bin/opennextjs-cloudflare"), "build"], checkout, build_env)
            if build_cache_entry is not None:
                try:
                    # Only cache a build the reuse path can prove: if the
                    # artifact does not carry every public file, a later hit
                    # would be refused anyway and the cache would be noise.
                    verify_public_assets(checkout)
                    store_build_cache(build_cache_entry, checkout, key=build_key, source_sha=args.ref)
                    receipt["buildCache"] = {"hit": False, "key": build_key}
                except (OSError, RuntimeError) as error:  # noqa: BLE001 - a cache is never a release gate
                    print(f"[release] build-cache store skipped ({type(error).__name__})", flush=True)
                    receipt["buildCache"] = {"hit": False, "stored": False}
        if args.preview_only:
            # A preview needs the compiled application and nothing else. The
            # Mailflare composition, the dry-run bundle and the artifact hashes
            # describe a production release, not a candidate the owner renders.
            unexpected_changes = tracked_changes_outside_runtime_overlay(
                checkout,
                runtime_provenance["changedPaths"] + ["next.config.mjs"],
                base,
                generated_untracked_roots=(".helloada-source-preview.next.mjs",
                                           ".mailflare", "public/helloada-release.json"),
            )
            if unexpected_changes:
                raise RuntimeError("build changed non-runtime source: " + ", ".join(unexpected_changes))
            receipt.update({
                "status": "built",
                "stage": "preview-built",
                "cloudflareMutations": [],
                "finishedAt": utc_now(),
            })
            atomic_json(receipt_path, receipt)
            print(f"[release] PREVIEW_BUILT receipt={receipt_path}", flush=True)
            return 0
        run([node, str(mailflare_builder), "--tenant-root", str(checkout), "--compose-assets"],
            checkout, build_env)
        if customer.get("presentationProfile") == "static":
            from site_agent.application.github_site_import import write_static_manifest
            write_static_manifest(checkout, json.loads((checkout / "helloada-frontend.json").read_text(encoding="utf-8")))
        receipt["mailflare"] = {
            "sourceCommit": mailflare_provenance["commit"],
            "packageVersion": mailflare_provenance["packageVersion"],
            "integrationPatchSet": mailflare_provenance["integrationPatchSet"],
            "basePath": mailflare_provenance["basePath"],
            "namespacedApiReferences": mailflare_provenance["namespacedApiReferences"],
            "migrationNames": mailflare_provenance["migrationNames"],
            "migrationsSha256": mailflare_provenance["migrationsSha256"],
        }
        custom_worker_bundle = directory / "custom-worker-dry-run"
        run([str(checkout / "node_modules/.bin/wrangler"), "deploy", "--dry-run",
             "--outdir", str(custom_worker_bundle)], checkout, build_env)
        receipt["artifactHashes"] = inspect_artifact(
            checkout, customer, args.ref, custom_worker_bundle,
            receipt["sharedRuntimeFingerprint"],
        )
        if customer.get("presentationProfile") == "static":
            from site_agent.application.github_site_import import validate_static_declaration, validate_static_artifact
            validate_static_artifact(
                checkout,
                validate_static_declaration(checkout, wrangler, imported_source_sha=imported_source_sha),
            )
        # Keep the dry-run bundle until the upload stage has re-hashed it. It
        # is discarded at the end of the run; deleting it here made every
        # post-upload artifact comparison fail with "no compiled custom
        # Worker" even though the bundle had just been built.
        unexpected_changes = tracked_changes_outside_runtime_overlay(
            checkout, runtime_provenance["changedPaths"], base,
            generated_untracked_roots=(".mailflare", "public/helloada-release.json"),
        )
        if unexpected_changes:
            raise RuntimeError("build changed non-runtime source: " + ", ".join(unexpected_changes))
        stage("artifact-verified")
        if args.build_only:
            receipt.update({
                "status": "built",
                "stage": "artifact-verified",
                "cloudflareMutations": [],
                "finishedAt": utc_now(),
            })
            atomic_json(receipt_path, receipt)
            print(f"[release] BUILT receipt={receipt_path}", flush=True)
            return 0
        before_deploy = cloudflare_deployment(customer, deploy_env)
        if before_deploy.get("id") != receipt["previousDeployment"].get("id"):
            raise RuntimeError("production changed during the build; reconcile that deployment before retrying")
        stage("provision-mailflare-resources")
        receipt["tenantResources"] = provision_tenant_mail_resources(customer, deploy_env)
        atomic_json(receipt_path, receipt)
        stage("migrate-mailflare-schema")
        receipt["mailflareMigrations"] = reconcile_mailflare_migrations(
            checkout, customer, deploy_env, base,
        )
        atomic_json(receipt_path, receipt)
        stage("provision-turnstile")
        if args.runner:
            # Turnstile is platform-owned state: a runner cannot persist the
            # widget pair where the next release will look for it, so the
            # platform's registered sitekey is the only one it may publish.
            receipt["turnstile"] = {
                "state": "deferred",
                "sitekey": str(customer.get("turnstileSiteKey") or wrangler.get("turnstileSiteKey") or ""),
            }
        else:
            receipt["turnstile"] = provision_turnstile_for_tenant(
                args.tenant, customer, wrangler, manifest, deploy_env,
            )
        runtime_secrets = tenant_runtime_secrets(manifest, args.tenant)
        from site_agent.application.runtime_binding_delivery import binding_hashes
        receipt["runtimeBindings"] = binding_hashes(runtime_secrets)
        if not runtime_secrets.get("HELLOADA_TURNSTILE_SECRET_KEY"):
            raise RuntimeError("tenant Turnstile secret was not persisted before Worker upload")
        def verify_candidate_schema() -> None:
            # Schema changes are explicitly queued and fully verified before an
            # atomic Durable Object lifecycle deployment. Ordinary versioned
            # releases retain the previous Worker until these gates pass.
            receipt["appliedMigrations"] = enforce_payload_migrations(
                checkout, customer, deploy_env, args.initialize_schema_head,
                args.schema_migration_from_ledger_identity, base, manifest, args.tenant, stage, wrangler, temporary_root,
            )
            receipt["verifiedMigrationHead"] = customer["migrationHead"]
            if args.release_purpose == "workspace-bootstrap":
                stage("verify-workspace-bootstrap-contract")
                verify_workspace_bootstrap_contract(
                    checkout, receipt, customer, args.initialize_schema_head,
                )
            else:
                stage("verify-payload-contract")
                run_payload_contract_verifier(
                    checkout, customer, wrangler, deploy_env, base, temporary_root,
                    imported_source_sha=imported_source_sha,
                )
            atomic_json(receipt_path, receipt)

        release_variables = {
            "HELLOADA_TURNSTILE_SITE_KEY": receipt["turnstile"]["sitekey"],
        }
        if receipt["rolloutMode"] == "atomic":
            if worker_artifact_hashes(checkout, custom_worker_bundle) != receipt["artifactHashes"]:
                raise RuntimeError("atomic deploy inputs differ from the verified Worker artifact")
            verify_candidate_schema()
            if cloudflare_deployment(customer, deploy_env).get("id") != before_deploy.get("id"):
                raise RuntimeError("production changed during the build; reconcile before atomic deployment")
            stage("deploy-durable-object-lifecycle")
            lifecycle = receipt["durableObjectLifecycle"]
            lifecycle.update({"state": "applying", "startedAt": utc_now()})
            atomic_json(receipt_path, receipt)
            try:
                deploy_worker_with_lifecycle(
                    checkout, args.ref, args.release_id, workspace_path, runtime_secrets,
                    deploy_env, release_variables,
                )
            except Exception as error:
                lifecycle.update({"state": "outcome-unknown", "errorType": type(error).__name__})
                atomic_json(receipt_path, receipt)
                raise
            lifecycle.update({"state": "applied", "appliedAt": utc_now()})
            atomic_json(receipt_path, receipt)
            receipt["deployment"], receipt["uploadedVersion"] = wait_for_atomic_worker_version(
                customer, deploy_env, before_deploy,
            )
            lifecycle.update({
                "versionId": receipt["uploadedVersion"],
                "deploymentId": receipt["deployment"]["id"],
            })
            atomic_json(receipt_path, receipt)
            if worker_artifact_hashes(checkout, custom_worker_bundle) != receipt["artifactHashes"]:
                raise RuntimeError("atomic deploy changed an inspected Worker release input")
        else:
            stage("upload")
            receipt["uploadedVersion"] = upload_worker_version(
                checkout, args.ref, args.release_id, workspace_path, runtime_secrets,
                deploy_env, release_variables,
            )
            if worker_artifact_hashes(checkout, custom_worker_bundle) != receipt["artifactHashes"]:
                raise RuntimeError("upload changed an inspected custom Worker release input")
            verify_candidate_schema()

            # Version upload is immutable; production must still be the snapshot
            # captured before the candidate was built when it is promoted.
            stage("promote")
            if cloudflare_deployment(customer, deploy_env).get("id") != before_deploy.get("id"):
                raise RuntimeError("production changed during upload; reconcile before promotion")
            wait_for_uploaded_worker_version(customer, deploy_env, receipt["uploadedVersion"])
            promote_worker_version(checkout, customer, receipt["uploadedVersion"], deploy_env)

        stage("reconcile-cron-triggers")
        receipt["cronTriggers"] = reconcile_worker_cron_schedules(
            customer, wrangler["crons"], deploy_env,
        )
        atomic_json(receipt_path, receipt)

        stage("reconcile-queue-consumers")
        receipt["queueConsumers"] = reconcile_worker_queue_consumers(
            customer, wrangler, receipt["tenantResources"], deploy_env,
        )
        atomic_json(receipt_path, receipt)

        stage("verify-deployment")
        if receipt["rolloutMode"] == "versioned":
            deployment = wait_for_versioned_worker_deployment(
                customer, deploy_env, before_deploy, receipt["uploadedVersion"],
            )
        else:
            deployment = cloudflare_deployment(customer, deploy_env)
            if not deployment or deployment.get("id") == before_deploy.get("id"):
                raise RuntimeError("Cloudflare did not create a new deployment")
        receipt["deployment"] = deployment
        verify_live(receipt, customer, manifest, deploy_env, base, stage, runner=args.runner)
        receipt.update({"status": "deployed", "stage": "awaiting-browser-verification", "finishedAt": utc_now()})
        atomic_json(receipt_path, receipt)
        # Publish the completed receipt before waking reconcilers. They must
        # never replace a bootstrap release still marked running. A runner has
        # no scheduler; the platform wakes these when it adopts the release.
        for key, wake in (("emailProvisioning", trigger_email_provisioning_after_worker_release),
                          ("seoProvisioning", trigger_seo_provisioning_after_worker_release)):
            if args.runner:
                receipt[key] = {"state": "deferred", "owner": "platform"}
                continue
            try:
                receipt[key] = wake(manifest, args.tenant)
            except Exception as exc:
                receipt[key] = {"state": "error", "error": type(exc).__name__, "action": "reconcile registered tenant scheduler"}
        atomic_json(receipt_path, receipt)
        print(f"[release] DEPLOYED receipt={receipt_path}", flush=True)
        return 0
    except Exception as error:
        if args.verify_only:
            print(f"[release] VERIFICATION_FAILED stage={receipt['stage']}: {error}", file=sys.stderr, flush=True)
        else:
            receipt.update({"status": "failed", "error": str(error), "finishedAt": utc_now()})
            atomic_json(receipt_path, receipt)
            print(f"[release] FAILED stage={receipt['stage']}: {error}", file=sys.stderr, flush=True)
        return 1
    finally:
        if workspace is not None and not args.verify_only:
            try:
                workspace.cleanup()
                receipt["workspaceCleanupStatus"] = "complete"
            except OSError as error:
                receipt["workspaceCleanupStatus"] = "failed"
                receipt["workspaceCleanupError"] = f"{type(error).__name__}: {error}"
                print(f"[release] WORKSPACE_CLEANUP_FAILED: {error}", file=sys.stderr, flush=True)
            leftover = directory / "custom-worker-dry-run"
            if leftover.exists():
                receipt["artifactBundleCleanup"] = discard_artifact_bundle(leftover)
            atomic_json(receipt_path, receipt)


if __name__ == "__main__":
    raise SystemExit(main())
