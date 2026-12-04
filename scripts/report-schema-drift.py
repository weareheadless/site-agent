#!/usr/bin/env python3
"""Report every registered tenant whose Payload schema ledger has fallen behind.

The migration chain is platform-owned: it ships in the shared-runtime overlay,
so a tenant inherits new migrations with its next release. Nothing made that
visible, so a site could sit several migrations behind while its own health
check reported it healthy — the Worker compared the database to its own stale
copy of the chain.

This is read-only. It reads the canonical chain from the control checkout and
each tenant's live ledger from D1, and names every tenant that is behind or has
diverged. Run it before and after a release, and in CI.

Exit status is 1 when any tenant is not current, so it can gate a release.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "deploy/payload-customers.json"
TEMPLATE = ROOT / "src/site_agent/templates/next-payload"


def canonical_chain() -> list[str]:
    manifest = json.loads((TEMPLATE / "template-manifest.json").read_text(encoding="utf-8"))
    return [str(entry["name"]) for entry in manifest["migrations"]]


def cloudflare_environment(profile_file: Path) -> dict[str, str]:
    """Resolve the Cloudflare profile through the one credential resolver.

    The host profile names the env file and the variable names; the values are
    read by ``site_agent.credentials`` so this script never rediscovers keys.
    """
    sys.path.insert(0, str(ROOT / "src"))
    from site_agent import credentials

    config = {"credentials": {"profile_file": str(profile_file)}}
    values = credentials.profile_environment(config, "cloudflare")
    token_name, account_name = credentials.cloudflare_env_names(config)
    env = {
        "CLOUDFLARE_API_TOKEN": values.get(token_name, ""),
        "CLOUDFLARE_ACCOUNT_ID": values.get(account_name, ""),
    }
    if not env["CLOUDFLARE_API_TOKEN"] or not env["CLOUDFLARE_ACCOUNT_ID"]:
        raise SystemExit("the Cloudflare credential profile is missing its token or account id")
    return env


def d1_query(env: dict[str, str], database_id: str, sql: str) -> list[dict]:
    response = subprocess.run(
        [
            "curl", "-s", "-X", "POST",
            f"https://api.cloudflare.com/client/v4/accounts/{env['CLOUDFLARE_ACCOUNT_ID']}"
            f"/d1/database/{database_id}/query",
            "-H", f"Authorization: Bearer {env['CLOUDFLARE_API_TOKEN']}",
            "-H", "Content-Type: application/json",
            "-d", json.dumps({"sql": sql}),
        ],
        capture_output=True, text=True, timeout=90,
    )
    payload = json.loads(response.stdout)
    if not payload.get("success"):
        raise RuntimeError(json.dumps(payload.get("errors"))[:300])
    return payload["result"][0]["results"]


def classify(chain: list[str], ledger: list[str]) -> str:
    if ledger == chain:
        return "current"
    if ledger and len(ledger) < len(chain) and chain[: len(ledger)] == ledger:
        return "behind"
    return "diverged"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-file", default="/SOCIAL/configs/host-credentials.yaml")
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    args = parser.parse_args()

    chain = canonical_chain()
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))["customers"]
    env = cloudflare_environment(Path(args.profile_file))

    report = []
    for tenant, customer in sorted(registry.items()):
        database = customer.get("d1DatabaseId")
        if not database:
            report.append({"tenant": tenant, "state": "unregistered", "ledger": [], "missing": chain})
            continue
        try:
            ledger = [
                row["name"]
                for row in d1_query(env, database, "select name from payload_migrations order by id")
            ]
        except Exception as error:  # one unreachable tenant must not hide the rest
            report.append({"tenant": tenant, "state": "unreadable", "error": str(error)[:200],
                           "ledger": [], "missing": chain})
            continue
        state = classify(chain, ledger)
        report.append({
            "tenant": tenant,
            "state": state,
            "migrations": len(ledger),
            "expected": len(chain),
            "missing": [name for name in chain if name not in ledger],
            "unexpected": [name for name in ledger if name not in chain],
        })

    if args.json:
        print(json.dumps({"canonical": chain, "tenants": report}, indent=2))
    else:
        print(f"canonical chain: {len(chain)} migrations, head {chain[-1]}")
        print()
        print(f"{'TENANT':44} {'STATE':9} {'LEDGER':>8}  MISSING")
        for item in report:
            count = f"{item.get('migrations')}/{len(chain)}" if "migrations" in item else "-"
            missing = ", ".join(item.get("missing") or []) or "-"
            print(f"{item['tenant']:44} {item['state']:9} {count:>8}  {missing}")
        if any(item["state"] == "diverged" for item in report):
            print()
            print("diverged tenants carry a ledger the platform cannot reconstruct from "
                  "its chain; they need an operator decision, not an automatic migration.")

    return 0 if all(item["state"] == "current" for item in report) else 1


if __name__ == "__main__":
    raise SystemExit(main())
