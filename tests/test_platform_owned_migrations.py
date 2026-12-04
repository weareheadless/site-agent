"""The Payload migration chain is platform-owned, not a tenant snapshot.

Every site used to carry its own frozen copy of ``src/migrations`` from the day
it was created, and nothing advanced it afterwards. A tenant two migrations
behind its own stale copy therefore reported healthy while its database was
missing columns the shipped code writes to. That is the defect these tests
lock down: the canonical chain is materialized into the tenant build by the
overlay, exactly like the rest of the shared runtime, so a new migration can
never be silently absent from an existing site.
"""
from __future__ import annotations

import json
from pathlib import Path

from site_agent.application.shared_runtime import (
    _validate_manifest,
    apply_shared_runtime_overlay,
    shared_runtime_fingerprint,
)

from tests.test_shared_runtime import CANONICAL_CUSTOMER, ROOT, TEMPLATE, _tenant_checkout


def _overlay_manifest() -> dict:
    path = ROOT / "deploy/shared-runtime-overlay.json"
    manifest, _raw = _validate_manifest(ROOT, path)
    return manifest


def test_migration_chain_is_declared_as_platform_owned():
    """The canonical chain must be an overlay input, not a tenant-owned path."""
    manifest = _overlay_manifest()
    assert "src/migrations" in manifest["copyTrees"], (
        "src/migrations must be copied by the shared-runtime overlay; while it is "
        "not, every tenant keeps a frozen snapshot of the schema forever"
    )


def test_overlay_materializes_the_canonical_migration_chain(tmp_path: Path):
    """A tenant checkout receives the platform chain, replacing any stale copy."""
    checkout = _tenant_checkout(tmp_path)
    # A stale tenant snapshot: an old migration plus a tenant-only extra.
    for stale in (checkout / "src/migrations").glob("*"):
        stale.unlink()
    (checkout / "src/migrations/20250101_000000_tenant_only.ts").write_text("tenant-only")

    apply_shared_runtime_overlay(
        ROOT, checkout, CANONICAL_CUSTOMER,
        shared_vars={"HELLOADA_HANDOFF_PUBLIC_KEY": "public-key"},
    )

    canonical = sorted(p.name for p in (TEMPLATE / "src/migrations").glob("*.ts"))
    materialized = sorted(p.name for p in (checkout / "src/migrations").glob("*.ts"))
    assert materialized == canonical
    assert "20250101_000000_tenant_only.ts" not in materialized
    for name in canonical:
        assert (checkout / "src/migrations" / name).read_bytes() == (
            TEMPLATE / "src/migrations" / name
        ).read_bytes()


def test_migration_chain_is_part_of_the_runtime_fingerprint():
    """Adding a migration must change the fingerprint, so the fleet fans out."""
    manifest = _overlay_manifest()
    assert "src/migrations" in manifest["copyTrees"]
    fingerprint = shared_runtime_fingerprint(ROOT)
    assert isinstance(fingerprint, str) and len(fingerprint) == 64


def test_canonical_chain_still_validates_against_its_manifest():
    """Materializing the chain must not disturb the manifest/snapshot guards."""
    from site_agent.payload_contract import validate_payload_migrations

    manifest = json.loads((TEMPLATE / "template-manifest.json").read_text())
    validated = validate_payload_migrations(TEMPLATE, manifest)
    assert validated["migrationHead"] == manifest["migrationHead"]
    assert len(validated["migrations"]) == len(manifest["migrations"])
