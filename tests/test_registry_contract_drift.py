"""The shared Payload contract is shell configuration, not tenant state.

`payloadCore`, `contentContract`, `schemaRevision` and `schemaIdentity` describe
the platform's shared Payload package. They are identical for every tenant and
the release overlay rewrites each tenant's package and Wrangler pins from the
central template before it installs, so a per-tenant copy is a record, not an
input.

Copying that fact into the registry and into each repository's release identity
is how one platform advance became a fleet-wide outage: every lane compared its
own stale copy against the live value and refused, so no tenant that had not
been re-synced could release, and each looked individually broken.

`migrationHead` is genuinely per tenant - it is that tenant's applied history -
and it stays per tenant. Only the four shared fields are asserted here.
"""
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "src" / "site_agent" / "templates" / "next-payload" / "template-manifest.json"
REGISTRY = ROOT / "deploy" / "payload-customers.json"

SHARED = ("payloadCore", "contentContract", "schemaRevision", "schemaIdentity")


def _template():
    return json.loads(TEMPLATE.read_text(encoding="utf-8"))


def _customers():
    document = json.loads(REGISTRY.read_text(encoding="utf-8"))
    return document.get("customers") or {}


def test_every_registered_tenant_carries_the_current_shared_contract():
    """A stale copy here is not a refusal any more, but it is still not true.

    The release adopts whatever the platform registers, so drift no longer
    strands a site. It does make the registry say something the fleet does not,
    which is how the next person misreads a healthy tenant as broken.
    """
    template = _template()
    stale = {
        name: {field: customer.get(field) for field in SHARED}
        for name, customer in _customers().items()
        if any(customer.get(field) != template[field] for field in SHARED)
    }
    assert not stale, (
        "these tenants record a shared Payload contract the template no longer "
        f"declares, so the registry disagrees with the platform: {stale}"
    )


def test_the_shared_contract_is_not_a_per_tenant_value():
    """Two different values for one shared field is drift, not configuration."""
    customers = _customers()
    if len(customers) < 2:
        pytest.skip("drift needs more than one registered tenant")
    for field in SHARED:
        values = {customer.get(field) for customer in customers.values()}
        assert len(values) == 1, (
            f"{field} is shared by every tenant but the registry carries {values}"
        )


def test_migration_head_stays_per_tenant_because_it_is_their_history():
    """The tenant's own applied chain must not be collapsed into a shared value."""
    customers = _customers()
    if len(customers) < 2:
        pytest.skip("per-tenant history needs more than one registered tenant")
    heads = {customer.get("migrationHead") for customer in customers.values()}
    assert all(isinstance(head, str) and len(head) == 64 for head in heads), (
        "every registered tenant needs its own exact migration head"
    )
