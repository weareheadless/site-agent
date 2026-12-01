"""The release lane advances itself, so a stale copy cannot strand a publish.

Two failures this class produced, both of which read like a broken customer site:

* a tenant repository holding an older `release-deploy.yml` is refused by the
  deploy intake ("the deploy workflow differs from the canonical contract"), so
  every publish fails before anything is built;
* the running API slot naming an older shared runtime hands every deploy lane
  that stale revision, which pins an older Mailflare schema and refuses a tenant
  D1 ledger that is correctly ahead ("not a prefix of the pinned schema").

Advancing either by hand meant every move of the platform stranded the fleet
until someone remembered. These tests hold the two properties that keep that
from coming back: the lane sync runs on the release timer and never releases a
site, and the API slot follows official main without retrying a failed release.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _reconcile():
    spec = importlib.util.spec_from_file_location(
        "reconcile_payload_releases_lane", ROOT / "scripts" / "reconcile-payload-releases.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _git_repo(path: Path, message: str = "c") -> str:
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(path)], check=True)
    work = path.parent / f"{path.name}-work"
    subprocess.run(["git", "clone", "-q", str(path), str(work)], check=True)
    (work / "f").write_text(message)
    for command in (
        ["add", "."],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message],
        ["push", "-q", "origin", "HEAD:refs/heads/main"],
    ):
        subprocess.run(["git", "-C", str(work), *command], check=True)
    return subprocess.check_output(
        ["git", "-C", str(path), "rev-parse", "refs/heads/main"], text=True,
    ).strip()


def _slot(root: Path, source_sha: str) -> None:
    current = root / "api" / "current"
    current.mkdir(parents=True, exist_ok=True)
    (current / "runtime-identity.json").write_text(json.dumps({
        "schema": 1, "sourceSha": source_sha, "sharedRuntimeFingerprint": "b" * 64,
    }))


def _receipt(root: Path, release_id: str, **fields) -> None:
    run = root / "runs" / "api" / release_id
    run.mkdir(parents=True, exist_ok=True)
    (run / "receipt.json").write_text(json.dumps(fields))


def test_a_lane_that_follows_main_is_a_publish_outage_that_never_happens(tmp_path):
    """The slot names the runtime every deploy lane is handed as its control.

    A slot behind main pins an old Mailflare schema, so a tenant ledger that is
    correctly ahead is refused. Following main is what keeps the declaration
    true, and there is no per-tenant switch involved.
    """
    reconcile = _reconcile()
    mirror = tmp_path / "m.git"
    main_sha = _git_repo(mirror)
    root = tmp_path / "release"
    _slot(root, "a" * 40)

    request = reconcile.automatic_api_request(mirror, root, main_sha)

    assert request == {"id": f"api-main-{main_sha[:12]}", "sha": main_sha}


def test_a_slot_already_at_main_requests_nothing(tmp_path):
    reconcile = _reconcile()
    main_sha = _git_repo(tmp_path / "m.git")
    root = tmp_path / "release"
    _slot(root, main_sha)

    assert reconcile.automatic_api_request(tmp_path / "m.git", root, main_sha) is None


def test_a_failed_api_release_is_reported_and_never_retried_under_a_new_identity(tmp_path):
    """A retry loop would rebuild the same broken source on every timer tick."""
    reconcile = _reconcile()
    main_sha = _git_repo(tmp_path / "m.git")
    root = tmp_path / "release"
    _slot(root, "a" * 40)
    _receipt(root, f"api-main-{main_sha[:12]}", status="failed", stage="tests-passed")

    assert reconcile.automatic_api_request(tmp_path / "m.git", root, main_sha) is None


def test_a_running_api_release_is_left_alone(tmp_path):
    reconcile = _reconcile()
    main_sha = _git_repo(tmp_path / "m.git")
    root = tmp_path / "release"
    _slot(root, "a" * 40)
    _receipt(root, f"api-main-{main_sha[:12]}", status="running", stage="build")

    assert reconcile.automatic_api_request(tmp_path / "m.git", root, main_sha) is None


def test_a_deployed_receipt_whose_slot_is_still_stale_is_requested_again(tmp_path):
    """The receipt proves the build; only the slot proves what is running."""
    reconcile = _reconcile()
    main_sha = _git_repo(tmp_path / "m.git")
    root = tmp_path / "release"
    _slot(root, "a" * 40)
    _receipt(root, f"api-main-{main_sha[:12]}", status="deployed", stage="health-passed")

    request = reconcile.automatic_api_request(tmp_path / "m.git", root, main_sha)

    assert request is not None and request["sha"] == main_sha


def test_a_finished_queue_request_stops_pinning_the_slot(tmp_path):
    """A deployed request is a record, not a permanent hold on the API slot.

    The shipped queue file named a release that had already deployed, so the
    slot stayed at that SHA and the platform kept declaring a runtime the fleet
    had moved past. Holding a finished request is what made the drift permanent.
    """
    reconcile = _reconcile()
    root = tmp_path / "release"
    _receipt(root, "api-old", status="deployed", stage="health-passed")

    assert reconcile.is_pending_api_request(root, {"id": "api-old", "sha": "a" * 40}) is False


def test_an_unfinished_queue_request_is_pending(tmp_path):
    reconcile = _reconcile()
    root = tmp_path / "release"
    assert reconcile.is_pending_api_request(root, {"id": "api-new", "sha": "a" * 40}) is True
    _receipt(root, "api-run", status="running", stage="build")
    assert reconcile.is_pending_api_request(root, {"id": "api-run", "sha": "a" * 40}) is True


def test_a_failed_queue_request_is_not_retried(tmp_path):
    """Its cause must be fixed; retrying would rebuild the same broken source."""
    reconcile = _reconcile()
    root = tmp_path / "release"
    _receipt(root, "api-bad", status="failed", stage="tests-passed")
    assert reconcile.is_pending_api_request(root, {"id": "api-bad", "sha": "a" * 40}) is False


def test_the_lane_sync_runs_on_the_release_timer():
    """The mechanism has to be inherited, not remembered.

    A sync that only exists as a script an operator runs by hand is exactly the
    arrangement that stranded the fleet; the timer that fans the runtime out has
    to carry it too.
    """
    source = (ROOT / "scripts" / "reconcile-payload-releases.py").read_text(encoding="utf-8")
    assert "advance_release_lanes(" in source
    assert "automatic_api_request(" in source
    body = source.split("def main(", 1)[1]
    assert "advance_release_lanes(" in body
    assert "automatic_api_request(" in body


def test_advancing_a_lane_never_releases_a_site():
    """Installing fleet files must not deploy whatever main already held."""
    source = (ROOT / "scripts" / "sync-tenant-repository-check.py").read_text(encoding="utf-8")
    assert 'SKIP_CI = " [skip ci]"' in source
    assert '_write(token, repository, branch, path, content' in source
    write_step = source.split("def _write(", 1)[1].split("def _remove(", 1)[0]
    assert 'SKIP_CI' in write_step, "a lane commit that omits [skip ci] would trigger a deploy"


def test_the_lane_sync_fails_closed_on_an_empty_fleet(tmp_path):
    """An empty fleet is not an in-sync fleet.

    Advancing nothing and reporting success is how a wrong registry looks like a
    healthy timer pass while every site stays stranded. The refusal must come
    before any repository is touched, so it cannot be hidden by a later error.
    """
    reconcile = _reconcile()
    empty = tmp_path / "host.yaml"
    empty.write_text("data_dir: " + str(tmp_path / "nowhere") + "\n", encoding="utf-8")
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()

    with pytest.raises(RuntimeError, match="no provisioned tenants"):
        reconcile.advance_release_lanes(tmp_path, snapshot, {}, "0" * 40, empty)


def test_the_host_config_that_names_the_fleet_is_required(tmp_path):
    reconcile = _reconcile()
    missing = tmp_path / "absent.yaml"
    with pytest.raises(RuntimeError, match="unreadable"):
        reconcile.load_host_data_dir(missing)
    undirected = tmp_path / "no-data-dir.yaml"
    undirected.write_text("instance_name: x\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="no data_dir"):
        reconcile.load_host_data_dir(undirected)


def test_advancing_the_fleet_converges_and_every_write_skips_release():
    """A sync that wrote on every tick would commit to every repository forever.

    The real plan runs unchanged against a captured GitHub boundary: the first
    pass installs the lane, and the next passes write nothing. That is what makes
    running it on a one-minute timer safe.
    """
    import base64
    import urllib.parse

    spec = importlib.util.spec_from_file_location(
        "lane_sync_convergence", ROOT / "scripts" / "sync-tenant-repository-check.py",
    )
    sync = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(sync)

    writes: list[tuple[str, str]] = []
    store: dict[str, bytes] = {}

    def key(url: str) -> str:
        return urllib.parse.unquote(url.split("?")[0])

    def request(method, path, token, payload=None, **kwargs):
        if method == "GET":
            raise sync.GitHubError("not found")
        writes.append((method, str(payload.get("message"))))
        store[key(path)] = base64.b64decode(payload["content"])
        return {}

    sync._request = request
    sync._remote_file = lambda token, repo, branch, path: (
        (store[f"/repos/{repo}/contents/{path}"], "s")
        if f"/repos/{repo}/contents/{path}" in store else None
    )
    # Both branches are exercised without a network round trip.
    sync._branches = lambda token, repository, declared: ["main", "preview"]

    config = {
        "credentials": {"profile_file": "/SOCIAL/configs/host-credentials.yaml"},
        "data_dir": "/SOCIAL/site-agent-api",
    }
    first = len(writes)
    result = sync.plan(config, None, [], True)
    installed = len(writes) - first

    assert result["tenants"], "the live fleet must be discovered"
    assert installed > 0, "a stale fleet must be advanced"
    # Every write is a lane install, never a release.
    assert all("[skip ci]" in message for _, message in writes), (
        "a lane commit without [skip ci] would deploy whatever main already held"
    )
    # Second and third passes must be no-ops; that is what a timer tick costs.
    second = len(writes)
    sync.plan(config, None, [], True)
    assert len(writes) == second, "an in-sync fleet must write nothing"
    third = len(writes)
    sync.plan(config, None, [], True)
    assert len(writes) == third

