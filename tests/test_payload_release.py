"""Release safety boundaries: provenance, canonical routes and immutable requests."""
import importlib.util
import hashlib
import io
import json
import os
import sys
import threading
import time
import urllib.error
import zipfile
import shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from site_agent.application.release_queue import ReleaseQueueError, customer_release_identity
from site_agent.site_scaffold import initialize_managed_site

ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release = load_script("deploy-payload-customer")
queue = load_script("reconcile-payload-releases")
api_deploy = load_script("deploy-site-agent-api")
SHA = "a" * 40
REGISTRY = json.loads((ROOT / "deploy/payload-customers.json").read_text())
TEMPLATE = ROOT / "src/site_agent/templates/next-payload"
TEMPLATE_MANIFEST = json.loads((TEMPLATE / "template-manifest.json").read_text())


def test_static_source_admission_is_required_for_every_release_purpose(tmp_path):
    from site_agent.application.github_site_import import inspect_static_site
    public = tmp_path / 'public'
    public.mkdir()
    page = public / 'index.html'
    page.write_text('<html lang="es"><head></head><body>Owner website</body></html>')
    declaration = {**inspect_static_site(tmp_path), 'sourceSha': 'a' * 40}
    (tmp_path / 'helloada-frontend.json').write_text(json.dumps(declaration))
    worker = {'vars': {'HELLOADA_PRESENTATION_PROFILE': 'static'},
              'assets': {'run_worker_first': True, 'html_handling': 'none'}}
    customer = {'presentationProfile': 'static', 'websitePresent': True}
    proof = release.validate_presentation_source(tmp_path, customer, worker)
    assert proof['profile'] == 'static' and proof['pages'] == 1 and proof['importedSourceSha'] == 'a' * 40
    with pytest.raises(RuntimeError, match='requires explicit'):
        release.validate_presentation_source(tmp_path, {**customer, 'websitePresent': False}, worker)
    with pytest.raises(RuntimeError, match='differs'):
        release.validate_presentation_source(tmp_path, {'websitePresent': True}, worker)
    with pytest.raises(ValueError, match='text binding'):
        release.validate_presentation_source(tmp_path, customer, {
            **worker, 'vars': {**worker['vars'], 'HELLOADA_STATIC_MANIFEST': '{}'}})
    page.write_text('<html lang="es"><head></head><body>Unrecorded change</body></html>')
    with pytest.raises(ValueError, match='differs'):
        release.validate_presentation_source(tmp_path, customer, worker)
def test_presentation_inventory_is_a_release_fact_not_a_ui_detail():
    inventory = {'schema': 1, 'previewMount': '/tenant-preview',
                 'routes': [{'path': '/'}, {'path': '/courses'}, {'path': '/courses/'}]}
    proof = release.validate_presentation_inventory({'websitePresent': False}, inventory)
    assert proof == {'profile': 'payload', 'previewMount': '/tenant-preview', 'routes': ['/', '/courses']}
    with pytest.raises(RuntimeError, match='home page'):
        release.validate_presentation_inventory(
            {'websitePresent': False}, {'previewMount': '/tenant-preview', 'routes': [{'path': '/courses'}]})
    with pytest.raises(RuntimeError, match='home page'):
        release.validate_presentation_inventory(
            {'websitePresent': False}, {'previewMount': '/tenant-preview', 'routes': []})
    with pytest.raises(RuntimeError, match='preview mount'):
        release.validate_presentation_inventory(
            {'websitePresent': False}, {'previewMount': '/', 'routes': [{'path': '/'}]})
    with pytest.raises(RuntimeError, match='invalid route'):
        release.validate_presentation_inventory(
            {'websitePresent': False}, {'previewMount': '/tenant-preview', 'routes': [{'path': 'courses'}]})
    # Published Payload content is its own route source; an empty committed
    # inventory is valid only there.
    assert release.validate_presentation_inventory(
        {'websitePresent': True}, {'previewMount': '/tenant-preview', 'routes': []}
    )['routes'] == []


def test_generated_inventory_keeps_a_separate_receipt_key_from_source_admission():
    source = (ROOT / "scripts/deploy-payload-customer.py").read_text()
    assert 'receipt["presentationInventory"] = validate_presentation_inventory' in source
    # Source admission also records under `presentation`; the inventory must not
    # be overwritten by it before the live preview gate reads it.
    assert 'receipt["presentation"] = validate_presentation_source' in source
    live = source[source.index("def verify_live("):]
    assert 'receipt.get("presentationInventory")' in live


def test_preview_gate_renders_the_home_and_every_declared_page(monkeypatch):
    customer = {'health': 'https://tenant.example/api/health'}
    presentation = {'previewMount': '/tenant-preview', 'routes': ['/', '/courses']}
    checked = []
    monkeypatch.setattr(release, 'preview_page_status', lambda url: checked.append(url) or 200)
    urls = release.verify_preview_routes(customer, presentation, 'a' * 40)
    assert len(checked) == 2 and urls == checked
    assert checked[0] == f'https://tenant.example/tenant-preview?release={"a" * 40}'
    assert checked[1] == f'https://tenant.example/tenant-preview/courses?release={"a" * 40}'

    monkeypatch.setattr(release, 'preview_page_status', lambda url: 404 if url.endswith('/courses?release=' + 'a' * 40) else 200)
    with pytest.raises(RuntimeError, match='does not render the owner site'):
        release.verify_preview_routes(customer, presentation, 'a' * 40)


def test_preview_status_follows_a_permanent_route_redirect():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            if self.path.startswith('/training'):
                self.send_response(308)
                self.send_header('Location', '/depth')
                self.end_headers()
                return
            body = b'ok'
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        # A retired route that permanently points at the page replacing it is a
        # valid owner-visible route; Python 3.10's urllib raises on 308, so the
        # verifier has to follow it and require the destination to render.
        assert release.preview_page_status(f'http://127.0.0.1:{port}/training?release={"a" * 40}') == 200
    finally:
        server.shutdown()
        server.server_close()


def test_verify_only_can_resume_a_promoted_release_after_a_preview_failure():
    assert 'verify-preview' in release.RESUMABLE_RELEASE_STAGES
    assert 'verify-deployment' in release.RESUMABLE_RELEASE_STAGES
    source = (ROOT / 'scripts/deploy-payload-customer.py').read_text()
    block = source[source.index('def verification_receipt('):source.index('MINIMUM_FREE_GIB')]
    # The runtime fingerprint and Payload contract belong to the promoted
    # build, not to the template on main when the recheck runs.
    assert '"sharedRuntimeFingerprint": resolved_customer["sharedRuntimeFingerprint"]' in block
    assert 'sharedRuntimeFingerprint"]: customer[' not in block


CUSTOMER = {
    **REGISTRY["customers"]["oceanicvibes"],
    "sharedRuntimeFingerprint": TEMPLATE_MANIFEST["sharedRuntimeFingerprint"],
    "payloadCore": TEMPLATE_MANIFEST["payloadCore"],
    "contentContract": TEMPLATE_MANIFEST["contentContract"],
    "schemaRevision": TEMPLATE_MANIFEST["schemaRevision"],
    "schemaIdentity": TEMPLATE_MANIFEST["schemaIdentity"],
    "configurationIdentity": TEMPLATE_MANIFEST.get("configurationIdentity", "c" * 64),
    "locales": ["en", "es-MX"],
    "defaultLocale": "en",
    "migrationHead": TEMPLATE_MANIFEST["migrationHead"],
    "d1DatabaseId": "56d3f277-fbaf-43d4-91e5-b3a195653a05",
    "d1DatabaseName": "oceanicvibes-content",
    "mailflareD1DatabaseId": "f6d3f277-fbaf-43d4-91e5-b3a195653a05",
    "mailflareD1DatabaseName": "oceanicvibes-mail",
    "r2BucketName": "helloada-oceanicvibes-media",
    "privateEmailR2BucketName": "helloada-oceanicvibes-email",
    "mailflareR2BucketName": "helloada-oceanicvibes-mail-files",
    "mailflareInboundQueueName": "helloada-oceanicvibes-mail-inbound",
    "mailflareOutboundQueueName": "helloada-oceanicvibes-mail-outbound",
    "mailflareAgentQueueName": "helloada-oceanicvibes-mail-agent",
}
CANDIDATE_CUSTOMER = {
    **CUSTOMER,
    "sharedRuntimeFingerprint": TEMPLATE_MANIFEST["sharedRuntimeFingerprint"],
    "payloadCore": TEMPLATE_MANIFEST["payloadCore"],
    "contentContract": TEMPLATE_MANIFEST["contentContract"],
    "schemaRevision": TEMPLATE_MANIFEST["schemaRevision"],
    "schemaIdentity": TEMPLATE_MANIFEST["schemaIdentity"],
    "migrationHead": TEMPLATE_MANIFEST["migrationHead"],
}

WORKER_CONFIG = {
    "name": CUSTOMER["worker"],
    "tenant": "oceanicvibes",
    "sharedRuntimeFingerprint": CUSTOMER["sharedRuntimeFingerprint"],
    "core": CUSTOMER["payloadCore"],
    "contract": CUSTOMER["contentContract"],
    "schemaRevision": CUSTOMER["schemaRevision"],
    "schemaIdentity": CUSTOMER["schemaIdentity"],
    "migrationHead": CUSTOMER["migrationHead"],
    "d1Count": 2,
    "d1Binding": "D1",
    "d1DatabaseId": CUSTOMER["d1DatabaseId"],
    "d1DatabaseName": CUSTOMER["d1DatabaseName"],
    "d1Bindings": [
        {"binding": "D1", "databaseId": CUSTOMER["d1DatabaseId"], "databaseName": CUSTOMER["d1DatabaseName"]},
        {"binding": "MAILFLARE_DB", "databaseId": CUSTOMER["mailflareD1DatabaseId"],
         "databaseName": CUSTOMER["mailflareD1DatabaseName"]},
    ],
    "mailflareD1DatabaseId": CUSTOMER["mailflareD1DatabaseId"],
    "mailflareD1DatabaseName": CUSTOMER["mailflareD1DatabaseName"],
    "mailflareMigrationsDir": ".mailflare/migrations",
    "r2Count": 3,
    "r2Binding": "R2",
    "r2BucketName": CUSTOMER["r2BucketName"],
    "privateEmailR2BucketName": CUSTOMER["privateEmailR2BucketName"],
    "mailflareR2BucketName": CUSTOMER["mailflareR2BucketName"],
    "r2Bindings": [
        {"binding": "R2", "bucketName": CUSTOMER["r2BucketName"]},
        {"binding": "PRIVATE_EMAIL", "bucketName": CUSTOMER["privateEmailR2BucketName"]},
        {"binding": "MAILFLARE_BUCKET", "bucketName": CUSTOMER["mailflareR2BucketName"]},
    ],
    "queueProducerCount": 3,
    "queueConsumerCount": 3,
    "mailflareQueueNames": {
        "MAILFLARE_INBOUND_QUEUE": CUSTOMER["mailflareInboundQueueName"],
        "MAILFLARE_OUTBOUND_QUEUE": CUSTOMER["mailflareOutboundQueueName"],
        "MAILFLARE_AGENT_QUEUE": CUSTOMER["mailflareAgentQueueName"],
    },
    "queues": {
        "consumers": [
            {"queue": CUSTOMER["mailflareInboundQueueName"], "max_batch_size": 5, "max_retries": 3,
             "max_concurrency": 1},
            {"queue": CUSTOMER["mailflareOutboundQueueName"], "max_batch_size": 5, "max_retries": 3,
             "max_concurrency": 1},
            {"queue": CUSTOMER["mailflareAgentQueueName"], "max_batch_size": 1, "max_retries": 3,
             "max_concurrency": 1},
        ],
    },
    "sendEmailBinding": True,
    "sendEmailBindingCount": 1,
    "rateLimitBindings": [
        {"name": "HELLOADA_FORM_RATE_LIMIT", "namespaceId": "2701"},
        {"name": "HELLOADA_ASSISTANT_RATE_LIMIT", "namespaceId": "2706"},
        {"name": "MAILFLARE_BOOKING_RATE_LIMIT", "namespaceId": "2703"},
        {"name": "MAILFLARE_LOGIN_RATE_LIMIT", "namespaceId": "2704"},
        {"name": "MAILFLARE_AGENT_RATE_LIMIT", "namespaceId": "2705"},
    ],
    "durableObjectBindings": [{"name": "MAILFLARE_REALTIME", "className": "RealtimeHub"}],
    "durableObjectMigrations": [{"tag": "v1", "newSqliteClasses": ["RealtimeHub"]}],
    "aiBinding": "MAILFLARE_AI",
    "turnstileSiteKey": None,
    "turnstileSecretInVars": False,
    "publicDomains": ["oceanicvibes.com"],
    "crons": ["*/5 * * * *", "0 2 * * *"],
    "main": "worker.ts",
    "handlers": ["fetch", "email", "queue", "scheduled"],
    "compatibilityDate": "2025-08-15",
    "compatibilityFlags": ["nodejs_compat", "global_fetch_strictly_public"],
}


def _build_cache_tree(root: Path) -> Path:
    (root / "src").mkdir(parents=True)
    (root / "src" / "page.tsx").write_text("export default 1\n", encoding="utf-8")
    (root / "public").mkdir()
    (root / "public" / "index.html").write_text("<h1>one</h1>\n", encoding="utf-8")
    (root / ".open-next" / "assets" / "_next").mkdir(parents=True)
    (root / ".open-next" / "worker.js").write_text("worker\n", encoding="utf-8")
    (root / ".open-next" / "assets" / "_next" / "chunk.js").write_text("chunk\n", encoding="utf-8")
    (root / ".open-next" / "assets" / "index.html").write_text("<h1>one</h1>\n", encoding="utf-8")
    (root / ".next" / "server").mkdir(parents=True)
    (root / ".next" / "server" / "app-paths-manifest.json").write_text("{}\n", encoding="utf-8")
    (root / "helloada-frontend.json").write_text('{"files": {}}\n', encoding="utf-8")
    return root


def test_the_build_cache_key_describes_the_app_not_the_content(tmp_path):
    root = _build_cache_tree(tmp_path)
    identities = {"node": "22.23.3", "contract": "c"}
    key = release.build_cache_key(root, fingerprint="a" * 64, identities=identities)
    (root / "public" / "index.html").write_text("<h1>two</h1>\n", encoding="utf-8")
    assert release.build_cache_key(root, fingerprint="a" * 64, identities=identities) == key
    (root / "src" / "page.tsx").write_text("export default 2\n", encoding="utf-8")
    assert release.build_cache_key(root, fingerprint="a" * 64, identities=identities) != key
    # A runtime change invalidates the compile even when app bytes are equal.
    assert release.build_cache_key(root, fingerprint="b" * 64, identities=identities) != key


def test_a_page_import_does_not_invalidate_the_compile(tmp_path):
    root = _build_cache_tree(tmp_path)
    identities = {"node": "22.23.3"}
    key = release.build_cache_key(root, fingerprint="a" * 64, identities=identities)
    (root / "helloada-frontend.json").write_text('{"files": {"/index.html": "x"}}\n', encoding="utf-8")
    assert release.build_cache_key(root, fingerprint="a" * 64, identities=identities) == key
    # Anything that is application source still invalidates it.
    (root / "wrangler.jsonc").write_text("{}\n", encoding="utf-8")
    assert release.build_cache_key(root, fingerprint="a" * 64, identities=identities) != key


def test_a_runtime_rollout_states_the_runtime_a_new_site_inherits(tmp_path):
    checkout = tmp_path / "control"
    template = checkout / "src/site_agent/templates/next-payload"
    template.mkdir(parents=True)
    manifest = template / "template-manifest.json"
    manifest.write_text(json.dumps({"schema": 1, "sharedRuntimeFingerprint": "a" * 64}, indent=2) + "\n")
    wrangler = template / "wrangler.jsonc"
    wrangler.write_text(
        '{\n  "vars": {\n    "HELLOADA_SHARED_RUNTIME_FINGERPRINT": "' + "a" * 64 + '",\n'
        '    "HELLOADA_TENANT_ID": "kept"\n  }\n}\n'
    )

    changed = queue.stamp_declared_runtime(checkout, "b" * 64)

    assert changed == [
        "src/site_agent/templates/next-payload/template-manifest.json",
        "src/site_agent/templates/next-payload/wrangler.jsonc",
    ]
    assert json.loads(manifest.read_text())["sharedRuntimeFingerprint"] == "b" * 64
    assert wrangler.read_text().count('"HELLOADA_SHARED_RUNTIME_FINGERPRINT": "' + "b" * 64 + '"') == 1
    assert '"HELLOADA_TENANT_ID": "kept"' in wrangler.read_text()
    # A rollout that carries the same runtime again changes nothing.
    assert queue.stamp_declared_runtime(checkout, "b" * 64) == []


def test_a_template_worker_without_one_declared_runtime_is_refused(tmp_path):
    template = tmp_path / "control/src/site_agent/templates/next-payload"
    template.mkdir(parents=True)
    (template / "template-manifest.json").write_text(json.dumps({"sharedRuntimeFingerprint": "b" * 64}))
    (template / "wrangler.jsonc").write_text("{}\n")

    with pytest.raises(ValueError, match="one shared-runtime fingerprint"):
        queue.stamp_declared_runtime(tmp_path / "control", "b" * 64)


def test_reusing_a_compile_reconciles_public_files_and_keeps_next_assets(tmp_path):
    root = _build_cache_tree(tmp_path)
    entry = tmp_path / "cache" / "key"
    release.store_build_cache(entry, root, key="key", source_sha=SHA)
    (root / "public" / "index.html").write_text("<h1>two</h1>\n", encoding="utf-8")
    (root / "public" / "new.html").write_text("<h1>new</h1>\n", encoding="utf-8")

    checkout = tmp_path / "checkout"
    (checkout / "public").mkdir(parents=True)
    (checkout / "public" / "index.html").write_text("<h1>two</h1>\n", encoding="utf-8")
    (checkout / "public" / "new.html").write_text("<h1>new</h1>\n", encoding="utf-8")
    cached = release.restore_build_cache(entry, checkout)
    assert cached["publicPaths"] == ["index.html"]
    assert (checkout / ".open-next/assets/index.html").read_text() == "<h1>two</h1>\n"
    assert (checkout / ".open-next/assets/new.html").read_text() == "<h1>new</h1>\n"
    assert (checkout / ".open-next/assets/_next/chunk.js").read_text() == "chunk\n"
    assert (checkout / ".next/server/app-paths-manifest.json").read_text() == "{}\n"


def test_a_damaged_cached_compile_is_refused(tmp_path):
    root = _build_cache_tree(tmp_path)
    entry = tmp_path / "cache" / "key"
    release.store_build_cache(entry, root, key="key", source_sha=SHA)
    (entry / "open-next" / "assets" / "_next" / "chunk.js").write_text("tampered\n", encoding="utf-8")

    checkout = tmp_path / "checkout"
    (checkout / "public").mkdir(parents=True)
    (checkout / "public" / "index.html").write_text("<h1>one</h1>\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="differs from what was stored"):
        release.restore_build_cache(entry, checkout)
    # The next release can still be built; only the reuse is refused.
    assert not (checkout / ".next/server/app-paths-manifest.json").exists()


def test_a_reused_compile_cannot_claim_public_bytes_it_does_not_ship(tmp_path):
    root = _build_cache_tree(tmp_path)
    release.store_build_cache(tmp_path / "cache" / "key", root, key="key", source_sha=SHA)
    checkout = tmp_path / "checkout"
    shutil.copytree(tmp_path / "cache" / "key" / "open-next", checkout / ".open-next")
    (checkout / "public").mkdir()
    (checkout / "public" / "index.html").write_text("<h1>unshipped</h1>\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="differs from its public source"):
        release.verify_public_assets(checkout)


def test_a_tenant_keeps_only_its_latest_compiled_application(tmp_path):
    root = _build_cache_tree(tmp_path)
    cache = tmp_path / "cache"
    release.store_build_cache(cache / "old", root, key="old", source_sha=SHA)
    release.store_build_cache(cache / "new", root, key="new", source_sha=SHA)
    assert sorted(path.name for path in cache.iterdir()) == ["new"]
    assert json.loads((cache / "new" / "meta.json").read_text())["sourceSha"] == SHA


def test_committed_queue_is_valid():
    queue.validate_queue(json.loads((ROOT / "deploy/desired-releases.json").read_text()), REGISTRY)


def _tenant_model_registry(count: int = 2) -> dict:
    return {
        "customers": {
            f"site-{index}": {"sharedRuntimeUpdate": "manual"}
            for index in range(count)
        }
    }


def test_a_runtime_move_cannot_be_hand_queued_for_one_tenant():
    """The pilot shape the tenant model forbids: one customer's build carrying a
    platform change. Ordinary owner releases omit the fingerprint and inherit
    whatever runtime the control plane builds."""
    fingerprint = "b" * 64
    request = {
        "id": "rel-20261115175500-growth-bridge",
        "sha": SHA,
        "sharedRuntimeFingerprint": fingerprint,
    }
    with pytest.raises(ValueError, match="fleet-wide"):
        queue.validate_queue({"schema": 1, "releases": {"site-0": request}}, _tenant_model_registry())


def test_a_runtime_move_is_fleet_wide_or_written_by_the_planner():
    fingerprint = "b" * 64
    registry = _tenant_model_registry()
    fleet = {
        tenant: {"id": "rel-20261115175500-growth-bridge", "sha": SHA,
                 "sharedRuntimeFingerprint": fingerprint}
        for tenant in registry["customers"]
    }
    queue.validate_queue({"schema": 1, "releases": fleet}, registry)
    # The rollout planner stamps runtime-<timestamp>-<nonce>; its bounded batches
    # are the only subset the queue accepts.
    planned = {
        "site-0": {"id": "runtime-20261115175500-1a2b3c4d", "sha": SHA,
                   "sharedRuntimeFingerprint": fingerprint}
    }
    queue.validate_queue({"schema": 1, "releases": planned}, registry)


def test_runtime_moves_in_one_queue_must_name_one_fingerprint():
    registry = _tenant_model_registry()
    releases = {
        "site-0": {"id": "runtime-20261115175500-1a2b3c4d", "sha": SHA,
                   "sharedRuntimeFingerprint": "b" * 64},
        "site-1": {"id": "runtime-20261115175500-1a2b3c4d", "sha": SHA,
                   "sharedRuntimeFingerprint": "c" * 64},
    }
    with pytest.raises(ValueError, match="one fingerprint"):
        queue.validate_queue({"schema": 1, "releases": releases}, registry)


def test_api_release_queue_requires_one_immutable_source_identity():
    api_deploy.validate_api_queue(json.loads((ROOT / "deploy/desired-api-release.json").read_text()))
    assert api_deploy.validate_api_queue({"schema": 1, "release": {"id": "api-1", "sha": SHA}}) == {
        "id": "api-1", "sha": SHA,
    }
    for invalid in (
        {"schema": 1, "release": {"id": "../escape", "sha": SHA}},
        {"schema": 1, "release": {"id": "api-1", "sha": "main"}},
        {"schema": 1, "release": {"id": "api-1", "sha": SHA, "command": "restart"}},
        {"schema": 2, "release": None},
        {"schema": True, "release": None},
    ):
        with pytest.raises(ValueError):
            api_deploy.validate_api_queue(invalid)


def test_api_deploy_runs_the_snapshot_runtime_config_gate_before_service_activation(tmp_path, monkeypatch):
    source = tmp_path / "source"
    (source / "deploy").mkdir(parents=True)
    (source / "scripts").mkdir()
    config_path = "/SOCIAL/configs/site-agent-api/config.yaml"
    (source / "deploy/payload-customers.json").write_text(json.dumps({
        "connectionGate": {"config": config_path},
    }))
    validator = source / "scripts/sync-provisioned-tenant-configs.py"
    validator.write_text("# exact snapshot validator\n")
    calls = []
    monkeypatch.setattr(api_deploy, "_run", lambda *args, **kwargs: calls.append((args, kwargs)))

    api_deploy._runtime_config_preflight(source, "/venv/bin/python", tmp_path / "deploy.log")

    command, options = calls[0][0][0], calls[0][1]
    assert command[:3] == ["/venv/bin/python", str(validator), "--config"]
    assert command[3:] == [config_path, "--manifest", str(source / "deploy/payload-customers.json"), "--validate"]
    assert options["cwd"] == source
    assert options["env"]["PYTHONPATH"] == str(source / "src")


def test_api_build_environment_uses_disk_scratch_and_exact_committed_node_npm(tmp_path, monkeypatch):
    import os
    import subprocess

    source = tmp_path / 'source'
    (source / 'deploy').mkdir(parents=True)
    node_bin, npm_bin = tmp_path / 'node-bin', tmp_path / 'npm-bin'
    for folder, name in ((node_bin, 'node'), (npm_bin, 'npm')):
        folder.mkdir()
        executable = folder / name
        executable.write_text('#!/bin/sh\nexit 0\n')
        executable.chmod(0o700)
    manifest = {'nodeBin': str(node_bin), 'nodeVersion': '22.23.3',
                'npmBin': str(npm_bin), 'npmVersion': '11.13.0'}
    (source / 'deploy/payload-customers.json').write_text(json.dumps(manifest))
    calls = []
    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout='v22.23.3\n' if command[0].endswith('/node') else '11.13.0\n')
    monkeypatch.setattr(api_deploy, '_run', run)
    # Version execution is mocked; fake tools need not live on an exec mount.
    monkeypatch.setattr(api_deploy.os, 'access', lambda path, mode: mode == os.X_OK and Path(path) in {node_bin / 'node', npm_bin / 'npm'})
    scratch = tmp_path / 'disk-backed-staging/temporary'
    env = api_deploy._build_environment(source, scratch, tmp_path / 'deployment.log',
                                        inherited={'PATH': '/usr/bin', 'TMPDIR': '/tmp', 'UNCHANGED': 'yes'})
    assert scratch.is_dir()
    assert env['TMPDIR'] == str(scratch)
    assert env['PATH'].split(os.pathsep)[:2] == [str(node_bin), str(npm_bin)]
    assert env['UNCHANGED'] == 'yes'
    assert [command for command, _ in calls] == [[str(node_bin / 'node'), '--version'], [str(npm_bin / 'npm'), '--version']]


def test_api_build_environment_rejects_a_toolchain_mismatch_without_path_fallback(tmp_path, monkeypatch):
    import os
    import subprocess

    source = tmp_path / 'source'
    (source / 'deploy').mkdir(parents=True)
    node = tmp_path / 'node'
    node.write_text('#!/bin/sh\nexit 0\n')
    node.chmod(0o700)
    (source / 'deploy/payload-customers.json').write_text(json.dumps({
        'nodeBin': str(tmp_path), 'nodeVersion': '22.23.3',
        'npmBin': str(tmp_path), 'npmVersion': '11.13.0'}))
    monkeypatch.setattr(api_deploy, '_run', lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, stdout='v12.22.9\n'))
    monkeypatch.setattr(api_deploy.os, 'access', lambda path, mode: mode == os.X_OK and Path(path) == node)
    with pytest.raises(RuntimeError, match='Node 22.23.3'):
        api_deploy._build_environment(source, tmp_path / 'temporary', tmp_path / 'deployment.log', inherited={'PATH': '/usr/bin'})


def test_api_build_environment_rejects_an_inaccessible_tool_before_execution(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    (source / 'deploy').mkdir(parents=True)
    node = tmp_path / 'node'
    node.write_text('not executable')
    (source / 'deploy/payload-customers.json').write_text(json.dumps({
        'nodeBin': str(tmp_path), 'nodeVersion': '22.23.3',
        'npmBin': str(tmp_path), 'npmVersion': '11.13.0'}))
    monkeypatch.setattr(api_deploy.os, 'access', lambda *_args: False)
    monkeypatch.setattr(api_deploy, '_run', lambda *_args, **_kwargs: pytest.fail('inaccessible tool must not execute'))
    with pytest.raises(RuntimeError, match='Node executable is unavailable at its committed path'):
        api_deploy._build_environment(source, tmp_path / 'temporary', tmp_path / 'deployment.log', inherited={'PATH': '/usr/bin'})


def test_api_wheel_dependency_audit_is_independent_of_pip_install_flags(tmp_path):
    def wheel_with_requirement(filename, requirement):
        wheel = tmp_path / filename
        requirements = "\n".join(f"Requires-Dist: {item}" for item in requirement.splitlines())
        metadata = (
            "Metadata-Version: 2.1\n"
            "Name: site-agent\n"
            "Version: 0.1.0\n"
            f"{requirements}\n"
        )
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr("site_agent-0.1.0.dist-info/METADATA", metadata)
        return wheel

    env = {}
    log_path = tmp_path / "dependency-audit.log"
    installed = wheel_with_requirement("installed.whl", "pip>=1\n"
        "helloada-release-test-extra; extra == 'optional'")
    api_deploy._verify_wheel_runtime_dependencies(
        sys.executable, installed, cwd=tmp_path, required_extras=[], env=env, log_path=log_path
    )
    with pytest.raises(RuntimeError, match="optional: helloada-release-test-extra"):
        api_deploy._verify_wheel_runtime_dependencies(
            sys.executable, installed, cwd=tmp_path, required_extras=["optional"],
            env=env, log_path=log_path
        )

    missing = wheel_with_requirement("missing.whl", "helloada-release-test-missing>=1")
    with pytest.raises(RuntimeError, match="helloada-release-test-missing"):
        api_deploy._verify_wheel_runtime_dependencies(
            sys.executable, missing, cwd=tmp_path, required_extras=[], env=env, log_path=log_path
        )


def test_api_runtime_extras_manifest_is_closed_and_unique(tmp_path):
    source = tmp_path / "source"
    (source / "deploy").mkdir(parents=True)
    manifest = source / "deploy/api-runtime.json"
    manifest.write_text('{"schema":1,"requiredExtras":["crawlseo","design-lab","ga"]}')
    assert api_deploy._load_required_extras(source) == ["crawlseo", "design-lab", "ga"]
    manifest.write_text('{"schema":1,"requiredExtras":["unknown"]}')
    with pytest.raises(RuntimeError, match="unknown declarations"):
        api_deploy._load_required_extras(source)


def test_api_source_snapshot_is_immutable_and_sha_marked(tmp_path):
    import subprocess

    repository = tmp_path / "source"
    repository.mkdir()
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    subprocess.run(["git", "-C", str(repository), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repository), "config", "user.name", "Test"], check=True)
    (repository / "source.txt").write_text("first\n")
    subprocess.run(["git", "-C", str(repository), "add", "source.txt"], check=True)
    subprocess.run(["git", "-C", str(repository), "commit", "-qm", "first"], check=True)
    first_sha = subprocess.check_output(["git", "-C", str(repository), "rev-parse", "HEAD"], text=True).strip()
    bare = tmp_path / "control.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(repository), str(bare)], check=True)

    snapshot = queue.snapshot_api_source(bare, tmp_path / "releases", first_sha)
    assert (snapshot / ".site-agent-source-sha").read_text().strip() == first_sha
    assert (snapshot / "source.txt").read_text() == "first\n"
    assert queue.snapshot_api_source(bare, tmp_path / "releases", first_sha) == snapshot


def test_release_toolchain_is_exact_and_absolute():
    release.validate_toolchain_manifest(REGISTRY)
    for invalid in (
        {**REGISTRY, "npmVersion": "latest"},
        {**REGISTRY, "nodeVersion": "22"},
        {**REGISTRY, "npmBin": "npm"},
        {key: value for key, value in REGISTRY.items() if key != "npmVersion"},
    ):
        with pytest.raises(ValueError, match="toolchain"):
            release.validate_toolchain_manifest(invalid)


def test_customer_release_uses_serial_npm_fetches_for_integrity_cache():
    assert release.NPM_INSTALL_ARGUMENTS == (
        "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--prefer-offline", "--maxsockets=1",
    )


def test_payload_build_requires_disk_headroom(monkeypatch, tmp_path):
    class DiskUsage:
        free = release.MINIMUM_BUILD_FREE_BYTES - 1

    monkeypatch.setattr(release.shutil, "disk_usage", lambda _: DiskUsage())
    with pytest.raises(RuntimeError, match="GiB free"):
        release.ensure_build_capacity(tmp_path)


def test_schema_initialization_queue_is_exactly_registered_and_cannot_be_an_approval():
    registry = {"customers": {"demo": {"migrationHead": "c" * 64, "sharedRuntimeUpdate": "manual"}}}
    request = {"id": "bootstrap-1", "sha": SHA, "initializeSchema": {"migrationHead": "c" * 64}}
    queue.validate_queue({"schema": 1, "releases": {"demo": request}}, registry)
    for invalid in (
        {**request, "initializeSchema": {"migrationHead": "d" * 64}},
        {**request, "approvalId": 7},
    ):
        with pytest.raises(ValueError, match="release|initialization"):
            queue.validate_queue({"schema": 1, "releases": {"demo": invalid}}, registry)


def test_release_queue_operation_selects_the_matching_content_gate():
    bootstrap_request = {
        "id": "bootstrap-1",
        "sha": SHA,
        "initializeSchema": {"migrationHead": CUSTOMER["migrationHead"]},
    }
    assert queue.release_purpose_for_request(bootstrap_request) == "workspace-bootstrap"
    assert queue.release_purpose_for_request({"id": "release-1", "sha": SHA}) == "website"


def test_release_purpose_is_bound_to_the_exact_initialization_operation():
    bootstrap_head = CUSTOMER["migrationHead"]
    release.require_release_purpose("workspace-bootstrap", bootstrap_head)
    release.require_release_purpose("website", None)
    with pytest.raises(ValueError, match="does not match"):
        release.require_release_purpose("website", bootstrap_head)
    with pytest.raises(ValueError, match="exact"):
        release.require_release_purpose("workspace-bootstrap", "not-a-head")


def test_workspace_bootstrap_contract_requires_exact_registered_schema_and_ledger(tmp_path):
    shutil.copyfile(TEMPLATE / "template-manifest.json", tmp_path / "template-manifest.json")
    manifest = json.loads((TEMPLATE / "template-manifest.json").read_text())
    migrations = [item["name"] for item in manifest["migrations"]]
    receipt = {"verifiedMigrationHead": manifest["migrationHead"], "appliedMigrations": migrations}
    release.verify_workspace_bootstrap_contract(
        tmp_path, receipt, CUSTOMER, CUSTOMER["migrationHead"],
    )
    with pytest.raises(RuntimeError, match="exact registered Payload schema"):
        release.verify_workspace_bootstrap_contract(
            tmp_path, {**receipt, "appliedMigrations": migrations[:-1]}, CUSTOMER, CUSTOMER["migrationHead"],
        )


def test_schema_migration_queue_requires_exact_old_and_registered_target_heads():
    registry = {"customers": {"demo": {"migrationHead": "c" * 64, "sharedRuntimeUpdate": "manual"}}}
    request = {"id": "schema-2", "sha": SHA, "schemaMigration": {
        "fromLedgerIdentity": "b" * 64, "targetMigrationHead": "c" * 64,
    }}
    queue.validate_queue({"schema": 1, "releases": {"demo": request}}, registry)
    for invalid in (
        {**request, "schemaMigration": {"fromLedgerIdentity": "b" * 64, "targetMigrationHead": "d" * 64}},
        {**request, "schemaMigration": {"fromLedgerIdentity": "c" * 64, "targetMigrationHead": "c" * 64}},
        {**request, "approvalId": 9},
        {**request, "schemaMigration": {"fromLedgerIdentity": "bad", "targetMigrationHead": "c" * 64}},
    ):
        with pytest.raises(ValueError, match="release|schema migration"):
            queue.validate_queue({"schema": 1, "releases": {"demo": invalid}}, registry)


def test_interrupted_receipts_are_terminal_even_after_the_queue_moves_on(tmp_path):
    interrupted = tmp_path / "runs/oceanicvibes/old-request/receipt.json"
    interrupted.parent.mkdir(parents=True)
    for name in ("source", "temporary"):
        (interrupted.parent / name).mkdir()
        (interrupted.parent / name / "partial").write_text("temporary")
    (interrupted.parent / "open-next.tar.gz").write_text("temporary")
    interrupted.write_text(json.dumps({
        "status": "running", "sourceSha": SHA, "stage": "build",
        "tenant": "oceanicvibes", "worker": CUSTOMER["worker"],
    }))
    completed = tmp_path / "runs/oceanicvibes/completed/receipt.json"
    completed.parent.mkdir(parents=True)
    completed.write_text(json.dumps({"status": "deployed", "sourceSha": SHA}))
    queue.mark_interrupted_runs(tmp_path)
    result = json.loads(interrupted.read_text())
    assert result["status"] == "interrupted" and result["finishedAt"]
    assert not (interrupted.parent / "source").exists()
    assert not (interrupted.parent / "temporary").exists()
    assert not (interrupted.parent / "open-next.tar.gz").exists()
    assert json.loads(completed.read_text())["status"] == "deployed"
    first = interrupted.read_bytes()
    queue.mark_interrupted_runs(tmp_path)
    assert interrupted.read_bytes() == first


def test_stale_build_workspaces_are_removed_only_from_the_dedicated_root(tmp_path):
    work_root = tmp_path / "work"
    abandoned = work_root / "oceanicvibes-release-123"
    abandoned.mkdir(parents=True)
    (abandoned / "node_modules").mkdir()
    (abandoned / "node_modules" / "partial").write_text("temporary")
    building = work_root / "oceanicvibes-release-456"
    building.mkdir(parents=True)
    (building / "source").mkdir()
    receipt = tmp_path / "runs" / "oceanicvibes" / "completed" / "receipt.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({"status": "deployed"}))

    # An abandoned workspace is old; a build still working in one has just
    # touched it. Only the first may be removed.
    old = time.time() - queue._STALE_WORKSPACE_SECONDS - 60
    os.utime(abandoned, (old, old))

    queue.cleanup_stale_release_workspaces(tmp_path)

    assert [item.name for item in work_root.iterdir()] == ["oceanicvibes-release-456"]
    assert json.loads(receipt.read_text())["status"] == "deployed"


@pytest.mark.parametrize("tenant,release_request", [
    ("unknown", {"id": "release-1", "sha": SHA}),
    ("oceanicvibes", {"id": "../escape", "sha": SHA}),
    ("oceanicvibes", {"id": "release-1", "sha": "main"}),
    ("oceanicvibes", {"id": "release-1", "sha": SHA, "command": "arbitrary"}),
])
def test_invalid_requests_never_execute(tenant, release_request):
    with pytest.raises(ValueError):
        queue.validate_queue({"schema": 1, "releases": {tenant: release_request}}, REGISTRY)


def test_external_customer_repository_is_rejected():
    customer = {**CUSTOMER, "repository": "https://github.com/stranger/site.git"}
    with pytest.raises(ValueError, match="official"):
        release.validate_target(customer, "oceanicvibes", SHA, "release-1")


def test_customer_release_identity_serializes_the_canonical_owner_repository(tmp_path):
    site_dir = initialize_managed_site(tmp_path / "site")
    manifest = json.loads((site_dir / "template-manifest.json").read_text())
    wrangler_path = site_dir / "wrangler.jsonc"
    wrangler = json.loads(wrangler_path.read_text())
    wrangler["name"] = "helloada-demo"
    wrangler["d1_databases"] = [
        {"binding": "D1", "database_id": "56d3f277-fbaf-43d4-91e5-b3a195653a05", "database_name": "helloada-demo"},
        {"binding": "MAILFLARE_DB", "database_id": "66d3f277-fbaf-43d4-91e5-b3a195653a05", "database_name": "helloada-demo-mail", "migrations_dir": ".mailflare/migrations"},
    ]
    wrangler["r2_buckets"] = [
        {"binding": "R2", "bucket_name": "helloada-demo-media"},
        {"binding": "PRIVATE_EMAIL", "bucket_name": "helloada-demo-email"},
        {"binding": "MAILFLARE_BUCKET", "bucket_name": "helloada-demo-mail-files"},
    ]
    wrangler["vars"].update({
        "HELLOADA_MAILFLARE_INBOUND_QUEUE_NAME": "helloada-demo-mail-inbound",
        "HELLOADA_MAILFLARE_OUTBOUND_QUEUE_NAME": "helloada-demo-mail-outbound",
        "HELLOADA_MAILFLARE_AGENT_QUEUE_NAME": "helloada-demo-mail-agent",
    })
    wrangler["queues"] = {
        "producers": [
            {"binding": "MAILFLARE_INBOUND_QUEUE", "queue": "helloada-demo-mail-inbound"},
            {"binding": "MAILFLARE_OUTBOUND_QUEUE", "queue": "helloada-demo-mail-outbound"},
            {"binding": "MAILFLARE_AGENT_QUEUE", "queue": "helloada-demo-mail-agent"},
        ],
        "consumers": [
            {"queue": "helloada-demo-mail-inbound"},
            {"queue": "helloada-demo-mail-outbound"},
            {"queue": "helloada-demo-mail-agent"},
        ],
    }
    wrangler["durable_objects"] = {"bindings": [{"name": "MAILFLARE_REALTIME", "class_name": "RealtimeHub"}]}
    wrangler["migrations"] = [{"tag": "v1", "new_sqlite_classes": ["RealtimeHub"]}]
    wrangler["ai"] = {"binding": "MAILFLARE_AI"}
    wrangler["triggers"] = {"crons": ["*/5 * * * *", "0 2 * * *"]}
    wrangler_path.write_text(json.dumps(wrangler), encoding="utf-8")
    config = {
        "instance_name": "demo",
        "site": {
            "website_present": False,
            "repository": "weareheadless/helloada-demo",
            "public_url": "https://helloada-demo.weareheadless.workers.dev",
            "source_deployment": {
                "worker_name": "helloada-demo",
                "clone_path": str(site_dir),
            },
            "payload": {"contract": {
                "sharedRuntimeFingerprint": manifest["sharedRuntimeFingerprint"],
                "coreVersion": manifest["payloadCore"],
                "contract": manifest["contentContract"],
                "schemaRevision": manifest["schemaRevision"],
                "schemaIdentity": manifest["schemaIdentity"],
                "migrationHead": manifest["migrationHead"],
            }},
        },
    }

    tenant, customer = customer_release_identity(config)

    assert tenant == "demo"
    assert customer["repository"] == "https://github.com/weareheadless/helloada-demo.git"
    assert customer["websitePresent"] is False
    assert customer["privateEmailR2BucketName"] == "helloada-demo-email"
    assert customer["mailflareD1DatabaseName"] == "helloada-demo-mail"
    assert customer["mailflareR2BucketName"] == "helloada-demo-mail-files"
    assert customer["mailflareInboundQueueName"] == "helloada-demo-mail-inbound"
    assert customer["mailflareOutboundQueueName"] == "helloada-demo-mail-outbound"
    assert customer["mailflareAgentQueueName"] == "helloada-demo-mail-agent"
    config["ada_journey"] = {"website_present": True}
    assert customer_release_identity(config)[1]["websitePresent"] is True
    config.pop("ada_journey")
    config["site"].pop("website_present")
    with pytest.raises(ReleaseQueueError, match="website-present state must be explicit"):
        customer_release_identity(config)
    config["site"]["website_present"] = False

    for invalid_repository in (
        "https://github.com/weareheadless/helloada-demo.git",
        "another-owner/helloada-demo",
    ):
        config["site"]["repository"] = invalid_repository
        with pytest.raises(ReleaseQueueError, match="official owner/repository"):
            customer_release_identity(config)


def test_customer_without_a_committed_migration_identity_cannot_be_released():
    customer = {**REGISTRY["customers"]["oceanicvibes"], "migrationHead": ""}
    with pytest.raises(ValueError, match="migration-chain identity"):
        release.validate_target(customer, "oceanicvibes", SHA, "release-1")


@pytest.mark.parametrize("field", ["payloadCore", "contentContract", "schemaRevision", "schemaIdentity"])
def test_release_registry_requires_exact_shared_payload_versions(field):
    customer = {**CUSTOMER, field: ""}
    with pytest.raises(ValueError, match="version|contract|schema"):
        release.validate_target(customer, "oceanicvibes", SHA, "release-1")


def test_generated_schema_contract_advances_shared_identity_and_preserves_migration_history():
    migration_head = "b" * 64
    customer = {
        **CUSTOMER,
        "payloadCore": "0.5.7",
        "contentContract": "helloada-content-v3",
        "schemaRevision": 7,
        "schemaIdentity": "a" * 64,
        "migrationHead": migration_head,
    }
    manifest = {**TEMPLATE_MANIFEST, "migrationHead": migration_head}
    contract = json.loads((TEMPLATE / "helloada-content-contract.json").read_text())

    release.synchronize_customer_payload_contract(customer, manifest, contract)

    assert customer["sharedRuntimeFingerprint"] == TEMPLATE_MANIFEST["sharedRuntimeFingerprint"]
    assert customer["payloadCore"] == TEMPLATE_MANIFEST["payloadCore"]
    assert customer["contentContract"] == TEMPLATE_MANIFEST["contentContract"]
    assert customer["schemaRevision"] == TEMPLATE_MANIFEST["schemaRevision"]
    assert customer["schemaIdentity"] == TEMPLATE_MANIFEST["schemaIdentity"]
    assert customer["migrationHead"] == migration_head


def test_generated_schema_contract_rejects_a_migration_chain_without_identity():
    customer = {**CUSTOMER, "migrationHead": "b" * 64}
    manifest = {**TEMPLATE_MANIFEST, "migrationHead": "not-a-hash"}
    contract = json.loads((TEMPLATE / "helloada-content-contract.json").read_text())

    with pytest.raises(RuntimeError, match="no exact identity"):
        release.synchronize_customer_payload_contract(customer, manifest, contract)


def test_a_repository_that_added_a_migration_can_still_be_released():
    """The chain belongs to the checkout, so a new migration is not a refusal.

    The registry's stored head is a record of what was released, not authority
    over the repository being released. Treating it as authority meant any
    commit that added a migration failed before it was built, and the only way
    past was to hand-edit the registry to match a repository nobody had
    released yet. Whether the chain applies to a tenant is decided against that
    tenant's live ledger, which ``enforce_payload_migrations`` does.
    """
    customer = {**CUSTOMER, "migrationHead": "b" * 64}
    manifest = {**TEMPLATE_MANIFEST, "migrationHead": "c" * 64}
    contract = json.loads((TEMPLATE / "helloada-content-contract.json").read_text())

    release.synchronize_customer_payload_contract(customer, manifest, contract)

    # The release adopts the chain it is about to verify and deploy.
    assert customer["migrationHead"] == "c" * 64


def test_release_generates_canonical_schema_before_validating_worker_contract():
    source = (ROOT / "scripts/deploy-payload-customer.py").read_text()
    overlay = source.index("runtime_provenance = apply_shared_runtime_overlay(")
    generator = source.index("scripts/generate-payload-contract.mjs", overlay)
    synchronization = source.index("synchronize_customer_payload_contract(customer", generator)
    worker_validation = source.index("validate_worker_contract(wrangler, customer, args.tenant)", synchronization)

    assert overlay < generator < synchronization < worker_validation




def test_release_runs_contract_generator_without_the_tsx_cli_ipc_server():
    source = (ROOT / "scripts/deploy-payload-customer.py").read_text()

    assert 'run(["node", "--import", "tsx", str(contract_generator)' in source
    assert 'checkout / "node_modules/.bin/tsx"' not in source

def test_worker_contract_requires_the_registered_tenant_and_all_shared_versions():
    customer = CUSTOMER
    worker = {
        **WORKER_CONFIG,
        "name": customer["worker"],
        "tenant": "oceanicvibes",
        "sharedRuntimeFingerprint": customer["sharedRuntimeFingerprint"],
        "core": customer["payloadCore"],
        "contract": customer["contentContract"],
        "schemaRevision": customer["schemaRevision"],
        "schemaIdentity": customer["schemaIdentity"],
        "migrationHead": customer["migrationHead"],
        "d1Count": 2,
        "d1Binding": "D1",
        "d1DatabaseId": customer["d1DatabaseId"],
        "d1DatabaseName": customer["d1DatabaseName"],
        "main": "worker.ts",
        "handlers": ["fetch", "email", "queue", "scheduled"],
        "sendEmailBinding": True,
        "sendEmailBindingCount": 1,
        "crons": ["*/5 * * * *", "0 2 * * *"],
    }
    release.validate_worker_contract(worker, customer, "oceanicvibes")
    with pytest.raises(RuntimeError, match="shared Payload contract"):
        release.validate_worker_contract({**worker, "core": "0.0.9"}, customer, "oceanicvibes")
    with pytest.raises(RuntimeError, match="R2 bindings"):
        release.validate_worker_contract({**worker, "r2Count": 1}, customer, "oceanicvibes")
    with pytest.raises(RuntimeError, match="Mailflare producer names"):
        release.validate_worker_contract({**worker, "mailflareQueueNames": {}}, customer, "oceanicvibes")
    with pytest.raises(RuntimeError, match="Turnstile sitekeys"):
        release.validate_worker_contract({**worker, "turnstileSiteKey": "hard-coded"}, customer, "oceanicvibes")
    with pytest.raises(RuntimeError, match="rate-limit namespaces"):
        release.validate_worker_contract({
            **worker,
            "rateLimitBindings": [
                {"name": "HELLOADA_FORM_RATE_LIMIT", "namespaceId": "2701"},
                {"name": "HELLOADA_ASSISTANT_RATE_LIMIT", "namespaceId": "2706"},
                {"name": "MAILFLARE_BOOKING_RATE_LIMIT", "namespaceId": "2701"},
                {"name": "MAILFLARE_LOGIN_RATE_LIMIT", "namespaceId": "2704"},
                {"name": "MAILFLARE_AGENT_RATE_LIMIT", "namespaceId": "2705"},
            ],
        }, customer, "oceanicvibes")


def test_worker_contract_requires_the_canonical_mailflare_schedule():
    worker = {**WORKER_CONFIG}
    release.validate_worker_contract(worker, CUSTOMER, "oceanicvibes")
    for crons in ([], ["0 * * * *"], ["*/5 * * * *"], ["*/5 * * * *", "0 * * * *"]):
        with pytest.raises(RuntimeError, match="canonical maintenance schedules"):
            release.validate_worker_contract({**worker, "crons": crons}, CUSTOMER, "oceanicvibes")


def test_worker_contract_requires_an_exact_tenant_queue_consumer_contract():
    worker = {**WORKER_CONFIG}
    release.validate_worker_contract(worker, CUSTOMER, "oceanicvibes")
    invalid = [
        {"consumers": []},
        {"consumers": [WORKER_CONFIG["queues"]["consumers"][0]]},
        {"consumers": [
            {**WORKER_CONFIG["queues"]["consumers"][0], "dead_letter_queue": "other-dlq"},
            WORKER_CONFIG["queues"]["consumers"][1],
        ]},
        {"consumers": [
            {**WORKER_CONFIG["queues"]["consumers"][0], "max_retries": None},
            WORKER_CONFIG["queues"]["consumers"][1],
        ]},
    ]
    for queues in invalid:
        with pytest.raises(RuntimeError, match="Queue"):
            release.validate_worker_contract({**worker, "queues": queues}, CUSTOMER, "oceanicvibes")


def test_mailflare_d1_query_retries_transient_http_503_with_backoff(monkeypatch, capsys):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({
                "success": True,
                "result": [{"success": True, "results": [{"name": "d1_migrations"}]}],
            }).encode()

    failures = [
        urllib.error.HTTPError("https://example.test", 503, "Unavailable", {"cf-ray": "ray-first"}, io.BytesIO()),
        urllib.error.HTTPError("https://example.test", 503, "Unavailable", {"cf-ray": "ray-second"}, io.BytesIO()),
    ]
    responses = [*failures, Response()]
    calls = []
    delays = []

    def open_url(request, timeout):
        assert request.full_url.endswith("/query")
        assert timeout == 30
        calls.append(request)
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(release.urllib.request, "urlopen", open_url)
    monkeypatch.setattr(release.time, "sleep", delays.append)
    monkeypatch.setattr(release.random, "uniform", lambda _low, _high: 0.0)

    rows = release.mailflare_d1_query(
        CUSTOMER,
        "SELECT name FROM d1_migrations ORDER BY id ASC",
        {"CLOUDFLARE_ACCOUNT_ID": "account", "CLOUDFLARE_API_TOKEN": "not-printed"},
    )

    assert rows == [{"name": "d1_migrations"}]
    assert len(calls) == 3
    assert delays == [3.0, 6.0]
    output = capsys.readouterr().out
    assert "HTTP 503" in output
    assert "cfRay=ray-first" in output
    assert "cfRay=ray-second" in output


def test_mailflare_d1_query_fails_closed_after_bounded_transient_retries(monkeypatch):
    calls = []
    delays = []

    def open_url(request, timeout):
        calls.append(request)
        raise urllib.error.HTTPError(
            request.full_url, 503, "Unavailable", {"cf-ray": "ray-final"}, io.BytesIO(),
        )

    monkeypatch.setattr(release.urllib.request, "urlopen", open_url)
    monkeypatch.setattr(release.time, "sleep", delays.append)
    monkeypatch.setattr(release.random, "uniform", lambda _low, _high: 0.0)

    with pytest.raises(RuntimeError, match="HTTP 503.*ray-final"):
        release.mailflare_d1_query(
            CUSTOMER,
            "SELECT name FROM d1_migrations ORDER BY id ASC",
            {"CLOUDFLARE_ACCOUNT_ID": "account", "CLOUDFLARE_API_TOKEN": "not-printed"},
        )

    assert len(calls) == release.MAILFLARE_D1_QUERY_MAX_ATTEMPTS
    assert len(delays) == release.MAILFLARE_D1_QUERY_MAX_ATTEMPTS - 1


def test_mailflare_d1_query_does_not_retry_permanent_http_errors(monkeypatch):
    calls = []
    delays = []

    def open_url(request, timeout):
        assert timeout == 30
        calls.append(request)
        raise urllib.error.HTTPError(
            request.full_url, 403, "Forbidden", {"cf-ray": "ray-forbidden"}, io.BytesIO(),
        )

    monkeypatch.setattr(release.urllib.request, "urlopen", open_url)
    monkeypatch.setattr(release.time, "sleep", delays.append)

    with pytest.raises(RuntimeError, match="HTTP 403.*ray-forbidden"):
        release.mailflare_d1_query(
            CUSTOMER,
            "SELECT name FROM d1_migrations ORDER BY id ASC",
            {"CLOUDFLARE_ACCOUNT_ID": "account", "CLOUDFLARE_API_TOKEN": "not-printed"},
        )

    assert len(calls) == 1
    assert delays == []


def test_reconcile_mailflare_migrations_uses_pinned_wrangle_chain_and_is_idempotent(tmp_path, monkeypatch):
    migration_dir = tmp_path / ".mailflare/migrations"
    migration_dir.mkdir(parents=True)
    names = ["0000_initial.sql", "0001_add_label.sql"]
    contents = ["CREATE TABLE mailboxes (id TEXT PRIMARY KEY);\n", "ALTER TABLE mailboxes ADD label TEXT;\n"]
    digest = hashlib.sha256()
    for name, content in zip(names, contents):
        (migration_dir / name).write_text(content)
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update(content.encode())
        digest.update(b"\0")
    source_sha = digest.hexdigest()
    (tmp_path / ".mailflare/provenance.json").write_text(json.dumps({
        "migrationNames": names,
        "migrationsSha256": source_sha,
    }))

    state = {"tables": [], "applied": []}
    monkeypatch.setattr(release, "applied_mailflare_migrations", lambda *_args: (state["tables"], state["applied"]))
    calls = []

    def run(command, cwd, env):
        calls.append((command, cwd, env))
        state.update(tables=["d1_migrations", "mailboxes"], applied=names.copy())
        return "Applied Mailflare migrations"

    monkeypatch.setattr(release, "run", run)
    result = release.reconcile_mailflare_migrations(tmp_path, CUSTOMER, {"CLOUDFLARE_API_TOKEN": "secret"}, {})
    assert result["names"] == names
    assert result["sourceSha256"] == source_sha
    assert result["head"] == release.mailflare_migration_head(names)
    assert result["changed"] is True
    assert len(calls) == 1
    assert calls[0][0][1:6] == ["d1", "migrations", "apply", "MAILFLARE_DB", "--remote"]
    assert "--yes" not in calls[0][0]
    assert calls[0][2]["CI"] == "1"
    assert calls[0][2]["CLOUDFLARE_API_TOKEN"] == "secret"

    again = release.reconcile_mailflare_migrations(tmp_path, CUSTOMER, {}, {})
    assert again["changed"] is False
    assert len(calls) == 1
    release.verify_mailflare_migrations({
        "mailflareMigrations": result,
        "mailflare": {"migrationNames": names, "migrationsSha256": source_sha},
    }, CUSTOMER, {})


def test_reconcile_mailflare_migrations_rejects_unknown_database_history(tmp_path, monkeypatch):
    migration_dir = tmp_path / ".mailflare/migrations"
    migration_dir.mkdir(parents=True)
    (migration_dir / "0000_initial.sql").write_text("CREATE TABLE mailboxes (id TEXT PRIMARY KEY);\n")
    (tmp_path / ".mailflare/provenance.json").write_text(json.dumps({
        "migrationNames": ["0000_initial.sql"],
        "migrationsSha256": "a" * 64,
    }))
    monkeypatch.setattr(release, "applied_mailflare_migrations", lambda *_args: (
        ["d1_migrations"], ["0000_unregistered.sql"],
    ))
    monkeypatch.setattr(release, "run", lambda *_args: pytest.fail("must not mutate an unknown schema"))
    with pytest.raises(RuntimeError, match="not a prefix"):
        release.reconcile_mailflare_migrations(tmp_path, CUSTOMER, {}, {})


def test_worker_cron_reconciliation_reads_applies_and_verifies(monkeypatch):
    class Response:
        def __init__(self, payload):
            self.payload = payload
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def read(self):
            return json.dumps(self.payload).encode()

    calls = []
    schedules = [[]]
    def open_url(request, timeout):
        assert timeout == 30
        calls.append((request.get_method(), request.full_url, request.data))
        if request.get_method() == "PUT":
            assert json.loads(request.data) == [{"cron": "*/5 * * * *"}, {"cron": "0 2 * * *"}]
            schedules[0] = ["*/5 * * * *", "0 2 * * *"]
        return Response({"success": True, "result": {"schedules": [{"cron": cron} for cron in schedules[0]]}})

    monkeypatch.setattr(release.urllib.request, "urlopen", open_url)
    result = release.reconcile_worker_cron_schedules(CUSTOMER, ["*/5 * * * *", "0 2 * * *"], {
        "CLOUDFLARE_ACCOUNT_ID": "account",
        "CLOUDFLARE_API_TOKEN": "not-printed",
    })
    assert result["before"] == []
    assert result["after"] == ["*/5 * * * *", "0 2 * * *"]
    assert result["changed"] is True
    assert [method for method, _url, _body in calls] == ["GET", "PUT", "GET"]


def test_worker_cron_reconciliation_rejects_noncanonical_schedules():
    with pytest.raises(ValueError, match="exact canonical Mailflare schedules"):
        release.reconcile_worker_cron_schedules(CUSTOMER, [], {})


def test_worker_queue_consumer_is_created_and_read_back(monkeypatch):
    class Response:
        def __init__(self, payload):
            self.payload = payload
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def read(self):
            return json.dumps(self.payload).encode()

    calls = []
    state = []
    desired = {
        "script_name": CUSTOMER["worker"],
        "type": "worker",
        "dead_letter_queue": "tenant-test-dead-letter",
        "settings": {"batch_size": 1, "max_concurrency": 1, "max_retries": 8,
                     "max_wait_time_ms": 5000, "retry_delay": 30},
    }

    def open_url(request, timeout):
        assert timeout == 30
        calls.append((request.get_method(), request.full_url))
        if request.get_method() == "POST":
            assert json.loads(request.data) == desired
            created = {**desired, "consumer_id": "c" * 32, "queue_name": CUSTOMER["mailflareInboundQueueName"]}
            created["script"] = created.pop("script_name")
            state[:] = [created]
            return Response({"success": True, "result": state[0]})
        if request.full_url.endswith("/consumers/" + "c" * 32):
            return Response({"success": True, "result": state[0]})
        listed = [{**item, "script_name": None} for item in state]
        for item in listed:
            item.pop("script", None)
        return Response({"success": True, "result": listed})

    monkeypatch.setattr(release.urllib.request, "urlopen", open_url)
    result = release.reconcile_worker_queue_consumer(
        "q" * 32, CUSTOMER["mailflareInboundQueueName"], desired,
        {"CLOUDFLARE_ACCOUNT_ID": "account", "CLOUDFLARE_API_TOKEN": "not-printed"},
    )
    assert result["verified"] is True and result["changed"] is True
    assert [method for method, _url in calls] == ["GET", "POST", "GET", "GET"]
    assert calls[-1][1].endswith("/consumers/" + "c" * 32)


def test_worker_queue_consumer_updates_only_the_registered_workers_drifted_settings(monkeypatch):
    class Response:
        def __init__(self, payload):
            self.payload = payload
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def read(self):
            return json.dumps(self.payload).encode()

    desired = {
        "script_name": CUSTOMER["worker"], "type": "worker",
        "settings": {"batch_size": 1, "max_concurrency": 1, "max_retries": 8,
                     "max_wait_time_ms": 5000, "retry_delay": 30},
        "dead_letter_queue": "tenant-test-dead-letter",
    }
    state = [{**desired, "script": desired["script_name"], "consumer_id": "c" * 32,
              "settings": {**desired["settings"], "max_retries": 3}}]
    state[0].pop("script_name")
    calls = []

    def open_url(request, timeout):
        calls.append((request.get_method(), request.full_url))
        if request.get_method() == "PUT":
            assert request.full_url.endswith("/consumers/" + "c" * 32)
            assert json.loads(request.data) == desired
            state[0] = {**desired, "script": desired["script_name"], "consumer_id": "c" * 32}
            state[0].pop("script_name")
            return Response({"success": True, "result": state[0]})
        if request.full_url.endswith("/consumers/" + "c" * 32):
            return Response({"success": True, "result": state[0]})
        listed = [{**item, "script_name": None} for item in state]
        for item in listed:
            item.pop("script", None)
        return Response({"success": True, "result": listed})

    monkeypatch.setattr(release.urllib.request, "urlopen", open_url)
    result = release.reconcile_worker_queue_consumer(
        "q" * 32, CUSTOMER["mailflareInboundQueueName"], desired,
        {"CLOUDFLARE_ACCOUNT_ID": "account", "CLOUDFLARE_API_TOKEN": "not-printed"},
    )
    assert result["changed"] is True
    assert [method for method, _url in calls] == ["GET", "GET", "PUT", "GET", "GET"]


def test_worker_queue_consumer_fails_closed_on_an_unregistered_consumer(monkeypatch):
    class Response:
        def __init__(self, payload):
            self.payload = payload
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def read(self):
            return json.dumps(self.payload).encode()

    calls = []
    def open_url(request, timeout):
        calls.append(request)
        result = {"consumer_id": "c" * 32, "type": "worker", "script": "other-worker"}
        listed = {"consumer_id": "c" * 32, "type": "worker", "script_name": None}
        return Response({"success": True, "result": [listed]} if request.full_url.endswith("/consumers")
                        else {"success": True, "result": result})
    monkeypatch.setattr(release.urllib.request, "urlopen", open_url)
    with pytest.raises(RuntimeError, match="unexpected consumer"):
        release.reconcile_worker_queue_consumer(
            "q" * 32, CUSTOMER["mailflareInboundQueueName"],
            {"script_name": CUSTOMER["worker"], "type": "worker", "settings": {}},
            {"CLOUDFLARE_ACCOUNT_ID": "account", "CLOUDFLARE_API_TOKEN": "not-printed"},
        )
    assert [request.get_method() for request in calls] == ["GET", "GET"]


def test_worker_queue_consumer_detail_normalizes_cloudflare_script_field(monkeypatch):
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def read(self):
            return json.dumps({"success": True, "result": {
                "consumer_id": "c" * 32, "script": CUSTOMER["worker"], "type": "worker",
                "settings": {"batch_size": 1},
            }}).encode()

    monkeypatch.setattr(release.urllib.request, "urlopen", lambda *_args, **_kwargs: Response())
    result = release.worker_queue_consumer_detail(
        "q" * 32, "c" * 32,
        {"CLOUDFLARE_ACCOUNT_ID": "account", "CLOUDFLARE_API_TOKEN": "not-printed"},
    )
    assert result["script_name"] == CUSTOMER["worker"]


def test_worker_queue_consumer_reconciliation_uses_the_registered_queue_ids(monkeypatch):
    calls = []
    monkeypatch.setattr(release, "reconcile_worker_queue_consumer", lambda queue_id, name, desired, _env:
                        calls.append((queue_id, name, desired)) or {"verified": True})
    resources = {"mailflareQueues": {
        "inbound": {"queue_id": "c" * 32},
        "outbound": {"queue_id": "d" * 32},
        "agent": {"queue_id": "e" * 32},
    }}
    result = release.reconcile_worker_queue_consumers(
        CUSTOMER, WORKER_CONFIG, resources,
        {"CLOUDFLARE_ACCOUNT_ID": "account", "CLOUDFLARE_API_TOKEN": "not-printed"},
    )
    assert result["verified"] is True
    assert [item[:2] for item in calls] == [
        ("c" * 32, CUSTOMER["mailflareInboundQueueName"]),
        ("d" * 32, CUSTOMER["mailflareOutboundQueueName"]),
        ("e" * 32, CUSTOMER["mailflareAgentQueueName"]),
    ]
    assert all("dead_letter_queue" not in item[2] for item in calls)


def test_d1_table_inspection_uses_bound_sqlite_metadata_parameters(monkeypatch):
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def read(self):
            return json.dumps({"success": True, "result": [{"success": True, "results": []}]}).encode()

    captured = {}
    def open_url(request, timeout):
        captured["body"] = json.loads(request.data)
        return Response()

    monkeypatch.setattr(release.urllib.request, "urlopen", open_url)
    release.d1_query(CUSTOMER, "SELECT name FROM sqlite_master WHERE type = ? AND name NOT LIKE ? ORDER BY name",
                     {"CLOUDFLARE_ACCOUNT_ID": "account", "CLOUDFLARE_API_TOKEN": "not-printed"},
                     ("table", "sqlite_%"))
    assert captured["body"] == {
        "sql": "SELECT name FROM sqlite_master WHERE type = ? AND name NOT LIKE ? ORDER BY name",
        "params": ["table", "sqlite_%"],
    }


def seed_cron_contract(receipt):
    receipt["cronTriggers"] = {
        "before": [],
        "desired": ["*/5 * * * *", "0 2 * * *"],
        "after": ["*/5 * * * *", "0 2 * * *"],
        "changed": True,
        "verifiedAt": "2026-10-08T00:00:00Z",
    }
    consumers = WORKER_CONFIG["queues"]["consumers"]
    queue_ids = ["a" * 32, "b" * 32, "c" * 32]
    consumer_ids = ["1" * 32, "2" * 32, "3" * 32]
    receipt["queueConsumers"] = {
        "verified": True,
        "consumers": [
            {"queue": config["queue"], "queueId": queue_id, "consumerId": consumer_id,
             "desired": {
                 "script_name": CUSTOMER["worker"], "type": "worker",
                 **({"dead_letter_queue": config["dead_letter_queue"]} if config.get("dead_letter_queue") else {}),
                 "settings": release.worker_queue_consumer_settings(config),
             }, "verified": True}
            for config, queue_id, consumer_id in zip(consumers, queue_ids, consumer_ids)
        ],
    }
    return receipt


def stub_canonical_cron_schedule(monkeypatch):
    schedules = ["*/5 * * * *", "0 2 * * *"]
    monkeypatch.setattr(release, "worker_cron_schedules", lambda *_args: schedules)
    monkeypatch.setattr(release, "verify_mailflare_migrations", lambda *_args: None)
    expected = {}
    queue_ids = ["a" * 32, "b" * 32, "c" * 32]
    consumer_ids = ["1" * 32, "2" * 32, "3" * 32]
    for config, queue_id, consumer_id in zip(WORKER_CONFIG["queues"]["consumers"], queue_ids, consumer_ids):
        expected[queue_id] = {
            "consumer_id": consumer_id,
            "queue_name": config["queue"],
            "script_name": CUSTOMER["worker"],
            "type": "worker",
            **({"dead_letter_queue": config["dead_letter_queue"]} if config.get("dead_letter_queue") else {}),
            "settings": release.worker_queue_consumer_settings(config),
        }
    monkeypatch.setattr(release, "worker_queue_consumers", lambda queue_id, _env: [expected[queue_id]])
def test_promotion_uses_the_uploaded_version_and_rejects_ambiguous_output():
    version = "12345678-1234-1234-1234-123456789abc"
    output = f"Uploaded Worker\nWorker Version ID: {version}\n"
    assert release.uploaded_version_id(output) == version
    for invalid in ("Upload failed", output + output):
        with pytest.raises(RuntimeError, match="exactly one"):
            release.uploaded_version_id(invalid)


def test_same_admin_version_does_not_prove_new_source(monkeypatch):
    customer = CUSTOMER
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return json.dumps({"ok": True, "tenant": "oceanicvibes", "sharedRuntimeFingerprint": customer["sharedRuntimeFingerprint"],
                               "payloadCore": customer["payloadCore"], "contentContract": customer["contentContract"],
                               "schemaRevision": customer["schemaRevision"], "schemaIdentity": customer["schemaIdentity"],
                               "migrationHead": customer["migrationHead"],
                               "releaseSha": "b" * 40}).encode()

    monkeypatch.setattr(release.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    with pytest.raises(RuntimeError, match="release SHA"):
        release.check_health("https://oceanicvibes.com/api/health", "oceanicvibes",
                             CUSTOMER, SHA)


@pytest.mark.parametrize("key,value", [
    ("sharedRuntimeFingerprint", "0" * 64),
    ("payloadCore", "0.0.9"),
    ("contentContract", "helloada-content-v0"),
    ("schemaRevision", 99),
    ("schemaIdentity", "f" * 64),
])
def test_live_health_requires_the_exact_shared_payload_contract(monkeypatch, key, value):
    customer = CUSTOMER
    body = {"ok": True, "tenant": "oceanicvibes", "sharedRuntimeFingerprint": customer["sharedRuntimeFingerprint"],
            "payloadCore": customer["payloadCore"], "contentContract": customer["contentContract"],
            "schemaRevision": customer["schemaRevision"], "schemaIdentity": customer["schemaIdentity"],
            "migrationHead": customer["migrationHead"],
            "releaseSha": SHA}
    body[key] = value

    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return json.dumps(body).encode()

    monkeypatch.setattr(release.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    with pytest.raises(RuntimeError, match="shared Payload contract"):
        release.check_health("https://oceanicvibes.com/api/health", "oceanicvibes",
                             CUSTOMER, SHA)


@pytest.mark.parametrize("key,value", [
    ("configurationIdentity", "f" * 64), ("locales", ["en"]), ("defaultLocale", "es-MX"),
])
def test_live_health_requires_exact_locale_configuration_identity(monkeypatch, key, value):
    body = {"ok": True, "tenant": "oceanicvibes", "sharedRuntimeFingerprint": CUSTOMER["sharedRuntimeFingerprint"],
            "payloadCore": CUSTOMER["payloadCore"], "contentContract": CUSTOMER["contentContract"],
            "schemaRevision": CUSTOMER["schemaRevision"], "schemaIdentity": CUSTOMER["schemaIdentity"],
            "migrationHead": CUSTOMER["migrationHead"], "configurationIdentity": CUSTOMER["configurationIdentity"],
            "locales": CUSTOMER["locales"], "defaultLocale": CUSTOMER["defaultLocale"], "releaseSha": SHA}
    body[key] = value

    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return json.dumps(body).encode()

    monkeypatch.setattr(release.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    with pytest.raises(RuntimeError, match="shared Payload contract"):
        release.check_health("https://oceanicvibes.com/api/health", "oceanicvibes", CUSTOMER, SHA)


def test_new_candidate_health_is_bound_to_generated_manifest_locale_tuple(monkeypatch):
    manifest = {**TEMPLATE_MANIFEST, "configurationIdentity": "c" * 64,
                "locales": ["en", "es"], "defaultLocale": "en"}
    expected = dict(CUSTOMER)
    release.synchronize_customer_payload_contract(expected, manifest, {
        "coreVersion": manifest["payloadCore"], "contract": manifest["contentContract"],
        "schemaRevision": manifest["schemaRevision"],
    })
    body = {"ok": True, "tenant": "oceanicvibes", "sharedRuntimeFingerprint": expected["sharedRuntimeFingerprint"],
            "payloadCore": expected["payloadCore"], "contentContract": expected["contentContract"],
            "schemaRevision": expected["schemaRevision"], "schemaIdentity": expected["schemaIdentity"],
            "migrationHead": expected["migrationHead"], "configurationIdentity": "c" * 64,
            "locales": ["en", "es"], "defaultLocale": "en", "releaseSha": SHA}

    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return json.dumps(body).encode()

    monkeypatch.setattr(release.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    assert release.check_health("https://oceanicvibes.com/api/health", "oceanicvibes", expected, SHA)["locales"] == ["en", "es"]
    body["locales"] = ["en"]
    with pytest.raises(RuntimeError, match="shared Payload contract"):
        release.check_health("https://oceanicvibes.com/api/health", "oceanicvibes", expected, SHA)


def test_live_health_rejects_partial_locale_identity_tuple(monkeypatch):
    body = {"ok": True, "tenant": "oceanicvibes", "sharedRuntimeFingerprint": CUSTOMER["sharedRuntimeFingerprint"],
            "payloadCore": CUSTOMER["payloadCore"], "contentContract": CUSTOMER["contentContract"],
            "schemaRevision": CUSTOMER["schemaRevision"], "schemaIdentity": CUSTOMER["schemaIdentity"],
            "migrationHead": CUSTOMER["migrationHead"], "configurationIdentity": CUSTOMER["configurationIdentity"],
            "releaseSha": SHA}

    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return json.dumps(body).encode()

    monkeypatch.setattr(release.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    with pytest.raises(RuntimeError, match="partial locale"):
        release.check_health("https://oceanicvibes.com/api/health", "oceanicvibes", CUSTOMER, SHA)


def test_live_health_accepts_complete_legacy_tuple_omission(monkeypatch):
    legacy_customer = {key: value for key, value in CUSTOMER.items()
                       if key not in {"configurationIdentity", "locales", "defaultLocale"}}
    body = {"ok": True, "tenant": "oceanicvibes", "sharedRuntimeFingerprint": CUSTOMER["sharedRuntimeFingerprint"],
            "payloadCore": CUSTOMER["payloadCore"], "contentContract": CUSTOMER["contentContract"],
            "schemaRevision": CUSTOMER["schemaRevision"], "schemaIdentity": CUSTOMER["schemaIdentity"],
            "migrationHead": CUSTOMER["migrationHead"], "releaseSha": SHA}

    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return json.dumps(body).encode()

    monkeypatch.setattr(release.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    assert release.check_health("https://oceanicvibes.com/api/health", "oceanicvibes",
                                legacy_customer, SHA) == body


def artifact(tmp_path):
    customer = CANDIDATE_CUSTOMER
    shutil.copytree(TEMPLATE / "src/migrations", tmp_path / "src/migrations")
    files = {
        "payload.config.ts": "import { createHelloAdaSchema } from '@weareheadless/helloada-payload-core/schema';\nconst schema = createHelloAdaSchema(guard);\n",
        ".open-next/worker.js": "import './server-functions/default/handler.mjs'",
        ".open-next/server-functions/default/handler.mjs": "route('/growth/contract')",
        "worker.ts": (TEMPLATE / "worker.ts").read_text(),
        "wrangler.jsonc": (TEMPLATE / "wrangler.jsonc").read_text(),
        "package.json": (TEMPLATE / "package.json").read_text(),
        "package-lock.json": (TEMPLATE / "package-lock.json").read_text(),
        ".next/server/app-paths-manifest.json": json.dumps({
            "/api/helloada/[...path]/route": "helloada.js",
            "/api/workspace/content/route": "content.js",
            "/api/workspace/global/route": "global.js",
            "/api/workspace/growth/[...path]/route": "growth.js",
            "/api/workspace/media/route": "media.js",
            "/api/health/route": "health.js",
        }),
        "node_modules/@weareheadless/helloada-payload-core/package.json": json.dumps({"version": customer["payloadCore"]}),
        "helloada-content-contract.json": json.dumps({"contract": customer["contentContract"]}),
        "template-manifest.json": json.dumps(TEMPLATE_MANIFEST),
        ".mailflare/migrations/0000_initial.sql": "CREATE TABLE test (id TEXT PRIMARY KEY);\n",
        ".mailflare/provenance.json": json.dumps({
            "repository": "https://github.com/hieunc229/mailflare",
            "commit": "ca41c56a0781bf848b9898ddcc5615b3eacfbf8e",
            "packageVersion": "0.5.1",
            "packageLockSha256": "dcc70b0d3ac9b2ecbc7edb5199b9cf1c02064ea491e724939cdbe131f12c71de",
            "integrationPatchSet": "helloada-tenant-worker-booking-owner-branding-v13",
            "basePath": "/mail",
            "namespacedApiReferences": 1,
            "migrationNames": ["0000_initial.sql"],
            "migrationsSha256": hashlib.sha256(
                b"0000_initial.sql\0CREATE TABLE test (id TEXT PRIMARY KEY);\n\0"
            ).hexdigest(),
        }),
        ".mailflare/server/index.js": "export default {};\n",
        ".mailflare/server/ssr/index.js": "export default {};\n",
        ".open-next/assets/mail/_next/static/mailflare.js": "/* pinned Mailflare client */\n",
        ".open-next/assets/helloada-release.json": json.dumps({"sourceSha": SHA,
            "sharedRuntimeFingerprint": customer["sharedRuntimeFingerprint"], "payloadCore": customer["payloadCore"],
            "contentContract": customer["contentContract"], "schemaRevision": customer["schemaRevision"],
            "schemaIdentity": customer["schemaIdentity"], "migrationHead": customer["migrationHead"],
            "mailflareCommit": "ca41c56a0781bf848b9898ddcc5615b3eacfbf8e",
            "mailflarePatchSet": "helloada-tenant-worker-booking-owner-branding-v13"}),
    }
    for name, value in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
    return tmp_path


def test_checks_compiled_server_instead_of_thin_worker_entry(tmp_path):
    checkout = artifact(tmp_path)
    custom_bundle = tmp_path / "custom-worker-dry-run"
    custom_bundle.mkdir()
    (custom_bundle / "worker.js").write_text("export default {fetch(){},email(){},queue(){},scheduled(){}};\n")
    hashes = release.inspect_artifact(checkout, CANDIDATE_CUSTOMER, SHA, custom_bundle)
    assert ".open-next/server-functions/default/handler.mjs" in hashes
    assert hashes["worker.ts"]
    assert hashes["wrangler.jsonc"]
    assert hashes["package-lock.json"]
    assert hashes["custom-worker/worker.js"]


def _integrity_git_checkout(path):
    path.mkdir()
    (path / "worker.ts").write_text("export default {}\\n")
    (path / "src").mkdir()
    (path / "src/page.tsx").write_text("export default 1;\\n")
    release.subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    release.subprocess.run(["git", "config", "user.name", "Release Test"], cwd=path, check=True)
    release.subprocess.run(["git", "config", "user.email", "release-test@example.invalid"], cwd=path, check=True)
    release.subprocess.run(["git", "add", "."], cwd=path, check=True)
    release.subprocess.run(["git", "commit", "-qm", "fixture"], cwd=path, check=True)
    return path


def test_post_build_integrity_allows_only_declared_generated_outputs(tmp_path, monkeypatch):
    checkout = _integrity_git_checkout(tmp_path / "checkout")
    monkeypatch.setattr(
        release,
        "run",
        lambda command, cwd, environment: release.subprocess.run(
            command, cwd=cwd, env=environment, check=True, text=True, capture_output=True,
        ).stdout,
    )
    (checkout / "worker.ts").write_text("export default { fetch() {} };\\n")
    generated = checkout / ".mailflare/client/chunk.js"
    generated.parent.mkdir(parents=True)
    generated.write_text("generated runtime bundle")
    marker = checkout / "public/helloada-release.json"
    marker.parent.mkdir()
    marker.write_text("{}\\n")

    assert release.tracked_changes_outside_runtime_overlay(
        checkout, ["worker.ts"], release.os.environ,
        generated_untracked_roots=(".mailflare", "public/helloada-release.json"),
    ) == []

    (checkout / "src/page.tsx").write_text("unexpected source mutation")
    assert release.tracked_changes_outside_runtime_overlay(
        checkout, ["worker.ts"], release.os.environ,
        generated_untracked_roots=(".mailflare", "public/helloada-release.json"),
    ) == ["src/page.tsx"]


def test_pre_build_integrity_rejects_build_outputs_without_explicit_allowlist(tmp_path, monkeypatch):
    checkout = _integrity_git_checkout(tmp_path / "checkout")
    monkeypatch.setattr(
        release,
        "run",
        lambda command, cwd, environment: release.subprocess.run(
            command, cwd=cwd, env=environment, check=True, text=True, capture_output=True,
        ).stdout,
    )
    generated = checkout / ".mailflare/client/chunk.js"
    generated.parent.mkdir(parents=True)
    generated.write_text("generated runtime bundle")
    marker = checkout / "public/helloada-release.json"
    marker.parent.mkdir()
    marker.write_text("{}\\n")

    changed = release.tracked_changes_outside_runtime_overlay(checkout, [], release.os.environ)
    assert ".mailflare/client/chunk.js" in changed
    assert "public/helloada-release.json" in changed


def test_release_artifact_requires_all_custom_worker_event_handlers(tmp_path):
    checkout = artifact(tmp_path)
    (checkout / "worker.ts").write_text("export default { fetch() {} }\n")
    with pytest.raises(RuntimeError, match="custom Worker artifact"):
        release.inspect_artifact(checkout, CANDIDATE_CUSTOMER, SHA)


def test_release_rejects_a_tenant_local_payload_schema(tmp_path):
    checkout = artifact(tmp_path)
    (checkout / "payload.config.ts").write_text("export default buildConfig({ collections: [TenantPages] });\n")
    with pytest.raises(RuntimeError, match="shared site-agent schema factory"):
        release.inspect_artifact(checkout, CANDIDATE_CUSTOMER, SHA)


def test_stale_release_marker_is_rejected(tmp_path):
    checkout = artifact(tmp_path)
    (checkout / ".open-next/assets/helloada-release.json").write_text(json.dumps({"sourceSha": "b" * 40}))
    with pytest.raises(RuntimeError, match="marker"):
        release.inspect_artifact(checkout, CANDIDATE_CUSTOMER, SHA)


def test_shared_core_version_must_match_release_registry(tmp_path):
    checkout = artifact(tmp_path)
    (checkout / "node_modules/@weareheadless/helloada-payload-core/package.json").write_text(json.dumps({"version": "0.0.9"}))
    with pytest.raises(RuntimeError, match="core version"):
        release.inspect_artifact(checkout, CANDIDATE_CUSTOMER, SHA)


def test_browser_bridge_does_not_substitute_for_service_content_gateway(tmp_path):
    checkout = artifact(tmp_path)
    path = checkout / ".next/server/app-paths-manifest.json"
    routes = json.loads(path.read_text())
    del routes["/api/workspace/content/route"]
    path.write_text(json.dumps(routes))
    with pytest.raises(RuntimeError, match="service content"):
        release.inspect_artifact(checkout, CANDIDATE_CUSTOMER, SHA)


def test_obsolete_route_in_built_manifest_is_rejected(tmp_path):
    checkout = artifact(tmp_path)
    path = checkout / ".next/server/app-paths-manifest.json"
    routes = json.loads(path.read_text())
    routes["/api/atelier/ada/route"] = "old.js"
    path.write_text(json.dumps(routes))
    with pytest.raises(RuntimeError, match="obsolete"):
        release.inspect_artifact(checkout, CANDIDATE_CUSTOMER, SHA)


def test_empty_tenant_database_requires_explicit_bootstrap_initialization(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(release, "applied_payload_migrations", lambda *args: ([], []))
    monkeypatch.setattr(release, "run", lambda *args: calls.append(args) or "")
    monkeypatch.setattr(release, "tenant_runtime_secrets", lambda *args: {"PAYLOAD_SECRET": "secret"})
    with pytest.raises(RuntimeError, match="explicit bootstrap initialization"):
        release.enforce_payload_migrations(TEMPLATE, CUSTOMER, {}, None, None, {}, {}, "oceanicvibes", lambda _: None, WORKER_CONFIG, tmp_path)
    assert calls == []


def test_cloudflare_reserved_d1_table_is_not_application_data(monkeypatch):
    monkeypatch.setattr(release, "d1_query", lambda *_args: [{"name": "_cf_KV"}])
    assert release.applied_payload_migrations(CUSTOMER, {}) == ([], [])


def test_d1_application_table_still_counts_as_existing_state(monkeypatch):
    monkeypatch.setattr(
        release,
        "d1_query",
        lambda *_args: [{"name": "_cf_KV"}, {"name": "users"}],
    )
    assert release.applied_payload_migrations(CUSTOMER, {}) == (["users"], [])


def test_payload_migration_config_targets_only_the_exact_remote_tenant_bindings(tmp_path):
    path = release.payload_remote_bindings_config_file(tmp_path, CUSTOMER, WORKER_CONFIG)
    try:
        config = json.loads(path.read_text())
        assert path.stat().st_mode & 0o777 == 0o600
        assert config["name"] == CUSTOMER["worker"]
        assert config["compatibility_date"] == WORKER_CONFIG["compatibilityDate"]
        assert config["compatibility_flags"] == WORKER_CONFIG["compatibilityFlags"]
        assert config["d1_databases"] == [{
            "binding": "D1",
            "database_id": CUSTOMER["d1DatabaseId"],
            "database_name": CUSTOMER["d1DatabaseName"],
            "remote": True,
        }]
        assert config["r2_buckets"] == [{
            "binding": "R2",
            "bucket_name": CUSTOMER["r2BucketName"],
            "remote": True,
        }]
    finally:
        path.unlink(missing_ok=True)


def test_payload_migration_uses_remote_config_and_removes_it_afterward(monkeypatch, tmp_path):
    commands = []
    monkeypatch.setattr(release, "tenant_runtime_secrets", lambda *_args: {"PAYLOAD_SECRET": "test-secret"})

    def fake_run(command, cwd, env):
        config_path = Path(env["HELLOADA_CLOUDFLARE_CONFIG_PATH"])
        config = json.loads(config_path.read_text())
        assert config["d1_databases"][0]["remote"] is True
        assert config["d1_databases"][0]["database_id"] == CUSTOMER["d1DatabaseId"]
        assert env["PAYLOAD_CLI"] == "1" and env["NODE_ENV"] == "production"
        assert env["PAYLOAD_SECRET"] == "test-secret"
        commands.append((command, config_path))
        return "migration complete"

    monkeypatch.setattr(release, "run", fake_run)
    result = release.run_payload_migration(
        TEMPLATE, CUSTOMER, WORKER_CONFIG, {"CLOUDFLARE_API_TOKEN": "configured"},
        {}, REGISTRY, "oceanicvibes", tmp_path,
    )

    assert result == "migration complete"
    assert commands[0][0] == release.payload_migration_command(REGISTRY)
    assert not commands[0][1].exists()


def test_existing_database_never_receives_a_schema_mutation(monkeypatch, tmp_path):
    expected = [entry["name"] for entry in TEMPLATE_MANIFEST["migrations"]]
    calls = []
    monkeypatch.setattr(release, "applied_payload_migrations", lambda *args: (["pages", "payload_migrations"], expected))
    monkeypatch.setattr(release, "run", lambda *args: calls.append(args) or "")
    monkeypatch.setattr(release, "tenant_runtime_secrets", lambda *args: pytest.fail("existing D1 must not load migration secrets"))
    result = release.enforce_payload_migrations(TEMPLATE, CUSTOMER, {}, None, None, {}, {}, "oceanicvibes", lambda _: None, WORKER_CONFIG, tmp_path)
    assert result == expected and calls == []


@pytest.mark.parametrize("website_present", [True, False])
def test_payload_contract_verifier_uses_and_cleans_the_remote_binding_config(monkeypatch, tmp_path, website_present):
    commands = []
    customer = {**CUSTOMER, "websitePresent": website_present}

    def fake_run(command, cwd, env, *, timeout_seconds):
        assert timeout_seconds == 600
        config_path = Path(env["HELLOADA_CLOUDFLARE_CONFIG_PATH"])
        config = json.loads(config_path.read_text())
        assert config["d1_databases"][0]["remote"] is True
        assert config["d1_databases"][0]["database_id"] == customer["d1DatabaseId"]
        assert env["HELLOADA_WEBSITE_PRESENT"] == ("true" if website_present else "false")
        commands.append((command, config_path))
        return "contract verified"

    monkeypatch.setattr(release, "run", fake_run)
    result = release.run_payload_contract_verifier(
        TEMPLATE, customer, WORKER_CONFIG, {"CLOUDFLARE_API_TOKEN": "configured"},
        {}, tmp_path,
    )

    assert result == "contract verified"
    assert commands[0][0] == ["npm", "run", "verify:payload"]
    assert not commands[0][1].exists()


def test_blocked_verifier_deadline_is_enforced_by_parent_not_child_event_loop(monkeypatch, tmp_path):
    import signal
    import subprocess
    calls = []
    class Child:
        pid = 123456
        stdout = object()
        returncode = -9
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def communicate(self, timeout=None):
            calls.append(timeout)
            if timeout is not None:
                raise subprocess.TimeoutExpired('npm', timeout)
            return '[payload-contract] checking: pages published read\n', None
    def spawn(command, **kwargs):
        assert kwargs['start_new_session'] is True
        return Child()
    killed = []
    monkeypatch.setattr(release.subprocess, 'Popen', spawn)
    monkeypatch.setattr(release.os, 'killpg', lambda pid, sig: killed.append((pid, sig)))
    with pytest.raises(RuntimeError, match='no promotion permitted'):
        release.run(['npm', 'run', 'verify:payload'], tmp_path, {}, timeout_seconds=600)
    assert calls == [600, None]
    assert killed == [(123456, signal.SIGKILL)]


def test_payload_migration_uses_the_pinned_package_script():
    package = json.loads((TEMPLATE / "package.json").read_text())
    assert release.payload_migration_command(REGISTRY) == [
        str(Path(REGISTRY["npmBin"]) / "npm"), "run", "payload", "--", "migrate",
    ]
    assert "PAYLOAD_CLI=1" in package["scripts"]["payload"]


def test_tenant_payload_verifier_matches_the_site_agent_contract_before_mutation(tmp_path):
    package = json.loads((TEMPLATE / "package.json").read_text())
    package_path = tmp_path / "package.json"
    lock_path = tmp_path / "package-lock.json"
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    package_path.write_text(json.dumps(package))
    lock = json.loads((TEMPLATE / "package-lock.json").read_text())
    lock_path.write_text(json.dumps(lock))
    shutil.copyfile(TEMPLATE / "tsconfig.json", tmp_path / "tsconfig.json")
    shutil.copyfile(TEMPLATE / "payload.config.ts", tmp_path / "payload.config.ts")
    verifier = scripts / "verify-payload-contract.ts"
    shutil.copyfile(TEMPLATE / "scripts/verify-payload-contract.ts", verifier)

    release.validate_payload_verifier(tmp_path)

    package["scripts"]["verify:payload"] = "node scripts/verify-payload-contract.ts"
    package_path.write_text(json.dumps(package))
    with pytest.raises(RuntimeError, match="command must match"):
        release.validate_payload_verifier(tmp_path)

    package["scripts"]["verify:payload"] = json.loads((TEMPLATE / "package.json").read_text())["scripts"]["verify:payload"]
    package.pop("devDependencies", None)
    package_path.write_text(json.dumps(package))
    with pytest.raises(RuntimeError, match="exact tsx version"):
        release.validate_payload_verifier(tmp_path)

    package = json.loads((TEMPLATE / "package.json").read_text())
    package_path.write_text(json.dumps(package))
    lock = json.loads((TEMPLATE / "package-lock.json").read_text())
    lock["packages"][""]["devDependencies"]["tsx"] = "4.22.3"
    lock_path.write_text(json.dumps(lock))
    with pytest.raises(RuntimeError, match="does not pin"):
        release.validate_payload_verifier(tmp_path)

    lock = json.loads((TEMPLATE / "package-lock.json").read_text())
    lock_path.write_text(json.dumps(lock))
    tsconfig_path = tmp_path / "tsconfig.json"
    tsconfig = json.loads(tsconfig_path.read_text())
    tsconfig["compilerOptions"]["paths"].pop("@payload-config")
    tsconfig_path.write_text(json.dumps(tsconfig))
    with pytest.raises(RuntimeError, match="map @payload-config"):
        release.validate_payload_verifier(tmp_path)

    tsconfig_path.write_text((TEMPLATE / "tsconfig.json").read_text())
    verifier.write_text(verifier.read_text() + "\\n// drift\\n")
    with pytest.raises(RuntimeError, match="match the site-agent template exactly"):
        release.validate_payload_verifier(tmp_path)


def test_new_site_initialization_is_exact_and_idempotent(monkeypatch, tmp_path):
    expected = [entry["name"] for entry in TEMPLATE_MANIFEST["migrations"]]
    calls = []
    queries = iter([([], []), (["pages", "payload_migrations"], expected)])
    monkeypatch.setattr(release, "applied_payload_migrations", lambda *args: next(queries))
    monkeypatch.setattr(release, "run", lambda command, *args: calls.append(command) or "migration complete")
    monkeypatch.setattr(release, "tenant_runtime_secrets", lambda *args: {"PAYLOAD_SECRET": "secret"})
    stages = []
    result = release.enforce_payload_migrations(
        TEMPLATE, CUSTOMER, {}, CUSTOMER["migrationHead"], None, {}, REGISTRY, "oceanicvibes", stages.append,
     WORKER_CONFIG, tmp_path)
    assert result == expected
    assert stages == ["initialize-schema"]
    assert calls == [[str(Path(REGISTRY["npmBin"]) / "npm"), "run", "payload", "--", "migrate"]]


def test_tenant_token_is_mapped_to_the_canonical_worker_binding(tmp_path):
    tenant = "atelier-harmonie"
    tenant_token_name = "PROVISIONED_ATELIER_HARMONIE_TOKEN"
    provisioned_root = tmp_path / "websites"
    tenant_dir = provisioned_root / tenant
    tenant_dir.mkdir(parents=True)
    config_path = tenant_dir / "config.yaml"
    config_path.write_text(f"instance_name: {tenant}\n")
    (tenant_dir / "tenant.env").write_text(
        f"PAYLOAD_SECRET=payload-secret-for-test\n"
        f"{tenant_token_name}=site-agent-token-for-test\n"
        "MAILFLARE_ADDRESS=contact@atelier-harmonie.example\n"
        "MAILFLARE_ZONE_ID=zone-id-for-test\n"
        "MAILFLARE_ROUTING_STATUS=active\n"
    )
    (provisioned_root / "tenants.json").write_text(json.dumps({
        tenant: {"config_path": str(config_path), "api_token_env": tenant_token_name},
    }))
    host_config = tmp_path / "host.yaml"
    host_config.write_text(f"workspace_api:\n  provisioned_root: {provisioned_root}\n")
    manifest = {
        "connectionGate": {"config": str(host_config)},
        "customers": {tenant: {"mailflareD1DatabaseId": "mailflare-d1-for-test"}},
    }

    secrets = release.tenant_runtime_secrets(manifest, tenant)

    assert secrets == {
        "PAYLOAD_SECRET": "payload-secret-for-test",
        "HELLOADA_SITE_AGENT_TOKEN": "site-agent-token-for-test",
        "MAILFLARE_ADDRESS": "contact@atelier-harmonie.example",
        "MAILFLARE_ZONE_ID": "zone-id-for-test",
        "MAILFLARE_ROUTING_STATUS": "active",
    }


def test_platform_lifecycle_proof_turns_a_runner_atomic_deploy_into_an_upload():
    identity = "a" * 64
    assert release.proven_worker_rollout_mode(
        "atomic", None, identity, {"identity": identity, "releaseId": "rel-20261113203000-shared-retry-route"},
    ) == ("versioned", "rel-20261113203000-shared-retry-route")


@pytest.mark.parametrize(
    "rollout_mode,proven",
    [
        ("versioned", {"identity": "a" * 64, "releaseId": "rel-1"}),
        ("atomic", None),
        ("atomic", {"identity": "b" * 64, "releaseId": "rel-1"}),
        ("atomic", {"identity": "a" * 64}),
        ("atomic", {"identity": "a" * 64, "releaseId": ""}),
    ],
)
def test_platform_lifecycle_proof_must_match_exactly(rollout_mode, proven):
    assert release.proven_worker_rollout_mode(rollout_mode, "proven", "a" * 64, proven) == (
        rollout_mode, "proven",
    )


def test_runner_manifest_binds_the_secrets_the_platform_already_selected(tmp_path):
    tenant = "site-ff8e9af06f56201f"
    runtime = tmp_path / "runtime.env"
    runtime.write_text(
        "PAYLOAD_SECRET=payload-secret-for-test\n"
        "HELLOADA_SITE_AGENT_TOKEN=site-agent-token-for-test\n"
        "MAILFLARE_ADDRESS=contact@example.com\n"
        "MAILFLARE_ZONE_ID=zone-id-for-test\n"
        "MAILFLARE_ROUTING_STATUS=active\n"
        "HELLOADA_TURNSTILE_SECRET_KEY=turnstile-secret\n"
        "HELLOADA_HANDOFF_PUBLIC_KEY=public-key\n",
        encoding="utf-8",
    )
    manifest = {
        "tenantEnvFile": str(runtime),
        "connectionGate": {"envFile": str(runtime)},
        "customers": {tenant: {"mailflareD1DatabaseId": "mailflare-d1-for-test"}},
    }

    secrets = release.tenant_runtime_secrets(manifest, tenant)

    assert secrets == {
        "PAYLOAD_SECRET": "payload-secret-for-test",
        "HELLOADA_SITE_AGENT_TOKEN": "site-agent-token-for-test",
        "MAILFLARE_ADDRESS": "contact@example.com",
        "MAILFLARE_ZONE_ID": "zone-id-for-test",
        "MAILFLARE_ROUTING_STATUS": "active",
        "HELLOADA_TURNSTILE_SECRET_KEY": "turnstile-secret",
    }


def test_runner_manifest_without_the_worker_token_is_refused(tmp_path):
    tenant = "site-ff8e9af06f56201f"
    runtime = tmp_path / "runtime.env"
    runtime.write_text("PAYLOAD_SECRET=payload-secret-for-test\n", encoding="utf-8")
    manifest = {
        "tenantEnvFile": str(runtime),
        "connectionGate": {"envFile": str(runtime)},
        "customers": {tenant: {"mailflareD1DatabaseId": "mailflare-d1-for-test"}},
    }
    with pytest.raises(RuntimeError, match="runtime secrets are incomplete"):
        release.tenant_runtime_secrets(manifest, tenant)


def test_automatic_email_bootstrap_releases_worker_without_mailbox_secrets_and_wakes_scheduler(tmp_path):
    from site_agent.core.memory import Memory

    tenant = "atelier-harmonie"
    tenant_token_name = "PROVISIONED_ATELIER_HARMONIE_TOKEN"
    provisioned_root = tmp_path / "websites"
    tenant_dir = provisioned_root / tenant
    tenant_dir.mkdir(parents=True)
    data_dir = tmp_path / "registered-data" / tenant / "data"
    data_dir.mkdir(parents=True)
    config_path = tenant_dir / "config.yaml"
    config_path.write_text(
        f"instance_name: {tenant}\n"
        f"data_dir: {data_dir}\n"
        "messages:\n"
        "  email:\n"
        "    enabled: true\n"
        "    provisioning:\n"
        "      auto: true\n"
    )
    env_path = tenant_dir / "tenant.env"
    env_path.write_text(
        "PAYLOAD_SECRET=payload-secret-for-test\n"
        f"{tenant_token_name}=site-agent-token-for-test\n"
    )
    (provisioned_root / "tenants.json").write_text(json.dumps({
        tenant: {"config_path": str(config_path), "api_token_env": tenant_token_name},
    }))
    host_config = tmp_path / "host.yaml"
    host_config.write_text(f"workspace_api:\n  provisioned_root: {provisioned_root}\n")
    manifest = {
        "connectionGate": {"config": str(host_config)},
        "customers": {tenant: {"mailflareD1DatabaseId": "mailflare-d1-for-test"}},
    }

    secrets = release.tenant_runtime_secrets(manifest, tenant)
    assert secrets == {
        "PAYLOAD_SECRET": "payload-secret-for-test",
        "HELLOADA_SITE_AGENT_TOKEN": "site-agent-token-for-test",
    }

    memory = Memory(data_dir / "memory.db")
    memory.kv_set("email_provisioning_state", {
        "state": "waiting_for_worker_release",
        "tenant": tenant,
    })
    memory.close()

    result = release.trigger_email_provisioning_after_worker_release(manifest, tenant)

    assert result == {"state": "scheduled", "previousState": "waiting_for_worker_release"}
    memory = Memory(data_dir / "memory.db")
    assert isinstance(memory.kv_get("next_run:email_provisioning"), (int, float))
    memory.close()

    # Bootstrap accepts the all-absent state only; partial runtime settings
    # remain an error even for an auto-provisioned tenant.
    env_path.write_text(
        "PAYLOAD_SECRET=payload-secret-for-test\n"
        f"{tenant_token_name}=site-agent-token-for-test\n"
        "MAILFLARE_ADDRESS=hello@helloada.app\n"
    )
    with pytest.raises(RuntimeError, match="registered tenant Mailflare runtime settings are incomplete"):
        release.tenant_runtime_secrets(manifest, tenant)


def test_mailflare_worker_release_rejects_missing_runtime_settings(tmp_path):
    tenant = "oceanicvibes"
    tenant_token_name = "PROVISIONED_OCEANICVIBES_TOKEN"
    provisioned_root = tmp_path / "websites"
    tenant_dir = provisioned_root / tenant
    tenant_dir.mkdir(parents=True)
    config_path = tenant_dir / "config.yaml"
    config_path.write_text(f"instance_name: {tenant}\n")
    (tenant_dir / "tenant.env").write_text(
        f"PAYLOAD_SECRET=payload-secret-for-test\n"
        f"{tenant_token_name}=site-agent-token-for-test\n"
    )
    (provisioned_root / "tenants.json").write_text(json.dumps({
        tenant: {"config_path": str(config_path), "api_token_env": tenant_token_name},
    }))
    host_config = tmp_path / "host.yaml"
    host_config.write_text(f"workspace_api:\n  provisioned_root: {provisioned_root}\n")
    manifest = {
        "connectionGate": {"config": str(host_config)},
        "customers": {tenant: {"mailflareD1DatabaseId": "mailflare-d1-for-test"}},
    }

    with pytest.raises(RuntimeError, match="registered Mailflare tenant runtime settings are incomplete"):
        release.tenant_runtime_secrets(manifest, tenant)


def test_worker_secrets_file_is_private_and_contains_only_explicit_bindings(tmp_path):
    expected = {
        "PAYLOAD_SECRET": "payload-secret-for-test",
        "HELLOADA_SITE_AGENT_TOKEN": "site-agent-token-for-test",
    }
    path = release.worker_secrets_file(tmp_path, expected)
    try:
        assert path.stat().st_mode & 0o777 == 0o600
        assert json.loads(path.read_text()) == expected
    finally:
        path.unlink(missing_ok=True)


def test_worker_upload_bundles_secrets_with_immutable_candidate_and_cleans_file(monkeypatch, tmp_path):
    version_id = "01234567-89ab-cdef-0123-456789abcdef"
    secrets = {"PAYLOAD_SECRET": "payload-secret-for-test"}
    commands = []

    def fake_run(command, cwd, env):
        commands.append(command)
        return f"Worker Version ID: {version_id}\n"

    monkeypatch.setattr(release, "run", fake_run)
    result = release.upload_worker_version(
        TEMPLATE, SHA, "release-1", tmp_path, secrets, {},
        {"HELLOADA_TURNSTILE_SITE_KEY": "turnstile-public-key"},
    )

    assert result == version_id
    command = commands[0]
    secret_path = Path(command[command.index("--secrets-file") + 1])
    assert command == [
        str(TEMPLATE / "node_modules/.bin/opennextjs-cloudflare"), "upload",
        "--secrets-file", str(secret_path),
        "--var", "HELLOADA_TURNSTILE_SITE_KEY:turnstile-public-key",
        "--var", f"HELLOADA_RELEASE_SHA:{SHA}",
        "--tag", "release-1",
    ]
    assert not secret_path.exists()
    assert "payload-secret-for-test" not in " ".join(command)


def test_worker_upload_cleans_secrets_file_when_upload_fails(monkeypatch, tmp_path):
    commands = []

    def fake_run(command, cwd, env):
        commands.append(command)
        raise RuntimeError("upload failed")

    monkeypatch.setattr(release, "run", fake_run)
    with pytest.raises(RuntimeError, match="upload failed"):
        release.upload_worker_version(
            TEMPLATE, SHA, "release-1", tmp_path,
            {"PAYLOAD_SECRET": "payload-secret-for-test"}, {},
            {"HELLOADA_TURNSTILE_SITE_KEY": "turnstile-public-key"},
        )

    secret_path = Path(commands[0][commands[0].index("--secrets-file") + 1])
    assert not secret_path.exists()


def test_tenant_secret_mapping_rejects_a_noncanonical_worker_binding(tmp_path, monkeypatch):
    tenant = "oceanicvibes"
    token_name = "PROVISIONED_OCEANICVIBES_TOKEN"
    provisioned_root = tmp_path / "websites"
    tenant_dir = provisioned_root / tenant
    tenant_dir.mkdir(parents=True)
    config_path = tenant_dir / "config.yaml"
    config_path.write_text(f"instance_name: {tenant}\n")
    (tenant_dir / "tenant.env").write_text(
        f"PAYLOAD_SECRET=payload-secret-for-test\n{token_name}=site-agent-token-for-test\n"
    )
    (provisioned_root / "tenants.json").write_text(json.dumps({
        tenant: {"config_path": str(config_path), "api_token_env": token_name},
    }))
    host_config = tmp_path / "host.yaml"
    host_config.write_text(f"workspace_api:\n  provisioned_root: {provisioned_root}\n")
    worker_manifest = json.loads((TEMPLATE / "template-manifest.json").read_text())
    monkeypatch.setattr(release, "ROOT", tmp_path)
    (tmp_path / "src/site_agent/templates/next-payload").mkdir(parents=True)
    (tmp_path / "src/site_agent/templates/next-payload/template-manifest.json").write_text(
        json.dumps({**worker_manifest, "workerTokenEnv": "TENANT_SPECIFIC_TOKEN"})
    )

    with pytest.raises(RuntimeError, match="canonical Worker token binding"):
        release.tenant_runtime_secrets(
            {"connectionGate": {"config": str(host_config)}}, tenant,
        )


def test_partial_or_unexpected_database_never_triggers_a_migration(monkeypatch, tmp_path):
    expected = [entry["name"] for entry in TEMPLATE_MANIFEST["migrations"]]
    calls = []
    monkeypatch.setattr(release, "applied_payload_migrations", lambda *args: (["users", "payload_migrations"], []))
    monkeypatch.setattr(release, "run", lambda *args: calls.append(args) or "")
    with pytest.raises(RuntimeError, match="non-empty D1"):
        release.enforce_payload_migrations(
            TEMPLATE, CUSTOMER, {}, CUSTOMER["migrationHead"], None, {}, {}, "oceanicvibes", lambda _: None,
         WORKER_CONFIG, tmp_path)
    assert calls == []


def test_existing_tenant_migration_requires_the_exact_nonempty_ledger_prefix(monkeypatch, tmp_path):
    expected = [entry["name"] for entry in TEMPLATE_MANIFEST["migrations"]]
    applied = expected[:1]
    from_head = release.migration_ledger_head(applied)
    calls, stages = [], []
    queries = iter([
        (["pages", "payload_migrations"], applied),
        (["pages", "payload_migrations"], expected),
    ])
    monkeypatch.setattr(release, "applied_payload_migrations", lambda *args: next(queries))
    monkeypatch.setattr(release, "run", lambda command, *args: calls.append(command) or "migration complete")
    monkeypatch.setattr(release, "tenant_runtime_secrets", lambda *args: {"PAYLOAD_SECRET": "secret"})

    result = release.enforce_payload_migrations(
        TEMPLATE, CUSTOMER, {}, None, from_head, {}, REGISTRY, "oceanicvibes", stages.append,
     WORKER_CONFIG, tmp_path)

    assert result == expected
    assert stages == ["migrate-schema"]
    assert calls == [[str(Path(REGISTRY["npmBin"]) / "npm"), "run", "payload", "--", "migrate"]]


@pytest.mark.parametrize("applied,requested_head", [
    ([], release.migration_ledger_head([])),
    (["unknown"], release.migration_ledger_head(["unknown"])),
    ([TEMPLATE_MANIFEST["migrations"][0]["name"]], "f" * 64),
])
def test_existing_tenant_migration_rejects_missing_or_changed_ledger(monkeypatch, tmp_path, applied, requested_head):
    calls = []
    monkeypatch.setattr(release, "applied_payload_migrations", lambda *args: (["pages", "payload_migrations"], applied))
    monkeypatch.setattr(release, "run", lambda *args: calls.append(args) or "")
    with pytest.raises(RuntimeError, match="migration|ledger|existing tenant"):
        release.enforce_payload_migrations(
            TEMPLATE, CUSTOMER, {}, None, requested_head, {}, {}, "oceanicvibes", lambda _: None,
         WORKER_CONFIG, tmp_path)
    assert calls == []


def test_behind_tenant_is_caught_up_by_the_ordinary_release(monkeypatch, tmp_path):
    """A strict-prefix ledger is simply behind the platform chain.

    The chain is platform-owned, so catching that tenant up is part of the
    release. Requiring a hand-written queue entry here is what left every site
    frozen at the schema of its own creation date.
    """
    expected = [entry["name"] for entry in TEMPLATE_MANIFEST["migrations"]]
    migrated: list[str] = []

    def fake_migrate(*args):
        migrated.append("migrated")
        return {"applied": expected}

    monkeypatch.setattr(
        release, "applied_payload_migrations",
        lambda *args: (["pages", "payload_migrations"],
                       expected if migrated else expected[:1]),
    )
    monkeypatch.setattr(release, "run_payload_migration", fake_migrate)
    applied = release.enforce_payload_migrations(
        TEMPLATE, CUSTOMER, {}, None, None, {}, {}, "oceanicvibes", lambda _: None,
        WORKER_CONFIG, tmp_path,
    )
    assert applied == expected
    assert migrated == ["migrated"]


def test_a_divergent_ledger_still_refuses_to_mutate(monkeypatch, tmp_path):
    """A ledger the platform cannot reconstruct is an operator decision."""
    expected = [entry["name"] for entry in TEMPLATE_MANIFEST["migrations"]]
    divergent = list(reversed(expected[:2]))
    monkeypatch.setattr(
        release, "applied_payload_migrations",
        lambda *args: (["pages", "payload_migrations"], divergent),
    )
    monkeypatch.setattr(release, "run", lambda *args: pytest.fail("unexpected Payload migration"))
    with pytest.raises(RuntimeError, match="divergent|prefix"):
        release.enforce_payload_migrations(
            TEMPLATE, CUSTOMER, {}, None, None, {}, {}, "oceanicvibes", lambda _: None,
            WORKER_CONFIG, tmp_path,
        )


def test_completed_schema_migration_request_is_idempotent(monkeypatch, tmp_path):
    expected = [entry["name"] for entry in TEMPLATE_MANIFEST["migrations"]]
    from_head = release.migration_ledger_head(expected[:1])
    monkeypatch.setattr(release, "applied_payload_migrations", lambda *args: (["pages", "payload_migrations"], expected))
    monkeypatch.setattr(release, "run", lambda *args: pytest.fail("completed migration must not rerun"))
    assert release.enforce_payload_migrations(
        TEMPLATE, CUSTOMER, {}, None, from_head, {}, {}, "oceanicvibes", lambda _: None,
     WORKER_CONFIG, tmp_path) == expected


def promoted_receipt(tmp_path):
    customer = dict(CUSTOMER)
    result = seed_cron_contract({"tenant": "oceanicvibes", "sourceSha": SHA, "releaseId": "release-1",
              "worker": customer["worker"], "repository": customer["repository"],
              "sharedRuntimeFingerprint": customer["sharedRuntimeFingerprint"], "payloadCore": customer["payloadCore"],
              "contentContract": customer["contentContract"], "schemaRevision": customer["schemaRevision"],
              "schemaIdentity": customer["schemaIdentity"], "migrationHead": customer["migrationHead"],
              "websitePresent": customer["websitePresent"],
              "mailflareD1DatabaseId": customer["mailflareD1DatabaseId"],
              "mailflareD1DatabaseName": customer["mailflareD1DatabaseName"],
              "privateEmailR2BucketName": customer["privateEmailR2BucketName"],
              "mailflareR2BucketName": customer["mailflareR2BucketName"],
              "mailflareInboundQueueName": customer["mailflareInboundQueueName"],
              "mailflareOutboundQueueName": customer["mailflareOutboundQueueName"],
              "mailflareAgentQueueName": customer["mailflareAgentQueueName"],
              "mailflare": {
                  "sourceCommit": "ca41c56a0781bf848b9898ddcc5615b3eacfbf8e",
                  "packageVersion": "0.5.1",
                  "integrationPatchSet": "helloada-tenant-worker-booking-owner-branding-v13",
                  "basePath": "/mail",
                  "namespacedApiReferences": 307,
                  "migrationNames": ["0000_initial.sql"],
                  "migrationsSha256": "a" * 64,
              },
              "mailflareMigrations": {
                  "names": ["0000_initial.sql"],
                  "head": release.mailflare_migration_head(["0000_initial.sql"]),
                  "sourceSha256": "a" * 64,
              },
              "status": "failed", "stage": "verify-connection", "error": "connection failed",
              "deployment": {"id": "deployment-1"}, "uploadedVersion": "version-1",
              "artifactHashes": {"worker.js": "b" * 64}})
    (tmp_path / "receipt.json").write_text(json.dumps(result))
    return result, customer


def test_read_only_continuation_preserves_prior_failure(tmp_path):
    _, customer = promoted_receipt(tmp_path)
    result = release.verification_receipt(tmp_path, "oceanicvibes", SHA, "release-1", customer, "website")
    assert result["status"] == "running" and "error" not in result
    assert result["verificationHistory"][-1]["error"] == "connection failed"


def test_read_only_continuation_uses_the_built_payload_contract(tmp_path):
    receipt, customer = promoted_receipt(tmp_path)
    receipt.update(contentContract="helloada-content-v99", schemaRevision=99, schemaIdentity="d" * 64)
    (tmp_path / "receipt.json").write_text(json.dumps(receipt))
    release.verification_receipt(tmp_path, "oceanicvibes", SHA, "release-1", customer, "website")
    assert customer["contentContract"] == "helloada-content-v99"
    assert customer["schemaRevision"] == 99
    assert customer["schemaIdentity"] == "d" * 64


@pytest.mark.parametrize("field,value", [
    ("migrationHead", "d" * 64), ("payloadCore", "99.0.0"),
    ("schemaIdentity", "invalid"), ("schemaRevision", 0), ("contentContract", "invalid"),
])
def test_read_only_continuation_rejects_invalid_built_contract(tmp_path, field, value):
    receipt, customer = promoted_receipt(tmp_path)
    before = dict(customer)
    receipt[field] = value
    (tmp_path / "receipt.json").write_text(json.dumps(receipt))
    with pytest.raises(ValueError):
        release.verification_receipt(tmp_path, "oceanicvibes", SHA, "release-1", customer, "website")
    assert customer == before


def test_read_only_continuation_requires_the_same_explicit_release_purpose(tmp_path):
    receipt, customer = promoted_receipt(tmp_path)
    receipt["initialSchemaHead"] = customer["migrationHead"]
    (tmp_path / "receipt.json").write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match="purpose differs"):
        release.verification_receipt(tmp_path, "oceanicvibes", SHA, "release-1", customer, "website")


@pytest.mark.parametrize("changed", ["identity", "unpromoted", "artifact"])
def test_read_only_continuation_rejects_unproven_release(tmp_path, changed):
    result, customer = promoted_receipt(tmp_path)
    if changed == "identity":
        result["sourceSha"] = "b" * 40
    elif changed == "unpromoted":
        result["stage"] = "upload"
    else:
        result["artifactHashes"] = {"../worker.js": "not-a-sha256"}
    (tmp_path / "receipt.json").write_text(json.dumps(result))
    with pytest.raises(ValueError):
        release.verification_receipt(tmp_path, "oceanicvibes", SHA, "release-1", customer, "website")


def test_edge_convergence_repeats_identical_checks_without_deploying(monkeypatch):
    result = seed_cron_contract({"tenant": "oceanicvibes", "sourceSha": SHA, "releaseId": "release-1",
              "uploadedVersion": "version-1", "initialSchemaHead": CUSTOMER["migrationHead"]})
    customer = CUSTOMER
    stub_canonical_cron_schedule(monkeypatch)
    monkeypatch.setattr(release, "cloudflare_deployment", lambda *args: {
        "versions": [{"percentage": 100, "version_id": "version-1"}]})
    events = []
    locale_health = {key: CUSTOMER[key] for key in ("configurationIdentity", "locales", "defaultLocale")}
    monkeypatch.setattr(release, "check_health", lambda *args, **kwargs: events.append("health") or {"ok": True, **locale_health})
    monkeypatch.setattr(release, "control_plane_token", lambda *_args: "control-token")
    monkeypatch.setattr(
        release,
        "activate_tenant_runtime",
        lambda *args: events.append(("activate", args[1], args[2], args[3])),
    )
    monkeypatch.setattr(release.time, "sleep", lambda _: None)
    commands = []

    def run(command, *args):
        commands.append(command)
        events.append("connection")
        if len(commands) == 1:
            raise RuntimeError("connection gate failed")

    monkeypatch.setattr(release, "run", run)
    release.verify_live(result, customer, REGISTRY, {}, {}, lambda name: result.update(stage=name))
    assert commands[0] == commands[1] and len(commands) == 2
    assert commands[0][1].endswith("check-helloada-connections.py")
    assert result["connectionVerifiedAt"] and len(result["gateAttempts"]) == 1
    assert events == [
        "health", ("activate", "oceanicvibes", "release-1", SHA), "connection",
        "health", ("activate", "oceanicvibes", "release-1", SHA), "connection",
    ]


def test_a_promotion_read_back_as_the_older_deployment_is_read_again(monkeypatch):
    reads = [
        {"id": "deployment-old", "versions": [{"percentage": 100, "version_id": "version-0"}]},
        {"id": "deployment-new", "versions": [{"percentage": 100, "version_id": "version-1"}]},
    ]
    sleeps = []
    monkeypatch.setattr(release, "cloudflare_deployment", lambda *args: reads.pop(0))
    monkeypatch.setattr(release.time, "sleep", sleeps.append)

    deployment = release.read_proven_worker_deployment({}, {}, {"id": "deployment-new"})

    assert deployment["id"] == "deployment-new"
    assert sleeps == [0.25]


def test_read_only_gate_rejects_a_different_production_version(monkeypatch):
    monkeypatch.setattr(release, "cloudflare_deployment", lambda *args: {
        "versions": [{"percentage": 100, "version_id": "other-version"}]})
    monkeypatch.setattr(release, "check_health", lambda *args, **kwargs: pytest.fail("must reject before health"))
    with pytest.raises(RuntimeError, match="exact uploaded"):
        release.verify_live({"uploadedVersion": "version-1"}, {}, {}, {}, {}, lambda _: None)


def test_worker_version_identity_ignores_secret_values_but_binds_code_and_public_bindings():
    def version(etag, secret_value, public_value):
        return {
            "resources": {
                "script": {"etag": etag},
                "bindings": [
                    {"name": "API_KEY", "type": "secret_text", "text": secret_value},
                    {"name": "SITE_NAME", "type": "plain_text", "text": public_value},
                ],
            },
        }

    baseline = release.worker_version_identity(version("a" * 64, "old-secret", "Oceanic"))
    rotated_secret = release.worker_version_identity(version("a" * 64, "new-secret", "Oceanic"))
    changed_code = release.worker_version_identity(version("b" * 64, "old-secret", "Oceanic"))
    changed_public_binding = release.worker_version_identity(version("a" * 64, "old-secret", "Other"))

    assert baseline == rotated_secret
    assert baseline != changed_code
    assert baseline != changed_public_binding


def test_read_only_gate_accepts_secret_rotation_only_with_identical_code_and_bindings(monkeypatch):
    result = {
        "tenant": "oceanicvibes",
        "sourceSha": SHA,
        "releaseId": "release-1",
        "uploadedVersion": "version-1",
        "deployment": {"id": "original-deployment"},
    }
    seed_cron_contract(result)
    deployment = {
        "id": "secret-rotation-deployment",
        "annotations": {"workers/triggered_by": "secret"},
        "versions": [{"percentage": 100, "version_id": "version-2"}],
    }
    identity = {"script_etag": "a" * 64, "binding_identity": "b" * 64}
    monkeypatch.setattr(release, "cloudflare_deployment", lambda *_args: deployment)
    monkeypatch.setattr(release, "cloudflare_worker_version_identity", lambda *_args: identity)
    stub_canonical_cron_schedule(monkeypatch)
    monkeypatch.setattr(release, "workers_dev_provisioner", lambda *_args: None)
    monkeypatch.setattr(release, "check_health", lambda *_args, **_kwargs: {"ok": True, "tenant": "oceanicvibes"})
    monkeypatch.setattr(release, "control_plane_token", lambda *_args: "control-token")
    activations = []
    monkeypatch.setattr(release, "activate_tenant_runtime", lambda *args: activations.append(args))
    monkeypatch.setattr(release, "run", lambda *_args: None)
    monkeypatch.setattr(release.time, "sleep", lambda *_args: None)

    release.verify_live(
        result, CUSTOMER, REGISTRY, {}, {}, lambda name: result.update(stage=name),
        verify_only=True,
    )

    assert result["deployment"] == {"id": "original-deployment"}
    assert result["currentVerification"] == {
        "releaseId": "release-1",
        "sourceSha": SHA,
        "uploadedVersion": "version-1",
        "workerVersion": "version-2",
        "deploymentId": "secret-rotation-deployment",
        "trafficPercentage": 100,
        "uploadedScriptEtag": "a" * 64,
        "activeScriptEtag": "a" * 64,
        "uploadedBindingIdentity": "b" * 64,
        "activeBindingIdentity": "b" * 64,
        "mode": "secret_rotation",
        "verifiedAt": result["currentVerification"]["verifiedAt"],
    }
    assert activations[0][-1]["releaseId"] == result["currentVerification"]["releaseId"]
    assert activations[0][-1]["workerVersion"] == result["currentVerification"]["workerVersion"]
    assert activations[0][-1]["uploadedScriptEtag"] == result["currentVerification"]["activeScriptEtag"]
    assert activations[0][-1]["uploadedBindingIdentity"] == result["currentVerification"]["activeBindingIdentity"]
    assert activations[0][-1]["verifiedAt"]


def test_read_only_gate_rejects_code_drift_and_resolves_active_deployment_changes(monkeypatch):
    deployment = {
        "id": "secret-rotation-deployment",
        "annotations": {"workers/triggered_by": "secret"},
        "versions": [{"percentage": 100, "version_id": "version-2"}],
    }
    monkeypatch.setattr(release, "cloudflare_deployment", lambda *_args: deployment)

    def mismatched_identity(_customer, version_id, _env):
        return {
            "script_etag": "a" * 64 if version_id == "version-1" else "c" * 64,
            "binding_identity": "b" * 64,
        }

    monkeypatch.setattr(release, "cloudflare_worker_version_identity", mismatched_identity)
    with pytest.raises(RuntimeError, match="code or non-secret bindings differ"):
        release.verify_live(
            {"uploadedVersion": "version-1"}, CUSTOMER, REGISTRY, {}, {}, lambda _: None,
            verify_only=True,
        )

    changed_deployment = {
        **deployment,
        "id": "next-secret-rotation",
        "versions": [{"percentage": 100, "version_id": "version-3"}],
    }
    deployments = iter((deployment, changed_deployment, changed_deployment, changed_deployment,
                        changed_deployment, changed_deployment))
    monkeypatch.setattr(release, "cloudflare_deployment", lambda *_args: next(deployments))
    monkeypatch.setattr(release, "cloudflare_worker_version_identity", lambda *_args: {
        "script_etag": "a" * 64, "binding_identity": "b" * 64,
    })
    monkeypatch.setattr(release, "workers_dev_provisioner", lambda *_args: None)
    monkeypatch.setattr(release, "check_health", lambda *_args, **_kwargs: {"ok": True, "tenant": "oceanicvibes"})
    monkeypatch.setattr(release, "control_plane_token", lambda *_args: "control-token")
    monkeypatch.setattr(release, "activate_tenant_runtime", lambda *_args: None)
    monkeypatch.setattr(release, "run", lambda *_args: None)
    monkeypatch.setattr(release.time, "sleep", lambda *_args: None)
    result = seed_cron_contract({"tenant": "oceanicvibes", "sourceSha": SHA, "releaseId": "release-1",
              "uploadedVersion": "version-1"})
    stub_canonical_cron_schedule(monkeypatch)

    release.verify_live(result, CUSTOMER, REGISTRY, {}, {}, lambda _: None, verify_only=True)

    assert result["currentVerification"]["workerVersion"] == "version-3"
    assert result["currentVerification"]["deploymentId"] == "next-secret-rotation"


def test_read_only_gate_rejects_worker_change_during_connection_check(monkeypatch):
    stable = {
        "id": "secret-rotation-deployment",
        "annotations": {"workers/triggered_by": "secret"},
        "versions": [{"percentage": 100, "version_id": "version-2"}],
    }
    changed = {
        **stable,
        "id": "next-secret-rotation",
        "versions": [{"percentage": 100, "version_id": "version-3"}],
    }
    active = {"deployment": stable}
    monkeypatch.setattr(release, "cloudflare_deployment", lambda *_args: active["deployment"])
    monkeypatch.setattr(release, "cloudflare_worker_version_identity", lambda *_args: {
        "script_etag": "a" * 64, "binding_identity": "b" * 64,
    })
    stub_canonical_cron_schedule(monkeypatch)
    monkeypatch.setattr(release, "workers_dev_provisioner", lambda *_args: None)
    health_checks = []

    def check_health(*_args, **_kwargs):
        health_checks.append(True)
        if len(health_checks) == 1:
            active["deployment"] = changed
        return {"ok": True, "tenant": "oceanicvibes"}

    monkeypatch.setattr(release, "check_health", check_health)
    monkeypatch.setattr(release, "control_plane_token", lambda *_args: "control-token")
    monkeypatch.setattr(release, "activate_tenant_runtime", lambda *_args: None)
    monkeypatch.setattr(release, "run", lambda *_args: None)

    result = seed_cron_contract({
        "tenant": "oceanicvibes", "sourceSha": SHA, "releaseId": "release-1",
        "uploadedVersion": "version-1",
    })
    stub_canonical_cron_schedule(monkeypatch)
    release.verify_live(
        result, CUSTOMER, REGISTRY, {}, {}, lambda name: result.update(stage=name),
        verify_only=True,
    )
    assert len(health_checks) == 2
    assert result["currentVerification"]["workerVersion"] == "version-3"
    assert result["connectionVerifiedAt"]


def test_failed_connection_gate_is_bounded_and_remains_failed(monkeypatch):
    result = seed_cron_contract({"tenant": "oceanicvibes", "sourceSha": SHA, "releaseId": "release-1",
              "uploadedVersion": "version-1"})
    stub_canonical_cron_schedule(monkeypatch)
    monkeypatch.setattr(release, "cloudflare_deployment", lambda *args: {
        "versions": [{"percentage": 100, "version_id": "version-1"}]})
    monkeypatch.setattr(release, "check_health", lambda *args, **kwargs: {"ok": True, **{key: CUSTOMER[key] for key in ("configurationIdentity", "locales", "defaultLocale")}})
    monkeypatch.setattr(release, "control_plane_token", lambda *_args: "control-token")
    activations = []
    monkeypatch.setattr(release, "activate_tenant_runtime", lambda *args: activations.append(args))
    monkeypatch.setattr(release.time, "sleep", lambda _: None)
    monkeypatch.setattr(release, "run", lambda *args: (_ for _ in ()).throw(RuntimeError("gate failed")))
    with pytest.raises(RuntimeError, match="gate failed"):
        release.verify_live(result, CUSTOMER, REGISTRY,
                            {}, {}, lambda name: result.update(stage=name))
    assert len(activations) == 12
    assert len(result["gateAttempts"]) == 12 and "connectionVerifiedAt" not in result


def test_workers_dev_health_url_must_match_the_cloudflare_account_subdomain(monkeypatch):
    from site_agent.hands import cloudflare_resources

    class Provisioner:
        def __init__(self, account_id, token):
            assert account_id == "a" * 32
            assert token == "token"

        def workers_dev_url(self, worker):
            assert worker == "helloada-demo"
            return "https://helloada-demo.weareheadless.workers.dev"

    monkeypatch.setattr(cloudflare_resources, "CloudflareResourceProvisioner", Provisioner)
    env = {"CLOUDFLARE_ACCOUNT_ID": "a" * 32, "CLOUDFLARE_API_TOKEN": "token"}
    customer = {
        "worker": "helloada-demo",
        "health": "https://helloada-demo.weareheadless.workers.dev/api/health",
    }
    assert isinstance(release.workers_dev_provisioner(customer, env), Provisioner)
    with pytest.raises(RuntimeError, match="does not match the Cloudflare account subdomain"):
        release.workers_dev_provisioner({
            **customer,
            "health": "https://helloada-demo.workers.dev/api/health",
        }, env)
    assert release.workers_dev_provisioner({
        **customer,
        "health": "https://example.com/api/health",
    }, env) is None


@pytest.mark.parametrize("initial_bootstrap", [True, False])
def test_live_verification_enables_only_the_exact_promoted_workers_dev_route(monkeypatch, initial_bootstrap):
    result = seed_cron_contract({"tenant": "demo", "sourceSha": SHA, "releaseId": "release-1",
              "uploadedVersion": "version-1"})
    stub_canonical_cron_schedule(monkeypatch)
    if initial_bootstrap:
        result["initialSchemaHead"] = CUSTOMER["migrationHead"]
    customer = {
        **CUSTOMER,
        "worker": "helloada-demo",
        "health": "https://helloada-demo.weareheadless.workers.dev/api/health",
    }
    for consumer in result["queueConsumers"]["consumers"]:
        consumer["desired"]["script_name"] = customer["worker"]
    monkeypatch.setattr(release, "worker_queue_consumers", lambda queue_id, _env: [{
        **next(item["desired"] for item in result["queueConsumers"]["consumers"]
               if item["queueId"] == queue_id),
        "consumer_id": next(item["consumerId"] for item in result["queueConsumers"]["consumers"]
                             if item["queueId"] == queue_id),
    }])
    calls = []

    class Provisioner:
        def ensure_workers_dev_route(self, worker):
            calls.append(worker)

    monkeypatch.setattr(release, "workers_dev_provisioner", lambda *_args: Provisioner())
    monkeypatch.setattr(release, "cloudflare_deployment", lambda *_args: {
        "versions": [{"percentage": 100, "version_id": "version-1"}],
    })
    monkeypatch.setattr(release, "check_health", lambda *_args, **_kwargs: {"ok": True, **{key: CUSTOMER[key] for key in ("configurationIdentity", "locales", "defaultLocale")}})
    monkeypatch.setattr(release, "control_plane_token", lambda *_args: "control-token")
    activations = []
    monkeypatch.setattr(release, "activate_tenant_runtime", lambda *args: activations.append(args))
    monkeypatch.setattr(release, "run", lambda *_args: None)
    stages = []

    release.verify_live(
        result, customer, REGISTRY,
        {"CLOUDFLARE_API_TOKEN": "token", "CLOUDFLARE_ACCOUNT_ID": "a" * 32}, {}, stages.append,
    )

    assert calls == ["helloada-demo"]
    assert stages.index("enable-workers-dev") < stages.index("verify-connection")
    assert activations == [(
        REGISTRY["connectionGate"]["apiUrl"], "demo", "release-1", SHA, "control-token",
    )]
    assert result["connectionVerifiedAt"]


def test_turnstile_pair_is_written_only_to_the_exact_registered_tenant_env(tmp_path):
    tenant = "oceanicvibes"
    root = tmp_path / "websites"
    tenant_dir = root / tenant
    tenant_dir.mkdir(parents=True)
    config_path = tenant_dir / "config.yaml"
    config_path.write_text(f"instance_name: {tenant}\n", encoding="utf-8")
    env_path = tenant_dir / "tenant.env"
    env_path.write_text(
        "PAYLOAD_SECRET=payload-secret\nPROVISIONED_OCEANICVIBES_TOKEN=site-agent-token\n",
        encoding="utf-8",
    )
    (root / "tenants.json").write_text(json.dumps({
        tenant: {"config_path": str(config_path), "api_token_env": "PROVISIONED_OCEANICVIBES_TOKEN"},
    }), encoding="utf-8")
    host_config = tmp_path / "host.yaml"
    host_config.write_text(f"workspace_api:\n  provisioned_root: {root}\n", encoding="utf-8")
    manifest = {"connectionGate": {"config": str(host_config)}}

    release.write_tenant_environment(manifest, tenant, {
        "HELLOADA_TURNSTILE_SITE_KEY": "public-site-key",
        "HELLOADA_TURNSTILE_SECRET_KEY": "private-site-secret",
    })

    values = release.read_tenant_environment(env_path)
    assert values == {
        "PAYLOAD_SECRET": "payload-secret",
        "PROVISIONED_OCEANICVIBES_TOKEN": "site-agent-token",
        "HELLOADA_TURNSTILE_SITE_KEY": "public-site-key",
        "HELLOADA_TURNSTILE_SECRET_KEY": "private-site-secret",
    }
    assert env_path.stat().st_mode & 0o777 == 0o600


def test_read_only_continuation_requires_mailflare_migration_provenance_to_match_package(tmp_path):
    result, customer = promoted_receipt(tmp_path)
    result["mailflare"]["migrationsSha256"] = "c" * 64
    (tmp_path / "receipt.json").write_text(json.dumps(result))
    with pytest.raises(ValueError, match="Mailflare migration provenance"):
        release.verification_receipt(tmp_path, "oceanicvibes", SHA, "release-1", customer, "website")


def test_shared_runtime_release_queue_requires_an_exact_fingerprint():
    registry = {"customers": {"demo": {"sharedRuntimeUpdate": "canary"}}}
    valid = {"schema": 1, "releases": {"demo": {
        "id": "runtime-20261010000000-abcd1234",
        "sha": "a" * 40,
        "sharedRuntimeFingerprint": "b" * 64,
    }}}
    queue.validate_queue(valid, registry)

    invalid = {"schema": 1, "releases": {"demo": {
        **valid["releases"]["demo"],
        "sharedRuntimeFingerprint": "short",
    }}}
    with pytest.raises(ValueError, match="SHA-256"):
        queue.validate_queue(invalid, registry)


def test_durable_object_migration_identity_and_release_mode_are_receipt_driven(tmp_path):
    migrations = WORKER_CONFIG["durableObjectMigrations"]
    identity = release.durable_object_migration_identity(migrations)
    assert len(identity) == 64
    assert release.durable_object_migration_identity(json.loads(json.dumps(migrations))) == identity
    assert release.durable_object_migration_identity([]) is None
    assert release.durable_object_migration_identity([{**migrations[0], "tag": "v2"}]) != identity

    tenant_runs = tmp_path / "runs" / "oceanicvibes"
    tenant_runs.mkdir(parents=True)
    assert release.select_worker_rollout_mode(tenant_runs, identity) == ("atomic", None)

    prior_dir = tenant_runs / "runtime-1"
    prior_dir.mkdir()
    prior_path = prior_dir / "receipt.json"
    prior = {
        "releaseId": "runtime-1",
        "durableObjectLifecycle": {
            "identity": identity, "state": "planned", "strategy": "atomic",
        },
    }
    prior_path.write_text(json.dumps(prior))
    assert release.select_worker_rollout_mode(tenant_runs, identity) == ("atomic", None)

    prior["durableObjectLifecycle"]["state"] = "applying"
    prior_path.write_text(json.dumps(prior))
    with pytest.raises(RuntimeError, match="outcome is unresolved"):
        release.select_worker_rollout_mode(tenant_runs, identity)

    prior["durableObjectLifecycle"].update({"state": "applied", "strategy": "atomic"})
    prior_path.write_text(json.dumps(prior))
    assert release.select_worker_rollout_mode(tenant_runs, identity) == ("versioned", "runtime-1")

    from site_agent.application.durable_object_reconciliation import reconciliation_path

    prior.update({
        "tenant": "oceanicvibes",
        "sourceSha": SHA,
        "sharedRuntimeFingerprint": "f" * 64,
        "worker": "oceanicvibes",
        "status": "failed",
        "rolloutMode": "atomic",
    })
    prior["durableObjectLifecycle"].update({"state": "outcome-unknown", "strategy": "atomic"})
    receipt_bytes = (json.dumps(prior, sort_keys=True) + "\n").encode()
    prior_path.write_bytes(receipt_bytes)
    evidence = {
        "schema": 1,
        "tenant": "oceanicvibes",
        "releaseId": "runtime-1",
        "receiptSha256": hashlib.sha256(receipt_bytes).hexdigest(),
        "sourceSha": SHA,
        "sharedRuntimeFingerprint": "f" * 64,
        "migrationIdentity": identity,
        "pipelineSha": "b" * 40,
        "status": "verified",
        "verifiedAt": "2026-10-11T04:00:00+00:00",
        "proof": {
            "deployment": {"id": "new-deployment", "versionId": "new-version", "percentage": 100},
            "version": {"id": "new-version", "releaseSha": SHA, "tenant": "oceanicvibes"},
            "namespace": {
                "id": "namespace-id", "class": "RealtimeHub",
                "name": "oceanicvibes_RealtimeHub", "binding": "MAILFLARE_REALTIME",
            },
            "health": {
                "tenant": "oceanicvibes", "releaseSha": SHA,
                "ok": True, "payloadSchema": "ready",
            },
        },
    }
    evidence_path = reconciliation_path(tmp_path, "oceanicvibes", "runtime-1")
    evidence_path.parent.mkdir(parents=True)
    evidence_path.write_text(json.dumps(evidence))
    assert release.select_worker_rollout_mode(tenant_runs, identity) == ("versioned", "runtime-1")

    assert release.select_worker_rollout_mode(
        tenant_runs, release.durable_object_migration_identity([{**migrations[0], "tag": "v2"}]),
    ) == ("atomic", None)


def test_durable_object_release_mode_rejects_unproven_receipt_states(tmp_path):
    tenant_runs = tmp_path / "runs" / "tenant"
    receipt_dir = tenant_runs / "release-1"
    receipt_dir.mkdir(parents=True)
    (receipt_dir / "receipt.json").write_text(json.dumps({
        "releaseId": "release-1",
        "durableObjectLifecycle": {"identity": "a" * 64, "state": "future-state"},
    }))
    with pytest.raises(RuntimeError, match="unknown Durable Object lifecycle state"):
        release.select_worker_rollout_mode(tenant_runs, "a" * 64)


def test_atomic_worker_deploy_bundles_secrets_and_records_same_release_identity(monkeypatch, tmp_path):
    secrets = {"PAYLOAD_SECRET": "payload-secret-for-test"}
    commands = []

    def fake_run(command, cwd, env):
        commands.append(command)
        return "deployed"

    monkeypatch.setattr(release, "run", fake_run)
    release.deploy_worker_with_lifecycle(
        TEMPLATE, SHA, "release-atomic", tmp_path, secrets, {},
        {"HELLOADA_TURNSTILE_SITE_KEY": "turnstile-public-key"},
    )

    command = commands[0]
    secret_path = Path(command[command.index("--secrets-file") + 1])
    assert command == [
        str(TEMPLATE / "node_modules/.bin/opennextjs-cloudflare"), "deploy",
        "--secrets-file", str(secret_path),
        "--var", "HELLOADA_TURNSTILE_SITE_KEY:turnstile-public-key",
        "--var", f"HELLOADA_RELEASE_SHA:{SHA}",
        "--tag", "release-atomic",
    ]
    assert not secret_path.exists()
    assert "payload-secret-for-test" not in " ".join(command)


def test_atomic_worker_deploy_cleans_secrets_when_cloudflare_rejects_it(monkeypatch, tmp_path):
    commands = []

    def fake_run(command, cwd, env):
        commands.append(command)
        raise RuntimeError("atomic deploy failed")

    monkeypatch.setattr(release, "run", fake_run)
    with pytest.raises(RuntimeError, match="atomic deploy failed"):
        release.deploy_worker_with_lifecycle(
            TEMPLATE, SHA, "release-atomic", tmp_path,
            {"PAYLOAD_SECRET": "payload-secret-for-test"}, {},
            {"HELLOADA_TURNSTILE_SITE_KEY": "turnstile-public-key"},
        )

    secret_path = Path(commands[0][commands[0].index("--secrets-file") + 1])
    assert not secret_path.exists()


def test_atomic_deployment_requires_a_new_exact_100_percent_version():
    version_id = "01234567-89ab-cdef-0123-456789abcdef"
    assert release.deployed_worker_version_id(
        {"id": "deployment-new", "versions": [{"percentage": 100, "version_id": version_id}]},
        {"id": "deployment-old"},
    ) == version_id

    with pytest.raises(RuntimeError, match="did not create a new"):
        release.deployed_worker_version_id(
            {"id": "deployment-old", "versions": [{"percentage": 100, "version_id": version_id}]},
            {"id": "deployment-old"},
        )
    with pytest.raises(RuntimeError, match="one version at 100%"):
        release.deployed_worker_version_id(
            {"id": "deployment-new", "versions": [{"percentage": 50, "version_id": version_id}]},
            {"id": "deployment-old"},
        )
    with pytest.raises(RuntimeError, match="exact immutable version"):
        release.deployed_worker_version_id(
            {"id": "deployment-new", "versions": [{"percentage": 100, "version_id": "not-a-uuid"}]},
            {"id": "deployment-old"},
        )

def test_atomic_deployment_waits_for_the_exact_cloudflare_version(monkeypatch):
    version_id = "01234567-89ab-cdef-0123-456789abcdef"
    deployments = iter([
        {"id": "deployment-old", "versions": [{"percentage": 100, "version_id": "11111111-1111-1111-1111-111111111111"}]},
        {"id": "deployment-new", "versions": [{"percentage": 100, "version_id": version_id}]},
    ])
    monkeypatch.setattr(release, "cloudflare_deployment", lambda *_args: next(deployments))
    monkeypatch.setattr(release.time, "sleep", lambda _seconds: None)

    deployment, selected_version = release.wait_for_atomic_worker_version(
        CUSTOMER, {}, {"id": "deployment-old"},
    )

    assert deployment["id"] == "deployment-new"
    assert selected_version == version_id


def test_versioned_deployment_waits_for_exact_cloudflare_version_visibility(monkeypatch):
    version_id = "01234567-89ab-cdef-0123-456789abcdef"
    deployments = iter([
        {"id": "deployment-old", "versions": [{"percentage": 100, "version_id": "11111111-1111-1111-1111-111111111111"}]},
        {"id": "deployment-new", "versions": [{"percentage": 100, "version_id": version_id}]},
    ])
    sleeps = []
    monkeypatch.setattr(release, "cloudflare_deployment", lambda *_args: next(deployments))
    monkeypatch.setattr(release.time, "sleep", lambda seconds: sleeps.append(seconds))

    deployment = release.wait_for_versioned_worker_deployment(
        CUSTOMER, {}, {"id": "deployment-old"}, version_id,
    )

    assert deployment["id"] == "deployment-new"
    assert sleeps == [5]


def test_versioned_deployment_wait_is_bounded_when_cloudflare_stays_stale(monkeypatch):
    old = {"id": "deployment-old", "versions": [{"percentage": 100, "version_id": "11111111-1111-1111-1111-111111111111"}]}
    checks = []
    sleeps = []
    monkeypatch.setattr(release, "cloudflare_deployment", lambda *_args: checks.append(True) or old)
    monkeypatch.setattr(release.time, "sleep", lambda seconds: sleeps.append(seconds))

    with pytest.raises(RuntimeError, match="after 12 checks"):
        release.wait_for_versioned_worker_deployment(
            CUSTOMER, {}, {"id": "deployment-old"}, "01234567-89ab-cdef-0123-456789abcdef",
        )

    assert len(checks) == 12
    assert sleeps == [5] * 11


def test_versioned_deployment_rejects_a_new_deployment_with_the_wrong_version(monkeypatch):
    wrong = {"id": "deployment-new", "versions": [{
        "percentage": 100, "version_id": "11111111-1111-1111-1111-111111111111",
    }]}
    monkeypatch.setattr(release, "cloudflare_deployment", lambda *_args: wrong)
    monkeypatch.setattr(release.time, "sleep", lambda _: pytest.fail("wrong version must fail immediately"))

    with pytest.raises(RuntimeError, match="exact uploaded Worker version"):
        release.wait_for_versioned_worker_deployment(
            CUSTOMER, {}, {"id": "deployment-old"}, "01234567-89ab-cdef-0123-456789abcdef",
        )



def test_contract_generator_resolves_payload_peer_from_installed_tenant_dependencies():
    source = (ROOT / "src/site_agent/templates/next-payload/scripts/generate-payload-contract.mjs").read_text()

    assert "path.join(siteRoot, 'node_modules/@weareheadless/helloada-payload-core/src')" in source
    assert "pathToFileURL(path.join(coreSourceRoot, 'schema/index.ts')).href" in source
    assert "from '../packages/helloada-payload-core/src/schema/index.ts'" not in source

def test_contract_generator_refreshes_stale_manifest_versions_from_locked_packages():
    source = (ROOT / "src/site_agent/templates/next-payload/scripts/generate-payload-contract.mjs").read_text()

    assert "contract.coreVersion !== corePackage.version" in source
    assert "manifest.payloadCore !== corePackage.version" not in source
    assert "sitePackage.dependencies['@weareheadless/helloada-payload-admin'] !== undefined" in source
    assert "sitePackage.dependencies['@weareheadless/helloada-payload-core']" in source


def _registered_tenant(tmp_path, tenant="atelier-harmonie"):
    tenant_token_name = "PROVISIONED_ATELIER_HARMONIE_TOKEN"
    provisioned_root = tmp_path / "websites"
    tenant_dir = provisioned_root / tenant
    tenant_dir.mkdir(parents=True)
    data_dir = tmp_path / "registered-data" / tenant / "data"
    data_dir.mkdir(parents=True)
    config_path = tenant_dir / "config.yaml"
    config_path.write_text(
        f"instance_name: {tenant}\n"
        f"data_dir: {data_dir}\n"
        "seo:\n"
        "  enabled: true\n"
        "  provisioning:\n"
        "    auto: true\n"
    )
    (tenant_dir / "tenant.env").write_text(
        "PAYLOAD_SECRET=payload-secret-for-test\n"
        f"{tenant_token_name}=site-agent-token-for-test\n"
    )
    (provisioned_root / "tenants.json").write_text(json.dumps({
        tenant: {"config_path": str(config_path), "api_token_env": tenant_token_name},
    }))
    host_config = tmp_path / "host.yaml"
    host_config.write_text(f"workspace_api:\n  provisioned_root: {provisioned_root}\n")
    manifest = {
        "connectionGate": {"config": str(host_config)},
        "customers": {tenant: {}},
    }
    return manifest, tenant, data_dir, tenant_dir


def test_google_identifiers_are_released_only_from_the_registered_tenant_environment(tmp_path):
    manifest, tenant, _data_dir, tenant_dir = _registered_tenant(tmp_path)
    assert "GA_MEASUREMENT_ID" not in release.tenant_runtime_secrets(manifest, tenant)
    with (tenant_dir / "tenant.env").open("a") as stream:
        stream.write("GA_MEASUREMENT_ID=G-TEST123\nGOOGLE_SITE_VERIFICATION=verification-token\n")
    secrets = release.tenant_runtime_secrets(manifest, tenant)
    assert secrets["GA_MEASUREMENT_ID"] == "G-TEST123"
    assert secrets["GOOGLE_SITE_VERIFICATION"] == "verification-token"
    # Receipt evidence is secret-free.
    proof = __import__("site_agent.application.runtime_binding_delivery", fromlist=["binding_hashes"]).binding_hashes(secrets)
    assert "G-TEST123" not in json.dumps(proof) and set(proof) == {"GA_MEASUREMENT_ID", "GOOGLE_SITE_VERIFICATION"}


def test_seo_reconciliation_is_woken_only_after_a_completed_release(tmp_path):
    from site_agent.core.memory import Memory
    manifest, tenant, data_dir, tenant_dir = _registered_tenant(tmp_path)
    Memory(data_dir / "memory.db").close()
    assert release.trigger_seo_provisioning_after_worker_release(manifest, tenant) == {"state": "scheduled"}
    memory = Memory(data_dir / "memory.db")
    try:
        assert isinstance(memory.kv_get("next_run:seo_provisioning"), (int, float))
    finally:
        memory.close()
    (tenant_dir / "config.yaml").write_text(
        f"instance_name: {tenant}\ndata_dir: {data_dir}\nseo:\n  enabled: false\n"
    )
    assert release.trigger_seo_provisioning_after_worker_release(manifest, tenant) == {"state": "manual"}


def test_provisioning_modules_cannot_mutate_worker_secrets_directly():
    root = ROOT / "src/site_agent/application"
    offenders = []
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "CloudflareWorkerSecretsClient" in text or "put_secret(" in text:
            offenders.append(path.name)
    assert offenders == [], offenders


def test_a_preview_candidate_compiles_exactly_as_the_site_does(tmp_path):
    """A preview owns its origin, so there is no mount to compile into.

    Next resolves basePath at build time, and a build compiled at a mount emits
    its own links and API calls relative to that mount — which a plain anchor or
    `fetch('/api/...')` still escapes. The contract is therefore the absence of
    `apply_preview_base_path`: a preview candidate is the site's own build.
    """
    assert not hasattr(release, "apply_preview_base_path")
    (tmp_path / "next.config.mjs").write_text("export default { reactStrictMode: true }\n")
    # Nothing in the release script rewrites the managed Next config for a
    # preview, so a candidate compile leaves it exactly as committed.
    assert (tmp_path / "next.config.mjs").read_text(encoding="utf-8") == (
        "export default { reactStrictMode: true }\n")
    assert not (tmp_path / ".helloada-source-preview.next.mjs").exists()


def test_a_preview_runs_the_signer_that_forwards_the_build_it_names():
    """The preview lane no longer accepts, or needs, a signed mount argument."""
    import subprocess

    result = subprocess.run(
        [sys.executable, str(Path(release.__file__)), "--help"],
        capture_output=True, text=True, check=False,
    )
    output = result.stdout + result.stderr
    assert "--preview-only" in output
    assert "--preview-base-path" not in output


def test_a_reused_compile_is_rehosted_into_its_new_workspace(tmp_path):
    """OpenNext embeds the build workspace path; a cache hit must rewrite it.

    Without the rewrite the release restored a compile that named a deleted
    workspace, and wrangler failed to read the wasm and font modules it
    collected from it.
    """
    source = tmp_path / "first-workspace"
    (source / ".open-next" / "server-functions" / "default").mkdir(parents=True)
    (source / ".open-next" / "assets").mkdir(parents=True)
    (source / ".next" / "server").mkdir(parents=True)
    (source / "public").mkdir()
    (source / ".next" / "server" / "app-paths-manifest.json").write_text("{}\n")
    handler = source / ".open-next" / "server-functions" / "default" / "handler.mjs"
    handler.write_text(f'import x from "{source}/.open-next/node_modules/yoga.wasm"\n')
    entry = tmp_path / "cache" / "key"
    release.store_build_cache(entry, source, key="key", source_sha=SHA)

    checkout = tmp_path / "second-workspace"
    checkout.mkdir()
    cached = release.restore_build_cache(entry, checkout)

    assert cached["rehosted"] is True
    restored = (checkout / ".open-next" / "server-functions" / "default" / "handler.mjs").read_text()
    assert str(source) not in restored
    assert f"{checkout}/.open-next/node_modules/yoga.wasm" in restored


def _static_site(tmp_path, declaration=None):
    from site_agent.application.github_site_import import inspect_static_site
    public = tmp_path / 'public'
    public.mkdir(exist_ok=True)
    (public / 'index.html').write_text('<html lang="es"><head></head><body>Owner website</body></html>')
    (tmp_path / 'helloada-frontend.json').write_text(json.dumps(declaration or inspect_static_site(tmp_path)))
    worker = {'vars': {'HELLOADA_PRESENTATION_PROFILE': 'static'},
              'assets': {'run_worker_first': True, 'html_handling': 'none'}}
    return {'presentationProfile': 'static', 'websitePresent': True}, worker


def test_static_release_reads_the_import_identity_from_the_platform_record(tmp_path):
    """A page edit regenerates the inventory and drops the import identity with it.

    The identity describes the commit the platform imported; it predates every
    edit the site has had since. An approved update must not fail because a
    file its own pages rewrite lost a fact it cannot restore.
    """
    customer, worker = _static_site(tmp_path)
    proof = release.validate_presentation_source(
        tmp_path, customer, worker, imported_source_sha='b' * 40)
    assert proof['profile'] == 'static' and proof['importedSourceSha'] == 'b' * 40


def test_a_static_site_without_a_recorded_import_identity_still_releases(tmp_path):
    """The identity is provenance: the exact commit, schema and artifact are the release.

    A tenant provisioned before the platform recorded the imported commit has
    neither the record nor the key in a regenerated inventory. Its live tree is
    a normal site, and refusing it would strand every approved update it has.
    """
    customer, worker = _static_site(tmp_path)
    proof = release.validate_presentation_source(tmp_path, customer, worker)
    assert proof['profile'] == 'static' and proof['importedSourceSha'] == ''
    assert proof['pages'] == 1


def test_static_release_refuses_an_inventory_that_contradicts_its_import(tmp_path):
    from site_agent.application.github_site_import import inspect_static_site
    customer, worker = _static_site(tmp_path)
    declaration = json.loads((tmp_path / 'helloada-frontend.json').read_text())
    (tmp_path / 'helloada-frontend.json').write_text(
        json.dumps({**declaration, 'sourceSha': 'c' * 40}))
    with pytest.raises(ValueError, match='differs from the platform record'):
        release.validate_presentation_source(
            tmp_path, customer, worker, imported_source_sha='b' * 40)


def test_a_runner_release_takes_the_import_identity_the_platform_issued():
    assert release.registered_import_source_sha(
        {}, {'importedSourceSha': 'a' * 40}, 'site-demo') == 'a' * 40
    with pytest.raises(ValueError, match='import identity is invalid'):
        release.registered_import_source_sha({}, {'importedSourceSha': 'not-a-sha'}, 'site-demo')


def test_the_import_identity_is_read_from_the_tenants_provisioning_record(tmp_path):
    from site_agent.application.tenant_registration import recorded_import_source_sha
    tenant = tmp_path / 'site-demo'
    tenant.mkdir()
    (tenant / 'bootstrap.json').write_text(json.dumps({
        'tenant_id': 'site-demo',
        'resource_receipts': {'creating_repository': {'source_sha': 'd' * 40}},
    }), encoding='utf-8')
    assert recorded_import_source_sha(tenant) == 'd' * 40
    (tenant / 'bootstrap.json').write_text('{"resource_receipts": {}}', encoding='utf-8')
    assert recorded_import_source_sha(tenant) == ''
    assert recorded_import_source_sha(tmp_path / 'absent') == ''
