from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest

from site_agent.site_scaffold import payload_template_copy_ignore
from site_agent.application.shared_runtime import (
    SharedRuntimeError,
    apply_shared_runtime_overlay,
    shared_package_versions,
    shared_runtime_fingerprint,
)

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "src/site_agent/templates/next-payload"
CUSTOMER = {
    "tenantId": "oceanicvibes",
    "worker": "oceanicvibes",
    "payloadCore": "0.5.7",
    "contentContract": "helloada-content-v3",
    "schemaRevision": 7,
    "schemaIdentity": "a" * 64,
    "migrationHead": "b" * 64,
    "d1DatabaseId": "9496d871-ab28-42ee-9d38-3f38471f953d",
    "d1DatabaseName": "oceanicvibes-content",
    "mailflareD1DatabaseId": "5e503625-c5a5-4a9a-ad28-be26dd602fd7",
    "mailflareD1DatabaseName": "helloada-oceanicvibes-mail",
    "r2BucketName": "helloada-oceanicvibes-media",
    "privateEmailR2BucketName": "helloada-oceanicvibes-email",
    "mailflareR2BucketName": "helloada-oceanicvibes-mail-files",
    "mailflareInboundQueueName": "helloada-oceanicvibes-mail-inbound",
    "mailflareOutboundQueueName": "helloada-oceanicvibes-mail-outbound",
    "mailflareAgentQueueName": "helloada-oceanicvibes-mail-agent",
}
# The overlay installs the canonical template identity. Derive the expected
# version/revision values from that template so a legitimate shared package
# release does not require editing this fixture, while a stale tenant pin or a
# missing overlay copy still fails.
CANONICAL = json.loads((TEMPLATE / "template-manifest.json").read_text())
CANONICAL_CUSTOMER = {
    **CUSTOMER,
    "payloadCore": CANONICAL["payloadCore"],
}


def _repo_copy_ignore(directory: str, names: list[str]) -> set[str]:
    """Skip everything a checkout does not carry as source.

    ``payload_template_copy_ignore`` drops build output, caches and credentials;
    ``.git`` and ``.venv`` are repo-level and are added here. Without this a
    full-suite copy pulls in gigabytes of dependencies the fingerprint never
    reads.
    """
    return payload_template_copy_ignore(directory, names) | set(
        shutil.ignore_patterns(".git", ".venv")(directory, names)
    )


def _tenant_checkout(root: Path) -> Path:
    checkout = root / "tenant"
    # A tenant checkout is tracked source. Installed dependencies and previous
    # build output are not part of it and must never be copied into a fixture.
    shutil.copytree(TEMPLATE, checkout, ignore=payload_template_copy_ignore)
    config_path = checkout / "wrangler.jsonc"
    config = json.loads(config_path.read_text())
    config["name"] = CUSTOMER["worker"]
    config["routes"] = [{"pattern": "oceanicvibes.com", "custom_domain": True}]
    config["vars"].update({
        "SITE_AGENT_URL": "https://api.helloada.app/v1",
        "NEXT_PUBLIC_SITE_URL": "https://oceanicvibes.com",
        "HELLOADA_TENANT_ID": CUSTOMER["tenantId"],
        "HELLOADA_SITE_NAME": "OceanicVibes",
        "CUSTOM_TENANT_VAR": "keep-me",
        "HELLOADA_MESSAGES_QUEUE_NAME": "legacy-messages",
        "HELLOADA_MESSAGES_DLQ_NAME": "legacy-dead-letter",
    })
    config["d1_databases"] = [config["d1_databases"][0]]
    config["d1_databases"][0].update(
        database_id=CUSTOMER["d1DatabaseId"],
        database_name=CUSTOMER["d1DatabaseName"],
    )
    config["r2_buckets"] = config["r2_buckets"][:2]
    config["r2_buckets"][0]["bucket_name"] = CUSTOMER["r2BucketName"]
    config["r2_buckets"][1]["bucket_name"] = CUSTOMER["privateEmailR2BucketName"]
    config["r2_buckets"][1]["preview_bucket_name"] = CUSTOMER["privateEmailR2BucketName"]
    config_path.write_text(json.dumps(config, indent=2) + "\n")
    (checkout / "src/app/api/helloada/bookings").mkdir(parents=True)
    (checkout / "src/app/api/helloada/bookings/route.ts").write_text("legacy")
    (checkout / "src/components/site").mkdir(parents=True, exist_ok=True)
    (checkout / "src/components/site/TenantSections.tsx").write_text("tenant design")
    (checkout / "src/migrations").mkdir(parents=True, exist_ok=True)
    (checkout / "src/migrations/tenant-migration.ts").write_text("tenant migration")
    return checkout


def test_shared_overlay_updates_runtime_and_preserves_tenant_owned_content(tmp_path: Path):
    checkout = _tenant_checkout(tmp_path)
    upstream_path = checkout / "src/lib/helloada-upstream.ts"
    upstream_path.write_text("export function upstreamHeaders(request, path) {}")
    public_wrappers = (
        "src/components/PublicDocument.tsx",
        "src/app/(frontend)/[...slug]/page.tsx",
    )
    for relative in public_wrappers:
        (checkout / relative).write_text("tenant-approved routing and presentation adapter")
    preview_path = checkout / "src/app/(frontend)/helloada-preview/[token]/page.tsx"
    preview_path.parent.mkdir(parents=True, exist_ok=True)
    preview_path.write_text("tenant-specific preview renderer")
    preview_renderer_path = checkout / "src/lib/helloada-preview-renderer.tsx"
    preview_renderer_path.write_text("tenant-specific preview adapter")
    preview_renderer_before = preview_renderer_path.read_bytes()
    manifest_before = (checkout / "template-manifest.json").read_bytes()
    design_before = (checkout / "src/components/site/TenantSections.tsx").read_bytes()

    canonical_customer = CANONICAL_CUSTOMER
    result = apply_shared_runtime_overlay(
        ROOT,
        checkout,
        canonical_customer,
        shared_vars={"HELLOADA_HANDOFF_PUBLIC_KEY": "public-key"},
    )

    config = json.loads((checkout / "wrangler.jsonc").read_text())
    assert config["name"] == CUSTOMER["worker"]
    assert config["routes"] == [{"pattern": "oceanicvibes.com", "custom_domain": True}]
    assert config["vars"]["HELLOADA_TENANT_ID"] == CUSTOMER["tenantId"]
    assert config["vars"]["HELLOADA_HANDOFF_PUBLIC_KEY"] == "public-key"
    assert config["vars"]["CUSTOM_TENANT_VAR"] == "keep-me"
    assert "HELLOADA_MESSAGES_QUEUE_NAME" not in config["vars"]
    assert "HELLOADA_MESSAGES_DLQ_NAME" not in config["vars"]
    assert config["d1_databases"][0]["database_id"] == CUSTOMER["d1DatabaseId"]
    assert config["d1_databases"][1]["database_id"] == CUSTOMER["mailflareD1DatabaseId"]
    assert config["r2_buckets"][0]["bucket_name"] == CUSTOMER["r2BucketName"]
    assert config["r2_buckets"][1]["bucket_name"] == CUSTOMER["privateEmailR2BucketName"]
    assert config["r2_buckets"][2]["bucket_name"] == CUSTOMER["mailflareR2BucketName"]
    assert [item["queue"] for item in config["queues"]["producers"]] == [
        CUSTOMER["mailflareInboundQueueName"],
        CUSTOMER["mailflareOutboundQueueName"],
        CUSTOMER["mailflareAgentQueueName"],
    ]
    assert not (checkout / "src/app/api/helloada/bookings/route.ts").exists()
    assert (checkout / "worker.ts").read_bytes() == (TEMPLATE / "worker.ts").read_bytes()
    for relative in (
        "scripts/verify-payload-contract.ts",
        "src/app/api/helloada/admin-entry/route.ts",
        "src/app/api/workspace/authoring-contract/route.ts",
        "src/app/api/helloada/handoff/route.ts",
        "src/lib/helloada-handoff.ts",
        "src/lib/helloada-admin-entry.ts",
        "src/lib/helloada-upstream.ts",
        "src/components/platform/PublicRevision.tsx",
        "src/lib/public-revision.ts",
        "src/lib/runtime-env.ts",
    ):
        assert (checkout / relative).read_bytes() == (TEMPLATE / relative).read_bytes()
        assert relative in result["copiedPaths"]
    assert (checkout / "src/lib/cloudflare-context.ts").read_bytes() == (TEMPLATE / "src/lib/cloudflare-context.ts").read_bytes()
    assert (checkout / "src/app/api/workspace/growth/[...path]/route.ts").read_bytes() == (TEMPLATE / "src/app/api/workspace/growth/[...path]/route.ts").read_bytes()
    assert (checkout / "src/lib/growth-operations.ts").read_bytes() == (TEMPLATE / "src/lib/growth-operations.ts").read_bytes()
    assert "src/lib/cloudflare-context.ts" in result["changedPaths"]
    assert (checkout / "template-manifest.json").read_bytes() == manifest_before
    assert (checkout / "src/components/site/TenantSections.tsx").read_bytes() == design_before
    for relative in public_wrappers:
        assert (checkout / relative).read_text() == "tenant-approved routing and presentation adapter"
        assert relative not in result["copiedPaths"]
    assert preview_path.read_bytes() == (TEMPLATE / "src/app/(frontend)/helloada-preview/[token]/page.tsx").read_bytes()
    assert "src/app/(frontend)/helloada-preview/[token]/page.tsx" in result["copiedPaths"]
    assert preview_renderer_path.read_bytes() == preview_renderer_before
    assert "src/lib/helloada-preview-renderer.tsx" not in result["copiedPaths"]
    # The migration chain is platform-owned now: the overlay replaces the
    # tenant's snapshot with the canonical chain instead of leaving a stale
    # copy behind. This tenant-owned file is not part of that chain, so it goes.
    assert not (checkout / "src/migrations/tenant-migration.ts").exists()
    assert "src/migrations/tenant-migration.ts" in result["removedPaths"]
    package = json.loads((checkout / "package.json").read_text())
    lock = json.loads((checkout / "package-lock.json").read_text())
    manifest = json.loads((TEMPLATE / "template-manifest.json").read_text())
    template_lock = json.loads((TEMPLATE / "package-lock.json").read_text())
    core_pin = template_lock["packages"]["node_modules/@weareheadless/helloada-payload-core"]
    assert "payload-admin" not in json.dumps(package["dependencies"])
    assert "payload-admin" not in json.dumps(lock["packages"].get("") or {})
    assert lock["packages"].get("node_modules/@weareheadless/helloada-payload-admin") is None
    assert package["dependencies"]["@weareheadless/helloada-payload-core"] == core_pin["resolved"]
    assert lock["packages"]["node_modules/@weareheadless/helloada-payload-core"] == core_pin
    assert manifest["payloadCore"] == canonical_customer["payloadCore"]
    assert config["vars"]["HELLOADA_SHARED_RUNTIME_FINGERPRINT"] == result["fingerprint"]
    assert config["vars"]["HELLOADA_PAYLOAD_CORE_VERSION"] == CANONICAL_CUSTOMER["payloadCore"]
    assert manifest["migrationHead"] == CANONICAL["migrationHead"]
    assert manifest["contentContract"] == "helloada-content-v4"
    assert manifest["schemaRevision"] == CANONICAL["schemaRevision"]
    assert result["sharedRuntimeFingerprint"] == result["fingerprint"]
    assert len(result["fingerprint"]) == 64
    assert "worker.ts" in result["changedPaths"]
    assert "template-manifest.json" in result["changedPaths"]
    assert "helloada-content-contract.json" in result["changedPaths"]


def test_shared_package_versions_are_taken_from_pinned_canonical_lock():
    versions = shared_package_versions(ROOT)

    manifest = json.loads((TEMPLATE / "template-manifest.json").read_text())

    assert versions == {"@weareheadless/helloada-payload-core": manifest["payloadCore"]}


def test_runtime_fingerprint_covers_contract_generator_and_payload_schema_source(tmp_path: Path):
    control = tmp_path / "control"
    overlay_source = ROOT / "deploy/shared-runtime-overlay.json"
    overlay = json.loads(overlay_source.read_text())
    (control / "deploy").mkdir(parents=True)
    shutil.copyfile(overlay_source, control / "deploy/shared-runtime-overlay.json")

    (control / "src/site_agent/application").mkdir(parents=True)
    shutil.copyfile(ROOT / "src/site_agent/application/shared_runtime.py",
                    control / "src/site_agent/application/shared_runtime.py")
    template_scripts = control / "src/site_agent/templates/next-payload/scripts"
    template_scripts.mkdir(parents=True, exist_ok=True)
    for name in ("generate-payload-contract.mjs", "presentation-inventory.mjs",
                 "assistant-declaration.mjs"):
        shutil.copyfile(ROOT / "src/site_agent/templates/next-payload/scripts" / name,
                        template_scripts / name)
    (control / "pyproject.toml").write_text('[project]\\nversion = "0.0.0"\\n')

    template = control / "src/site_agent/templates/next-payload"
    for name in ("package.json", "package-lock.json", "wrangler.jsonc"):
        target = template / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(TEMPLATE / name, target)
    for relative in overlay["copy"]:
        target = template / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("runtime")
    for tree in overlay["copyTrees"]:
        target = template / tree / "tree-source.tsx"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("admin")
    for tree in overlay["fingerprintTrees"]:
        target = control / tree / "fingerprint-source.ts"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("schema")

    original = shared_runtime_fingerprint(control)
    generator = control / "src/site_agent/templates/next-payload/scripts/generate-payload-contract.mjs"
    generator.write_text(generator.read_text() + "\\n// changed")
    assert shared_runtime_fingerprint(control) != original

    generator.write_text((ROOT / "src/site_agent/templates/next-payload/scripts/generate-payload-contract.mjs").read_text())
    schema_source = control / "packages/helloada-payload-core/src/fingerprint-source.ts"
    schema_source.write_text("changed schema")
    assert shared_runtime_fingerprint(control) != original

    schema_source.write_text("schema")
    runtime_source = template / overlay["copy"][0]
    runtime_source.write_text("runtime changed")
    assert shared_runtime_fingerprint(control) != original

    runtime_source.write_text("runtime")
    lockfile = template / "package-lock.json"
    lock = json.loads(lockfile.read_text())
    lock["packages"]["node_modules/@weareheadless/helloada-payload-core"]["resolved"] += "?changed"
    lockfile.write_text(json.dumps(lock))
    assert shared_runtime_fingerprint(control) != original


def test_shared_overlay_rejects_wrong_tenant_resource_identity(tmp_path: Path):
    checkout = _tenant_checkout(tmp_path)
    wrong = {**CUSTOMER, "d1DatabaseId": "00000000-0000-0000-0000-000000000001"}

    with pytest.raises(SharedRuntimeError, match="Payload D1 identity"):
        apply_shared_runtime_overlay(
            ROOT,
            checkout,
            wrong,
            shared_vars={"HELLOADA_HANDOFF_PUBLIC_KEY": "public-key"},
        )


def test_overlay_requires_matching_actual_runtime_fingerprint_before_writes(tmp_path: Path):
    checkout = _tenant_checkout(tmp_path)
    before = {p.relative_to(checkout).as_posix(): p.read_bytes() for p in checkout.rglob("*") if p.is_file()}
    control = tmp_path / "control"
    shutil.copytree(ROOT, control, ignore=_repo_copy_ignore)
    actual = shared_runtime_fingerprint(control)
    with pytest.raises(SharedRuntimeError, match="does not match"):
        apply_shared_runtime_overlay(control, checkout, CUSTOMER,
            shared_vars={"HELLOADA_HANDOFF_PUBLIC_KEY": "public-key"}, expected_fingerprint="0" * 64)
    after = {p.relative_to(checkout).as_posix(): p.read_bytes() for p in checkout.rglob("*") if p.is_file()}
    assert after == before
    source = control / "src/site_agent/templates/next-payload/worker.ts"
    source.write_bytes(source.read_bytes() + b"// tampered")
    with pytest.raises(SharedRuntimeError, match="does not match"):
        apply_shared_runtime_overlay(control, checkout, CUSTOMER,
            shared_vars={"HELLOADA_HANDOFF_PUBLIC_KEY": "public-key"}, expected_fingerprint=actual)


def test_overlay_fingerprint_matching_and_omitted_expected(tmp_path: Path):
    actual = shared_runtime_fingerprint(ROOT)
    for expected in (actual, None):
        checkout = _tenant_checkout(tmp_path / str(expected is None))
        result = apply_shared_runtime_overlay(ROOT, checkout, CUSTOMER,
            shared_vars={"HELLOADA_HANDOFF_PUBLIC_KEY": "public-key"}, expected_fingerprint=expected)
        assert result["fingerprint"] == actual


def test_the_declared_runtime_fingerprint_is_the_runtime_that_ships() -> None:
    """A declared fingerprint nobody verifies is how a stale one survives.

    The template declared the identity of an earlier file set, so a new site
    stamped the wrong runtime while a fan-out release pinned the real one. The
    declaration and the shipped bytes are checked together here.
    """
    declared = json.loads((TEMPLATE / "template-manifest.json").read_text(encoding="utf-8"))
    actual = shared_runtime_fingerprint(ROOT)
    assert declared["sharedRuntimeFingerprint"] == actual
    assert f'"HELLOADA_SHARED_RUNTIME_FINGERPRINT": "{actual}"' in (TEMPLATE / "wrangler.jsonc").read_text(encoding="utf-8")


def test_overlay_rejects_malformed_expected_fingerprint_before_writes(tmp_path: Path):
    checkout = _tenant_checkout(tmp_path)
    before = {p.relative_to(checkout).as_posix(): p.read_bytes() for p in checkout.rglob("*") if p.is_file()}
    with pytest.raises(SharedRuntimeError, match="invalid"):
        apply_shared_runtime_overlay(ROOT, checkout, CUSTOMER,
            shared_vars={"HELLOADA_HANDOFF_PUBLIC_KEY": "public-key"}, expected_fingerprint="not-a-hash")
    assert {p.relative_to(checkout).as_posix(): p.read_bytes() for p in checkout.rglob("*") if p.is_file()} == before


def test_overlay_preserves_a_payload_site_asset_handling(tmp_path: Path):
    checkout = _tenant_checkout(tmp_path)
    apply_shared_runtime_overlay(
        ROOT, checkout, CANONICAL_CUSTOMER,
        shared_vars={"HELLOADA_HANDOFF_PUBLIC_KEY": "public-key"},
    )
    assets = json.loads((checkout / "wrangler.jsonc").read_text())["assets"]
    assert "run_worker_first" not in assets and "html_handling" not in assets


def test_overlay_routes_an_explicit_static_site_through_the_worker(tmp_path: Path):
    checkout = _tenant_checkout(tmp_path)
    config_path = checkout / "wrangler.jsonc"
    config = json.loads(config_path.read_text())
    config["vars"]["HELLOADA_PRESENTATION_PROFILE"] = "static"
    config["vars"]["HELLOADA_STATIC_MANIFEST"] = '{"kind":"static"}'
    config_path.write_text(json.dumps(config, indent=2) + "\n")
    apply_shared_runtime_overlay(
        ROOT, checkout, CANONICAL_CUSTOMER,
        shared_vars={"HELLOADA_HANDOFF_PUBLIC_KEY": "public-key"},
    )
    merged = json.loads(config_path.read_text())
    assert merged["assets"]["run_worker_first"] is True
    assert merged["assets"]["html_handling"] == "none"
    # The per-page inventory ships with the Worker assets; a text binding is
    # capped at 5.1 kB and a real site has one route per page.
    assert "HELLOADA_STATIC_MANIFEST" not in merged["vars"]


def test_overlay_rejects_an_unsupported_presentation_profile(tmp_path: Path):
    checkout = _tenant_checkout(tmp_path)
    config_path = checkout / "wrangler.jsonc"
    config = json.loads(config_path.read_text())
    config["vars"]["HELLOADA_PRESENTATION_PROFILE"] = "guessed"
    config_path.write_text(json.dumps(config, indent=2) + "\n")
    with pytest.raises(SharedRuntimeError, match="presentation profile"):
        apply_shared_runtime_overlay(
            ROOT, checkout, CANONICAL_CUSTOMER,
            shared_vars={"HELLOADA_HANDOFF_PUBLIC_KEY": "public-key"},
        )


def test_packaged_overlay_manifest_matches_the_release_manifest():
    """The API package must ship the exact manifest the release runner uses."""
    packaged = ROOT / "src/site_agent/templates/shared-runtime-overlay.json"
    released = ROOT / "deploy/shared-runtime-overlay.json"
    assert packaged.read_bytes() == released.read_bytes()


def test_preview_overlay_copies_and_removes_runtime_files(tmp_path: Path):
    """A compiled preview must compile the same runtime boundary as a release."""
    from site_agent.application.shared_runtime import apply_preview_runtime_overlay

    package = tmp_path / "package"
    template = package / "templates" / "next-payload"
    (template / "src/lib").mkdir(parents=True)
    (template / "src/lib/runtime.ts").write_text("export const runtime = 'canonical'\n")
    (template / "src/lib/shared").mkdir(parents=True)
    (template / "src/lib/shared/runtime.ts").write_text("export const shared = 'canonical'\n")
    (package / "templates").mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": 3,
        "contract": "helloada-shared-runtime-v3",
        "copy": ["src/lib/runtime.ts"],
        "copyTrees": ["src/lib/shared"],
        "remove": ["src/lib/retired.ts"],
        "fingerprintTrees": [],
    }
    (package / "templates/shared-runtime-overlay.json").write_text(json.dumps(manifest))

    admin_url = "https://example.test/payload-admin.tgz"
    core_url = "https://example.test/payload-core.tgz"
    template_package = {"dependencies": {
        "@weareheadless/helloada-payload-admin": admin_url,
        "@weareheadless/helloada-payload-core": core_url,
    }}
    template_lock = {"packages": {
        "": {"dependencies": dict(template_package["dependencies"])},
        "node_modules/@weareheadless/helloada-payload-admin": {
            "version": "0.10.50", "resolved": admin_url, "integrity": "sha512-AAAA==",
        },
        "node_modules/@weareheadless/helloada-payload-core": {
            "version": "0.6.4", "resolved": core_url, "integrity": "sha512-BBBB==",
        },
    }}
    (template / "package.json").write_text(json.dumps(template_package))
    (template / "package-lock.json").write_text(json.dumps(template_lock))

    worktree = tmp_path / "worktree"
    (worktree / "src/lib").mkdir(parents=True)
    (worktree / "src/lib/runtime.ts").write_text("export const runtime = 'stale'\n")
    (worktree / "src/lib/retired.ts").write_text("export const retired = true\n")
    tenant_package = {"dependencies": {
        "@weareheadless/helloada-payload-admin": "https://example.test/old-admin.tgz",
        "@weareheadless/helloada-payload-core": "https://example.test/old-core.tgz",
    }}
    tenant_lock = {"packages": {
        "": {"dependencies": dict(tenant_package["dependencies"])},
        "node_modules/@weareheadless/helloada-payload-admin": {"version": "0.10.8"},
        "node_modules/@weareheadless/helloada-payload-core": {"version": "0.5.7"},
    }}
    (worktree / "package.json").write_text(json.dumps(tenant_package))
    (worktree / "package-lock.json").write_text(json.dumps(tenant_lock))
    (worktree / "src").mkdir(parents=True, exist_ok=True)
    (worktree / "src/helloada.config.ts").write_text(
        "import { defineHelloAdaSite } from '@weareheadless/helloada-payload-admin/config'\n"
    )
    (worktree / "template-manifest.json").write_text(json.dumps({"templateSchema": 1, "payloadAdmin": "0.10.50"}))

    result = apply_preview_runtime_overlay(worktree, package_root=package, runtime_fingerprint="f" * 64)

    assert result["copied"] == ["src/lib/runtime.ts", "src/lib/shared/runtime.ts"]
    assert (worktree / "src/lib/shared/runtime.ts").read_text() == "export const shared = 'canonical'\n"
    assert result["removed"] == ["src/lib/retired.ts"]
    assert result["migrated"] == ["src/helloada.config.ts", "template-manifest.json"]
    stamped = json.loads((worktree / "template-manifest.json").read_text())
    assert stamped["sharedRuntimeFingerprint"] == "f" * 64
    assert "from '@/lib/site-config'" in (worktree / "src/helloada.config.ts").read_text()
    assert (worktree / "src/lib/runtime.ts").read_text() == "export const runtime = 'canonical'\n"
    assert not (worktree / "src/lib/retired.ts").exists()
    package_after = json.loads((worktree / "package.json").read_text())
    assert package_after["dependencies"]["@weareheadless/helloada-payload-core"] == core_url
    lock_after = json.loads((worktree / "package-lock.json").read_text())
    assert lock_after["packages"]["node_modules/@weareheadless/helloada-payload-core"]["version"] == "0.6.4"


def test_preview_overlay_rejects_a_symlink_inside_a_copied_tree(tmp_path: Path):
    from site_agent.application.shared_runtime import SharedRuntimeError, apply_preview_runtime_overlay

    package = tmp_path / "package"
    template = package / "templates" / "next-payload"
    (template / "src/lib/shared").mkdir(parents=True)
    (template / "src/lib/shared/real.tsx").write_text("export const real = true\n")
    (template / "src/lib/shared/link.tsx").symlink_to(template / "src/lib/shared/real.tsx")
    (package / "templates").mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": 3,
        "contract": "helloada-shared-runtime-v3",
        "copy": [],
        "copyTrees": ["src/lib/shared"],
        "remove": [],
        "fingerprintTrees": [],
    }
    (package / "templates/shared-runtime-overlay.json").write_text(json.dumps(manifest))
    (template / "package.json").write_text(json.dumps({"dependencies": {}}))
    (template / "package-lock.json").write_text(json.dumps({"packages": {"": {"dependencies": {}}}}))
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "src").mkdir()
    (worktree / "src/helloada.config.ts").write_text("export const helloAdaSite = {}\n")
    (worktree / "package.json").write_text(json.dumps({"dependencies": {}}))
    (worktree / "package-lock.json").write_text(json.dumps({"packages": {"": {"dependencies": {}}}}))

    with pytest.raises(SharedRuntimeError, match="symlink"):
        apply_preview_runtime_overlay(worktree, package_root=package, runtime_fingerprint="f" * 64)


def test_tenant_admin_imports_are_migrated_and_unknown_subpaths_fail_closed(tmp_path: Path):
    """Tenant-owned files may still name the retired admin package.

    The overlay replaces its own runtime files but cannot replace a tenant's
    legacy helper or site configuration. A known specifier is rewritten to the
    exact shared path; a specifier the shared runtime does not provide fails the
    build with the file that still names it, instead of a bare TS2307 later.
    """
    from site_agent.application.shared_runtime import _migrate_tenant_admin_source

    tenant = tmp_path / "tenant"
    (tenant / "src/lib/legacy").mkdir(parents=True)
    (tenant / "src/helloada.config.ts").write_text(
        "import { defineHelloAdaSite } from '@weareheadless/helloada-payload-admin/config'\n"
    )
    legacy = tenant / "src/lib/legacy/upstream.ts"
    legacy.write_text("import { helloAdaRuntime } from '@weareheadless/helloada-payload-admin/server'\n")
    config = tenant / "next.config.mjs"
    config.write_text(
        "export default { transpilePackages: ['@weareheadless/helloada-payload-admin', '@weareheadless/helloada-payload-core'] }\n"
    )

    migrated = _migrate_tenant_admin_source(tenant)

    assert migrated == ["next.config.mjs", "src/helloada.config.ts", "src/lib/legacy/upstream.ts"]
    assert "from '@/lib/helloada-runtime'" in legacy.read_text()
    assert "from '@/lib/site-config'" in (tenant / "src/helloada.config.ts").read_text()
    assert "@weareheadless/helloada-payload-admin" not in config.read_text()
    assert "@weareheadless/helloada-payload-core" in config.read_text()

    retired = tenant / "src/lib/legacy/version.ts"
    retired.write_text("import { HELLOADA_PAYLOAD_ADMIN_VERSION } from '@weareheadless/helloada-payload-admin/version'\n")
    with pytest.raises(SharedRuntimeError, match="src/lib/legacy/version.ts"):
        _migrate_tenant_admin_source(tenant)


def test_every_shared_module_the_overlay_ships_is_importable_by_a_tenant_build(tmp_path: Path) -> None:
    """A shared module absent from the copy list breaks the tenant build, not CI.

    Adding `mailflare-owner-identity.ts` to the template without adding it to the
    overlay left `mailflare-booking-service.ts` importing a module the tenant
    build never receives: `UNRESOLVED_IMPORT` in `mailflare-integration`, while
    every local template test passed because the file is present here.
    """
    overlay = json.loads((ROOT / "deploy/shared-runtime-overlay.json").read_text(encoding="utf-8"))
    copied = set(overlay["copy"])
    template = ROOT / "src/site_agent/templates/next-payload"

    # Every relative import between shared modules must resolve inside the set
    # the overlay actually copies.
    shared_modules = {entry for entry in copied if entry.endswith((".ts", ".tsx")) and "/" not in entry}
    for entry in sorted(shared_modules):
        source = (template / entry).read_text(encoding="utf-8")
        for match in re.finditer(r"from\s+['\"]\./([\w.-]+\.tsx?)['\"]", source):
            dependency = match.group(1)
            assert dependency in copied, (
                f"{entry} imports ./{dependency}, which the shared-runtime overlay does not copy: "
                "a tenant build cannot resolve it"
            )

    # And the packaged manifest must be the same contract the runner applies.
    packaged = ROOT / "src/site_agent/templates/shared-runtime-overlay.json"
    assert packaged.read_bytes() == (ROOT / "deploy/shared-runtime-overlay.json").read_bytes()
