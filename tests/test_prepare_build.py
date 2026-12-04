"""The local build materialization must match release conditions exactly.

The class of failure this covers: a tenant checkout cannot build on its own, so
a developer either sees a false error from the seeded sitemap and the generated
inventories, or "fixes" it by hand and tests something the release never builds.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from site_agent.application.prepare_build import (
    PREPARED_MARKER,
    PrepareBuildError,
    prepare_build,
    prepared_directory,
    resolve_revision,
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _ok(stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A minimal but real tenant checkout.

    Only the files the canonical overlay actually reads or validates are
    present: the package contract it repins, the site configuration its admin
    migration rewrites, and the manifest it stamps. Everything else a tenant
    carries is copied in by the overlay itself, which is the behaviour under
    test.
    """
    repo = tmp_path / "tenant"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    pin = "https://github.com/weareheadless/site-agent/releases/download/helloada-payload-core-v0.0.0/core.tgz"
    (repo / "package.json").write_text(
        json.dumps({"name": "tenant", "dependencies": {"@weareheadless/helloada-payload-core": pin}})
    )
    (repo / "package-lock.json").write_text(
        json.dumps({"packages": {"": {"dependencies": {"@weareheadless/helloada-payload-core": pin}}}})
    )
    (repo / "src").mkdir()
    (repo / "src/app.ts").write_text("export const value = 1\n")
    (repo / "src/helloada.config.ts").write_text("export const helloAdaSite = { locales: ['en'] }\n")
    (repo / "template-manifest.json").write_text(json.dumps({"templateSchema": 1}))
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "first")
    return repo


def _settings(tmp_path: Path) -> dict[str, str]:
    """A pinned toolchain contract whose executables exist but are never run.

    The runner is injected, so the version probes are answered by the fake
    runner rather than by executing a script from a possibly noexec temporary
    directory.
    """
    node_dir = tmp_path / "node-bin"
    node_dir.mkdir(exist_ok=True)
    node = node_dir / "node"
    node.write_text("")
    npm = tmp_path / "npm"
    npm.write_text("")
    # The runner answers the version probes, so these files are never executed;
    # the contract only requires that the configured executables exist and are
    # executable. /tmp is noexec on this host, which is why they are never run.
    node.chmod(0o755)
    npm.chmod(0o755)
    return {
        "node_path": str(node_dir),
        "node_version": "22.23.3",
        "npm_command": str(npm),
        "npm_version": "11.13.0",
    }


def _runner(calls: list[tuple[list[str], dict[str, str]]] | None = None):
    """Answer the toolchain probes, and record every build step."""

    def run(command: list[str], cwd: Path, env, timeout: int = 1_800):
        recorded = dict(env)
        if calls is not None:
            calls.append((list(command), recorded))
        if command[0].endswith("node") or command[0].endswith("npm"):
            if "--version" in command:
                return _ok("v22.23.3\n" if command[0].endswith("node") else "11.13.0\n")
            if "ci" in command:
                (cwd / "node_modules/@weareheadless/helloada-payload-core").mkdir(
                    parents=True, exist_ok=True
                )
                (cwd / "node_modules/@weareheadless/helloada-payload-core/package.json").write_text(
                    "{}"
                )
        return _ok()

    return run


def test_prepare_refuses_a_plain_directory(tmp_path: Path):
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    with pytest.raises(PrepareBuildError, match="not a Git checkout"):
        prepare_build(checkout=plain, settings={}, run=_runner())


def test_resolve_revision_rejects_an_unknown_ref(checkout: Path):
    with pytest.raises(PrepareBuildError):
        resolve_revision(checkout, "no-such-branch")


def test_prepare_fails_closed_when_the_toolchain_is_not_pinned(checkout: Path, tmp_path: Path):
    """An unset toolchain contract must not fall back to whatever is on PATH."""
    with pytest.raises(PrepareBuildError, match="node_path"):
        prepare_build(
            checkout=checkout, settings={}, directory=tmp_path / "build", run=_runner()
        )


def test_prepare_rejects_a_toolchain_that_does_not_match_the_pin(checkout: Path, tmp_path: Path):
    def wrong_version(command: list[str], cwd: Path, env, timeout: int = 1_800):
        if "--version" in command:
            return _ok("v20.0.0\n")
        return _ok()

    with pytest.raises(PrepareBuildError, match="22.23.3"):
        prepare_build(
            checkout=checkout,
            settings=_settings(tmp_path),
            directory=tmp_path / "build",
            run=wrong_version,
        )


def test_prepare_reuses_the_exact_worktree_for_the_same_revision(checkout: Path, tmp_path: Path):
    """Rebuilding one revision must not accumulate a worktree per run."""
    target = tmp_path / "build"
    first = prepare_build(
        checkout=checkout, settings=_settings(tmp_path), directory=target, run=_runner()
    )
    second = prepare_build(
        checkout=checkout, settings=_settings(tmp_path), directory=target, run=_runner()
    )
    assert first["commit"] == second["commit"]
    assert first["directory"] == second["directory"] == str(target)
    marker = json.loads((target / PREPARED_MARKER).read_text())
    assert marker["checkout"] == str(checkout)
    assert marker["commit"] == first["commit"]


def test_prepare_replaces_a_worktree_checked_out_at_another_revision(
    checkout: Path, tmp_path: Path
):
    target = tmp_path / "build"
    prepare_build(checkout=checkout, settings=_settings(tmp_path), directory=target, run=_runner())
    (checkout / "src/app.ts").write_text("export const value = 2\n")
    _git(checkout, "commit", "-qam", "second")
    result = prepare_build(
        checkout=checkout, settings=_settings(tmp_path), directory=target, run=_runner()
    )
    assert (target / "src/app.ts").read_text() == "export const value = 2\n"
    assert json.loads((target / PREPARED_MARKER).read_text())["commit"] == result["commit"]


def test_prepared_directory_is_derived_from_the_revision(checkout: Path):
    sha = resolve_revision(checkout, "HEAD")
    assert prepared_directory(checkout, sha).name == f"site-agent-build-{sha[:12]}"


def test_install_omits_the_production_node_env(checkout: Path, tmp_path: Path):
    """npm ci under NODE_ENV=production skips devDependencies the build needs."""
    calls: list[tuple[list[str], dict[str, str]]] = []
    prepare_build(
        checkout=checkout,
        settings=_settings(tmp_path),
        directory=tmp_path / "build",
        run=_runner(calls),
    )
    install = next(env for command, env in calls if "ci" in command)
    assert "NODE_ENV" not in install
    assert install["PATH"].startswith(str(tmp_path / "node-bin"))


def test_an_exact_install_is_not_repeated(checkout: Path, tmp_path: Path):
    calls: list[tuple[list[str], dict[str, str]]] = []
    target = tmp_path / "build"
    prepare_build(
        checkout=checkout, settings=_settings(tmp_path), directory=target, run=_runner(calls)
    )
    first = sum(1 for command, _ in calls if "ci" in command)
    prepare_build(
        checkout=checkout, settings=_settings(tmp_path), directory=target, run=_runner(calls)
    )
    assert sum(1 for command, _ in calls if "ci" in command) == first == 1


def test_a_stale_install_is_replaced_when_the_lockfile_changes(checkout: Path, tmp_path: Path):
    calls: list[tuple[list[str], dict[str, str]]] = []
    target = tmp_path / "build"
    prepare_build(
        checkout=checkout, settings=_settings(tmp_path), directory=target, run=_runner(calls)
    )
    # A real dependency change keeps the declared shared package; it only adds
    # another one, which is what makes the install stale.
    lock = json.loads((checkout / "package-lock.json").read_text())
    lock["packages"][""]["dependencies"]["left-pad"] = "1.3.0"
    (checkout / "package-lock.json").write_text(json.dumps(lock))
    _git(checkout, "commit", "-qam", "lockfile")
    prepare_build(
        checkout=checkout, settings=_settings(tmp_path), directory=target, run=_runner(calls)
    )
    assert sum(1 for command, _ in calls if "ci" in command) == 2


def test_the_contract_generator_receives_the_shared_runtime_fingerprint(
    checkout: Path, tmp_path: Path
):
    calls: list[tuple[list[str], dict[str, str]]] = []
    result = prepare_build(
        checkout=checkout,
        settings=_settings(tmp_path),
        directory=tmp_path / "build",
        run=_runner(calls),
    )
    generator = next(
        env for command, env in calls if any("generate-payload-contract" in part for part in command)
    )
    assert generator["HELLOADA_SHARED_RUNTIME_FINGERPRINT"] == result["sharedRuntimeFingerprint"]
    assert len(result["sharedRuntimeFingerprint"]) == 64


def test_a_failed_step_is_reported_with_its_own_output(checkout: Path, tmp_path: Path):
    def failing(command: list[str], cwd: Path, env, timeout: int = 1_800):
        if "--version" in command:
            return _ok("v22.23.3\n" if command[0].endswith("node") else "11.13.0\n")
        return subprocess.CompletedProcess(
            args=command, returncode=1, stdout="", stderr="generator failed: missing inventory\n"
        )

    with pytest.raises(PrepareBuildError, match="missing inventory"):
        prepare_build(
            checkout=checkout,
            settings=_settings(tmp_path),
            directory=tmp_path / "build",
            run=failing,
        )


def tree_git_files(root: Path, tree: str) -> list[str]:
    """Every file a copyTree expands to, matching the overlay's own enumeration."""
    directory = root / tree
    return [path.relative_to(root).as_posix() for path in sorted(directory.rglob("*")) if path.is_file()]


def test_the_overlay_is_the_canonical_one_not_a_local_copy(checkout: Path, tmp_path: Path):
    """The prepared tree must carry the platform's exact runtime bytes."""
    target = tmp_path / "build"
    result = prepare_build(
        checkout=checkout, settings=_settings(tmp_path), directory=target, run=_runner()
    )
    # The canonical manifest declares these; a hand-rolled copy would miss them.
    assert result["overlayCopied"] > 0
    assert (target / "src/lib/content-routes.ts").is_file()
    assert (target / "src/migrations").is_dir()
    manifest = json.loads(
        (Path(__file__).resolve().parents[1] / "deploy/shared-runtime-overlay.json").read_text()
    )
    # copyTrees expand to explicit files, so the count is every declared path
    # plus the contents of every declared tree.
    template = Path(__file__).resolve().parents[1] / "src/site_agent/templates/next-payload"
    tree_files = [
        path for tree in manifest["copyTrees"] for path in [*tree_git_files(template, tree)]
    ]
    assert result["overlayCopied"] == len(manifest["copy"]) + len(tree_files)


def test_the_owner_checkout_is_never_modified(checkout: Path, tmp_path: Path):
    before = _git(checkout, "status", "--porcelain")
    head = _git(checkout, "rev-parse", "HEAD")
    prepare_build(
        checkout=checkout,
        settings=_settings(tmp_path),
        directory=tmp_path / "build",
        run=_runner(),
    )
    assert _git(checkout, "status", "--porcelain") == before
    assert _git(checkout, "rev-parse", "HEAD") == head


def test_uncommitted_edits_are_reported_not_built(checkout: Path, tmp_path: Path):
    """A build is one commit; local edits must be named, never silently shipped."""
    (checkout / "src/app.ts").write_text("export const value = 'uncommitted'\n")
    (checkout / "src/new-file.ts").write_text("export const added = true\n")
    result = prepare_build(
        checkout=checkout,
        settings=_settings(tmp_path),
        directory=tmp_path / "build",
        run=_runner(),
    )
    assert sorted(result["uncommitted"]) == ["src/app.ts", "src/new-file.ts"]
    # The built tree carries the committed revision, not the edits.
    built = Path(result["directory"]) / "src/app.ts"
    assert "uncommitted" not in built.read_text()
