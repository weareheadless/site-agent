from __future__ import annotations

import sys
import datetime
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from site_agent.application import preview_host, source_deployment
from site_agent.core.memory import Memory


def test_revision_marker_is_written_only_to_the_detached_worktree(tmp_path):
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(tmp_path), "preview_branch": "preview"}},
    )
    try:
        marker = service._write_revision_marker(tmp_path, "A" * 40)
        assert marker.read_text(encoding="utf-8") == ("a" * 40) + "\n"
        assert marker.relative_to(tmp_path).as_posix() == "public/site-agent-revision.txt"
    finally:
        service.close()


def test_candidate_preview_retains_ready_result_after_a_newer_compile_fails(tmp_path):
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    try:
        service._jobs["preview-a"] = {
            "id": "preview-a", "design_run_id": "run-a", "mode": "compiled_preview",
            "commit": "a" * 40, "status": "ready", "preview_url": "/api/workspace/source/preview/preview-a/runtime/",
            "created_at": "2026-11-01T10:00:00+00:00",
        }
        service._jobs["failed-a"] = {
            "id": "failed-a", "design_run_id": "run-a", "mode": "compiled_preview",
            "commit": "a" * 40, "status": "failed", "created_at": "2026-11-02T10:00:00+00:00",
        }
        assert service.preview_for_candidate("run-a", "a" * 40)["id"] == "preview-a"
        del service._jobs["preview-a"]
        assert service.preview_for_candidate("run-a", "a" * 40)["id"] == "failed-a"
        assert service.preview_for_candidate("other-run", "a" * 40) == {}
    finally:
        service.close()


def test_preview_inventory_uses_only_the_host_owned_implementation(tmp_path):
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(tmp_path), "preview_branch": "preview"},
         "source_deployment": {"inventory_script": "customer-controlled-inventory.ts"}},
    )
    try:
        command = service._inventory_command(tmp_path, tmp_path)
        assert command[:2] == [sys.executable, str(source_deployment.Path(source_deployment.__file__).with_name("source_inventory.py").resolve())]
        assert command[-4:] == ["--root", str(tmp_path), "--presentation-profile", "payload"]
    finally:
        service.close()


def test_preview_inventory_follows_the_tenants_declared_presentation_profile(tmp_path):
    """A static presentation owns its copy, so the inventory is told so.

    The same command runs for every tenant; only the profile it carries differs,
    and it comes from the tenant's own site declaration rather than the caller.
    """
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(tmp_path), "preview_branch": "preview",
                  "presentation_profile": "static"}},
    )
    try:
        assert service._inventory_command(tmp_path, tmp_path)[-2:] == ["--presentation-profile", "static"]
    finally:
        service.close()


def test_source_deployment_build_environment_forces_production_mode(tmp_path):
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(tmp_path), "preview_branch": "preview"}},
        env={"NODE_ENV": "development", "PATH": "/usr/bin:/bin"},
    )
    try:
        assert service._child_env()["NODE_ENV"] == "development"
        assert service._child_env(production=True)["NODE_ENV"] == "production"
    finally:
        service.close()


def test_candidate_preview_environment_never_receives_platform_or_tenant_credentials(tmp_path):
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(tmp_path)}},
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": "/tmp/preview-home",
            "NODE_ENV": "development",
            "CLOUDFLARE_API_TOKEN": "cloudflare-production-token",
            "CLOUDFLARE_ACCOUNT_ID": "production-account",
            "PAYLOAD_SECRET": "tenant-signing-secret",
            "PAYLOAD_GATEWAY_TOKEN": "tenant-service-token",
            "GITHUB_TOKEN": "github-write-token",
            "OPENAI_API_KEY": "model-provider-key",
            "AWS_SECRET_ACCESS_KEY": "storage-secret",
        },
    )
    try:
        preview = service._preview_env(production=True)
        assert preview["NODE_ENV"] == "production"
        assert preview["HELLOADA_PREVIEW_MODE"] == "1"
        assert preview["HOME"] != "/tmp/preview-home"
        assert preview["NPM_CONFIG_CACHE"].startswith(preview["HOME"])
        assert preview["PAYLOAD_SECRET"] != "tenant-signing-secret"
        assert len(preview["PAYLOAD_SECRET"]) >= 32
        assert not {
            "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "PAYLOAD_GATEWAY_TOKEN",
            "GITHUB_TOKEN", "OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY",
        } & set(preview)
    finally:
        service.close()


def test_candidate_validation_commands_use_the_restricted_preview_environment(monkeypatch, tmp_path):
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(tmp_path)}},
        env={"PATH": "/usr/bin:/bin", "PAYLOAD_GATEWAY_TOKEN": "must-not-leak"},
    )
    observed = {}

    def run(command, **kwargs):
        observed.update(kwargs["env"])
        return source_deployment.subprocess.CompletedProcess(command, 0, "ok", "")

    monkeypatch.setattr(source_deployment.subprocess, "run", run)
    try:
        service._check(["npm", "ci"], tmp_path, "dependencies", 30)
        assert "PAYLOAD_GATEWAY_TOKEN" not in observed
        assert observed["HELLOADA_PREVIEW_MODE"] == "1"
        assert observed["PAYLOAD_SECRET"]
    finally:
        service.close()


def test_source_preview_uses_payload_revisions_from_the_persisted_review_draft(tmp_path):
    effect = {
        "kind": "collection",
        "operation": "update",
        "target": "pages",
        "document_id": "17",
        "revision": "sha256:" + "a" * 64,
        "locale": "es-MX",
        "fields": ["sections"],
        "summary": "Change the homepage copy",
    }
    encoded = json.dumps([effect], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    revision_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    memory = Memory(tmp_path / "memory.db")
    draft_id = memory.save_draft(
        "Homepage change", "diff", kind="merge",
        meta={"payload_effects": [effect], "payload_revision_set_hash": revision_hash},
    )
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(tmp_path)}}, memory=memory,
    )
    try:
        effects, verified_hash = service._reviewed_payload_effects(
            draft_id,
            {"payload_effects": [effect], "payload_revision_set_hash": revision_hash},
        )
        assert effects == [effect]
        assert verified_hash == revision_hash
        with pytest.raises(source_deployment.SourceDeploymentError, match="does not match the reviewed"):
            service._reviewed_payload_effects(draft_id, {"payload_revision_set_hash": "0" * 64})
    finally:
        service.close()
        memory.close()


def test_compiled_candidate_is_checked_against_frontend_allowlist_before_build(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Site Agent Test")
    git("config", "user.email", "site-agent-test@example.invalid")
    presentation = repo / "src/components/site/presentation/Hero.tsx"
    presentation.parent.mkdir(parents=True)
    presentation.write_text("export const Hero = () => <h1>Base</h1>\n", encoding="utf-8")
    package_json = repo / "package.json"
    package_json.write_text('{"name":"tenant-site"}\n', encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    base_sha = git("rev-parse", "HEAD")

    presentation.write_text("export const Hero = () => <h1>Candidate</h1>\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "presentation change")
    candidate_sha = git("rev-parse", "HEAD")
    memory = Memory(tmp_path / "memory.db")
    draft_id = memory.save_draft(
        "Candidate", "diff", kind="merge",
        meta={"base_sha": base_sha, "candidate_sha": candidate_sha},
    )
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(repo)}, "design_engine": {"build_profile": "next_react"}},
        memory=memory,
    )
    try:
        result = service._verify_candidate_source_boundary(repo, candidate_sha, draft_id)
        assert result["ok"] is True
        assert result["changed_files"] == 1

        package_json.write_text('{"name":"tenant-site","scripts":{"preinstall":"node evil.js"}}\n', encoding="utf-8")
        git("add", ".")
        git("commit", "-m", "attempt to change package scripts")
        prohibited_sha = git("rev-parse", "HEAD")
        bad_draft_id = memory.save_draft(
            "Unsafe candidate", "diff", kind="merge",
            meta={"base_sha": base_sha, "candidate_sha": prohibited_sha},
        )
        with pytest.raises(source_deployment.SourceDeploymentError, match="platform-owned or non-presentation"):
            service._verify_candidate_source_boundary(repo, prohibited_sha, bad_draft_id)
    finally:
        service.close()
        memory.close()


def test_pipeline_commits_on_the_preview_branch_are_not_the_owner_change(tmp_path):
    """The review boundary measures content against the build base.

    A candidate built on the preview branch inherits the release pipeline's own
    commits. Both branches then carry the same platform files with separate
    history, and a merge-base diff would attribute the pipeline's commits to the
    owner's change and refuse a preview that publishes nothing extra.
    """
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Site Agent Test")
    git("config", "user.email", "site-agent-test@example.invalid")
    presentation = repo / "src/components/site/presentation/Hero.tsx"
    presentation.parent.mkdir(parents=True)
    presentation.write_text("export const Hero = () => <h1>Base</h1>\n", encoding="utf-8")
    workflow = repo / ".github/workflows/release-build.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: release\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")

    # The pipeline commits its own platform files on main, then on preview.
    git("checkout", "-q", "-b", "preview")
    workflow.write_text("name: release\n# refreshed on preview\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "pipeline: refresh the preview workflow")
    built_from = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    workflow.write_text("name: release\n# refreshed on main\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "pipeline: refresh the main workflow")
    base_sha = git("rev-parse", "HEAD")

    git("checkout", "-q", "preview")
    presentation.write_text("export const Hero = () => <h1>Candidate</h1>\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "presentation change")
    candidate_sha = git("rev-parse", "HEAD")

    memory = Memory(tmp_path / "memory.db")
    draft_id = memory.save_draft(
        "Candidate", "diff", kind="merge",
        meta={"base_sha": base_sha, "candidate_sha": candidate_sha, "built_from_sha": built_from},
    )
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(repo)}, "design_engine": {"build_profile": "next_react"}},
        memory=memory,
    )
    try:
        result = service._verify_candidate_source_boundary(repo, candidate_sha, draft_id)

        assert result["ok"] is True
        assert result["changed_files"] == 1

        # A platform file the builder really edits is still refused: the
        # narrowing only drops paths the candidate did not author.
        workflow.write_text("name: release\n# builder edit\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-m", "touch the workflow")
        edited_sha = git("rev-parse", "HEAD")
        edited_draft = memory.save_draft(
            "Unsafe candidate", "diff", kind="merge",
            meta={"base_sha": base_sha, "candidate_sha": edited_sha, "built_from_sha": built_from},
        )
        with pytest.raises(source_deployment.SourceDeploymentError, match="platform-owned or non-presentation"):
            service._verify_candidate_source_boundary(repo, edited_sha, edited_draft)
    finally:
        service.close()
        memory.close()


def test_an_empty_preview_homepage_names_the_route_and_the_unpublished_page(tmp_path):
    """The owner and the agent read this message; a bare HTTP 404 is not it."""

    class _Gateway:
        def __init__(self, status):
            self.status = status

        def read(self, collection, *, identifier, identifier_kind, draft, locale):
            assert (collection, identifier, identifier_kind, draft) == ("pages", "home", "slug", False)
            return {"id": "1", "slug": "home", "_status": self.status}

    for status, expected in (("draft", "no published home document"), ("published", "")):
        service = source_deployment.SourceDeploymentService(
            {"site": {"clone_path": str(tmp_path)}},
        )
        service.payload_gateway = _Gateway(status)
        try:
            message = service._preview_unavailable_reason(
                {"id": "job-1"},
                source_deployment.SourceDeploymentError(
                    "compiled preview homepage returned HTTP 404; refusing to mark an unrendered site ready"
                ),
            )
            assert "HTTP 404" in message
            assert "HTTP Error 404" not in message
            if expected:
                assert expected in message
            else:
                assert "no published home document" not in message
        finally:
            service.close()


def test_the_cause_survives_the_runtime_log_ahead_of_its_truncation(tmp_path):
    """The job error is stored with a hard bound: the reason is not last."""

    class _Gateway:
        def read(self, *_args, **_kwargs):
            return {"id": "1", "slug": "home", "_status": "draft"}

    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    service.payload_gateway = _Gateway()
    log = tmp_path / "runtime.log"
    log.write_text("Environment Variable local\n" + ("env.NOISE (" + "x" * 40 + ")\n") * 40)
    service._runtime_logs["job-1"] = (None, log)
    try:
        message = service._preview_unavailable_reason(
            {"id": "job-1"},
            source_deployment.SourceDeploymentError("compiled preview homepage returned HTTP 404"),
        )
        assert message.index("no published home document") < message.index("preview runtime log:")
        assert len(message) < 1_000
    finally:
        service.close()


def test_a_gateway_that_cannot_answer_adds_no_claim(tmp_path):
    class _Broken:
        def read(self, *_args, **_kwargs):
            raise RuntimeError("gateway unavailable")

    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    service.payload_gateway = _Broken()
    try:
        message = service._preview_unavailable_reason(
            {"id": "job-1"}, source_deployment.SourceDeploymentError("the route refused to render"),
        )
        assert message == "the route refused to render"
    finally:
        service.close()


def test_compiled_preview_does_not_report_a_404_homepage_as_ready(tmp_path):
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(tmp_path)}},
    )
    try:
        assert service._preview_root_is_ready(200) is True
        assert service._preview_root_is_ready(204) is False
        with pytest.raises(source_deployment.SourceDeploymentError, match="HTTP 404; refusing to mark"):
            service._preview_root_is_ready(404)
    finally:
        service.close()


def test_retained_design_can_supply_preview_identity_before_owner_review(tmp_path, monkeypatch):
    memory = Memory(tmp_path / "memory.db")
    run = {"run_id": "retained", "status": "validating", "mode": "production_candidate",
           "publishable": True, "base_sha": "a" * 40, "candidate_sha": "b" * 40,
           "candidate_ref": "refs/ada-design/retained"}
    monkeypatch.setattr(memory, "get_design_run", lambda identifier: run if identifier == "retained" else None)
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(tmp_path)}}, memory=memory,
    )
    try:
        assert service._retained_design_run("retained", "b" * 40) == run
        with pytest.raises(source_deployment.SourceDeploymentError, match="exact candidate"):
            service._retained_design_run("retained", "c" * 40)
        run["publishable"] = False
        with pytest.raises(source_deployment.SourceDeploymentError, match="managed candidate"):
            service._retained_design_run("retained", "b" * 40)
    finally:
        service.close()
        memory.close()


def test_candidate_preview_lookup_is_read_only_and_exact(tmp_path):
    """#570: a retained candidate is viewable before its review draft exists."""
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(tmp_path), "preview_branch": "preview"}},
    )
    run_id, sha = "intake-lab-retained", "b" * 40
    try:
        service._jobs.update({
            "exact": {"id": "exact", "mode": "compiled_preview", "design_run_id": run_id,
                      "commit": sha, "status": "ready", "created_at": "2026-11-01T10:00:00+00:00"},
            "other-run": {"id": "other-run", "mode": "compiled_preview", "design_run_id": "someone-else",
                          "commit": sha, "status": "ready", "created_at": "2026-11-01T11:00:00+00:00"},
            "other-commit": {"id": "other-commit", "mode": "compiled_preview", "design_run_id": run_id,
                             "commit": "c" * 40, "status": "ready", "created_at": "2026-11-01T12:00:00+00:00"},
            "building": {"id": "building", "mode": "compiled_preview", "design_run_id": run_id,
                         "commit": sha, "status": "running", "created_at": "2026-11-01T13:00:00+00:00"},
        })
        # Read-only: the lookup returns a copy and never mutates the stored job.
        found = service.preview_for_candidate(run_id, sha)
        assert found["id"] == "exact"
        assert found is not service._jobs["exact"]
        found["status"] = "mutated"
        assert service._jobs["exact"]["status"] == "ready"
        # Each candidate resolves only its own preview, never a neighbouring one.
        assert service.preview_for_candidate(run_id, "c" * 40)["id"] == "other-commit"
        assert service.preview_for_candidate(run_id, "d" * 40) == {}
        assert service.preview_for_candidate("someone-else", sha)["id"] == "other-run"
        assert service.preview_for_candidate("unknown-run", sha) == {}
        assert service.preview_for_candidate("", sha) == {}
        assert service.preview_for_candidate(run_id, "not-a-sha") == {}
    finally:
        service.close()


def test_the_compiled_preview_is_not_mounted_at_a_path(tmp_path):
    """A preview compiles exactly as the site does, because it owns an origin.

    A build compiled at a mount emits its own links and API calls relative to
    that mount, and a plain anchor or ``fetch('/api/...')`` still leaves it. So
    the guarantee here is the absence of a mount: the managed Next config is left
    exactly as the repository wrote it.
    """
    original = "export default { reactStrictMode: true }\n"
    (tmp_path / "next.config.mjs").write_text(original)
    (tmp_path / "wrangler.jsonc").write_text(json.dumps({"name": "site", "main": "worker.ts",
        "d1_databases": [{"binding": "D1", "database_id": "local"}],
        "r2_buckets": [{"binding": "R2", "bucket_name": "local"}],
    }))
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    try:
        job = {"id": "6782629d-412a-425b-99f1-1c19c8a5efbf",
               "preview_origin": "https://p-abcdef12-6782629d-412a-425b-99f1-1c19c8a5efbf-0123456789.helloada.app"}
        service._prepare_preview_runtime(tmp_path, job)
        assert (tmp_path / "next.config.mjs").read_text() == original
        assert not (tmp_path / ".helloada-source-preview.next.mjs").exists()
        assert "runtime_base_path" not in job
    finally:
        service.close()


def test_a_preview_origin_is_signed_for_its_tenant_and_job():
    """The origin is the capability: self-describing, stable, unguessable."""
    env = {"HELLOADA_PREVIEW_SIGNING_KEY": "k" * 40,
           "HELLOADA_PREVIEW_BASE": "helloada.app"}
    job = "6782629d-412a-425b-99f1-1c19c8a5efbf"
    origin = preview_host.origin(env, "Tenant-One", job)
    # The tenant is normalized, and the tenant and job are both in the origin,
    # so whoever answers the request resolves them from the Host alone.
    assert origin == preview_host.origin(env, "tenant-one", job)
    host = origin.removeprefix("https://")
    digest, parsed_job = preview_host.parse_host(env, host)
    assert parsed_job == job
    assert digest == preview_host.tenant_digest("tenant-one")
    signature = preview_host.signature_from_host(host)
    assert preview_host.verify("k" * 40, "tenant-one", job, signature)
    # Another tenant cannot borrow the origin: the digest it carries is that
    # tenant's, and the signature is checked against the tenant that owns it.
    other = preview_host.origin(env, "tenant-two", job).removeprefix("https://")
    assert not preview_host.verify("k" * 40, "tenant-one", job, preview_host.signature_from_host(other))
    # A different job under the same tenant is a different origin too.
    assert preview_host.origin(env, "tenant-one", "11111111-2222-3333-4444-555555555555") != origin
    # A different key invalidates it, so a rotated platform secret retires every
    # origin that was handed out under the old one.
    assert not preview_host.verify("x" * 40, "tenant-one", job, signature)
    # The origin is one DNS label under the base: the zone certificate is a
    # one-level wildcard, so a deeper name would not verify at the edge.
    assert host.count(".") == 2 and host.endswith(".helloada.app")
    assert len(host.split(".")[0]) <= 63
    # A host that is not a preview origin is not one, so the workspace app keeps
    # serving its own hostnames untouched.
    assert preview_host.parse_host(env, "preview.helloada.app") is None
    assert preview_host.parse_host(env, "api.helloada.app") is None
    assert preview_host.parse_host(env, "p-abc.helloada.app") is None
    # A job id must be usable inside one DNS label, and a tenant id must be a
    # registry identity; neither is ever a caller-controlled string.
    with pytest.raises(preview_host.PreviewHostError):
        preview_host.origin(env, "tenant-one", "not a job")
    with pytest.raises(preview_host.PreviewHostError):
        preview_host.origin(env, "tenant/../one", job)


@pytest.mark.parametrize("redirect_status", [301, 302, 303, 307, 308])
def test_a_candidate_redirect_and_flight_request_stay_on_the_preview_origin(tmp_path, redirect_status):
    """The runtime receives the candidate's own path, and its redirect passes through.

    The preview owns its origin, so `/courses/training` is `/courses/training`:
    nothing prepends a mount, and a root-relative redirect already lands on the
    preview that emitted it.
    """
    import http.server
    import threading

    seen = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib handler
            seen["path"] = self.path
            seen["rsc"] = self.headers.get("RSC")
            seen["tree"] = self.headers.get("Next-Router-State-Tree")
            self.send_response(redirect_status)
            self.send_header("Location", "/depth")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})

    class Running:
        def poll(self):
            return None

    try:
        service._jobs["job"] = {
            "id": "job", "status": "ready", "commit": "a" * 40,
            "runtime_port": server.server_address[1],
            "preview_origin": "https://p-abcdef12-6782629d-412a-425b-99f1-1c19c8a5efbf-0123456789.helloada.app",
        }
        service._runtimes["job"] = (Running(), tmp_path)
        result = service.runtime("job", "courses/training", "", {
            "RSC": "1",
            "Next-Router-State-Tree": '["",{"children":["depth"]}]',
            "Accept": "text/html",
        })
    finally:
        service._runtimes.clear()
        service.close()
        server.shutdown()

    assert seen["path"] == "/courses/training"
    assert seen["rsc"] == "1"
    assert seen["tree"] == '["",{"children":["depth"]}]'
    assert result["status"] == redirect_status
    assert result["location"] == "/depth"


def test_compiled_preview_keeps_public_assets_untouched_at_its_origin(tmp_path):
    """The transport forwards bytes: a preview needs nothing rewritten.

    At its own origin every root-relative URL the build emits already resolves
    against the right place, so rewriting it would be the defect. The bindings
    are still localized, because the preview must read its own data.
    """
    (tmp_path / "next.config.mjs").write_text("export default { reactStrictMode: true }\n")
    (tmp_path / "wrangler.jsonc").write_text(json.dumps({"name": "site", "main": "worker.ts",
        "d1_databases": [{"binding": "D1", "database_id": "local"}],
        "r2_buckets": [{"binding": "R2", "bucket_name": "local"}],
        "ai": {"binding": "AI"}, "send_email": [{"name": "EMAIL"}],
    }))
    (tmp_path / "public/assets").mkdir(parents=True)
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(tmp_path)}})
    try:
        job = {"id": "6782629d-412a-425b-99f1-1c19c8a5efbf",
               "preview_origin": "https://p-abcdef12-6782629d-412a-425b-99f1-1c19c8a5efbf-0123456789.helloada.app"}
        service._prepare_preview_runtime(tmp_path, job)
        local = json.loads((tmp_path / "wrangler.jsonc").read_text())
        assert local["main"] == ".open-next/worker.js"
        assert "ai" not in local and "send_email" not in local
        # No basePath is baked and the managed config is untouched.
        assert (tmp_path / "next.config.mjs").read_text() == "export default { reactStrictMode: true }\n"
        assert not (tmp_path / ".helloada-source-preview.next.mjs").exists()
        samples = [
            (b'<img src="/assets/owner.webp">', "text/html"),
            (b'const src="/assets/owner.webp";', "application/javascript"),
            (b'background:url(/assets/owner.webp)', "text/css"),
            (b'{\\"src\\":\\"/assets/owner.webp\\"}', "text/html"),
            (b'<div style="background-image:url(&quot;/assets/owner.webp&quot;)">', "text/html"),
            (b'<a href="/about">About</a>', "text/html"),
            (b'<script>fetch("/api/assistant")</script>', "text/html"),
        ]
        for body, content_type in samples:
            assert service._rewrite_runtime_assets(body, content_type, job) == body
    finally:
        service.close()


def test_compiled_preview_navigation_and_api_calls_stay_at_the_root():
    """A candidate's own links and API calls are left exactly as the build emitted them.

    This is the defect the origin model removes: `inmersion` rendered every page
    but a link click went to a doubled mount, and the shared assistant client
    fetched `/api/assistant` from the origin root and got a 404. A preview at its
    own origin has neither problem, so the transport must not touch either.
    """
    job = {'preview_origin': 'https://p-abcdef12-6782629d-412a-425b-99f1-1c19c8a5efbf-0123456789.helloada.app',
           'public_asset_roots': ['/photos/', '/index.html']}
    for body, content_type in [
        ('<a href="/?locale=en">English</a>', 'text/html'),
        ('<a href="/work?locale=en">Work</a>', 'text/html'),
        ('{"href":"/blog"}', 'text/x-component'),
        (r'{\"href\":\"/blog\"}', 'text/html'),
        ('<img src="/photos/reef.webp">', 'text/html'),
        ('<a class="wordmark" href="/" aria-current="page">Inicio</a>', 'text/html'),
        ('<script>fetch("/api/assistant")</script>', 'text/html'),
    ]:
        assert source_deployment.SourceDeploymentService._rewrite_runtime_assets(
            body.encode(), content_type, job) == body.encode()


def test_source_deployment_prefers_configured_supported_node_runtime(tmp_path):
    node_bin = tmp_path / "node-bin"
    node_bin.mkdir()
    (node_bin / "node").touch()
    service = source_deployment.SourceDeploymentService(
        {
            "site": {
                "clone_path": str(tmp_path),
                "preview_branch": "preview",
                "source_deployment": {"node_path": str(node_bin)},
            }
        },
        env={"NODE_ENV": "development", "PATH": "/usr/bin:/bin"},
    )
    try:
        assert service._child_env()["PATH"].split(source_deployment.os.pathsep)[0] == str(node_bin)
    finally:
        service.close()


def test_source_deployment_requires_exact_shared_node_and_npm_toolchain(tmp_path, monkeypatch):
    node_bin = tmp_path / "node-bin"
    node_bin.mkdir()
    node = node_bin / "node"
    node.touch()
    node.chmod(0o755)
    npm = tmp_path / "npm"
    npm.touch()
    npm.chmod(0o755)
    service = source_deployment.SourceDeploymentService(
        {
            "source_deployment": {
                "node_path": str(node_bin),
                "node_version": "22.14.0",
                "npm_command": str(npm),
                "npm_version": "11.13.0",
            }
        },
        env={"PATH": "/usr/bin:/bin"},
    )
    calls = []

    def run(command, _cwd, *, timeout):
        calls.append((command, timeout))
        version = "v22.14.0\n" if command[-1] == "--version" and command[0] == str(node) else "11.13.0\n"
        return source_deployment.subprocess.CompletedProcess(command, 0, version, "")

    monkeypatch.setattr(service, "_run", run)
    try:
        assert service._verify_toolchain(tmp_path) == str(npm)
        assert [call[0][0] for call in calls] == [str(node), str(npm)]
        assert service._child_env()["PATH"].split(source_deployment.os.pathsep)[:2] == [
            str(tmp_path), str(node_bin)
        ]

        def mismatched_npm(command, _cwd, *, timeout):
            version = "v22.14.0\n" if command[0] == str(node) else "10.9.2\n"
            return source_deployment.subprocess.CompletedProcess(command, 0, version, "")

        monkeypatch.setattr(service, "_run", mismatched_npm)
        with pytest.raises(source_deployment.SourceDeploymentError, match="npm 11.13.0"):
            service._verify_toolchain(tmp_path)
    finally:
        service.close()


def test_source_deployment_does_not_fall_back_to_system_toolchain(tmp_path):
    service = source_deployment.SourceDeploymentService(
        {"source_deployment": {}}, env={"PATH": "/usr/bin:/bin"}
    )
    try:
        with pytest.raises(source_deployment.SourceDeploymentError, match="shared.*contract"):
            service._verify_toolchain(tmp_path)
    finally:
        service.close()


def test_public_revision_verification_requires_the_exact_commit(monkeypatch, tmp_path):
    expected = "b" * 40

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return (expected + "\n").encode("utf-8")

    requests = []

    def open_url(request, timeout):
        requests.append((request, timeout))
        return Response()

    monkeypatch.setattr(source_deployment.urllib.request, "urlopen", open_url)
    service = source_deployment.SourceDeploymentService(
        {
            "site": {"clone_path": str(tmp_path), "preview_branch": "preview"},
            "source_deployment": {"verification_timeout_seconds": 30},
        },
    )
    try:
        result = service._verify_public_revision(
            "https://tenant.example",
            expected,
            label="test runtime",
        )
        assert result["ok"] is True
        assert result["commit"] == expected
        assert len(requests) == 1
        request, timeout = requests[0]
        assert request.full_url == f"https://tenant.example/site-agent-revision.txt?revision_check={expected}"
        assert request.get_method() == "GET"
        assert request.get_header("X-site-agent-revision-check") == expected
        assert timeout == 10
    finally:
        service.close()


def test_compiled_preview_rebuilds_exact_commit_after_process_restart(monkeypatch, tmp_path):
    class Executor:
        def __init__(self, *args, **kwargs):
            self.submitted = []

        def submit(self, function, *args):
            self.submitted.append((function, args))

        def shutdown(self, **kwargs):
            return None

    monkeypatch.setattr(source_deployment, "ThreadPoolExecutor", Executor)
    memory = Memory(tmp_path / "memory.db")
    memory.kv_set(
        "source_preview_jobs",
        {
            "preview-job": {
                "id": "preview-job",
                "status": "ready",
                "ok": True,
                "branch": "preview",
                "commit": "a" * 40,
                "mode": "compiled_preview",
                "created_at": "2026-09-22T00:00:00+00:00",
                "updated_at": "2026-09-22T00:01:00+00:00",
                "runtime_path": "/old/runtime",
                "runtime_port": 34509,
            }
        },
    )

    service = source_deployment.SourceDeploymentService(
        {
            "site": {
                "repository": "owner/site",
                "branch": "main",
                "preview_branch": "preview",
                "clone_path": str(tmp_path),
            }
        },
        memory=memory,
    )

    job = service.status("preview-job")
    assert job["status"] == "queued"
    assert job["error"] == "source deployment process restarted; restarting the exact compiled preview"
    assert "runtime_path" not in job
    assert "runtime_port" not in job
    assert len(service._executor.submitted) == 1
    function, args = service._executor.submitted[0]
    assert function == service._run_job
    assert args == ("preview-job", "preview", "a" * 40, "compiled_preview")

    service.close()
    memory.close()


def test_a_dead_ready_preview_restarts_its_process_instead_of_reporting_itself_ready(monkeypatch, tmp_path):
    """A build receipt survives a restart; the process behind it does not.

    The record can say ``ready`` while its workerd process is gone. The address
    is still the right address, so a reader starts the process from the tree
    that was already built instead of being told to compile it again.
    """

    class Future:
        def done(self):
            return False

    class Executor:
        def __init__(self, *args, **kwargs):
            self.submitted = []

        def submit(self, function, *args):
            self.submitted.append((function, args))
            return Future()

        def shutdown(self, **kwargs):
            return None

    monkeypatch.setattr(source_deployment, "ThreadPoolExecutor", Executor)
    memory = Memory(tmp_path / "memory.db")
    worktree = tmp_path / "preview"
    (worktree / ".open-next").mkdir(parents=True)
    (worktree / "wrangler.jsonc").write_text("{}", encoding="utf-8")
    memory.kv_set(
        "source_preview_jobs",
        {
            "preview-job": {
                "id": "preview-job",
                "status": "ready",
                "ok": True,
                "branch": "preview",
                "commit": "a" * 40,
                "mode": "compiled_preview",
                "draft_id": 9,
                "created_at": "2026-09-22T00:00:00+00:00",
                "updated_at": "2026-09-22T00:01:00+00:00",
                "worktree_path": str(worktree),
                "runtime_path": "/old/runtime",
                "runtime_port": 34509,
            }
        },
    )
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview",
         "site": {"repository": "owner/site", "branch": "main", "preview_branch": "preview",
                  "clone_path": str(tmp_path)}},
        env={"HELLOADA_PREVIEW_SIGNING_KEY": "k" * 48,
             "HELLOADA_PREVIEW_BASE": "preview.example.test"},
        memory=memory,
    )
    try:
        # Boot keeps the build: the address names a tree that is still on disk.
        job = service.status("preview-job")
        assert job["status"] == "ready"
        assert "error" not in job
        assert "runtime_port" not in job
        assert service._executor.submitted == []

        # Nothing was built twice, but the reader that asks for it now starts
        # its process.
        service.latest_preview("preview", draft_id=9)
        assert len(service._warm_executor.submitted) == 1
        function, args = service._warm_executor.submitted[0]
        assert function == service._warm_runtime
        assert args == ("preview-job",)
    finally:
        service.close()
        memory.close()


def test_production_mode_requires_the_workspace_approval_boundary(tmp_path):
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(tmp_path), "preview_branch": "preview"}},
    )
    try:
        with pytest.raises(source_deployment.SourceDeploymentError, match="explicit owner approval"):
            service.start({"mode": "production", "branch": "main", "commit": "a" * 40})
    finally:
        service.close()


def _preview_service(tmp_path, memory):
    """A service whose preview origin is configured, as it is on the host."""
    return source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview",
         "site": {"clone_path": str(tmp_path), "preview_branch": "preview"}},
        {"HELLOADA_PREVIEW_BASE": "preview.example.test",
         "HELLOADA_PREVIEW_SIGNING_KEY": "k" * 40},
        memory=memory,
    )


def test_compiled_preview_completion_reconciles_pending_draft(monkeypatch, tmp_path):
    memory = Memory(tmp_path / "memory.db")
    draft_id = memory.save_draft(
        "Preview blocked: Homepage spacing",
        "diff",
        kind="merge",
        meta={
            "head_sha": "a" * 40,
            "preview": {
                "mode": "compile",
                "status": "building",
                "requires_build": True,
                "job_id": "preview-job",
                "head_sha": "a" * 40,
            },
        },
    )
    service = _preview_service(tmp_path, memory)
    service._jobs = {
        "preview-job": {
            "id": "preview-job",
            "status": "running",
            "ok": True,
            "branch": "preview",
            "commit": "a" * 40,
            "mode": "compiled_preview",
            "draft_id": draft_id,
            "preview_origin": "https://p-abcdef12-preview-job-0123456789.helloada.app",
            "error": "stale restart notice",
        }
    }
    monkeypatch.setattr(service, "_head", lambda branch: "a" * 40)
    monkeypatch.setattr(
        service,
        "_build",
        lambda job, branch, commit, mode: {
            "ok": True,
            "status": "ready",
            "mode": "compiled_preview",
            "branch": branch,
            "commit": commit,
            "deployment_mode": "isolated_host_runtime",
        },
    )

    service._run_job("preview-job", "preview", "a" * 40, "compiled_preview")

    draft = memory.list_drafts(limit=10)[0]
    assert draft["title"].startswith("Preview ready:")
    assert draft["meta"]["preview"]["status"] == "ready"
    assert draft["meta"]["preview"]["requires_build"] is False
    # The draft carries the one address the build is served at, so the
    # workspace inherits it instead of composing a second one.
    assert draft["meta"]["preview"]["preview_url"] == preview_host.origin(
        {"HELLOADA_PREVIEW_BASE": "preview.example.test",
         "HELLOADA_PREVIEW_SIGNING_KEY": "k" * 40},
        "tenant-preview", "preview-job",
    ) + "/"
    assert "runtime_path" not in draft["meta"]["preview"]
    assert service.status("preview-job")["preview_url"] == draft["meta"]["preview"]["preview_url"]
    assert "error" not in service.status("preview-job")
    service.close()
    memory.close()


def test_compiled_preview_failure_blocks_pending_draft(monkeypatch, tmp_path):
    memory = Memory(tmp_path / "memory.db")
    draft_id = memory.save_draft(
        "Preview preparing: Homepage spacing",
        "diff",
        kind="merge",
        meta={"head_sha": "b" * 40, "preview": {"status": "building", "requires_build": True}},
    )
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(tmp_path), "preview_branch": "preview"}},
        memory=memory,
    )
    service._jobs = {
        "failed-job": {
            "id": "failed-job",
            "status": "running",
            "ok": True,
            "branch": "preview",
            "commit": "b" * 40,
            "mode": "compiled_preview",
            "draft_id": draft_id,
        }
    }
    monkeypatch.setattr(service, "_head", lambda branch: "b" * 40)

    def fail(*_args):
        raise source_deployment.SourceDeploymentError("lint failed")

    monkeypatch.setattr(service, "_build", fail)
    service._run_job("failed-job", "preview", "b" * 40, "compiled_preview")

    draft = memory.list_drafts(limit=10)[0]
    assert draft["title"].startswith("Preview blocked:")
    assert draft["meta"]["preview"]["status"] == "blocked"
    assert draft["meta"]["preview"]["error"] == "lint failed"
    service.close()
    memory.close()


def test_content_inventory_fails_closed_when_the_tool_cannot_run(tmp_path, monkeypatch):
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    try:
        monkeypatch.setattr(service, "_inventory_command", lambda checkout, worktree: [sys.executable, "-c",
            "import sys; sys.stderr.write('Cannot find module typescript'); raise SystemExit(1)"])
        result = service._content_inventory(tmp_path, tmp_path, 30, "secret")
        assert result["status"] == "incomplete"
        assert "typescript" in result["error"]
    finally:
        service.close()



def test_content_inventory_returns_violations_as_actionable_findings(tmp_path):
    """A violation exit must still deliver the machine-readable report."""
    import json as _json
    from site_agent.hands.design_quality import _content_authority_findings
    payload = _json.dumps({"filesScanned": 2, "editableCount": 0, "bindingCount": 0, "violations": [
        {"path": "src/components/site/presentation/hero.tsx", "line": 76,
         "reason": "editable_field_needs_a_shared_binding"},
    ]})
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    try:
        import sys as _sys
        service._inventory_command = lambda checkout, worktree: [
            _sys.executable, "-c", f"import sys; sys.stdout.write({payload!r}); raise SystemExit(1)"]
        report = service._content_inventory(tmp_path, tmp_path, 30, "secret")
        assert report["status"] == "failed"
        evidence, findings = _content_authority_findings(report)
        assert evidence["status"] == "failed"
        assert findings[0]["code"] == "editable_field_needs_a_shared_binding"
        assert findings[0]["path"].endswith("hero.tsx")
        assert findings[0]["line"] == 76
    finally:
        service.close()


def test_for_draft_projects_the_central_release_receipt(tmp_path, monkeypatch):
    """The workspace reads for_draft, so a deployed release must not look queued."""
    from site_agent.core.memory import Memory

    memory = Memory(tmp_path / "for-draft" / "memory.db")
    draft_id = memory.save_draft("Approved candidate", "Review", kind="design")
    memory.update_draft_status(draft_id, "publishing")
    releases = tmp_path / "releases"
    (releases / "runs" / "tenant-a" / "rel-1").mkdir(parents=True)
    (releases / "runs" / "tenant-a" / "rel-1" / "receipt.json").write_text(json.dumps({
        "tenant": "tenant-a", "releaseId": "rel-1", "sourceSha": "a" * 40,
        "approvalId": draft_id, "status": "deployed", "stage": "verified",
    }))
    service = source_deployment.SourceDeploymentService({
        "instance_name": "tenant-a",
        "site": {"clone_path": str(tmp_path)},
        "deployment_pipeline": {"release_root": str(releases)},
    }, memory=memory)
    try:
        service._jobs["job-1"] = {
            "id": "job-1", "mode": "production", "status": "queued", "draft_id": draft_id,
            "commit": "a" * 40, "tenant_id": "tenant-a", "release_id": "rel-1",
            "created_at": "2026-11-03T00:00:00+00:00",
        }
        projected = service.for_draft(draft_id)
        assert projected["status"] == "deployed" and projected["ok"] is True
        assert memory.get_draft(draft_id)["status"] == "live"
    finally:
        service.close()
        memory.close()


def test_compiled_preview_resumes_from_its_existing_output(tmp_path, monkeypatch):
    worktree = tmp_path / "preview"
    (worktree / ".open-next").mkdir(parents=True)
    (worktree / ".dev.vars").write_text('PAYLOAD_SECRET="resume-secret"\n', encoding="utf-8")
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(tmp_path)}},
        {"HELLOADA_PREVIEW_BASE": "preview.example.test",
         "HELLOADA_PREVIEW_SIGNING_KEY": "k" * 40})
    commit = "a" * 40
    service._jobs["preview-1"] = {
        "id": "preview-1", "mode": "compiled_preview", "commit": commit, "status": "queued",
        "resume": True, "worktree_path": str(worktree), "checks": [{"name": "build", "ok": True}],
    }
    started = {}

    class Result:
        stdout = commit + "\n"

    monkeypatch.setattr(service, "_run", lambda *args, **kwargs: Result())
    def start_runtime(job, directory, expected=None, *, preview_secret, **kwargs):
        started.update({"worktree": directory, "secret": preview_secret})
        return {"runtime_port": 4321, "preview_origin": job.get("preview_origin")}

    monkeypatch.setattr(service, "_start_runtime", start_runtime)
    try:
        result = service._resume_build(service._jobs["preview-1"], "preview", commit, "compiled_preview")
        assert result["resumed"] is True
        assert result["commit"] == commit
        assert result["worktree_path"] == str(worktree)
        assert started == {"worktree": worktree, "secret": "resume-secret"}
        assert service._jobs["preview-1"]["build_step"] == "runtime"
    finally:
        service.close()


def test_compiled_preview_rebuilds_when_the_output_is_missing(tmp_path, monkeypatch):
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(tmp_path)}})
    try:
        monkeypatch.setattr(service, "_start_runtime", lambda *a, **k: pytest.fail("no output to resume"))
        job = {"id": "preview-2", "mode": "compiled_preview", "commit": "b" * 40,
               "resume": True, "worktree_path": str(tmp_path / "missing")}
        assert service._resume_build(job, "preview", "b" * 40, "compiled_preview") is None
    finally:
        service.close()


def test_a_kept_preview_is_served_by_starting_its_own_compiled_tree(tmp_path, monkeypatch):
    """The request path may start a process, never a compile."""
    worktree = tmp_path / "preview"
    (worktree / ".open-next").mkdir(parents=True)
    (worktree / "wrangler.jsonc").write_text("{}", encoding="utf-8")
    (worktree / ".dev.vars").write_text('PAYLOAD_SECRET="resume-secret"\n', encoding="utf-8")
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(tmp_path)}})
    commit = "a" * 40
    service._jobs["preview-1"] = {
        "id": "preview-1", "mode": "compiled_preview", "commit": commit, "status": "ready",
        "worktree_path": str(worktree), "preview_origin": "https://p-abcdef12-preview-1-0123456789.helloada.app",
    }
    started = {}

    class Result:
        stdout = commit + "\n"

    monkeypatch.setattr(service, "_run", lambda *args, **kwargs: Result())

    def start_runtime(job, directory, expected=None, **kwargs):
        started.update({"worktree": directory, "commit": expected, **kwargs})
        return {"status": "ready", "runtime_port": 4321,
                "preview_origin": job.get("preview_origin")}

    monkeypatch.setattr(service, "_start_runtime", start_runtime)
    try:
        served = service._served_preview("preview-1")
        assert started["worktree"] == worktree.resolve()
        assert started["commit"] == commit
        assert started["preview_secret"] == "resume-secret"
        assert started["discard_on_failure"] is False
        assert served["runtime_port"] == 4321
        assert served["status"] == "ready"
        assert service._jobs["preview-1"]["runtime_port"] == 4321
        # A second request finds the process that is already running.
        started.clear()
        assert service._served_preview("preview-1")["runtime_port"] == 4321
    finally:
        service.close()


def test_an_address_whose_build_is_gone_rebuilds_it_itself(tmp_path, monkeypatch):
    """The address is the bookmark, so opening it is the recovery."""

    class Executor:
        def __init__(self, *args, **kwargs):
            self.submitted = []

        def submit(self, function, *args):
            self.submitted.append((function, args))
            return None

        def shutdown(self, **kwargs):
            return None

    monkeypatch.setattr(source_deployment, "ThreadPoolExecutor", Executor)
    memory = Memory(tmp_path / "memory.db")
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(tmp_path)}},
        {"HELLOADA_PREVIEW_BASE": "preview.example.test",
         "HELLOADA_PREVIEW_SIGNING_KEY": "k" * 40},
        memory=memory,
    )
    commit = "a" * 40
    job = {
        "id": "preview-1", "mode": "compiled_preview", "status": "failed", "ok": False,
        "branch": "preview", "commit": commit, "draft_id": 3,
        "error": "compiled preview page / references /icon.svg, which returned 404",
        "preview_origin": "https://p-abcdef12-preview-1-0123456789.helloada.app",
        "worktree_path": "", "created_at": "2026-11-01T00:00:00+00:00",
        "updated_at": "2026-11-01T00:01:00+00:00",
    }
    service._jobs["preview-1"] = job
    try:
        with pytest.raises(source_deployment.SourceDeploymentError, match="being rebuilt"):
            service._served_preview("preview-1")
        assert job["status"] == "queued"
        assert job["address_retries"] == 1
        # The address is the bookmark, so a rebuild keeps the same origin.
        assert job["preview_origin"] == "https://p-abcdef12-preview-1-0123456789.helloada.app"
        assert service._executor.submitted == [
            (service._run_job, ("preview-1", "preview", commit, "compiled_preview")),
        ]

        # That attempt failing does not buy another compile: the next reload is
        # told why it is not there, and only a later one may try once more.
        job.update(status="failed", error="compiled preview page / references /icon.svg, which returned 404")
        with pytest.raises(source_deployment.SourceDeploymentError, match="icon.svg"):
            service._served_preview("preview-1")
        assert len(service._executor.submitted) == 1
    finally:
        service.close()
        memory.close()


def test_a_runtime_that_stops_answering_is_restarted_for_the_request(tmp_path, monkeypatch):
    """A parent process that outlives its Worker is not a running preview.

    wrangler supervises workerd; when workerd goes the port stops answering
    while the parent still looks alive. The address names a tree, so the request
    starts that tree again and is retried once.
    """
    worktree = tmp_path / "preview"
    (worktree / ".open-next").mkdir(parents=True)
    (worktree / "wrangler.jsonc").write_text("{}", encoding="utf-8")
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(tmp_path)}})
    commit = "a" * 40
    service._jobs["preview-1"] = {
        "id": "preview-1", "mode": "compiled_preview", "commit": commit, "status": "ready",
        "worktree_path": str(worktree), "runtime_port": 1111,
        "preview_origin": "https://p-abcdef12-preview-1-0123456789.helloada.app",
    }
    process = subprocess.Popen(["sleep", "60"], start_new_session=True)
    service._runtimes["preview-1"] = (process, worktree)
    restarted = []

    class Response:
        status = 200
        headers = {"Content-Type": "text/html; charset=utf-8"}

        def read(self):
            return b"<html><title>the site</title></html>"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class Opener:
        def __init__(self):
            self.urls = []

        def open(self, request, timeout=None):
            self.urls.append(request.full_url)
            if ":2222" not in request.full_url:
                raise source_deployment.urllib.error.URLError("connection refused")
            return Response()

    opener = Opener()

    def resume(job):
        restarted.append(str(job.get("id")))
        service._jobs["preview-1"]["runtime_port"] = 2222
        return dict(service._jobs["preview-1"])

    monkeypatch.setattr(service, "_resume_runtime", resume)
    monkeypatch.setattr(source_deployment.urllib.request, "build_opener", lambda *a, **k: opener)
    try:
        result = service.runtime("preview-1", "", "")
        assert result["status"] == 200
        assert restarted == ["preview-1"]
        assert opener.urls[0].startswith("http://127.0.0.1:1111/")
        assert opener.urls[1].startswith("http://127.0.0.1:2222/")
    finally:
        if process.poll() is None:
            process.kill()
        service.close()


def test_an_address_with_a_build_resumes_instead_of_rebuilding(tmp_path, monkeypatch):
    worktree = tmp_path / "preview"
    (worktree / ".open-next").mkdir(parents=True)
    (worktree / "wrangler.jsonc").write_text("{}", encoding="utf-8")
    (worktree / ".dev.vars").write_text('PAYLOAD_SECRET="resume-secret"\n', encoding="utf-8")
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(tmp_path)}})
    commit = "a" * 40
    service._jobs["preview-1"] = {
        "id": "preview-1", "mode": "compiled_preview", "commit": commit, "status": "failed",
        "worktree_path": str(worktree), "preview_origin": "https://p-abcdef12-preview-1-0123456789.helloada.app",
    }
    started = {}

    class Result:
        stdout = commit + "\n"

    monkeypatch.setattr(service, "_run", lambda *args, **kwargs: Result())

    def start_runtime(job, directory, expected=None, **kwargs):
        started.update({"worktree": directory, **kwargs})
        return {"status": "ready", "runtime_port": 4321,
                "preview_origin": job.get("preview_origin")}

    monkeypatch.setattr(service, "_start_runtime", start_runtime)
    try:
        served = service._served_preview("preview-1")
        assert served["runtime_port"] == 4321
        assert started["discard_on_failure"] is False
        assert service._jobs["preview-1"]["status"] == "ready"
    finally:
        service.close()


def test_starting_a_preview_keeps_the_previous_compiled_tree(tmp_path, monkeypatch):
    """One preview runs at a time; the one it replaced keeps what it built."""
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(tmp_path)}},
        {"HELLOADA_PREVIEW_BASE": "preview.example.test",
         "HELLOADA_PREVIEW_SIGNING_KEY": "k" * 40})
    kept = tmp_path / "site-agent-source-preview-kept"
    (kept / ".open-next").mkdir(parents=True)
    process = subprocess.Popen(["sleep", "60"], start_new_session=True)
    service._runtimes["preview-old"] = (process, kept)
    stopped = {}

    class Process:
        pid = 424242

        def poll(self):
            return None

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(service, "_stop_runtime",
                        lambda job_id, *, discard_worktree=True: stopped.update(
                            {"id": job_id, "discard": discard_worktree}))
    monkeypatch.setattr(service, "_preview_port", lambda: 4321)
    monkeypatch.setattr(service, "_preview_env", lambda **kwargs: {})
    monkeypatch.setattr(service, "_verify_public_revision", lambda *a, **k: {"verified": True})
    monkeypatch.setattr(service, "_verify_preview_routes", lambda *a, **k: (["/"], []))
    monkeypatch.setattr(source_deployment.subprocess, "Popen", lambda *a, **k: Process())
    monkeypatch.setattr(source_deployment.urllib.request, "urlopen", lambda *a, **k: Response())
    try:
        worktree = tmp_path / "next"
        worktree.mkdir()
        started = service._start_runtime(
            {"id": "preview-new", "commit": "b" * 40},
            worktree, "b" * 40, preview_secret="secret",
        )
        assert stopped == {"id": "preview-old", "discard": False}
        assert started["status"] == "ready"
        assert started["runtime_port"] == 4321
    finally:
        if process.poll() is None:
            process.kill()
        service.close()


def test_retrying_a_failed_preview_keeps_the_address_the_owner_has(tmp_path, monkeypatch):
    """A preview's address names the reviewed tree, not one attempt at it."""

    class Executor:
        def __init__(self, *args, **kwargs):
            self.submitted = []

        def submit(self, function, *args):
            self.submitted.append((function, args))
            return None

        def shutdown(self, **kwargs):
            return None

    monkeypatch.setattr(source_deployment, "ThreadPoolExecutor", Executor)
    memory = Memory(tmp_path / "memory.db")
    worktree = tmp_path / "preview"
    (worktree / ".open-next").mkdir(parents=True)
    (worktree / "wrangler.jsonc").write_text("{}", encoding="utf-8")
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(tmp_path)}},
        {"HELLOADA_PREVIEW_BASE": "preview.example.test",
         "HELLOADA_PREVIEW_SIGNING_KEY": "k" * 40},
        memory=memory,
    )
    commit = "a" * 40
    service._jobs["preview-1"] = {
        "id": "preview-1", "mode": "compiled_preview", "status": "failed", "ok": False,
        "error": "compiled preview did not become ready in time",
        "branch": "preview", "commit": commit, "draft_id": 7,
        "worktree_path": str(worktree),
        "created_at": "2026-11-01T00:00:00+00:00",
        "updated_at": "2026-11-01T00:01:00+00:00",
    }
    expected = preview_host.origin(
        {"HELLOADA_PREVIEW_BASE": "preview.example.test",
         "HELLOADA_PREVIEW_SIGNING_KEY": "k" * 40},
        "tenant-preview", "preview-1",
    )
    try:
        job = service.start({"branch": "preview", "commit": commit, "draft_id": 7,
                             "mode": "compiled_preview"})
        assert job["id"] == "preview-1"
        assert job["status"] == "queued"
        assert "error" not in job
        assert job["resume"] is True
        # The address names the reviewed tree, not one attempt: a retry keeps it.
        assert job["preview_origin"] == expected
        assert job["preview_url"] == expected + "/"
        assert service._executor.submitted == [
            (service._run_job, ("preview-1", "preview", commit, "compiled_preview")),
        ]
    finally:
        service.close()
        memory.close()


def test_old_compiled_previews_are_retired_but_the_newest_are_kept(tmp_path, monkeypatch):
    """A kept preview is a cache, and a cache needs a bound and a keeper."""
    memory = Memory(tmp_path / "memory.db")
    checkout = tmp_path / "repo"
    (checkout / ".git").mkdir(parents=True)
    monkeypatch.setattr(source_deployment.shutil, "disk_usage",
                        lambda path: type("Usage", (), {"free": 100 * 1024 ** 3})())
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(checkout)}},
        memory=memory,
    )
    trees = []
    for index in range(4):
        tree = tmp_path / f"site-agent-source-preview-{index}"
        (tree / ".open-next").mkdir(parents=True)
        (tree / "wrangler.jsonc").write_text("{}", encoding="utf-8")
        trees.append(tree)
        service._jobs[f"job-{index}"] = {
            "id": f"job-{index}", "mode": "compiled_preview", "status": "ready",
            "commit": f"{index}" * 40, "worktree_path": str(tree),
            "created_at": f"2026-11-0{index + 1}T00:00:00+00:00",
            "updated_at": f"2026-11-0{index + 1}T00:00:00+00:00",
        }
    # The oldest is the one being served, so it is not taken out from under a
    # reader even though it is the oldest.
    process = subprocess.Popen(["sleep", "60"], start_new_session=True)
    service._runtimes["job-0"] = (process, trees[0])
    try:
        service._prune_preview_worktrees()
        assert service._jobs["job-3"]["status"] == "ready" and trees[3].is_dir()
        assert service._jobs["job-2"]["status"] == "ready" and trees[2].is_dir()
        assert service._jobs["job-0"]["status"] == "ready" and trees[0].is_dir()
        assert service._jobs["job-1"]["status"] == "retired"
        assert service._jobs["job-1"]["worktree_path"] == ""
        assert not trees[1].exists()
    finally:
        if process.poll() is None:
            process.kill()
        service.close()
        memory.close()


def test_a_host_without_disk_room_refuses_the_next_build_not_the_owners_preview(tmp_path, monkeypatch):
    """Running out of space is a platform fault, not the owner's picture."""
    memory = Memory(tmp_path / "memory.db")
    checkout = tmp_path / "repo"
    (checkout / ".git").mkdir(parents=True)
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(checkout)}},
        memory=memory,
    )
    trees = []
    for index in range(2):
        tree = tmp_path / f"site-agent-source-preview-{index}"
        (tree / ".open-next").mkdir(parents=True)
        (tree / "wrangler.jsonc").write_text("{}", encoding="utf-8")
        trees.append(tree)
        service._jobs[f"job-{index}"] = {
            "id": f"job-{index}", "mode": "compiled_preview", "status": "ready",
            "commit": f"{index}" * 40, "worktree_path": str(tree),
            "updated_at": f"2026-11-0{index + 1}T00:00:00+00:00",
        }
    monkeypatch.setattr(source_deployment.shutil, "disk_usage",
                        lambda path: type("Usage", (), {"free": 1})(), raising=False)
    try:
        service._prune_preview_worktrees()
        # Low disk never deletes a preview the owner may be looking at.
        assert service._jobs["job-1"]["status"] == "ready"
        assert trees[1].is_dir()
        assert service._jobs["job-0"]["status"] == "ready"
        # It refuses the next build instead, naming the reason.
        with pytest.raises(source_deployment.SourceDeploymentError) as refused:
            service._require_preview_capacity(checkout)
        assert "Your current preview is unchanged." in str(refused.value)
    finally:
        service.close()
        memory.close()


def test_a_pending_reviews_preview_is_kept_behind_newer_builds(tmp_path, monkeypatch):
    """Leaving a draft for another one must not cost a recompile on return."""
    memory = Memory(tmp_path / "memory.db")
    checkout = tmp_path / "repo"
    (checkout / ".git").mkdir(parents=True)
    monkeypatch.setattr(source_deployment.shutil, "disk_usage",
                        lambda path: type("Usage", (), {"free": 100 * 1024 ** 3})())
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(checkout)}},
        memory=memory,
    )
    review_id = memory.save_draft("Depths", "AIDA 3 24-30 m", kind="merge")
    trees = []
    for index in range(3):
        tree = tmp_path / f"site-agent-source-preview-{index}"
        (tree / ".open-next").mkdir(parents=True)
        (tree / "wrangler.jsonc").write_text("{}", encoding="utf-8")
        trees.append(tree)
        service._jobs[f"job-{index}"] = {
            "id": f"job-{index}", "mode": "compiled_preview", "status": "ready",
            "commit": f"{index}" * 40, "worktree_path": str(tree),
            "updated_at": f"2026-11-0{index + 1}T00:00:00+00:00",
        }
    # The review the owner can still publish owns the oldest tree here.
    service._jobs["job-0"]["draft_id"] = review_id
    try:
        service._prune_preview_worktrees()
        assert service._jobs["job-0"]["status"] == "ready"
        assert service._jobs["job-0"]["worktree_path"] == str(trees[0])
        assert trees[0].is_dir()
        assert service._jobs["job-1"]["status"] == "ready"
        assert service._jobs["job-2"]["status"] == "ready"
    finally:
        service.close()
        memory.close()


def test_a_live_drafts_preview_is_kept_so_the_owner_can_still_compare(tmp_path, monkeypatch):
    """A published page is still something the owner is looking at."""
    memory = Memory(tmp_path / "memory.db")
    checkout = tmp_path / "repo"
    (checkout / ".git").mkdir(parents=True)
    monkeypatch.setattr(source_deployment.shutil, "disk_usage",
                        lambda path: type("Usage", (), {"free": 100 * 1024 ** 3})())
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(checkout)}},
        memory=memory,
    )
    live_id = memory.save_draft("Depths", "AIDA 3 24-30 m", kind="merge")
    memory.update_draft_status(live_id, "live")
    trees = []
    for index in range(3):
        tree = tmp_path / f"site-agent-source-preview-{index}"
        (tree / ".open-next").mkdir(parents=True)
        (tree / "wrangler.jsonc").write_text("{}", encoding="utf-8")
        trees.append(tree)
        service._jobs[f"job-{index}"] = {
            "id": f"job-{index}", "mode": "compiled_preview", "status": "ready",
            "commit": f"{index}" * 40, "worktree_path": str(tree),
            "updated_at": f"2026-11-0{index + 1}T00:00:00+00:00",
        }
    service._jobs["job-0"]["draft_id"] = live_id
    try:
        service._prune_preview_worktrees()
        assert service._jobs["job-0"]["status"] == "ready"
        assert trees[0].is_dir()
    finally:
        service.close()
        memory.close()


def test_a_publish_failed_drafts_preview_is_kept_for_the_retry(tmp_path, monkeypatch):
    """The platform refusing a release must not also take the review away."""
    memory = Memory(tmp_path / "memory.db")
    checkout = tmp_path / "repo"
    (checkout / ".git").mkdir(parents=True)
    monkeypatch.setattr(source_deployment.shutil, "disk_usage",
                        lambda path: type("Usage", (), {"free": 100 * 1024 ** 3})())
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(checkout)}},
        memory=memory,
    )
    failed_id = memory.save_draft("Depths", "AIDA 3 24-30 m", kind="merge")
    memory.update_draft_status(failed_id, "publish_failed")
    trees = []
    for index in range(3):
        tree = tmp_path / f"site-agent-source-preview-{index}"
        (tree / ".open-next").mkdir(parents=True)
        (tree / "wrangler.jsonc").write_text("{}", encoding="utf-8")
        trees.append(tree)
        service._jobs[f"job-{index}"] = {
            "id": f"job-{index}", "mode": "compiled_preview", "status": "ready",
            "commit": f"{index}" * 40, "worktree_path": str(tree),
            "updated_at": f"2026-11-0{index + 1}T00:00:00+00:00",
        }
    service._jobs["job-0"]["draft_id"] = failed_id
    try:
        service._prune_preview_worktrees()
        assert service._jobs["job-0"]["status"] == "ready"
        assert trees[0].is_dir()
    finally:
        service.close()
        memory.close()


def test_the_newest_preview_of_the_newest_draft_survives_any_status(tmp_path, monkeypatch):
    """Whatever the owner last built is theirs, even after it was decided."""
    memory = Memory(tmp_path / "memory.db")
    checkout = tmp_path / "repo"
    (checkout / ".git").mkdir(parents=True)
    monkeypatch.setattr(source_deployment.shutil, "disk_usage",
                        lambda path: type("Usage", (), {"free": 1})(), raising=False)
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(checkout)}},
        memory=memory,
    )
    trees = []
    for index in range(3):
        tree = tmp_path / f"site-agent-source-preview-{index}"
        (tree / ".open-next").mkdir(parents=True)
        (tree / "wrangler.jsonc").write_text("{}", encoding="utf-8")
        trees.append(tree)
        service._jobs[f"job-{index}"] = {
            "id": f"job-{index}", "mode": "compiled_preview", "status": "ready",
            "commit": f"{index}" * 40, "worktree_path": str(tree),
            "updated_at": f"2026-11-0{index + 1}T00:00:00+00:00",
        }
    # Decided, superseded, not pending: still the newest thing the owner built,
    # and the host is out of disk.
    decided = memory.save_draft("Depths", "", kind="merge")
    memory.update_draft_status(decided, "approved")
    service._jobs["job-2"]["draft_id"] = decided
    try:
        service._prune_preview_worktrees()
        assert service._jobs["job-2"]["status"] == "ready"
        assert trees[2].is_dir()
    finally:
        service.close()
        memory.close()


def test_undecided_reviews_are_bounded_so_they_cannot_spend_the_host(tmp_path, monkeypatch):
    """Protection is for the reviews still in play, not for a pile of drafts."""
    memory = Memory(tmp_path / "memory.db")
    checkout = tmp_path / "repo"
    (checkout / ".git").mkdir(parents=True)
    monkeypatch.setattr(source_deployment.shutil, "disk_usage",
                        lambda path: type("Usage", (), {"free": 100 * 1024 ** 3})())
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(checkout)}},
        memory=memory,
    )
    trees = []
    for index in range(5):
        tree = tmp_path / f"site-agent-source-preview-{index}"
        (tree / ".open-next").mkdir(parents=True)
        (tree / "wrangler.jsonc").write_text("{}", encoding="utf-8")
        trees.append(tree)
        service._jobs[f"job-{index}"] = {
            "id": f"job-{index}", "mode": "compiled_preview", "status": "ready",
            "commit": f"{index}" * 40, "worktree_path": str(tree),
            "updated_at": f"2026-11-0{index + 1}T00:00:00+00:00",
        }
    # Three pending reviews, each older than the newest two builds.
    for index in (0, 1, 2):
        service._jobs[f"job-{index}"]["draft_id"] = memory.save_draft(f"Review {index}", "", kind="merge")
    try:
        service._prune_preview_worktrees()
        # The two newest pending reviews and the two newest builds survive; the
        # third pending review is rebuilt on request like any other tree.
        assert service._jobs["job-2"]["status"] == "ready"
        assert service._jobs["job-1"]["status"] == "ready"
        assert service._jobs["job-0"]["status"] == "retired"
        assert service._jobs["job-3"]["status"] == "ready"
        assert service._jobs["job-4"]["status"] == "ready"
    finally:
        service.close()
        memory.close()


def test_the_latest_preview_can_be_asked_for_by_draft(tmp_path):
    """A second draft's newer preview must not hide the one being reviewed."""
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(tmp_path)}})
    service._jobs["preview-a"] = {
        "id": "preview-a", "mode": "compiled_preview", "status": "ready",
        "branch": "preview", "commit": "a" * 40, "draft_id": 1,
        "preview_origin": "https://p-abcdef12-preview-a-0123456789.helloada.app",
        "created_at": "2026-11-01T00:00:00+00:00", "updated_at": "2026-11-01T00:00:00+00:00",
    }
    service._jobs["preview-b"] = {
        "id": "preview-b", "mode": "compiled_preview", "status": "ready",
        "branch": "preview", "commit": "b" * 40, "draft_id": 2,
        "preview_origin": "https://p-abcdef12-preview-b-0123456789.helloada.app",
        "created_at": "2026-11-02T00:00:00+00:00", "updated_at": "2026-11-02T00:00:00+00:00",
    }
    try:
        assert service.latest_preview("preview")["id"] == "preview-b"
        assert service.latest_preview("preview", draft_id=1)["id"] == "preview-a"
        assert service.latest_preview("preview", draft_id=2)["id"] == "preview-b"
        assert service.latest_preview("preview", draft_id=3) == {}
    finally:
        service.close()


def test_a_retired_receipt_never_hides_a_build_of_the_same_review(tmp_path):
    """Pruning stamps the job it retires, and that stamp is not a new preview.

    The live failure: retiring an old tree to free disk updated the retired
    job seconds after the review's own build became ready, so "newest update
    wins" handed the workspace the retired receipt, disabled publication, and
    looped a build it already had.
    """
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(tmp_path)}},
        {"HELLOADA_PREVIEW_BASE": "preview.example.test",
         "HELLOADA_PREVIEW_SIGNING_KEY": "k" * 40},
    )
    service._jobs["preview-retired"] = {
        "id": "preview-retired", "mode": "compiled_preview", "status": "retired", "ok": False,
        "error": "this preview was retired to free disk; the next request rebuilds it",
        "branch": "preview", "commit": "b" * 40, "draft_id": 4, "worktree_path": "",
        "preview_origin": "https://p-abcdef12-preview-retired-0123456789.helloada.app",
        "created_at": "2026-11-01T00:00:00+00:00", "updated_at": "2026-11-03T00:00:05+00:00",
    }
    service._jobs["preview-ready"] = {
        "id": "preview-ready", "mode": "compiled_preview", "status": "ready",
        "branch": "preview", "commit": "a" * 40, "draft_id": 4,
        "preview_origin": "https://p-abcdef12-preview-ready-0123456789.helloada.app",
        "created_at": "2026-11-03T00:00:00+00:00", "updated_at": "2026-11-03T00:00:00+00:00",
    }
    try:
        latest = service.latest_preview("preview", draft_id=4)
        assert latest["id"] == "preview-ready"
        assert latest["status"] == "ready"
        assert latest["preview_url"] == preview_host.origin(
            {"HELLOADA_PREVIEW_BASE": "preview.example.test",
             "HELLOADA_PREVIEW_SIGNING_KEY": "k" * 40},
            "tenant-preview", "preview-ready",
        ) + "/"
    finally:
        service.close()


def test_a_review_whose_only_preview_was_retired_reports_no_preview(tmp_path):
    """A retired build is not a preview the workspace may frame or publish."""
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(tmp_path)}})
    service._jobs["preview-retired"] = {
        "id": "preview-retired", "mode": "compiled_preview", "status": "retired", "ok": False,
        "error": "this preview was retired to free disk; the next request rebuilds it",
        "branch": "preview", "commit": "a" * 40, "draft_id": 5, "worktree_path": "",
        "preview_origin": "https://p-abcdef12-preview-retired-0123456789.helloada.app",
        "created_at": "2026-11-01T00:00:00+00:00", "updated_at": "2026-11-03T00:00:00+00:00",
    }
    try:
        assert service.latest_preview("preview", draft_id=5) == {}
    finally:
        service.close()


def test_requesting_a_disk_retired_preview_rebuilds_the_address_the_owner_has(tmp_path, monkeypatch):
    """The retirement message promises a rebuild; the next request is that one."""

    class Executor:
        def __init__(self, *args, **kwargs):
            self.submitted = []

        def submit(self, function, *args):
            self.submitted.append((function, args))
            return None

        def shutdown(self, **kwargs):
            return None

    monkeypatch.setattr(source_deployment, "ThreadPoolExecutor", Executor)
    memory = Memory(tmp_path / "memory.db")
    service = source_deployment.SourceDeploymentService(
        {"instance_name": "tenant-preview", "site": {"clone_path": str(tmp_path)}},
        {"HELLOADA_PREVIEW_BASE": "preview.example.test",
         "HELLOADA_PREVIEW_SIGNING_KEY": "k" * 40},
        memory=memory,
    )
    commit = "a" * 40
    service._jobs["preview-1"] = {
        "id": "preview-1", "mode": "compiled_preview", "status": "retired", "ok": False,
        "error": "this preview was retired to free disk; the next request rebuilds it",
        "branch": "preview", "commit": commit, "draft_id": 6, "worktree_path": "",
        "runtime_base_path": "/p/tenant/preview-1/1799999999/signature",
        "created_at": "2026-11-01T00:00:00+00:00", "updated_at": "2026-11-01T00:01:00+00:00",
    }
    try:
        job = service.start({"branch": "preview", "commit": commit, "draft_id": 6,
                             "mode": "compiled_preview"})
        assert job["id"] == "preview-1"
        assert job["status"] == "queued"
        assert "error" not in job
        assert job["runtime_base_path"] == "/p/tenant/preview-1/1799999999/signature"
        assert job["preview_url"] == preview_host.origin(
            {"HELLOADA_PREVIEW_BASE": "preview.example.test",
             "HELLOADA_PREVIEW_SIGNING_KEY": "k" * 40},
            "tenant-preview", "preview-1",
        ) + "/"
        assert service._executor.submitted == [
            (service._run_job, ("preview-1", "preview", commit, "compiled_preview")),
        ]
    finally:
        service.close()
        memory.close()


def test_the_final_message_is_the_last_completed_answer_not_a_fragment():
    from site_agent.hands.opencode_runner import _final_message_reply

    per_message = {
        "m1": {"texts": ["I'll look at the site first."], "tools": 2},
        "m2": {"texts": [], "tools": 4},
        "m3": {"texts": ["Here is the reasoning."], "tools": 1},
        "m4": {"texts": ["The answer, in full."], "tools": 0},
    }
    assert _final_message_reply(per_message) == "The answer, in full."


def test_the_final_message_skips_a_trailing_message_that_only_called_tools():
    from site_agent.hands.opencode_runner import _final_message_reply

    per_message = {
        "m1": {"texts": ["The full answer."], "tools": 0},
        "m2": {"texts": ["One more check."], "tools": 1},
    }
    assert _final_message_reply(per_message) == "The full answer."


def test_no_completed_answer_returns_empty_so_the_caller_can_fall_back():
    from site_agent.hands.opencode_runner import _final_message_reply

    assert _final_message_reply({"m1": {"texts": ["working"], "tools": 3}}) == ""


def test_a_worktree_reuses_the_installed_tree_for_its_exact_lockfile(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "package.json").write_text('{"name": "site"}', encoding="utf-8")
    (worktree / "package-lock.json").write_text('{"lockfileVersion": 3}', encoding="utf-8")
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(checkout)}})
    linked: list[str] = []
    try:
        monkeypatch.setattr(service, "_verify_toolchain", lambda cwd: "/usr/bin/npm")
        monkeypatch.setattr(
            source_deployment, "github_api_token", lambda *args, **kwargs: "token",
        )
        monkeypatch.setattr(
            "site_agent.application.release_dependencies.prepare_release_dependencies",
            lambda *args, **kwargs: [{"package": "@weareheadless/helloada-payload-core"}],
        )
        monkeypatch.setattr(
            service, "_link_cached_node_modules",
            lambda wt, key: linked.append(key) or True,
        )
        monkeypatch.setattr(
            service, "_check",
            lambda *args, **kwargs: pytest.fail("a warm cache must not install again"),
        )

        checks = service.ensure_dependencies(worktree, timeout=60, npm="/usr/bin/npm")

        assert checks == [
            {"name": "dependencies", "ok": True, "cached": True},
        ]
        assert linked == [service._node_modules_key(worktree)]
    finally:
        service.close()


def test_a_preview_is_not_reused_across_different_payload_revisions(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").mkdir()
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(checkout)}})
    try:
        service._jobs["preview-a"] = {
            "id": "preview-a", "branch": "preview", "commit": "a" * 40,
            "mode": "compiled_preview", "draft_id": 69, "design_run_id": "",
            "payload_revision_set_hash": "", "status": "ready",
        }
        service._start_locked = lambda *args, **kwargs: pytest.fail("a new content set must not reuse the old preview")
        with pytest.raises(pytest.fail.Exception):
            service.start({"branch": "preview", "commit": "a" * 40, "draft_id": 69,
                           "payload_revision_set_hash": "b" * 64})
    finally:
        service.close()


def test_the_preview_snapshot_names_the_route_of_every_page_the_candidate_saved():
    from site_agent.application.compiled_preview_content import canonical_preview_snapshot

    revision = "sha256:" + "a" * 64

    class Gateway:
        def require_authoring_contract(self):
            return {"locales": ["en"], "defaultLocale": "en", "enabled": {"collections": ["pages"]}}

        def workspace_index(self):
            return {"routes": [], "documents": [{"collection": "pages", "id": "2", "status": "published"}]}

        def read(self, collection, identifier, **kwargs):
            return {"id": "2", "slug": "about", "_status": "published", "_helloadaRevision": revision}

        def read_global(self, slug, **kwargs):
            return {}

        def list_media(self, **kwargs):
            return []

    snapshot = canonical_preview_snapshot(Gateway(), [{
        "kind": "collection", "operation": "update", "target": "pages", "document_id": "2",
        "revision": revision, "locale": "en",
    }])

    assert snapshot["routes"] == ["/about"]


def test_a_preview_route_that_does_not_render_fails_the_candidate(tmp_path):
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib handler
            code = 200 if self.path.endswith("/ok") else 500
            self.send_response(code)
            self.end_headers()
            self.wfile.write(b"ok" if code == 200 else b"error")

        def log_message(self, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        assert service._verify_preview_routes(base, ["/ok"]) == (["/ok"], [])
        with pytest.raises(source_deployment.SourceDeploymentError, match="route /about returned 500"):
            service._verify_preview_routes(base, ["/ok", "/about"])
    finally:
        service.close()
        server.shutdown()


def _git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        "PATH": __import__("os").environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    }

    def run(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True, env=env)

    def head():
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, check=True,
            capture_output=True, text=True, env=env,
        ).stdout.strip()

    run("init", "-q")
    (repo / "src/app").mkdir(parents=True)
    (repo / "src/components/site/presentation").mkdir(parents=True)
    (repo / "src/app/sitemap.ts").write_text("export default function sitemap() { return [] }\n")
    (repo / "src/components/site/presentation/Hero.tsx").write_text("export default function Hero() { return null }\n")
    (repo / "package.json").write_text('{"name": "site"}\n')
    run("add", "-A")
    run("commit", "-q", "-m", "base")
    return repo, head(), run, head


def test_the_preview_boundary_accepts_the_crawl_files_authoring_allows(tmp_path):
    repo, base, run, head = _git_repo(tmp_path)
    (repo / "src/app/sitemap.ts").write_text("export default function sitemap() { return ['/blog'] }\n")
    (repo / "src/components/site/presentation/Hero.tsx").write_text("export default function Hero() { return null as never }\n")
    run("add", "-A")
    run("commit", "-q", "-m", "candidate")
    candidate = head()

    memory = Memory(tmp_path / "memory.db")
    try:
        draft = memory.save_draft("About", "", kind="merge", meta={
            "base_sha": base, "head_sha": candidate,
        })
        service = source_deployment.SourceDeploymentService({
            "site": {"clone_path": str(repo)},
            "design_engine": {"build_profile": "next_react"},
        }, env={}, memory=memory)
        try:
            check = service._verify_candidate_source_boundary(repo, candidate, draft)
            assert check["ok"] is True
            assert check["changed_files"] == 2
        finally:
            service.close()
    finally:
        memory.close()


def test_the_preview_boundary_still_refuses_platform_files(tmp_path):
    repo, base, run, head = _git_repo(tmp_path)
    (repo / "package.json").write_text('{"name": "site", "scripts": {}}\n')
    run("add", "-A")
    run("commit", "-q", "-m", "candidate")
    candidate = head()

    memory = Memory(tmp_path / "memory.db")
    try:
        draft = memory.save_draft("About", "", kind="merge", meta={
            "base_sha": base, "head_sha": candidate,
        })
        service = source_deployment.SourceDeploymentService({
            "site": {"clone_path": str(repo)},
            "design_engine": {"build_profile": "next_react"},
        }, env={}, memory=memory)
        try:
            with pytest.raises(source_deployment.SourceDeploymentError, match="package.json"):
                service._verify_candidate_source_boundary(repo, candidate, draft)
        finally:
            service.close()
    finally:
        memory.close()


def test_the_tab_icon_is_a_tenant_brand_asset():
    from site_agent.frontend_ownership import is_frontend_owned_path

    assert is_frontend_owned_path("public/favicon.ico")
    # The tenant's own homepage and routes are presentation source it authors.
    assert is_frontend_owned_path("src/app/(frontend)/page.tsx")
    # The shared route shell and layout remain platform-owned.
    assert not is_frontend_owned_path("src/app/(frontend)/[...slug]/page.tsx")
    assert not is_frontend_owned_path("src/app/(frontend)/layout.tsx")


def _preview_server(pages, files=None):
    """Serve exact documents and files, so a gate can be asked real questions."""
    import http.server
    import threading

    files = dict(files or {})

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib handler
            path = self.path.split("?")[0]
            if path in pages:
                body = pages[path].encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
            elif path in files:
                body = files[path]
                self.send_response(200)
                self.send_header("Content-Type", "image/x-icon")
            else:
                body = b"missing"
                self.send_response(404)
                self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_a_missing_icon_is_reported_and_does_not_withhold_the_page(tmp_path):
    # The tab icon case: the document, its styles and its scripts all render and
    # only the icon is missing. That is a defect on a page the owner can review,
    # not a reason to refuse the candidate and cost them another compile.
    server = _preview_server({
        "/": '<html><head><link rel="icon" href="/icon-1g134v.png"></head><body>ok</body></html>',
    }, {"/icon-4usi79.png": b"icon"})
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        verified, warnings = service._verify_preview_routes(base, ["/"])
        assert verified == ["/"]
        assert len(warnings) == 1 and "icon-1g134v.png" in warnings[0] and "404" in warnings[0]
    finally:
        service.close()
        server.shutdown()


def test_a_page_without_its_stylesheet_is_not_a_page(tmp_path):
    # Without the files the document is built from there is no page to review,
    # so a missing stylesheet still withholds the preview.
    server = _preview_server({
        "/": '<html><head><link rel="stylesheet" href="/styles.css"></head><body>ok</body></html>',
    })
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with pytest.raises(source_deployment.SourceDeploymentError, match="styles.css"):
            service._verify_preview_routes(base, ["/"])
    finally:
        service.close()
        server.shutdown()


def test_a_page_whose_assets_all_resolve_passes_the_render_gate(tmp_path):
    server = _preview_server({
        "/": '<html><head><link rel="icon" href="/favicon.ico"></head>'
             '<body><img src="/hero.jpg" srcset="/hero.jpg 1x, /hero@2x.jpg 2x"></body></html>',
    }, {"/favicon.ico": b"icon", "/hero.jpg": b"jpg", "/hero@2x.jpg": b"jpg2"})
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        assert service._verify_preview_routes(base, ["/"]) == (["/"], [])
    finally:
        service.close()
        server.shutdown()


def test_third_party_assets_are_not_this_previews_to_serve(tmp_path):
    server = _preview_server({
        "/": '<html><head><link rel="stylesheet" href="https://fonts.invalid/x.css"></head>'
             '<body>ok</body></html>',
    })
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        # Nothing on the local server would answer that URL, so passing means
        # the cross-origin reference was recognised and left alone.
        assert service._verify_preview_routes(base, ["/"]) == (["/"], [])
    finally:
        service.close()
        server.shutdown()


def test_the_home_page_is_always_part_of_the_render_gate(tmp_path):
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    try:
        assert service._required_preview_routes(["/about"]) == ["/", "/about"]
        assert service._required_preview_routes(["/", "/about"]) == ["/", "/about"]
        assert service._required_preview_routes([]) == ["/"]
    finally:
        service.close()


def test_the_preview_serves_the_candidates_own_media_at_the_root(tmp_path):
    """A candidate's media and its API live at its own origin's root.

    The bridge path used to be mounted so a preview's `/api/…` calls stayed
    inside it. At its own origin they are already correct, so the transport
    leaves them exactly as the build emitted them.
    """
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    job = {"public_asset_roots": ["/oceanic/"]}
    try:
        body = (
            '<html><head><link rel="preload" as="image" href="/api/media/file/hero.jpg">'
            '<link rel="stylesheet" href="/app.css">'
            "</head><body><img src=\"/api/media/file/logo.jpg\"></body></html>"
        ).encode()
        assert service._rewrite_runtime_assets(body, "text/html", job) == body
    finally:
        service.close()


def test_compiled_preview_generates_the_presentation_inventory_before_typecheck():
    """A candidate must compile the same committed-route declaration as the release."""
    source = (Path(__file__).resolve().parents[1] / "src/site_agent/application/source_deployment.py").read_text()
    overlay = source.index("apply_preview_runtime_overlay(")
    inventory = source.index("generate-payload-contract.mjs", overlay)
    typecheck = source.index('"typecheck"', inventory)
    build = source.index('"open_next_build"', inventory)
    assert overlay < inventory < typecheck < build


def test_the_runtime_root_is_the_origin_root():
    """A preview's root is `/`, and a slash request keeps its slash.

    Python's urllib does not follow a 308, so asking for a form Next redirects
    turns a working build into "did not become ready".
    """
    assert source_deployment.preview_runtime_url(8080) == "http://127.0.0.1:8080/"
    assert source_deployment.preview_runtime_url(8080, "/courses") == "http://127.0.0.1:8080/courses"
    assert source_deployment.preview_runtime_url(8080, "courses/") == "http://127.0.0.1:8080/courses/"
    # A proxied slash request keeps its slash: the root's own redirect points at
    # the slash form, so collapsing it here loops the browser.
    assert source_deployment.preview_runtime_url(8080, "/", trailing=True) == "http://127.0.0.1:8080/"
    with pytest.raises(source_deployment.SourceDeploymentError):
        source_deployment.preview_runtime_url(8080, "../admin")


def test_a_route_segment_reaches_the_runtime_escaped_once():
    """Next redirects a decoded bracket segment to its escaped form.

    The proxy receives the decoded path and must request the escaped one the
    build emitted; otherwise every client chunk under a `[...slug]` route is a
    307 back to itself and the browser loops instead of loading the page.
    """
    assert source_deployment.preview_runtime_url(
        8080, "_next/static/chunks/app/(frontend)/[...slug]/page-a1b2.js",
    ) == "http://127.0.0.1:8080/_next/static/chunks/app/(frontend)/%5B...slug%5D/page-a1b2.js"


def test_the_render_gate_asks_for_the_canonical_address(tmp_path):
    import http.server
    import threading

    mount = "/p/demo/6782629d-412a-425b-99f1-1c19c8a5efbf/1799999999/0123456789abcdef"
    seen: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib handler
            seen.append(self.path)
            if self.path == f"{mount}/":
                self.send_response(308)
                self.send_header("Location", mount)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b"<!doctype html><html><body>ok</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    try:
        verified, _warnings = service._verify_preview_routes(
            f"http://127.0.0.1:{server.server_address[1]}{mount}", ["/", "/courses"])
    finally:
        service.close()
        server.shutdown()
    assert verified == ["/", "/courses"]
    assert f"{mount}/" not in seen


def _candidate_artifacts(directory: Path, *, sha: str, layout: str = "directory"):
    """The two artifacts a repository candidate build reports.

    A candidate is identified by the commit it compiled: there is no mount, so
    there is nothing else a receipt could disagree about.
    """
    import zipfile

    build = directory / f"build-{layout}.zip"
    with zipfile.ZipFile(build, "w") as bundle:
        name = ".open-next/worker.js" if layout == "directory" else "worker.js"
        bundle.writestr(name, "export default {}\n")
    receipt = directory / "receipt.zip"
    with zipfile.ZipFile(receipt, "w") as bundle:
        bundle.writestr(
            "runs/tenant/ci-1-1/receipt.json",
            json.dumps({"sourceSha": sha, "status": "built"}),
        )
    return build, receipt


def _adopting_service(tmp_path, *, run, build, receipt, monkeypatch):
    service = source_deployment.SourceDeploymentService({
        "deployment_pipeline": {"provider": "github"},
        "site": {"clone_path": str(tmp_path), "repository": "weareheadless/tenant-site"},
    })
    monkeypatch.setattr(source_deployment, "github_api_token", lambda *args, **kwargs: "token")
    monkeypatch.setattr(service, "_dispatch_candidate_build", lambda *args, **kwargs: True)
    monkeypatch.setattr(service, "_candidate_build_run", lambda *args, **kwargs: dict(run))
    monkeypatch.setattr(
        service, "_download_candidate_artifact",
        lambda repository, run_id, name, destination: (
            build if name == source_deployment._CANDIDATE_BUILD_ARTIFACT else receipt
        ),
    )
    return service


@pytest.mark.parametrize("layout", ["directory", "contents"])
def test_a_repository_lane_preview_serves_the_candidate_its_run_compiled(tmp_path, monkeypatch, layout):
    """The host serves the compiled candidate instead of compiling it again."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    mount = "/p/tenant-preview/1799999999/0123456789abcdef"
    commit = "a" * 40
    build, receipt = _candidate_artifacts(tmp_path, sha=commit, layout=layout)
    service = _adopting_service(
        tmp_path, build=build, receipt=receipt, monkeypatch=monkeypatch,
        run={"id": 7, "status": "completed", "conclusion": "success", "url": ""},
    )
    try:
        assert service._adopt_runner_candidate_build(
            worktree, {"id": "preview-1"}, commit, 5,
        ) is True
        assert (worktree / ".open-next" / "worker.js").is_file()
    finally:
        service.close()


def test_a_failed_candidate_run_leaves_the_local_build_to_compile(tmp_path, monkeypatch):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    mount = "/p/tenant-preview/1799999999/0123456789abcdef"
    commit = "b" * 40
    build, receipt = _candidate_artifacts(tmp_path, sha=commit)
    service = _adopting_service(
        tmp_path, build=build, receipt=receipt, monkeypatch=monkeypatch,
        run={"id": 8, "status": "completed", "conclusion": "failure", "url": "https://example/run"},
    )
    try:
        assert service._adopt_runner_candidate_build(
            worktree, {"id": "preview-2"}, commit, 5,
        ) is False
        assert not (worktree / ".open-next").exists()
    finally:
        service.close()


def test_a_candidate_built_for_another_commit_is_not_served(tmp_path, monkeypatch):
    """A receipt names the commit it compiled; another commit's build is refused."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    commit = "c" * 40
    build, receipt = _candidate_artifacts(tmp_path, sha="d" * 40)
    service = _adopting_service(
        tmp_path, build=build, receipt=receipt, monkeypatch=monkeypatch,
        run={"id": 9, "status": "completed", "conclusion": "success", "url": ""},
    )
    try:
        assert service._adopt_runner_candidate_build(
            worktree, {"id": "preview-3"}, commit, 5,
        ) is False
        assert not (worktree / ".open-next").exists()
    finally:
        service.close()


def test_only_the_repository_release_lane_compiles_previews_in_the_repository(tmp_path):
    """The lane decides, and a tenant cannot opt into a second build path."""
    services = [
        source_deployment.SourceDeploymentService({
            "deployment_pipeline": {"provider": "github"},
            "site": {"clone_path": str(tmp_path), "repository": "weareheadless/tenant-site"},
        }),
        source_deployment.SourceDeploymentService({
            "deployment_pipeline": {"provider": "vps"},
            "site": {"clone_path": str(tmp_path), "repository": "weareheadless/tenant-site"},
        }),
        source_deployment.SourceDeploymentService({
            "deployment_pipeline": {"provider": "github"},
            "site": {"clone_path": str(tmp_path), "repository": "weareheadless/tenant-site"},
            "source_deployment": {"remote_preview_build": False},
        }),
        source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}}),
    ]
    try:
        assert [service._candidate_build_enabled() for service in services] == [
            True, False, False, False,
        ]
    finally:
        for service in services:
            service.close()


def test_a_repository_build_is_relocated_to_the_worktree_that_serves_it(tmp_path):
    """Next bakes its build root into the worker; the serving host rewrites it."""
    import zipfile

    worktree = tmp_path / "worktree"
    (worktree / ".open-next" / "server-functions" / "default").mkdir(parents=True)
    (worktree / ".open-next" / "worker.js").write_text("export default {}\n")
    handler = worktree / ".open-next" / "server-functions" / "default" / "handler.mjs"
    handler.write_text(
        'import yoga_wasm from "/home/runner/work/tenant-site/tenant-site/.open-next/og/yoga.wasm?module"\n'
    )
    binary = worktree / ".open-next" / "assets" / "blob.bin"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"\x00/home/runner/work/tenant-site/tenant-site\x00")

    source_deployment.SourceDeploymentService._relocate_candidate_build(
        worktree, "weareheadless/tenant-site",
    )
    assert f'from "{worktree}/.open-next/og/yoga.wasm?module"' in handler.read_text()
    assert b"/home/runner/" not in binary.read_bytes()
    assert (worktree / ".open-next" / "worker.js").read_text() == "export default {}\n"


def test_a_repository_build_is_not_relocated_for_another_repository(tmp_path):
    worktree = tmp_path / "worktree"
    handler = worktree / ".open-next" / "handler.mjs"
    handler.parent.mkdir(parents=True)
    body = 'import x from "/home/runner/work/other-site/other-site/x.wasm"\n'
    handler.write_text(body)
    source_deployment.SourceDeploymentService._relocate_candidate_build(
        worktree, "weareheadless/tenant-site",
    )
    assert handler.read_text() == body


def test_a_served_candidate_publishes_its_revision_inside_the_built_assets(tmp_path):
    """The readiness check reads the address the browser would; the root is the address."""
    worktree = tmp_path / "worktree"
    (worktree / ".open-next" / "assets").mkdir(parents=True)
    source_deployment.SourceDeploymentService._write_built_revision_marker(
        worktree, {"id": "preview-1"}, "d" * 40,
    )
    marker = worktree / ".open-next" / "assets" / "site-agent-revision.txt"
    assert marker.read_text(encoding="utf-8") == ("d" * 40) + "\n"


def test_a_candidate_without_a_built_asset_tree_writes_no_marker(tmp_path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    source_deployment.SourceDeploymentService._write_built_revision_marker(
        worktree, {"id": "preview-1"}, "e" * 40,
    )
    assert not (worktree / ".open-next").exists()


def _git_repo_with_a_preview_worktree(tmp_path, name="site-agent-source-preview-kept"):
    """A tenant checkout carrying one registered preview worktree."""
    repo = tmp_path / "site"
    repo.mkdir()
    run = lambda *args: subprocess.run(  # noqa: E731 - one test helper
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    run("init", "-q", "-b", "main")
    run("config", "user.email", "test@example.com")
    run("config", "user.name", "Test")
    (repo / "README.md").write_text("site\n", encoding="utf-8")
    run("add", "README.md")
    run("commit", "-q", "-m", "initial")
    worktree = tmp_path / name
    run("worktree", "add", "--detach", str(worktree), "HEAD")
    return repo, worktree


def test_shutdown_stops_the_preview_process_but_keeps_its_compiled_worktree(tmp_path):
    """A restart resumes the build; it must not pay for another compile.

    The worktree holds the OpenNext output and the seeded content store. The
    resume path only exists while that directory is there, so closing the
    process that serves a preview must not delete it.
    """
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    worktree = tmp_path / "site-agent-source-preview-kept"
    (worktree / ".open-next").mkdir(parents=True)
    process = subprocess.Popen(["sleep", "60"], start_new_session=True)
    service._runtimes["preview-a"] = (process, worktree)
    try:
        service.close()
    finally:
        if process.poll() is None:
            process.kill()

    assert process.poll() is not None
    assert (worktree / ".open-next").is_dir()


def test_a_superseded_preview_still_releases_its_worktree(tmp_path):
    """Only a shutdown keeps the tree; replacing a preview frees its disk."""
    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(tmp_path)}})
    worktree = tmp_path / "site-agent-source-preview-old"
    (worktree / ".open-next").mkdir(parents=True)
    process = subprocess.Popen(["sleep", "60"], start_new_session=True)
    service._runtimes["preview-old"] = (process, worktree)
    try:
        service._stop_runtime("preview-old")
    finally:
        if process.poll() is None:
            process.kill()

    assert not worktree.exists()


def test_a_service_without_the_job_ledger_leaves_preview_worktrees_alone(tmp_path):
    """Every worktree looks unreferenced to a service that cannot read the ledger."""
    repo, worktree = _git_repo_with_a_preview_worktree(tmp_path)

    service = source_deployment.SourceDeploymentService({"site": {"clone_path": str(repo)}})
    try:
        service._sweep_stale_worktrees()
    finally:
        service.close()

    assert worktree.is_dir()


def test_a_service_with_the_job_ledger_removes_a_worktree_no_job_owns(tmp_path):
    repo, worktree = _git_repo_with_a_preview_worktree(tmp_path)
    memory = Memory(tmp_path / "memory.db")

    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(repo)}}, memory=memory)
    try:
        service._sweep_stale_worktrees()
    finally:
        service.close()

    assert not worktree.exists()


def _repo_with_a_candidate_then_a_later_commit(tmp_path):
    """A tenant checkout whose preview branch moves on after the candidate.

    The candidate is what a preview job pins. The later commit stands for what
    actually moves that branch: the platform's own fleet sync, another owner
    change, or a release pointing preview at what is live.
    """
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    repo = tmp_path / "site"
    repo.mkdir()

    def run(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
        ).stdout.strip()

    run("init", "-q", "-b", "main")
    run("config", "user.email", "test@example.com")
    run("config", "user.name", "Test")
    (repo / "public").mkdir()
    (repo / "public/index.html").write_text('<html lang="es"><head></head></html>', encoding="utf-8")
    run("add", "-A")
    run("commit", "-q", "-m", "base")
    base = run("rev-parse", "HEAD")
    run("remote", "add", "origin", str(remote))
    run("push", "-q", "-u", "origin", "main")
    run("branch", "preview")
    run("checkout", "-q", "preview")
    (repo / "public/extra.html").write_text('<html lang="es"><head></head></html>', encoding="utf-8")
    run("add", "-A")
    run("commit", "-q", "-m", "candidate")
    candidate = run("rev-parse", "HEAD")
    run("push", "-q", "origin", "preview")
    (repo / "public/later.html").write_text('<html lang="es"><head></head></html>', encoding="utf-8")
    run("add", "-A")
    run("commit", "-q", "-m", "later platform commit")
    run("push", "-q", "origin", "preview")
    run("checkout", "-q", "main")
    return repo, base, candidate


def test_a_preview_worktree_builds_the_commit_it_pinned_after_the_branch_moves(tmp_path):
    """A job pins one commit; the branch moving on does not unpin it.

    The checkout used to require the pinned commit to be the fetched branch
    tip, so any later commit—a candidate, the platform's fleet sync, a release
    reset—turned an approved preview into "rescan and retry".
    """
    repo, _base, candidate = _repo_with_a_candidate_then_a_later_commit(tmp_path)
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(repo), "preview_branch": "preview"}},
    )
    try:
        worktree, resolved = service._worktree(repo, "preview", candidate)
    finally:
        service.close()

    assert resolved == candidate
    assert (worktree / "public/extra.html").is_file()
    assert not (worktree / "public/later.html").exists()


def test_a_pinned_preview_job_is_not_refused_when_the_branch_moves(tmp_path, monkeypatch):
    pinned = "a" * 40
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(tmp_path), "preview_branch": "preview"}},
    )
    service._jobs["preview-pinned"] = {
        "id": "preview-pinned", "mode": "compiled_preview", "status": "queued",
        "branch": "preview", "commit": pinned,
        "created_at": "2026-11-17T10:00:00+00:00", "updated_at": "2026-11-17T10:00:00+00:00",
    }
    monkeypatch.setattr(service, "_head", lambda _branch: "b" * 40)
    monkeypatch.setattr(service, "_resume_build", lambda *args, **kwargs: None)
    built = {}

    def _build(job, branch, commit, mode):
        built.update({"branch": branch, "commit": commit})
        return {"ok": True, "status": "ready", "commit": commit, "checks": []}

    monkeypatch.setattr(service, "_build", _build)
    try:
        service._run_job("preview-pinned", "preview", pinned, "compiled_preview")
        job = service._jobs["preview-pinned"]
    finally:
        service.close()

    assert built == {"branch": "preview", "commit": pinned}
    assert job["status"] == "ready" and job["commit"] == pinned


def test_a_publish_failed_draft_still_renders_the_candidate_the_owner_approved(tmp_path):
    """A failed publish is why the owner looks at the preview again.

    The lifecycle state of the draft does not decide whether its exact reviewed
    tree may be rendered; only a discarded decision does.
    """
    repo, base, candidate = _repo_with_a_candidate_then_a_later_commit(tmp_path)
    memory = Memory(tmp_path / "memory.db")
    draft_id = memory.save_draft(
        "Reviewed candidate", "", kind="merge",
        meta={"base_sha": base, "candidate_sha": candidate},
    )
    memory.update_draft_status(draft_id, "publish_failed")
    service = source_deployment.SourceDeploymentService(
        {"site": {"clone_path": str(repo), "writable_patterns": ["public/*", "public/**"]}},
        memory=memory,
    )
    try:
        proof = service._verify_candidate_source_boundary(repo, candidate, draft_id)
        assert proof["ok"] is True

        memory.update_draft_status(draft_id, "discarded")
        with pytest.raises(source_deployment.SourceDeploymentError, match="no renderable owner review decision"):
            service._verify_candidate_source_boundary(repo, candidate, draft_id)
    finally:
        service.close()
        memory.close()



def test_an_oversized_candidate_receipt_is_refused_before_it_is_downloaded(tmp_path, monkeypatch):
    """A receipt is one JSON file; a candidate-sized one is the whole tree.

    A repository whose release-build workflow uploaded `runner.temp/releases`
    under the receipt name produced a half-gigabyte artifact containing the
    compiled candidate again. Every preview downloaded all of it at the
    runner's link speed before reading the one small file it wanted, which the
    owner experiences as a preview that never finishes loading. The size is
    declared by the API, so the honest answer is immediate.
    """
    service = source_deployment.SourceDeploymentService({
        "deployment_pipeline": {"provider": "github"},
        "site": {"clone_path": str(tmp_path), "repository": "weareheadless/tenant-site"},
    })
    monkeypatch.setattr(source_deployment, "github_api_token", lambda *args, **kwargs: "token")
    monkeypatch.setattr(
        service, "_github_json",
        lambda *args, **kwargs: {"artifacts": [{
            "id": 5, "name": source_deployment._CANDIDATE_RECEIPT_ARTIFACT,
            "size_in_bytes": 532_064_331,
        }]},
    )
    downloaded = []
    monkeypatch.setattr(
        source_deployment.urllib.request, "urlopen",
        lambda *args, **kwargs: downloaded.append(args) or (_ for _ in ()).throw(AssertionError("downloaded")),
    )
    try:
        result = service._download_candidate_artifact(
            "weareheadless/tenant-site", 7,
            source_deployment._CANDIDATE_RECEIPT_ARTIFACT, tmp_path / "receipt.zip",
        )
        assert result is None
        assert downloaded == []
        assert not (tmp_path / "receipt.zip").exists()
    finally:
        service.close()


def test_the_compiled_candidate_is_never_refused_for_being_large(tmp_path, monkeypatch):
    """Only the receipt is one file. A site's compiled build grows with it.

    Bounding both artifacts by one number would refuse a large website's
    preview for being large, which is the opposite of what the bound is for.
    """
    service = source_deployment.SourceDeploymentService({
        "deployment_pipeline": {"provider": "github"},
        "site": {"clone_path": str(tmp_path), "repository": "weareheadless/tenant-site"},
    })
    monkeypatch.setattr(source_deployment, "github_api_token", lambda *args, **kwargs: "token")
    monkeypatch.setattr(
        service, "_github_json",
        lambda *args, **kwargs: {"artifacts": [{
            "id": 6, "name": source_deployment._CANDIDATE_BUILD_ARTIFACT,
            "size_in_bytes": 900 * 1024 ** 2,
        }]},
    )
    attempts = []

    class Redirected:
        def open(self, *args, **kwargs):
            attempts.append(args)
            raise source_deployment.urllib.error.HTTPError(
                "u", 302, "Found", {"Location": "https://example.test/a.zip"}, None)

    monkeypatch.setattr(
        source_deployment.urllib.request, "build_opener",
        lambda *args, **kwargs: Redirected(),
    )
    try:
        service._download_candidate_artifact(
            "weareheadless/tenant-site", 7,
            source_deployment._CANDIDATE_BUILD_ARTIFACT, tmp_path / "build.zip",
        )
        # It tried to fetch it rather than refusing it by size.
        assert attempts, "an oversized compiled candidate must still be fetched"
    finally:
        service.close()


def test_a_trickling_artifact_download_is_bounded_by_wall_clock(tmp_path, monkeypatch):
    """A per-read socket timeout never fires on a stream that keeps trickling.

    GitHub's artifact CDN served this host at ~50KB/s while the rest of the
    internet ran at 100MB/s, so a half-gigabyte artifact was hours of transfer
    that the job reported as "building". The budget is wall-clock and belongs to
    the transfer, not to the loop that checks between build steps.
    """
    service = source_deployment.SourceDeploymentService({
        "deployment_pipeline": {"provider": "github"},
        "site": {"clone_path": str(tmp_path), "repository": "weareheadless/tenant-site"},
    })
    monkeypatch.setattr(source_deployment, "github_api_token", lambda *args, **kwargs: "token")
    monkeypatch.setattr(
        service, "_github_json",
        lambda *args, **kwargs: {"artifacts": [{
            "id": 8, "name": source_deployment._CANDIDATE_BUILD_ARTIFACT,
            "size_in_bytes": 10 * 1024 ** 2,
        }]},
    )

    class Trickle:
        """Always returns bytes, never finishes, never stalls a read."""
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self, size=-1): return b"x" * 1024

    monkeypatch.setattr(
        source_deployment.urllib.request, "urlopen",
        lambda *args, **kwargs: Trickle(),
    )
    # The redirect probe is the first call and expects an HTTPError to follow.
    monkeypatch.setattr(
        source_deployment.urllib.request, "build_opener",
        lambda *args, **kwargs: type("O", (), {"open": lambda self, *a, **k: (_ for _ in ()).throw(
            source_deployment.urllib.error.HTTPError(
                "u", 302, "Found", {"Location": "https://example.test/a.zip"}, None))})(),
    )
    clock = {"t": 0.0}
    monkeypatch.setattr(source_deployment.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(source_deployment.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    original = source_deployment._CANDIDATE_DOWNLOAD_SECONDS
    monkeypatch.setattr(source_deployment, "_CANDIDATE_DOWNLOAD_SECONDS", 5)
    try:
        # Each read advances the clock, so the transfer must give up.
        def read(size=-1):
            clock["t"] += 1.0
            return b"x" * 1024
        Trickle.read = staticmethod(read)
        result = service._download_candidate_artifact(
            "weareheadless/tenant-site", 7,
            source_deployment._CANDIDATE_BUILD_ARTIFACT, tmp_path / "build.zip",
        )
        assert result is None
        assert not (tmp_path / "build.zip").exists()
    finally:
        monkeypatch.setattr(source_deployment, "_CANDIDATE_DOWNLOAD_SECONDS", original)
        service.close()
