"""Compile one tenant revision the way its release will.

A tenant repository does not contain a buildable site on its own. The platform
supplies the shared runtime with :func:`apply_preview_runtime_overlay`, and the
release generates the Payload contract, presentation inventory and Wrangler pins
with ``generate-payload-contract.mjs`` before it typechecks. Without those two
steps a bare checkout fails on files the release itself writes: the seeded
sitemap imports ``presentationRoutes`` from a shared-runtime module, and the
assistant and content routes import generated inventories.

This module runs exactly those two steps, in that order, in a disposable Git
worktree, so ``npm run typecheck`` and ``next build`` in the result match release
conditions. It reuses the canonical overlay rather than copying platform bytes
by hand, and it never writes into the developer's checkout: a prepared tree is
rebuildable output, not a branch.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .shared_runtime import (
    SharedRuntimeError,
    apply_preview_runtime_overlay,
    shared_runtime_fingerprint,
)

# The release installs with these exact flags; a prepared tree must not differ.
NPM_INSTALL_ARGUMENTS = ("ci", "--ignore-scripts", "--no-audit", "--no-fund", "--prefer-offline")
PREPARED_MARKER = ".site-agent-prepared-build.json"
_NODE_MODULES_KEY = ".site-agent-cache-key"


class PrepareBuildError(RuntimeError):
    """A tenant revision cannot be prepared for a local build."""


Runner = Callable[[list[str], Path, Mapping[str, str]], subprocess.CompletedProcess]


def _step(command: list[str], cwd: Path, env: Mapping[str, str], run: Runner,
          timeout: int = 1_800) -> subprocess.CompletedProcess:
    """Run one build step, failing closed with the tail of its own output."""
    try:
        result = run(command, cwd, env)
    except PrepareBuildError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise PrepareBuildError(f"{command[0]} did not complete: {exc}") from exc
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or "").strip().splitlines()
        raise PrepareBuildError(
            f"{' '.join(command[:3])} failed: {tail[-1] if tail else 'no output'}"
        )
    return result


def package_root() -> Path:
    """The installed package that carries the canonical templates."""
    return Path(__file__).resolve().parents[1]


def repository_root(start: Path | None = None) -> Path:
    """The Site-Agent checkout whose runtime bytes this build will ship.

    The shared-runtime fingerprint hashes ``deploy/shared-runtime-overlay.json``
    and the files it names, so it can only be computed from a repository
    checkout. A wheel installed from a release slot has neither; failing here is
    better than stamping a fingerprint that describes different bytes.
    """
    candidate = (start or Path(__file__).resolve()).resolve()
    for directory in (candidate, *candidate.parents):
        if (
            (directory / "deploy/shared-runtime-overlay.json").is_file()
            and (directory / "src/site_agent/application/shared_runtime.py").is_file()
        ):
            return directory
    raise PrepareBuildError(
        "prepare-build must run from a Site-Agent checkout: the shared runtime fingerprint "
        "is computed from deploy/shared-runtime-overlay.json and the files it names"
    )


def _subprocess_runner(command: list[str], cwd: Path, env: Mapping[str, str],
                       timeout: int = 1_800) -> subprocess.CompletedProcess:
    return subprocess.run(
        command, cwd=str(cwd), env=dict(env), capture_output=True, text=True, timeout=timeout,
    )


def _require_free_space(directory: Path) -> None:
    """A prepared tree needs its own install; refuse before filling the disk.

    A full filesystem breaks the production release pipeline on this host, not
    just this build, so the check fails closed rather than reclaiming anything.
    """
    free = shutil.disk_usage(directory).free
    required = 6 * 1024 ** 3
    if free < required:
        raise PrepareBuildError(
            f"a prepared build needs {required // (1024 ** 3)} GiB free; "
            f"only {free / (1024 ** 3):.1f} GiB is available"
        )


def _git(repo: Path, *args: str, timeout: int = 60) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PrepareBuildError(f"git {args[0]} did not complete") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        raise PrepareBuildError(
            f"git {args[0]} failed in {repo}: {detail[-1] if detail else 'no output'}"
        )
    return result.stdout.strip()


def resolve_revision(checkout: Path, ref: str) -> str:
    """Resolve one revision to its full commit id, refusing anything else."""
    sha = _git(checkout, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise PrepareBuildError(f"{ref} does not resolve to one commit")
    return sha


def uncommitted_paths(checkout: Path) -> list[str]:
    """Tracked or untracked paths a prepared build will not contain.

    A build is one commit, exactly as a release ships it, so local edits are
    never part of it. Reporting them keeps that a stated fact instead of a
    surprise when the built page differs from what the developer just wrote.
    """
    # ``_git`` strips its whole output, which would eat the first line's leading
    # space; read the raw porcelain text instead.
    try:
        result = subprocess.run(
            ["git", "-C", str(checkout), "status", "--porcelain"],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PrepareBuildError("git status did not complete") from exc
    if result.returncode != 0:
        raise PrepareBuildError("git status failed in the tenant checkout")
    # Porcelain v1 is two status columns, a space, then the path.
    return [line[3:] for line in result.stdout.splitlines() if line.strip()]


def prepared_directory(checkout: Path, sha: str) -> Path:
    """One reusable slot per checkout, so repeated builds do not accumulate."""
    return checkout.parent / f"site-agent-build-{sha[:12]}"


def _marker_path(directory: Path) -> Path:
    return directory / PREPARED_MARKER


def _remove_prepared(directory: Path, checkout: Path) -> bool:
    """Remove a prepared tree only when this command created it for this checkout."""
    marker = _marker_path(directory)
    try:
        recorded = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(recorded, dict) or recorded.get("checkout") != str(checkout):
        return False
    if directory.exists():
        # Remove it through Git so the parent's worktree metadata stays honest.
        subprocess.run(
            ["git", "-C", str(checkout), "worktree", "remove", "--force", str(directory)],
            capture_output=True, text=True, timeout=120,
        )
    shutil.rmtree(directory, ignore_errors=True)
    return True


def _node_modules_key(directory: Path) -> str:
    digest = hashlib.sha256()
    for name in ("package.json", "package-lock.json"):
        path = directory / name
        digest.update(name.encode("utf-8"))
        digest.update(path.read_bytes() if path.is_file() else b"\0")
    return digest.hexdigest()


def _installed_matches(directory: Path, key: str) -> bool:
    """True when node_modules was installed for exactly these lockfile bytes."""
    modules = directory / "node_modules"
    marker = modules / _NODE_MODULES_KEY
    try:
        if marker.read_text(encoding="utf-8").strip() != key:
            return False
    except (OSError, UnicodeError):
        return False
    package = modules / "@weareheadless/helloada-payload-core/package.json"
    return package.is_file()


def _worktree(checkout: Path, sha: str, directory: Path) -> Path:
    """Create or reuse the prepared worktree for one exact revision."""
    for stale in checkout.parent.glob("site-agent-build-*"):
        if stale.is_dir() and stale != directory:
            _remove_prepared(stale, checkout)
    if directory.exists():
        try:
            head = _git(directory, "rev-parse", "HEAD")
        except PrepareBuildError:
            head = ""
        if head == sha:
            return directory
        _remove_prepared(directory, checkout)
    directory.parent.mkdir(parents=True, exist_ok=True)
    _require_free_space(directory.parent)
    _git(checkout, "worktree", "add", "--detach", str(directory), sha, timeout=180)
    _marker_path(directory).write_text(
        json.dumps({"schema": 1, "checkout": str(checkout), "commit": sha}, indent=2) + "\n",
        encoding="utf-8",
    )
    return directory


def _generate_contract(directory: Path, fingerprint: str, env: Mapping[str, str],
                       run: Runner) -> None:
    generator = package_root() / "templates/next-payload/scripts/generate-payload-contract.mjs"
    if not generator.is_file():
        raise PrepareBuildError("the canonical contract generator is missing from this site-agent")
    _step(
        ["node", "--import", "tsx", str(generator), f"--site-root={directory}"],
        directory,
        {**env, "HELLOADA_SHARED_RUNTIME_FINGERPRINT": fingerprint},
        run,
    )


def prepare_build(
    *,
    checkout: str | Path,
    ref: str = "HEAD",
    settings: Mapping[str, Any],
    env: Mapping[str, str] | None = None,
    directory: str | Path | None = None,
    run: Runner | None = None,
) -> dict[str, Any]:
    """Materialize one tenant revision into a tree that builds like its release."""
    checkout_path = Path(checkout).expanduser().resolve()
    if not (checkout_path / ".git").exists():
        raise PrepareBuildError(f"{checkout_path} is not a Git checkout")

    from ..hands.site_build import SiteBuildError, configured_build_environment

    runner: Runner = run or _subprocess_runner

    # The same pinned Node/npm contract previews and releases use. A missing or
    # mismatched toolchain fails closed rather than building with whatever is on
    # the developer's PATH.
    try:
        build_env = configured_build_environment(
            settings, checkout_path, env,
            run=lambda command, cwd, timeout: _step(command, cwd, env or {}, runner, timeout),
        )
    except SiteBuildError as exc:
        raise PrepareBuildError(str(exc)) from exc
    npm = str(settings.get("npm_command") or "")
    if not Path(npm).is_file():
        raise PrepareBuildError("the configured npm executable is unavailable")

    root = repository_root()
    fingerprint = shared_runtime_fingerprint(root)
    sha = resolve_revision(checkout_path, ref)
    target = (
        Path(directory).expanduser().resolve()
        if directory is not None
        else prepared_directory(checkout_path, sha)
    )
    worktree = _worktree(checkout_path, sha, target)

    try:
        overlay = apply_preview_runtime_overlay(
            worktree,
            package_root=package_root(),
            runtime_fingerprint=fingerprint,
        )
    except SharedRuntimeError as exc:
        raise PrepareBuildError(str(exc)) from exc

    # Order matters: the overlay repins the shared package in package.json and
    # package-lock.json, so installing first would install a lockfile the build
    # never uses and leave node_modules disagreeing with the generated contract.
    key = _node_modules_key(worktree)
    installed = False
    if not _installed_matches(worktree, key):
        shutil.rmtree(worktree / "node_modules", ignore_errors=True)
        # ``configured_build_environment`` sets NODE_ENV=production for the
        # framework commands, and npm ci under it omits devDependencies. The
        # release typechecks and builds against the full tree (its own type
        # packages and ESLint live there), so the install must run without it.
        install_env = {name: value for name, value in build_env.items() if name != "NODE_ENV"}
        _step([npm, *NPM_INSTALL_ARGUMENTS], worktree, install_env, runner)
        (worktree / "node_modules" / _NODE_MODULES_KEY).write_text(key, encoding="utf-8")
        installed = True

    _generate_contract(worktree, fingerprint, build_env, runner)

    return {
        "checkout": str(checkout_path),
        "commit": sha,
        "directory": str(worktree),
        "sharedRuntimeFingerprint": fingerprint,
        "overlayCopied": len(overlay["copied"]),
        "overlayRemoved": len(overlay["removed"]),
        "dependenciesInstalled": installed,
        # A build is one commit; these edits are not in it.
        "uncommitted": uncommitted_paths(checkout_path),
    }
