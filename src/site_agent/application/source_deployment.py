"""Build private previews and release production through the repository's own run.

The service has no production Cloudflare deployment capability. Owner approval
merges the exact customer SHA to the tenant repository's ``main``; by default
that push starts the repository's own credential-free deploy workflow, and the
receipt that run reports is the only production evidence this service projects.
``deployment_pipeline.provider: vps`` selects the legacy central queue instead.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..credentials import credential_environment, cloudflare_env_names, github_api_token, github_ssh_command
from . import preview_host
from ..hands.github_static import GithubStatic
from .release_queue import ReleaseQueueError, release_root, request_release


class SourceDeploymentError(RuntimeError):
    """A source revision could not be validated or deployed."""


class _BrowserOwnedRedirects(urllib.request.HTTPRedirectHandler):
    """The browser follows redirects after the proxy rewrites the preview mount.

    Following here drops the signed mount and may forward owner cookies to a
    redirect target. Handle all redirect statuses at this one client boundary.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_BRANCH = re.compile(r"^[A-Za-z0-9._/-]+$")
_PREVIEW_PLATFORM_PATHS = ("/api", "/admin", "/mail", "/_next", "/favicon", "/robots.txt", "/sitemap.xml")
# Files the candidate itself serves from its Payload API rather than from
# `public/`. In production they answer at the site root; inside the preview they
# must answer through the preview mount like the rest of the candidate.
_PREVIEW_CANDIDATE_ASSET_ROOTS = ("/api/media/",)
_COMPILED_PREVIEW = "compiled_preview"
_PRODUCTION = "production"
# Draft states a failed release attempt still describes. Once the owner has
# decided something else — the change went live, or a later approval replaced
# it — the attempt is history and may not rewrite the decision.
_PENDING_PUBLISH_STATUSES = frozenset({"pending", "approved", "publishing", "publish_failed"})
# How many compiled previews one tenant keeps on disk. Each is a whole Next
# build with its dependencies, so the newest few stay resumable and an older
# one is rebuilt on request rather than left to fill the host.
_PREVIEW_WORKTREE_LIMIT = 2
# A review the owner may still be looking at is not cache: its preview is kept
# on top of the newest builds, so leaving one draft for another does not cost a
# recompile on return and a deployment never replaces the picture on the
# owner's screen. Bounded so a pile of abandoned drafts cannot spend the host.
_PREVIEW_PENDING_REVIEW_LIMIT = 2
# The draft states that describe a review the owner can still act on. A draft
# leaves this set when the owner's own decision moves it somewhere else.
_PROTECTED_REVIEW_STATUSES = frozenset({"pending", "publish_failed", "live"})
# Disk a compiled preview may never consume. The host builds and releases every
# tenant, and a preview that fills the disk stops all of them. This is the
# threshold at which a *new* preview build is refused; it never removes a
# preview the owner is looking at.
_PREVIEW_DISK_RESERVE_BYTES = 25 * 1024 ** 3
# How long a browser request may wait for a kept preview's process to bind. A
# process start is seconds; a compile is minutes, and a request must never look
# like one.
_PREVIEW_RESUME_TIMEOUT_SECONDS = 60
# An address is the owner's bookmark, so opening one whose build is gone heals
# it: at most this many rebuilds, and never two inside this window, so a
# candidate that keeps failing costs one compile instead of one per reload.
_PREVIEW_ADDRESS_RETRIES = 2
_PREVIEW_ADDRESS_RETRY_SECONDS = 600
# The repository compiles a preview candidate when the platform asks it to, so
# this host serves the artifact instead of paying for a second compile. The
# event, the run title and the artifact names are the whole contract between
# `application/source_deployment.py` and `templates/next-payload/.github`.
_CANDIDATE_BUILD_EVENT = "helloada-candidate"
_CANDIDATE_BUILD_ARTIFACT = "candidate-open-next"
# A candidate receipt is one JSON file. The compiled candidate is the other
# artifact and grows with the site, so only the receipt has a size bound; a
# receipt anywhere near this means the repository uploaded its whole release
# tree under that name, which is a download a preview cannot afford to wait for.
_MAX_CANDIDATE_RECEIPT_BYTES = 64 * 1024 ** 2
# How long one artifact download may take. A preview is a few minutes of work;
# this bounds the transfer itself, because a socket timeout is per read and a
# trickling stream can outlast every deadline the caller checks between steps.
_CANDIDATE_DOWNLOAD_SECONDS = 120
_CANDIDATE_RECEIPT_ARTIFACT = "candidate-receipt"
# A compiled candidate is a complete application, so it is served at its own
# signed origin (application/preview_host.py) instead of a route inside the
# workspace app. Nothing is mounted: the build's own links are already correct,
# and one service owns both the origin and the runtime behind it.
_PREVIEW_FLIGHT_REQUEST_HEADERS = (
    "rsc",
    "next-router-state-tree",
    "next-router-prefetch",
    "next-router-segment-prefetch",
    "next-url",
    "purpose",
    "x-nextjs-data",
)
_PREVIEW_ENV_ALLOWLIST = frozenset({
    "PATH", "LANG", "LC_ALL", "CI", "TZ",
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "NPM_CONFIG_CACHE",
    "NEXT_TELEMETRY_DISABLED",
})


def _seconds_since(stamp: Any) -> float:
    """How long ago a stored ISO timestamp was; unreadable means long ago."""
    try:
        value = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return float("inf")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - value).total_seconds())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def preview_runtime_url(port: int, path: str = "", *, trailing: bool = False) -> str:
    """The exact address of one candidate path inside its own runtime.

    A preview is served at the root of its own origin, so the runtime path is
    the document path and nothing else: there is no mount to prepend and none to
    escape. Every caller builds its request here so a readiness probe, the
    render gate and the owner's frame all ask for the same address.
    """
    clean = str(path or "").lstrip("/")
    if ".." in Path(clean).parts:
        raise SourceDeploymentError("compiled preview path is invalid")
    # The HTTP layer hands this over decoded. Next names its own chunks after
    # route segments such as `[...slug]` and redirects the decoded form to the
    # escaped one, so asking for the decoded form hands the browser a redirect
    # it follows forever. Everything a path segment may legally carry stays as
    # the build emitted it; only the characters Next escapes are escaped.
    escaped = urllib.parse.quote(clean, safe="/!$&'()*+,;=:@~")
    suffix = f"/{escaped}" if escaped else ("/" if trailing else "")
    return f"http://127.0.0.1:{int(port)}{suffix or '/'}"


class _DocumentAssets(HTMLParser):
    """Collect the files a rendered document makes the browser request.

    A page that returns 200 can still name a file the build never emitted, and
    the gate requests exactly what the markup names. Whether that is fatal
    depends on the file: a stylesheet or a client chunk is the page, an icon or
    an image is a defect on a page that still renders.
    """

    _ELEMENTS: tuple[tuple[str, str, bool | None], ...] = (
        # ``None`` means the element's own attributes decide (``link``).
        ("link", "href", None),
        ("script", "src", True),
        ("img", "src", False),
        ("img", "srcset", False),
        ("source", "src", False),
        ("source", "srcset", False),
        ("video", "src", False),
        ("video", "poster", False),
        ("audio", "src", False),
        ("track", "src", False),
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.urls: list[tuple[str, bool]] = []

    def _link_is_required(self, attributes: Mapping[str, str]) -> bool:
        rel = set(attributes.get("rel", "").lower().split())
        if rel & {"stylesheet", "modulepreload"}:
            return True
        return "preload" in rel and attributes.get("as", "").lower() in {"style", "script"}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {name: value or "" for name, value in attrs}
        for element, attribute, required in self._ELEMENTS:
            if tag != element:
                continue
            value = attributes.get(attribute, "").strip()
            if not value:
                continue
            if required is None:
                required = self._link_is_required(attributes)
            # srcset is a comma-separated candidate list; only the URL matters.
            candidates = [value] if attribute != "srcset" else [
                part.strip().split(" ")[0] for part in value.split(",")
            ]
            self.urls.extend((url, bool(required)) for url in candidates if url)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)


class SourceDeploymentService:
    """Run source validation and deploy one exact GitHub revision."""

    def __init__(
        self,
        config: Mapping[str, Any],
        env: Mapping[str, str] | None = None,
        *,
        memory: Any | None = None,
        payload_gateway: Any | None = None,
        design_service: Any | None = None,
    ) -> None:
        self.config = dict(config)
        self.env = dict(os.environ if env is None else env)
        self.memory = memory
        self.payload_gateway = payload_gateway
        self.design_service = design_service
        self._preview_home = Path(tempfile.mkdtemp(prefix="site-agent-preview-home-"))
        self._preview_home.chmod(0o700)
        for directory in (self._preview_home / "tmp", self._preview_home / ".npm"):
            directory.mkdir(mode=0o700)
        self.adapter = GithubStatic(self.config, self.env)
        saved = memory.kv_get("source_preview_jobs", {}) if memory is not None else {}
        self._jobs = dict(saved) if isinstance(saved, Mapping) else {}
        recover: list[tuple[str, str, str, str]] = []
        recovered_keys: set[tuple[str, str]] = set()
        for job in sorted(
            (
                value for value in self._jobs.values()
                if isinstance(value, dict)
                and value.get("mode") != _PRODUCTION
                and value.get("status") in {"queued", "running", "ready"}
            ),
            key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""),
            reverse=True,
        ):
            if isinstance(job, dict) and job.get("status") in {"queued", "running", "ready"}:
                job_id = str(job.get("id") or "")
                branch = str(job.get("branch") or self.site.get("preview_branch") or "preview")
                mode = str(job.get("mode") or _COMPILED_PREVIEW)
                commit = str(job.get("commit") or "").strip().lower()
                key = (branch, mode)
                if (
                    mode == _COMPILED_PREVIEW
                    and job.get("status") == "ready"
                    and self._compiled_preview_tree(job) is not None
                ):
                    # A finished preview is an artifact, not an attempt that was
                    # in flight. Its compiled tree is still on disk, so its
                    # address stays valid: the next request starts that build's
                    # process. Failing it here is what let every platform
                    # release destroy every owner's preview and ask them to wait
                    # out a full compile again.
                    job.update({
                        "status": "ready",
                        "ok": True,
                        "resume": True,
                    })
                    job.pop("error", None)
                    for stale_key in ("runtime_path", "runtime_port"):
                        job.pop(stale_key, None)
                    continue
                if (
                    mode == _COMPILED_PREVIEW
                    and job_id
                    and re.fullmatch(r"[0-9a-f]{40}", commit)
                    and key not in recovered_keys
                ):
                    job.update({
                        "status": "queued",
                        "ok": True,
                        "error": "source deployment process restarted; restarting the exact compiled preview",
                        "resume": bool(job.get("worktree_path")),
                        "updated_at": _now(),
                    })
                    for stale_key in ("runtime_path", "preview_url", "runtime_port"):
                        job.pop(stale_key, None)
                    recovered_keys.add(key)
                    recover.append((job_id, branch, commit, mode))
                else:
                    job.update({
                        "status": "failed",
                        "ok": False,
                        "error": "source deployment process restarted",
                        "updated_at": _now(),
                    })
        self._lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="site-agent-source-build")
        self._futures: dict[str, Any] = {}
        self._runtimes: dict[str, tuple[subprocess.Popen[str], Path]] = {}
        self._runtime_logs: dict[str, tuple[Any, Path]] = {}
        # One preview process runs at a time, so starting one is serialized;
        # warming is separate from building, because a kept preview must never
        # wait behind a compile to be shown.
        self._runtime_start_lock = threading.Lock()
        self._warm_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="site-agent-preview-start")
        self._warming: dict[str, Any] = {}
        with self._lock:
            self._recover_production_jobs()
            self._sweep_stale_worktrees()
            self._persist()
        for job_id, branch, commit, mode in recover:
            self._futures[job_id] = self._executor.submit(self._run_job, job_id, branch, commit, mode)

    def _sweep_stale_worktrees(self) -> None:
        """Remove this tenant's preview worktrees that no retained job owns.

        A killed build or a process restart leaves a full checkout (and its
        node_modules) behind. Only worktrees registered against this tenant's
        own checkout are considered, and one that a resumable job still points
        at is kept.
        """
        if self.memory is None:
            # Without the durable job ledger every worktree looks unreferenced,
            # and removing one discards a compiled preview that a restart was
            # about to resume. A service that cannot read the ledger does not
            # clean up.
            return
        try:
            checkout = self._local_checkout()
        except SourceDeploymentError:
            return
        try:
            listing = self._run(["git", "worktree", "list", "--porcelain"], checkout, timeout=60).stdout
        except SourceDeploymentError:
            return
        referenced = {
            str(Path(str(job.get("worktree_path"))).expanduser().resolve())
            for job in self._jobs.values()
            if isinstance(job, Mapping) and job.get("worktree_path")
        }
        for block in listing.split("\n\n"):
            path = next((line[len("worktree "):] for line in block.splitlines() if line.startswith("worktree ")), "")
            if not path:
                continue
            resolved = Path(path).expanduser().resolve()
            if resolved == checkout or not resolved.name.startswith("site-agent-source-preview-"):
                continue
            if str(resolved) in referenced:
                continue
            try:
                self._run(["git", "worktree", "remove", "--force", str(resolved)], checkout, timeout=120)
            except SourceDeploymentError:
                pass
            shutil.rmtree(resolved, ignore_errors=True)
        try:
            self._run(["git", "worktree", "prune"], checkout, timeout=60)
        except SourceDeploymentError:
            pass
        # A worktree removed without its Git registration leaves a partial
        # directory behind. A real preview worktree always carries both a Git
        # pointer and the Worker configuration, so an unreferenced directory
        # with neither is garbage from an interrupted build.
        root = checkout.parent
        if not root.is_dir():
            return
        for entry in root.glob("site-agent-source-preview-*"):
            if not entry.is_dir() or str(entry.resolve()) in referenced:
                continue
            if (entry / ".git").exists() or (entry / "wrangler.jsonc").exists():
                continue
            shutil.rmtree(entry, ignore_errors=True)
        self._prune_preview_worktrees()

    def _prune_preview_worktrees(self) -> None:
        """Keep the newest compiled previews, retire the rest with their trees.

        Previews survive each other and restarts now, which is what makes an
        address reliable; that only works while the host holds a bounded number
        of them. The oldest are removed and rebuilt on request, never the tree a
        runtime is currently serving, and never more than the host can hold.

        A preview the owner may be looking at is not cache. Only one preview
        process runs at a time, so opening a second draft stops the first one's
        process: before this, the review the owner had just left fell back to
        being "one of the older trees" and was retired behind them, and coming
        back cost a full recompile.

        Two things are protected, and neither depends on how much disk is free.
        The newest preview of the newest draft is the one on the owner's screen.
        Every other preview whose draft the owner can still act on is protected
        by ``_protected_review_draft_ids``. Disk pressure is a reason to refuse
        the next build, never a reason to delete a review out from under the
        owner: running out of space is a platform fault, and it is not repaired
        by changing what the owner sees.
        """
        try:
            checkout = self._local_checkout()
        except SourceDeploymentError:
            return
        keep = _PREVIEW_WORKTREE_LIMIT
        previews = [
            job for job in self._jobs.values()
            if isinstance(job, dict)
            and job.get("mode") == _COMPILED_PREVIEW
            and self._compiled_preview_tree(job) is not None
        ]
        previews.sort(key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""), reverse=True)
        kept = {str(job.get("id") or "") for job in previews[:keep]}
        # The newest preview of the newest draft is what the owner is looking at,
        # whatever its status and whatever the disk says.
        if previews:
            kept.add(str(previews[0].get("id") or ""))
        # Sorted newest first, so the first job seen for a protected review is
        # the preview that review would be shown.
        protected_reviews = self._protected_review_draft_ids()
        protected: set[int] = set()
        for job in previews:
            try:
                draft_id = int(job.get("draft_id") or 0)
            except (TypeError, ValueError):
                continue
            if draft_id not in protected_reviews or draft_id in protected:
                continue
            if len(protected) >= _PREVIEW_PENDING_REVIEW_LIMIT:
                break
            protected.add(draft_id)
            kept.add(str(job.get("id") or ""))
        retired = 0
        for job in previews:
            job_id = str(job.get("id") or "")
            if job_id in kept:
                continue
            if self._runtime_alive(job_id):
                continue
            path = self._compiled_preview_tree(job)
            if path is not None:
                try:
                    self._run(["git", "worktree", "remove", "--force", str(path)], checkout, timeout=120)
                except SourceDeploymentError:
                    shutil.rmtree(path, ignore_errors=True)
            # The address keeps naming this build, but the tree behind it is
            # gone, so it may not keep claiming to be ready: a reader that asks
            # for this draft again gets a new preview instead of a dead frame.
            job.update({
                "status": "retired",
                "ok": False,
                "error": "this preview was retired to free disk; the next request rebuilds it",
                "worktree_path": "",
                "updated_at": _now(),
            })
            job.pop("runtime_port", None)
            retired += 1
        # A worktree that holds no compiled application cannot be resumed, so
        # keeping it only spends disk: a failed compile leaves a full checkout
        # and its dependencies behind and no job can ever reopen it.
        for job in list(self._jobs.values()):
            if not isinstance(job, dict) or job.get("mode") != _COMPILED_PREVIEW:
                continue
            if job.get("status") in {"queued", "running", "verifying"}:
                continue
            if self._compiled_preview_tree(job) is not None:
                continue
            if self._runtime_alive(str(job.get("id") or "")):
                continue
            raw = str(job.get("worktree_path") or "").strip()
            if not raw:
                continue
            path = Path(raw).expanduser()
            if path.name.startswith("site-agent-source-preview-"):
                try:
                    self._run(["git", "worktree", "remove", "--force", str(path)], checkout, timeout=120)
                except SourceDeploymentError:
                    shutil.rmtree(path, ignore_errors=True)
                retired += 1
            job["worktree_path"] = ""
        if retired:
            if self.memory is not None:
                self.memory.record_action(
                    "preview_pruned",
                    f"retired {retired} preview worktrees; kept the {keep} newest compiled previews",
                )
            self._persist()

    def _require_preview_capacity(self, checkout: Path) -> None:
        """Refuse a new preview build while the host is short of disk.

        A compiled preview costs a checkout, its dependencies and a build. When
        the host cannot afford another one, the honest answer is that this build
        cannot run yet, with the reason named for the owner and the operator. It
        is never permission to delete a preview the owner is looking at: the
        review on their screen is not the thing that broke.
        """
        try:
            free = shutil.disk_usage(checkout.parent).free
        except OSError:
            return
        if free < _PREVIEW_DISK_RESERVE_BYTES:
            raise SourceDeploymentError(
                "this preview cannot be built yet: the host has "
                f"{free / 1024 ** 3:.1f} GiB free and a build needs "
                f"{_PREVIEW_DISK_RESERVE_BYTES / 1024 ** 3:.0f} GiB. Your current "
                "preview is unchanged."
            )

    def _protected_review_draft_ids(self) -> set[int]:
        """Reviews whose preview the owner may still be looking at.

        A preview is not cache: it is what the owner is working on. The owner
        decides when it goes away, by publishing, declining or returning to an
        earlier version; a deployment, a disk sweep or a newer build must never
        replace the picture on their screen.

        That holds for every decision the owner can still reach from what they
        are looking at, not only an undecided draft:

        * ``pending`` is a review waiting for the owner;
        * ``publish_failed`` is a review whose publication was refused by the
          platform, which the owner can retry or decline;
        * ``live`` is the page the owner may already be comparing against, and
          its preview is the only record of the exact tree they approved.

        A draft leaves this set only when the owner's own action moves it
        somewhere else (``approved``, ``declined``, ``discarded``,
        ``superseded``), or when a later draft it was superseded by is itself
        protected. The bound exists because an abandoned preview still spends
        the host's disk: the newest protected reviews are kept, oldest first
        out, and a review that has been outrun is rebuilt on request.
        """
        if self.memory is None:
            return set()
        try:
            drafts = self.memory.list_drafts(limit=_PREVIEW_PENDING_REVIEW_LIMIT * 8)
        except Exception:  # noqa: BLE001 - a cache sweep never fails a build
            return set()
        pending: set[int] = set()
        for draft in drafts:
            if str(draft.get("status") or "") not in _PROTECTED_REVIEW_STATUSES:
                continue
            if str(draft.get("kind") or "") not in {"design", "merge", "rollback"}:
                continue
            try:
                pending.add(int(draft["id"]))
            except (KeyError, TypeError, ValueError):
                continue
        return pending

    @staticmethod
    def _compiled_preview_tree(job: Mapping[str, Any]) -> Path | None:
        """The compiled application an address can be restarted from, if any.

        A preview is only resumable while the tree that was built is still on
        disk. This decides that, so no caller has to guess from the job status
        whether a process can be started or the tree has to be compiled again.
        """
        raw = str(job.get("worktree_path") or "").strip()
        if not raw:
            return None
        worktree = Path(raw).expanduser()
        if not (worktree / ".open-next").is_dir() or not (worktree / "wrangler.jsonc").is_file():
            return None
        return worktree.resolve()

    def _persist(self) -> None:
        if self.memory is None:
            return
        # Jobs remain inspectable by ID, including approvals older than the
        # most recent twenty previews. Never evict active or terminal receipts.
        rows = sorted(
            (dict(value) for value in self._jobs.values() if isinstance(value, Mapping)),
            key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""),
            reverse=True,
        )
        self.memory.kv_set("source_preview_jobs", {str(row.get("id")): row for row in rows if row.get("id")})

    def _recover_production_jobs(self) -> None:
        """Reconcile approvals only from the release receipt their lane produces."""
        seen: set[Any] = set()
        drafts = {row["id"]: row for row in self.memory.list_drafts(limit=100_000)} if self.memory else {}
        for job in sorted(self._jobs.values(), key=lambda j: str(j.get("created_at") or ""), reverse=True):
            if job.get("mode") != _PRODUCTION:
                continue
            draft_id = job.get("draft_id")
            if draft_id in seen:
                continue
            seen.add(draft_id)
            draft = drafts.get(draft_id)
            # A live draft is reconciled too: its release is the proof that
            # retires the failed attempts it contains, and that answer has to be
            # re-derived on every start rather than only when a release finished.
            if draft and draft.get("status") not in {"pending", "approved", "publishing", "publish_failed", "live"}:
                continue
            provider = str(job.get("provider") or ("vps" if job.get("release_id") else self._release_provider()))
            if provider == "github":
                if not str(job.get("commit") or "").strip() or not str(job.get("tenant_id") or "").strip():
                    job.update(
                        status="failed",
                        ok=False,
                        error="approved change has no durable repository release identity",
                        updated_at=_now(),
                    )
                    if draft and draft.get("status") == "publishing":
                        self.memory.update_draft_status(int(draft_id), "publish_failed")
                    continue
                self._refresh_release_job(job)
                self._retire_contained_failures_for(job)
                continue
            if not str(job.get("release_id") or "").strip() or not str(job.get("tenant_id") or "").strip():
                job.update(
                    status="failed",
                    ok=False,
                    error="approved change has no durable central release identity",
                    updated_at=_now(),
                )
                if draft and draft.get("status") == "publishing":
                    self.memory.update_draft_status(int(draft_id), "publish_failed")
                continue
            self._refresh_release_job(job)
            self._retire_contained_failures_for(job)
        for draft_id, draft in drafts.items():
            if draft.get("status") == "publishing" and draft_id not in seen:
                self.memory.update_draft_status(draft_id, "publish_failed")
                self.memory.record_action("publish_failed", f"#{draft_id}: process restarted before deployment was durably queued")

    def _refresh_release_job(self, job: dict[str, Any]) -> dict[str, Any]:
        """Project a release receipt; this service never builds or deploys production."""
        provider = str(job.get("provider") or ("vps" if job.get("release_id") else self._release_provider()))
        if provider == "github":
            return self._refresh_github_release_job(job)
        release_id = str(job.get("release_id") or "")
        tenant = str(job.get("tenant_id") or "")
        if not release_id or not tenant:
            return job
        try:
            path = release_root(self.config) / "runs" / tenant / release_id / "receipt.json"
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return job
        except (OSError, UnicodeError, ValueError, ReleaseQueueError) as exc:
            job.update(status="failed", ok=False, error=f"central release receipt is invalid: {type(exc).__name__}", updated_at=_now())
            self._sync_publish_failure(job)
            self._persist()
            return job
        if (
            receipt.get("tenant") != tenant
            or receipt.get("releaseId") != release_id
            or receipt.get("sourceSha") != job.get("commit")
            or receipt.get("approvalId") != job.get("draft_id")
        ):
            job.update(status="failed", ok=False, error="central release receipt identity does not match this approval", updated_at=_now())
            self._sync_publish_failure(job)
        elif receipt.get("status") in {"deployed", "verified"}:
            should_record = not bool(job.get("release_receipt_processed"))
            job.update(
                status="deployed",
                phase="verified_by_vps",
                ok=True,
                live=True,
                verified_commit=job.get("commit"),
                release_receipt_processed=True,
                release_receipt={
                    key: receipt.get(key)
                    for key in ("pipelineSha", "uploadedVersion", "connectionVerifiedAt", "finishedAt")
                    if receipt.get(key) is not None
                },
                updated_at=_now(),
            )
            job.pop("error", None)
            if should_record:
                self._record_production_publish(job, job)
            draft = next((row for row in self.memory.list_drafts(limit=500)
                if int(row.get("id") or 0) == int(job.get("draft_id") or 0)), None) if self.memory is not None else None
            if isinstance(((draft or {}).get("meta") or {}).get("growth_package"), Mapping):
                # Receipt refresh is also called by GET. It may project a pending
                # checkpoint, but it must never perform GitHub writes here.
                job.setdefault("growth_journal", {"status": "recording_pending"})
        elif receipt.get("status") in {"failed", "interrupted"}:
            job.update(
                status="failed",
                phase=str(receipt.get("stage") or "failed"),
                ok=False,
                error=str(receipt.get("error") or "central VPS release failed")[:1_000],
                updated_at=_now(),
            )
            self._sync_publish_failure(job)
        else:
            job.update(
                status="running",
                phase=str(receipt.get("stage") or "queued_on_vps"),
                pipeline_sha=str(receipt.get("pipelineSha") or ""),
                updated_at=_now(),
            )
        job["release_started_at"] = str(receipt.get("startedAt") or "") or job.get("release_started_at")
        job["release_finished_at"] = str(receipt.get("finishedAt") or "") or job.get("release_finished_at")
        self._jobs[str(job.get("id") or "")] = job
        self._persist()
        return job

    def reconcile_runner_release(self, commit: str, receipt: Mapping[str, Any]) -> dict[str, Any] | None:
        """Mark the approved change live from the receipt its own run reported.

        Activation already mounted the runtime; this is the owner-visible half:
        the draft becomes live and the preview branch advances to the delivered
        commit. It is idempotent because the receipt is the same evidence.
        """
        normalized = str(commit or "").strip().lower()
        with self._lock:
            jobs = [
                job for job in self._jobs.values()
                if isinstance(job, dict)
                and job.get("mode") == _PRODUCTION
                and str(job.get("commit") or "").strip().lower() == normalized
            ]
            if not jobs:
                return None
            job = max(jobs, key=lambda item: str(item.get("created_at") or ""))
            self._refresh_github_release_job(job)
            return dict(job)

    def _runner_receipt(self, tenant: str, commit: str) -> dict[str, Any] | None:
        """The newest recorded repository-run receipt for this exact commit."""
        if not tenant or not commit:
            return None
        try:
            root = release_root(self.config) / "runs" / tenant
        except ReleaseQueueError:
            return None
        found: list[tuple[str, dict[str, Any]]] = []
        for path in root.glob("ci-*/receipt.json"):
            if path.is_symlink():
                continue
            try:
                receipt = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, ValueError):
                continue
            if (
                isinstance(receipt, Mapping)
                and receipt.get("tenant") == tenant
                and receipt.get("sourceSha") == commit
                and receipt.get("status") in {"deployed", "verified"}
            ):
                found.append((str(receipt.get("finishedAt") or path.parent.name), dict(receipt)))
        return max(found, key=lambda item: item[0])[1] if found else None

    def _github_run(self, repository: str, commit: str) -> dict[str, Any] | None:
        """The newest deploy run GitHub reports for this exact commit, if any."""
        token = github_api_token(self.config, self._resolved_env())
        if not token:
            return None
        query = urllib.parse.urlencode({"head_sha": commit, "per_page": 10})
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repository}/actions/runs?{query}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "HelloAda-Release-Lane/1.0",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                body = json.loads(response.read(1024 * 1024).decode("utf-8") or "{}")
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None
        runs = body.get("workflow_runs") if isinstance(body, Mapping) else None
        if not isinstance(runs, list):
            return None
        candidates = [
            run for run in runs
            if isinstance(run, Mapping)
            and str(run.get("head_sha") or "").lower() == commit
            and str(run.get("path") or "").endswith("release-deploy.yml")
        ]
        if not candidates:
            return None
        run = max(candidates, key=lambda item: int(item.get("run_number") or 0))
        return {
            "id": run.get("id"),
            "status": str(run.get("status") or ""),
            "conclusion": str(run.get("conclusion") or ""),
            "url": str(run.get("html_url") or ""),
        }

    def _refresh_github_release_job(self, job: dict[str, Any]) -> dict[str, Any]:
        """Project the repository run's receipt for one approved commit.

        The run builds, uploads, promotes and verifies; the platform only reads
        the receipt it reported and the activation that receipt produced.
        """
        tenant = str(job.get("tenant_id") or "")
        commit = str(job.get("commit") or "").strip().lower()
        receipt = self._runner_receipt(tenant, commit)
        if receipt is not None:
            should_record = not bool(job.get("release_receipt_processed"))
            job.update(
                status="deployed",
                phase="verified_by_repository_run",
                ok=True,
                live=True,
                verified_commit=commit,
                release_id=str(receipt.get("releaseId") or ""),
                release_receipt_processed=True,
                release_receipt={
                    key: receipt.get(key)
                    for key in ("pipelineSha", "uploadedVersion", "connectionVerifiedAt", "finishedAt")
                    if receipt.get(key) is not None
                },
                updated_at=_now(),
            )
            job.pop("error", None)
            if should_record:
                self._record_production_publish(job, job)
            draft = next((row for row in self.memory.list_drafts(limit=500)
                if int(row.get("id") or 0) == int(job.get("draft_id") or 0)), None) if self.memory is not None else None
            if isinstance(((draft or {}).get("meta") or {}).get("growth_package"), Mapping):
                job.setdefault("growth_journal", {"status": "recording_pending"})
            self._jobs[str(job.get("id") or "")] = job
            self._persist()
            return job

        now = time.time()
        if now - float(job.get("github_checked_at") or 0) >= 30:
            try:
                run = self._github_run(self._github_repository(), commit)
            except SourceDeploymentError:
                run = None
            job["github_checked_at"] = now
            if run is not None:
                job["github_run"] = run
        run = job.get("github_run") if isinstance(job.get("github_run"), Mapping) else None
        if run is not None:
            if run.get("status") == "completed" and run.get("conclusion") not in {"success", "neutral", "skipped"}:
                live = self._live_activation_sha()
                if self._attempt_carried_by_live_release(job, commit, live):
                    # The attempt failed, but production moved past it: a later
                    # release of a descendant commit ships this change. The
                    # owner's site serves it, so the failure is history.
                    job.update(
                        status="deployed",
                        ok=True,
                        live=True,
                        phase="verified_by_live_release",
                        verified_commit=live,
                        updated_at=_now(),
                    )
                    job.pop("error", None)
                    self._supersede_attempt(job, commit, live)
                else:
                    job.update(
                        status="failed",
                        ok=False,
                        phase="github_run_failed",
                        error=(
                            f"the repository release run {run.get('conclusion') or 'failed'}"
                            f"{': ' + str(run.get('url')) if run.get('url') else ''}"
                        )[:1_000],
                        updated_at=_now(),
                    )
                    self._sync_publish_failure(job)
            elif run.get("status") in {"in_progress", "queued", "waiting", "requested", "pending"}:
                job.update(status="running", phase="github_run_running", updated_at=_now())
        self._jobs[str(job.get("id") or "")] = job
        self._persist()
        return job

    def _live_activation_sha(self) -> str:
        """The exact commit the authenticated runtime is serving, if one is mounted.

        Production identity is the activation the release lane mounted, never
        the newest attempt this host happens to have recorded.
        """
        site = self.site
        payload = site.get("payload") if isinstance(site.get("payload"), Mapping) else {}
        activation = payload.get("runtime_activation") if isinstance(payload, Mapping) else None
        if not isinstance(activation, Mapping):
            activation = site.get("runtime_activation") if isinstance(site.get("runtime_activation"), Mapping) else {}
        sha = str(activation.get("source_sha") or "").strip().lower() if isinstance(activation, Mapping) else ""
        return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else ""

    def _attempt_carried_by_live_release(self, job: Mapping[str, Any], commit: str,
                                         live: str) -> bool:
        """Whether the live release already ships this attempt's change.

        An attempt is not production. A release that failed its own run can be
        followed by a release of a descendant commit, from this workspace or
        from the repository's own lane, and that release carries the change
        into production. Proven from GitHub's compare against the authenticated
        activation, once per live commit; without proof the failure stands.
        """
        if job.get("status") == "deployed" and job.get("phase") == "verified_by_live_release":
            # Proven once is history: a later release that drops the change
            # supersedes it, it does not make the old attempt live again.
            return True
        if not re.fullmatch(r"[0-9a-f]{40}", commit) or not live:
            return False
        checked_for = str(job.get("live_release_checked_for") or "")
        if checked_for == live and "live_release_contains" in job:
            return bool(job.get("live_release_contains"))
        contained = self._live_release_contains(commit, live)
        job["live_release_checked_for"] = live
        job["live_release_contains"] = contained
        return contained

    def _live_release_contains(self, commit: str, live: str) -> bool:
        if commit == live:
            return True
        try:
            repository = self._github_repository()
        except SourceDeploymentError:
            return False
        token = github_api_token(self.config, self._resolved_env())
        if not token:
            return False
        comparison = self._github_json(
            f"https://api.github.com/repos/{repository}/compare/{commit}...{live}", token
        )
        if not isinstance(comparison, Mapping) or comparison.get("status") != "ahead":
            return False
        merge_base = comparison.get("merge_base_commit")
        return (
            isinstance(merge_base, Mapping)
            and str(merge_base.get("sha") or "").strip().lower() == commit
        )

    def _supersede_attempt(self, job: Mapping[str, Any], commit: str, live: str) -> None:
        """Retire the owner-facing failure once the live release carries it."""
        if self.memory is None or job.get("mode") != _PRODUCTION:
            return
        try:
            draft_id = int(job.get("draft_id"))
        except (TypeError, ValueError):
            return
        draft = next((row for row in self.memory.list_drafts(limit=500)
                      if int(row.get("id") or 0) == draft_id), None)
        if draft is None or str(draft.get("status") or "") not in _PENDING_PUBLISH_STATUSES:
            return
        self.memory.update_draft_status(draft_id, "superseded")
        self.memory.record_action(
            "superseded",
            f"#{draft_id}: the live release {live[:8]} includes {commit[:8]}",
        )

    def _dispatch_github_release(self, commit: str) -> None:
        """Ask the repository to run the deploy again for the same commit."""
        repository = self._github_repository()
        token = github_api_token(self.config, self._resolved_env())
        if not token:
            raise SourceDeploymentError("the platform cannot request a repository release run")
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repository}/dispatches",
            data=json.dumps({"event_type": "helloada-release", "client_payload": {"sha": commit}}).encode("utf-8"),
            method="POST",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": "HelloAda-Release-Lane/1.0",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                if int(response.status) not in {201, 204}:
                    raise SourceDeploymentError(
                        f"the repository release run was not accepted ({response.status})"
                    )
        except urllib.error.HTTPError as exc:
            raise SourceDeploymentError(
                f"the repository release run was refused ({exc.code})"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SourceDeploymentError(
                f"the repository release run could not be requested: {type(exc).__name__}"
            ) from exc

    def _candidate_build_enabled(self) -> bool:
        """Whether this host asks the repository to compile a preview candidate.

        A tenant whose releases already run in its own repository has a runner
        that can compile the exact candidate the owner reviews. This host keeps
        its own compile as the fallback, so the setting only ever removes work.
        """
        configured = self.settings.get("remote_preview_build")
        if configured is not None:
            return bool(configured)
        if self._release_provider() != "github":
            return False
        return bool(str(self.site.get("repository") or "").strip())

    def _github_json(self, url: str, token: str, *, method: str = "GET",
                     body: Mapping[str, Any] | None = None) -> Mapping[str, Any] | None:
        """One GitHub API read or write, returning no body on a refused call."""
        data = json.dumps(dict(body)).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "HelloAda-Preview-Candidate/1.0",
                "X-GitHub-Api-Version": "2022-11-28",
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                raw = response.read(4 * 1024 * 1024)
        except (urllib.error.URLError, TimeoutError, OSError):
            return None
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError):
            return None
        return parsed if isinstance(parsed, Mapping) else None

    def _dispatch_candidate_build(self, repository: str, commit: str, draft_id: Any) -> bool:
        """Ask the repository to compile the preview the owner is about to see.

        The candidate is compiled exactly as the site is, with no mount: it will
        be served at its own origin, so a build that needed a mount would be a
        build this host cannot serve. The run only carries the commit it must
        compile.
        """
        token = github_api_token(self.config, self._resolved_env())
        if not token:
            return False
        accepted = self._github_json(
            f"https://api.github.com/repos/{repository}/dispatches", token, method="POST",
            body={
                "event_type": _CANDIDATE_BUILD_EVENT,
                "client_payload": {"sha": commit, "draftId": str(draft_id or "")},
            },
        )
        return accepted is not None

    def _candidate_build_run(self, repository: str, commit: str,
                             since: str = "") -> dict[str, Any] | None:
        """The newest candidate-build run for this exact commit.

        ``since`` excludes runs started before this candidate asked for one, so
        a retried preview adopts the run it just requested instead of a stale
        run that was built for another signed mount.
        """
        token = github_api_token(self.config, self._resolved_env())
        if not token:
            return None
        query = urllib.parse.urlencode({"event": "repository_dispatch", "per_page": 30})
        body = self._github_json(f"https://api.github.com/repos/{repository}/actions/runs?{query}", token)
        runs = body.get("workflow_runs") if isinstance(body, Mapping) else None
        if not isinstance(runs, list):
            return None
        cutoff = 0.0
        if since:
            try:
                cutoff = datetime.fromisoformat(str(since).replace("Z", "+00:00")).timestamp() - 120
            except ValueError:
                cutoff = 0.0
        expected = f"candidate {commit}"
        candidates = []
        for run in runs:
            if not isinstance(run, Mapping):
                continue
            if not str(run.get("path") or "").endswith("release-build.yml"):
                continue
            title = str(run.get("display_title") or "")
            if title.strip().lower() != expected and commit not in title.lower():
                continue
            if cutoff:
                try:
                    created = datetime.fromisoformat(
                        str(run.get("created_at") or "").replace("Z", "+00:00")).timestamp()
                except ValueError:
                    continue
                if created < cutoff:
                    continue
            candidates.append(run)
        if not candidates:
            return None
        run = max(candidates, key=lambda item: int(item.get("run_number") or 0))
        return {
            "id": int(run.get("id") or 0),
            "status": str(run.get("status") or ""),
            "conclusion": str(run.get("conclusion") or ""),
            "url": str(run.get("html_url") or ""),
        }

    def _download_candidate_artifact(self, repository: str, run_id: int, name: str,
                                     destination: Path) -> Path | None:
        """Download one run artifact to an exact private path, following its redirect once."""
        token = github_api_token(self.config, self._resolved_env())
        if not token:
            return None
        listing = self._github_json(
            f"https://api.github.com/repos/{repository}/actions/runs/{run_id}/artifacts", token,
        )
        artifacts = listing.get("artifacts") if isinstance(listing, Mapping) else None
        if not isinstance(artifacts, list):
            return None
        match = next((item for item in artifacts
                      if isinstance(item, Mapping) and str(item.get("name") or "") == name), None)
        if match is None or not match.get("id"):
            return None
        # A receipt is one JSON file. A repository whose workflow uploads its
        # whole release tree under this name produces a candidate-sized
        # artifact, and downloading it at a runner's link speed is what a
        # preview "loading forever" actually is. Refuse it by size instead, so
        # the reason is immediate and the message can name the cause.
        #
        # The bound is the receipt's alone. `candidate-open-next` is the real
        # compiled site and grows with the site; refusing it by a fixed size
        # would refuse a large website's preview for being large.
        if name == _CANDIDATE_RECEIPT_ARTIFACT:
            declared = int(match.get("size_in_bytes") or 0)
            if declared > _MAX_CANDIDATE_RECEIPT_BYTES:
                if self.memory is not None:
                    self.memory.record_action(
                        "preview_candidate_receipt_oversized",
                        f"{name}: {declared / (1024 ** 2):.0f}MB exceeds the "
                        f"{_MAX_CANDIDATE_RECEIPT_BYTES // (1024 ** 2)}MB bound",
                    )
                return None
        archive = destination
        try:
            opener = urllib.request.build_opener(_BrowserOwnedRedirects())
            request = urllib.request.Request(
                f"https://api.github.com/repos/{repository}/actions/artifacts/{int(match['id'])}/zip",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                         "User-Agent": "HelloAda-Preview-Candidate/1.0"},
            )
            try:
                opener.open(request, timeout=30)
                return None
            except urllib.error.HTTPError as exc:
                if exc.code not in {301, 302, 303, 307, 308}:
                    return None
                location = str(exc.headers.get("Location") or "")
            if not location.startswith("https://"):
                return None
            # A socket timeout is per read, so a stream that keeps trickling
            # never trips it: on a degraded link this download ran for hours
            # while the preview reported "building". The budget is wall-clock,
            # and it is the caller's, so a slow link fails in the time a preview
            # is allowed to take rather than in however long the bytes need.
            started = time.monotonic()
            with urllib.request.urlopen(location, timeout=120) as response, archive.open("wb") as stream:
                while True:
                    if time.monotonic() - started > _CANDIDATE_DOWNLOAD_SECONDS:
                        raise TimeoutError(
                            f"artifact {name} did not download within "
                            f"{_CANDIDATE_DOWNLOAD_SECONDS}s"
                        )
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    stream.write(chunk)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            archive.unlink(missing_ok=True)
            return None
        return archive if archive.is_file() and archive.stat().st_size else None

    @staticmethod
    def _unpack_candidate_archive(archive: Path, worktree: Path, *, root: str) -> bool:
        """Place one artifact's ``root`` directory into the candidate worktree.

        ``actions/upload-artifact`` archives a single directory relative to that
        directory, so the compiled tree can arrive either as ``root/...`` or as
        its own contents at the archive root. Both are the same build.
        """
        staging = Path(tempfile.mkdtemp(prefix="candidate-artifact-", dir=str(worktree.parent)))
        try:
            with zipfile.ZipFile(archive) as bundle:
                for member in bundle.infolist():
                    target = (staging / member.filename).resolve()
                    if not str(target).startswith(str(staging.resolve()) + os.sep):
                        return False
                bundle.extractall(staging)
            found = staging / root
            if not found.is_dir():
                nested = [path for path in staging.iterdir() if path.is_dir()]
                found = next((path / root for path in nested if (path / root).is_dir()), found)
            if not found.is_dir() and (staging / "worker.js").is_file():
                found = staging
            if not found.is_dir():
                return False
            destination = worktree / root
            shutil.rmtree(destination, ignore_errors=True)
            shutil.move(str(found), str(destination))
            return destination.is_dir()
        except (OSError, zipfile.BadZipFile, ValueError):
            return False
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    @staticmethod
    def _relocate_candidate_build(worktree: Path, repository: str) -> None:
        """Point a repository build at the directory that will serve it.

        Next bakes the build root into its server output: tracing manifests,
        source maps, and the wasm module imports the worker resolves when it
        starts. The run built under ``/home/runner/work/<repo>/<repo>``; this
        host serves the same tree from its own worktree, so that root is
        rewritten instead of leaving the worker pointing at a path that does
        not exist here.
        """
        name = str(repository or "").split("/")[-1]
        if not name:
            return
        origin = f"/home/runner/work/{name}/{name}".encode()
        target = str(worktree).encode()
        if origin == target:
            return
        for path in (worktree / ".open-next").rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            try:
                body = path.read_bytes()
            except OSError:
                continue
            if origin not in body:
                continue
            path.write_bytes(body.replace(origin, target))

    def _adopt_candidate_artifacts(self, worktree: Path, repository: str, run_id: int,
                                   commit: str) -> Any:
        """Adopt one run's compiled candidate, or say why it cannot be used.

        Returns true when the candidate is in place, ``"mismatch"`` when this
        run compiled another commit (a newer run may still be on its way), and
        false for a run whose artifacts are unusable.
        """
        staging = Path(tempfile.mkdtemp(prefix="candidate-download-", dir=str(worktree.parent)))
        try:
            receipts = self._download_candidate_artifact(
                repository, run_id, _CANDIDATE_RECEIPT_ARTIFACT, staging / "receipt.zip",
            )
            if receipts is None:
                return False
            try:
                with zipfile.ZipFile(receipts) as bundle:
                    name = next((item for item in bundle.namelist()
                                 if item.endswith("/receipt.json") or item == "receipt.json"), "")
                    receipt = json.loads(bundle.read(name).decode("utf-8")) if name else None
            except (OSError, zipfile.BadZipFile, KeyError, UnicodeError, ValueError):
                receipt = None
            finally:
                receipts.unlink(missing_ok=True)
            if not isinstance(receipt, Mapping):
                return False
            if (receipt.get("sourceSha") != commit
                    or receipt.get("status") != "built"):
                return "mismatch"
            archive = self._download_candidate_artifact(
                repository, run_id, _CANDIDATE_BUILD_ARTIFACT, staging / "build.zip",
            )
            if archive is None:
                return False
            if not self._unpack_candidate_archive(archive, worktree, root=".open-next"):
                return False
            self._relocate_candidate_build(worktree, repository)
            return True
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _adopt_runner_candidate_build(self, worktree: Path, job: dict[str, Any], commit: str,
                                      timeout: int) -> bool:
        """Serve the candidate the repository compiled, instead of compiling here.

        Returns false for every reason it cannot be used, so the caller falls
        back to the local build: a failed run, a missing artifact, a receipt
        that names another commit.
        """
        repository = self._github_repository()
        requested_at = _now()
        if not self._dispatch_candidate_build(repository, commit, job.get("draft_id")):
            return False
        deadline = time.monotonic() + max(5, min(int(timeout), 1_200))
        appearance_deadline = time.monotonic() + 180
        rejected: set[int] = set()
        while time.monotonic() < deadline:
            run = self._candidate_build_run(repository, commit, since=requested_at)
            if run is None:
                if time.monotonic() > appearance_deadline:
                    # A dispatch that never produces a run means this repository
                    # cannot compile candidates yet; waiting out the build
                    # timeout would only delay the local fallback.
                    if self.memory is not None:
                        self.memory.record_action(
                            "preview_candidate_absent",
                            f"{commit[:8]}: the repository did not start a candidate build",
                        )
                    return False
                time.sleep(10)
                continue
            if run.get("status") != "completed":
                time.sleep(10)
                continue
            if run.get("conclusion") != "success":
                if self.memory is not None:
                    self.memory.record_action(
                        "preview_candidate_failed",
                        f"{commit[:8]}: {run.get('url') or 'the repository candidate build failed'}",
                    )
                return False
            if int(run["id"]) in rejected:
                time.sleep(10)
                continue
            adopted = self._adopt_candidate_artifacts(
                worktree, repository, int(run["id"]), commit,
            )
            if adopted is True:
                if self.memory is not None:
                    self.memory.record_action(
                        "preview_candidate_built",
                        f"{commit[:8]}: compiled by run {run['id']} and served here",
                    )
                return True
            if adopted == "mismatch":
                # This run compiled a different mount; a newer run for the same
                # commit may still be on its way.
                rejected.add(int(run["id"]))
                time.sleep(10)
                continue
            return False
        if self.memory is not None:
            self.memory.record_action(
                "preview_candidate_timeout",
                f"{commit[:8]}: the repository did not finish the candidate build",
            )
        return False

    def _sync_publish_failure(self, job: Mapping[str, Any]) -> None:
        """Project one failed attempt onto its draft, while that is still the truth.

        A job is a record of one attempt and stays readable forever, so this
        projection also runs long after the draft moved on: the change may be
        live, or a later approval may have re-applied it and retired the
        attempt. In those states the failure is history, not the draft's
        status, and rewriting it would show the owner a retry of content their
        site already serves.
        """
        if self.memory is not None and job.get("mode") == _PRODUCTION and job.get("draft_id") is not None:
            draft_id = int(job["draft_id"])
            draft = next((row for row in self.memory.list_drafts(limit=500) if int(row.get("id") or 0) == draft_id), None)
            if draft is not None and str(draft.get("status") or "") not in _PENDING_PUBLISH_STATUSES:
                return
            self.memory.update_draft_status(draft_id, "publish_failed")
            package = (draft.get("meta") or {}).get("growth_package") if draft else None
            if isinstance(package, Mapping) and package.get("candidateType") == "source_code":
                reason = str(job.get("error") or "The approved website release failed its production checks")[:700]
                for initiative in self.memory.list_strategy_initiatives(limit=500):
                    if int(initiative.get("draft_id") or 0) != draft_id or initiative.get("state") not in {"publishing", "verifying_live"}:
                        continue
                    validation = dict(initiative.get("validation") or {})
                    validation.update({"status": "blocked", "error": reason})
                    self.memory.transition_strategy_initiative(
                        int(initiative["id"]), "blocked", last_error=reason, validation=validation,
                    )
                from .growth_candidates import wake_growth_pending

                wake_growth_pending(self.memory)

    def _fail_job(self, job_id: str, error: str) -> None:
        with self._lock:
            job = self._jobs[job_id]
            job.update(status="failed", ok=False, error=error[:1_000], updated_at=_now())
            self._persist()
        self._sync_publish_failure(job)

    def _reviewed_payload_effects(self, draft_id: Any, request: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str]:
        try:
            numeric_id = int(draft_id)
        except (TypeError, ValueError):
            if request.get("payload_effects") or request.get("payload_revision_set_hash"):
                raise SourceDeploymentError("the exact Payload dependency set requires an owner review draft identity")
            return [], ""
        draft = self.memory.get_draft(numeric_id) if self.memory is not None and callable(getattr(self.memory, "get_draft", None)) else None
        if not isinstance(draft, Mapping):
            if request.get("payload_effects") or request.get("payload_revision_set_hash"):
                raise SourceDeploymentError("the exact Payload dependency set has no persisted owner review draft")
            return [], ""
        meta = draft.get("meta") if isinstance(draft.get("meta"), Mapping) else {}
        effects = meta.get("payload_effects") if isinstance(meta.get("payload_effects"), list) else []
        if not effects:
            if request.get("payload_effects") or request.get("payload_revision_set_hash"):
                raise SourceDeploymentError("the review draft does not contain the requested exact Payload dependency set")
            return [], ""
        from ..core.payload_receipts import payload_revision_manifest

        try:
            normalized, digest = payload_revision_manifest(effects)
        except ValueError as exc:
            raise SourceDeploymentError(f"the review draft's Payload dependency set is invalid: {exc}") from exc
        if normalized != effects:
            raise SourceDeploymentError("the review draft's Payload dependency set is not in canonical form")
        recorded = str(meta.get("payload_revision_set_hash") or "")
        if recorded != digest:
            raise SourceDeploymentError("the review draft's Payload dependency hash does not match its receipts")
        supplied = str(request.get("payload_revision_set_hash") or "")
        if supplied and supplied != digest:
            raise SourceDeploymentError("the requested preview does not match the reviewed Payload revisions")
        for effect in normalized:
            if (
                effect.get("kind") not in {"collection", "global"}
                or not str(effect.get("target") or "").strip()
                or not str(effect.get("document_id") or "").strip()
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(effect.get("revision") or ""))
                or not str(effect.get("locale") or "").strip()
            ):
                raise SourceDeploymentError("the review draft contains an incomplete Payload revision receipt")
        if request.get("payload_effects") and request.get("payload_effects") != normalized:
            raise SourceDeploymentError("the requested preview's Payload receipts differ from the owner review")
        return normalized, digest

    @property
    def site(self) -> Mapping[str, Any]:
        return _mapping(self.config.get("site"))

    @property
    def settings(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for candidate in (
            self.site.get("source_deployment"),
            self.config.get("source_deployment"),
        ):
            if isinstance(candidate, Mapping):
                result.update(candidate)
        return result

    def _release_provider(self) -> str:
        """The one release lane the shell uses, never a per-tenant choice."""
        pipeline = self.config.get("deployment_pipeline")
        pipeline = pipeline if isinstance(pipeline, Mapping) else {}
        provider = str(pipeline.get("provider") or "github").strip().lower()
        if provider not in {"github", "vps"}:
            raise SourceDeploymentError("deployment_pipeline.provider must be github or vps")
        return provider

    def _github_repository(self) -> str:
        repository = str(self.site.get("repository") or "").strip()
        if not re.fullmatch(r"weareheadless/[A-Za-z0-9_.-]+", repository):
            raise SourceDeploymentError("managed tenant repository identity is unavailable")
        return repository

    def _require_github_release_lane(self, commit: str) -> None:
        """Refuse an approval the repository cannot actually deploy.

        The repository's own workflow is the only deploy path. A repository
        without it would sit "awaiting deploy" forever, so the platform reads
        the pinned identity and the workflow at this exact commit before the
        approval is recorded. The fleet mechanism installs both; this is a
        rollout guard, never a per-tenant step.
        """
        from .github_oidc import GitHubOIDCError, repo_file, verify_canonical_workflow

        repository = self._github_repository()
        token = github_api_token(self.config, self._resolved_env())
        if not token:
            raise SourceDeploymentError("the platform cannot read the repository release workflow")
        try:
            identity = json.loads(
                repo_file(repository, commit, ".github/helloada-release.json", token)
            )
            verify_canonical_workflow(
                repository, commit, token, control_sha=str(identity.get("controlSha") or ""),
            )
        except (GitHubOIDCError, ValueError) as exc:
            raise SourceDeploymentError(
                "the repository cannot deploy this commit yet: its release workflow is missing "
                "or not the platform's canonical one; run "
                "scripts/sync-tenant-repository-check.py --apply"
            ) from exc

    def _branch(self, value: Any) -> str:
        branch = str(value or self.site.get("preview_branch") or "preview").strip()
        if not branch or not _BRANCH.fullmatch(branch) or branch.startswith("/") or branch.endswith("/") or ".." in Path(branch).parts:
            raise SourceDeploymentError("source deployment branch is invalid")
        return branch

    def _local_checkout(self) -> Path:
        raw = str(self.settings.get("clone_path") or self.site.get("clone_path") or "").strip()
        if not raw:
            raise SourceDeploymentError("source deployment clone_path is not configured")
        path = Path(raw).expanduser().resolve()
        if not (path / ".git").exists():
            raise SourceDeploymentError("source deployment clone_path is not a Git checkout")
        return path

    def _env_name(self, setting: str, default: str) -> str:
        return str(self.settings.get(setting) or default).strip()

    def _resolved_env(self) -> dict[str, str]:
        return credential_environment(self.config, self.env)

    def _child_env(self, *, production: bool = False) -> dict[str, str]:
        child = self._resolved_env()
        # Tenant workers intentionally run with a development NODE_ENV for
        # their interactive loop. Only production framework commands should
        # override it: applying production mode to `npm ci` would omit the
        # dev tools needed by the validation checks (for example, ESLint).
        if production:
            child["NODE_ENV"] = "production"
        node_path = str(self.settings.get("node_path") or "").strip()
        npm_command = str(self.settings.get("npm_command") or "").strip()
        tool_paths = [str(Path(npm_command).expanduser().parent)] if npm_command else []
        if node_path:
            tool_paths.append(node_path)
        if tool_paths:
            inherited_path = child.get("PATH") or os.environ.get("PATH", "")
            child["PATH"] = os.pathsep.join([*tool_paths, inherited_path])
        ssh_command = str(self.settings.get("git_ssh_command") or "").strip()
        if ssh_command:
            child["GIT_SSH_COMMAND"] = ssh_command
        else:
            ssh_command = github_ssh_command(self.config, child)
        if ssh_command:
            child["GIT_SSH_COMMAND"] = ssh_command
        profile_token_name, profile_account_name = cloudflare_env_names(self.config)
        token_name = self._env_name("cloudflare_api_token_env", profile_token_name)
        account_name = self._env_name("cloudflare_account_id_env", profile_account_name)
        token = child.get(token_name, "")
        account = child.get(account_name, "")
        if token:
            child["CLOUDFLARE_API_TOKEN"] = token
        if account:
            child["CLOUDFLARE_ACCOUNT_ID"] = account
        payload = _mapping(self.site.get("payload"))
        secret_file = str(
            self.settings.get("payload_secret_file")
            or payload.get("secret_file")
            or ""
        ).strip()
        if secret_file and not child.get("PAYLOAD_SECRET"):
            try:
                secret = Path(secret_file).expanduser().read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                secret = ""
            if secret:
                child["PAYLOAD_SECRET"] = secret
        return child

    def _preview_env(self, *, production: bool = False, payload_secret: str | None = None) -> dict[str, str]:
        """Give untrusted candidate code only an isolated local-preview environment."""
        preview = {
            name: str(self.env[name])
            for name in _PREVIEW_ENV_ALLOWLIST
            if str(self.env.get(name) or "")
        }
        node_path = str(self.settings.get("node_path") or "").strip()
        npm_command = str(self.settings.get("npm_command") or "").strip()
        tool_paths = [str(Path(npm_command).expanduser().parent)] if npm_command else []
        if node_path:
            tool_paths.append(node_path)
        if tool_paths:
            preview["PATH"] = os.pathsep.join([*tool_paths, preview.get("PATH", "")])
        preview["HOME"] = str(self._preview_home)
        preview["TMPDIR"] = str(self._preview_home / "tmp")
        preview["TMP"] = preview["TMPDIR"]
        preview["TEMP"] = preview["TMPDIR"]
        preview["NPM_CONFIG_CACHE"] = str(self._preview_home / ".npm")
        preview["NPM_CONFIG_INCLUDE"] = "dev"
        if production:
            preview["NODE_ENV"] = "production"
        elif self.env.get("NODE_ENV"):
            preview["NODE_ENV"] = str(self.env["NODE_ENV"])
        preview["NEXT_TELEMETRY_DISABLED"] = "1"
        # Payload needs a secret to initialize in the local Worker. Never pass
        # the tenant's signing key into a candidate build or preview process.
        preview["PAYLOAD_SECRET"] = payload_secret or secrets.token_urlsafe(48)
        preview["HELLOADA_PREVIEW_MODE"] = "1"
        return preview

    def _verify_toolchain(self, cwd: Path) -> str:
        from ..hands.site_build import configured_build_environment, SiteBuildError

        try:
            configured_build_environment(self.settings, cwd, self._preview_env(production=True), run=self._run)
        except SiteBuildError as exc:
            raise SourceDeploymentError(str(exc)) from exc
        return str(self.settings["npm_command"])

    def _run(self, command: list[str], cwd: Path, *, timeout: int) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                command,
                cwd=str(cwd),
                env=self._child_env(),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SourceDeploymentError(f"command failed: {' '.join(command[:4])}: {str(exc)[:300]}") from exc
        if result.returncode:
            from ..hands.opencode_runner import summarize_build_failure
            output = summarize_build_failure((result.stdout or "") + "\n" + (result.stderr or ""))
            raise SourceDeploymentError(f"{' '.join(command[:4])}: {output or 'command failed'}")
        return result

    def _head(self, branch: str) -> str:
        get_head = getattr(self.adapter, "get_branch_head", None)
        if not callable(get_head):
            raise SourceDeploymentError("GitHub adapter cannot resolve the deployment branch head")
        try:
            head = str(get_head(branch) or "").strip().lower()
        except Exception as exc:  # noqa: BLE001 - normalize adapter details
            raise SourceDeploymentError(str(exc)[:500]) from exc
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            raise SourceDeploymentError("GitHub returned an invalid deployment branch head")
        return head

    def _runtime_url(self) -> str:
        url = str(self.site.get("preview_url") or self.site.get("url") or "").strip().rstrip("/")
        if not url:
            raise SourceDeploymentError("the single Worker URL is not configured")
        return url

    @staticmethod
    def _revision_marker_path(worktree: Path) -> Path:
        """Return the ephemeral public marker used to verify an exact build."""
        return worktree / "public" / "site-agent-revision.txt"

    def _write_revision_marker(self, worktree: Path, commit: str) -> Path:
        """Write a deployment-only marker into the detached build worktree.

        This file is never committed to the customer's repository.  It is
        included in the built artifact so a successful deployment can be
        distinguished from an older runtime that merely returns HTTP 200.
        """
        marker = self._revision_marker_path(worktree)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"{commit.strip().lower()}\n", encoding="utf-8")
        return marker

    @staticmethod
    def _write_built_revision_marker(worktree: Path, job: Mapping[str, Any], commit: str) -> None:
        """Publish the revision marker inside the artifact a run compiled.

        The repository build finished before this host wrote its marker, so the
        marker is also written into the served asset tree. The readiness check
        then reads the same address the owner's browser would.
        """
        assets = worktree / ".open-next" / "assets"
        if not assets.is_dir():
            return
        target = assets / "site-agent-revision.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{commit.strip().lower()}\n", encoding="utf-8")

    def _verify_public_revision(self, base_url: str, expected_commit: str, *, label: str) -> dict[str, Any]:
        """Confirm that a runtime serves the exact built revision."""
        expected = str(expected_commit or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", expected):
            raise SourceDeploymentError("deployment revision verification needs a full commit SHA")
        base = str(base_url or "").strip().rstrip("/")
        if not base:
            raise SourceDeploymentError(f"{label} URL is not configured for verification")
        timeout = max(30, int(self.settings.get("verification_timeout_seconds") or 180))
        request_timeout = max(3, min(15, int(self.settings.get("verification_request_timeout_seconds") or 10)))
        marker_url = f"{base}/site-agent-revision.txt?revision_check={expected}"
        deadline = time.monotonic() + timeout
        last_reason = "no response"
        while time.monotonic() < deadline:
            request = urllib.request.Request(
                marker_url,
                headers={
                    "User-Agent": "site-agent/1.0",
                    "Cache-Control": "no-cache",
                    "X-Site-Agent-Revision-Check": expected,
                },
                method="GET",
            )
            try:
                with urllib.request.urlopen(request, timeout=request_timeout) as response:
                    body = response.read().decode("utf-8", errors="replace").strip().lower()
                    status = int(response.status)
                    if status == 200 and body == expected:
                        return {
                            "name": f"{label.lower().replace(' ', '_')}_revision",
                            "ok": True,
                            "status": status,
                            "url": marker_url.split("?", 1)[0],
                            "commit": expected,
                        }
                    last_reason = f"HTTP {status} served revision {body[:80] or '(empty)'}"
            except urllib.error.HTTPError as exc:
                last_reason = f"HTTP {exc.code}"
            except (OSError, urllib.error.URLError) as exc:
                last_reason = str(exc)[:200]
            time.sleep(1)
        raise SourceDeploymentError(
            f"{label} verification did not confirm commit {expected[:12]}: {last_reason}"
        )

    def _worktree(self, checkout: Path, branch: str, commit: str, *, retained: bool = False) -> tuple[Path, str]:
        fetch_timeout = int(self.settings.get("fetch_timeout_seconds") or 120)
        if retained:
            local_head = self._resolve_commit(checkout, commit)
        else:
            try:
                self._run(["git", "fetch", "--no-tags", "origin", f"+{branch}:refs/remotes/origin/{branch}"], checkout, timeout=fetch_timeout)
            except SourceDeploymentError:
                # A commit this repository already holds is still buildable; the
                # fetch is how it arrives, not a condition of the job.
                pass
            local_head = self._resolve_commit(checkout, commit)
            if local_head != commit:
                # The branch moved past this commit, so fetching the branch no
                # longer carries it by name. Ask for the exact object.
                try:
                    self._run(["git", "fetch", "--no-tags", "origin", commit], checkout, timeout=fetch_timeout)
                except SourceDeploymentError:
                    pass
                local_head = self._resolve_commit(checkout, commit)
        if local_head != commit:
            raise SourceDeploymentError("local Git checkout did not fetch the requested GitHub commit")
        configured_root = str(self.settings.get("worktree_root") or "").strip()
        worktree_root = Path(configured_root).expanduser().resolve() if configured_root else checkout.parent
        if not worktree_root.is_dir():
            raise SourceDeploymentError("source deployment worktree_root is not a directory")
        # The host's /tmp is noexec, so npm's native install scripts (notably
        # esbuild) cannot run from a temporary worktree there. Keep the
        # ephemeral checkout beside the configured repository unless a tenant
        # explicitly supplies another executable filesystem.
        directory = Path(tempfile.mkdtemp(prefix="site-agent-source-preview-", dir=str(worktree_root)))
        try:
            self._run(["git", "worktree", "add", "--detach", str(directory), commit], checkout, timeout=120)
        except Exception:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        return directory, local_head

    def _resolve_commit(self, checkout: Path, commit: str) -> str:
        """The local object id for an exact commit, or '' when it is not here."""
        try:
            return self._run(
                ["git", "rev-parse", "--verify", f"{commit}^{{commit}}"], checkout, timeout=30
            ).stdout.strip().lower()
        except SourceDeploymentError:
            return ""

    def _mark_step(self, job: Mapping[str, Any], step: str) -> None:
        """Publish the current build step so the owner sees movement, not a spinner."""
        with self._lock:
            current = self._jobs.get(str(job.get("id") or ""))
            if current is None:
                return
            current["build_step"] = step
            current["updated_at"] = _now()
            self._persist()

    def ensure_dependencies(self, worktree: Path, *, timeout: int,
                            preview_secret: str = "", npm: str | None = None,
                            ) -> list[dict[str, Any]]:
        """Install one worktree's exact locked dependencies through the cache.

        The compiled preview and the owner turn both run tenant code in an
        isolated worktree, and both need the tenant's real toolchain. They share
        one cache keyed by the lockfile, so whichever runs second hard-links an
        already-installed tree instead of installing a second copy.
        """
        checks: list[dict[str, Any]] = []
        npm = npm or self._verify_toolchain(worktree)
        from .release_dependencies import prepare_release_dependencies

        def seed_private_package(command: list[str], directory: Path) -> None:
            checks.append(self._check(
                command, directory, "private_package_cache", timeout,
                preview_secret=preview_secret,
            ))

        assets = prepare_release_dependencies(
            worktree,
            github_api_token(self.config, self._resolved_env()),
            npm,
            self._preview_home / "tmp",
            seed_private_package,
        )
        dependency_key = self._node_modules_key(worktree)
        if self._link_cached_node_modules(worktree, dependency_key):
            checks.append({"name": "dependencies", "ok": True, "cached": True})
        else:
            checks.append(self._check(
                [npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--prefer-offline"],
                worktree, "dependencies", timeout, preview_secret=preview_secret,
            ))
            self._store_node_modules(worktree, dependency_key)
        if not assets:
            raise SourceDeploymentError("candidate source did not resolve the locked shared package")
        return checks

    def _node_modules_root(self) -> Path | None:
        configured = str(self.settings.get("worktree_root") or "").strip()
        root = Path(configured).expanduser().resolve() if configured else self._local_checkout().parent
        if not root.is_dir():
            return None
        tenant = re.sub(r"[^a-z0-9-]+", "-", str(self.config.get("instance_name") or "tenant").lower()).strip("-")
        if not tenant:
            return None
        return root / ".site-agent-node-modules" / tenant

    @staticmethod
    def _node_modules_key(worktree: Path) -> str:
        digest = hashlib.sha256()
        for name in ("package.json", "package-lock.json"):
            digest.update(name.encode("utf-8"))
            path = worktree / name
            digest.update(path.read_bytes() if path.is_file() else b"")
        return digest.hexdigest()[:24]

    def _link_cached_node_modules(self, worktree: Path, key: str) -> bool:
        """Hard-link an exact, already-installed dependency tree into a new worktree.

        A preview starts from a fresh Git worktree, so a cold ``npm ci`` of the
        same lockfile ran on every build. The tree is identical for an identical
        lockfile, and hard links cost only directory metadata.
        """
        root = self._node_modules_root()
        if root is None:
            return False
        cache = root / key
        if not (cache / ".site-agent-cache-key").is_file():
            return False
        target = worktree / "node_modules"
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        try:
            result = subprocess.run(
                ["cp", "-a", "-l", str(cache), str(target)],
                capture_output=True, text=True, timeout=300,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        if result.returncode != 0:
            shutil.rmtree(target, ignore_errors=True)
            return False
        (target / ".site-agent-cache-key").write_text(key, encoding="utf-8")
        return True

    def _store_node_modules(self, worktree: Path, key: str) -> None:
        root = self._node_modules_root()
        if root is None:
            return
        cache = root / key
        if cache.exists():
            return
        source = worktree / "node_modules"
        if not source.is_dir():
            return
        try:
            root.mkdir(parents=True, exist_ok=True)
            staging = root / f".{key}.{os.getpid()}"
            shutil.rmtree(staging, ignore_errors=True)
            result = subprocess.run(
                ["cp", "-a", "-l", str(source), str(staging)],
                capture_output=True, text=True, timeout=600,
            )
            if result.returncode != 0:
                shutil.rmtree(staging, ignore_errors=True)
                return
            (staging / ".site-agent-cache-key").write_text(key, encoding="utf-8")
            os.rename(staging, cache)
        except (OSError, subprocess.TimeoutExpired):
            return
        # One lockfile identity per tenant is normal; keep one previous build in
        # case the owner reverts a dependency change.
        entries = sorted(
            (item for item in root.iterdir() if item.is_dir() and not item.name.startswith(".")),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        for stale in entries[2:]:
            shutil.rmtree(stale, ignore_errors=True)

    def _check(
        self,
        command: list[str],
        cwd: Path,
        name: str,
        timeout: int,
        *,
        parse_json: bool = False,
        production: bool = False,
        preview_secret: str | None = None,
        local_payload: bool = False,
        env_extra: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        started = time.monotonic()
        try:
            child_env = self._preview_env(production=production, payload_secret=preview_secret)
            if env_extra:
                child_env.update({key: str(value) for key, value in env_extra.items()})
            if local_payload:
                child_env.update({"NODE_ENV": "development", "PAYLOAD_CLI": "1"})
            result = subprocess.run(
                command,
                cwd=str(cwd),
                env=child_env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SourceDeploymentError(f"command failed: {' '.join(command[:4])}: {str(exc)[:300]}") from exc
        if result.returncode:
            output = (result.stderr or result.stdout or "command failed").strip()
            raise SourceDeploymentError(f"{' '.join(command[:4])}: {output[-1_500:]}")
        item: dict[str, Any] = {"name": name, "ok": True, "seconds": round(time.monotonic() - started, 1)}
        output = (result.stdout or result.stderr or "").strip()
        if parse_json:
            try:
                inventory = json.loads(output)
            except json.JSONDecodeError as exc:
                raise SourceDeploymentError(f"{name} did not return JSON") from exc
            if isinstance(inventory, Mapping):
                item["inventory"] = {
                    key: inventory.get(key)
                    for key in ("root", "filesScanned", "editableCount", "dynamicCount", "bindingCount", "editableImages", "imageElements", "violations")
                    if key in inventory
                }
            else:
                raise SourceDeploymentError(f"{name} returned an invalid inventory")
        if output:
            item["output"] = output[-2_000:]
        return item

    def _inventory_command(self, checkout: Path, worktree: Path) -> list[str]:
        """Run the single host-owned inventory over the immutable preview tree."""
        del checkout
        inventory = Path(__file__).with_name("source_inventory.py").resolve()
        if not inventory.is_file():
            raise SourceDeploymentError("host source inventory is not installed")
        profile = str(self.site.get("presentation_profile") or "payload").strip()
        if profile not in {"payload", "static"}:
            raise SourceDeploymentError("site.presentation_profile must be payload or static")
        return [sys.executable, str(inventory), "--root", str(worktree),
                "--presentation-profile", profile]

    def _retained_design_run(self, run_id: str, commit: str) -> Mapping[str, Any]:
        """Resolve the immutable candidate before its owner decision exists.

        Browser validation must precede that decision. This is the same compiled
        preview job, not an approval or a separate candidate store.
        """
        run = self.memory.get_design_run(str(run_id)) if self.memory is not None else None
        if (not isinstance(run, Mapping) or run.get("mode") != "production_candidate"
                or not run.get("publishable")
                or run.get("status") not in {"validating", "needs_repair", "incomplete", "ready_for_review"}):
            raise SourceDeploymentError("compiled preview requires a retained managed candidate")
        if run.get("candidate_sha") != commit or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise SourceDeploymentError("compiled preview requires the retained run's exact candidate")
        return run

    def _verify_candidate_source_boundary(self, worktree: Path, commit: str, draft_id: Any,
                                          *, design_run_id: str = "") -> dict[str, Any]:
        """Reject source outside the tenant presentation allowlist before any candidate code runs."""
        if design_run_id:
            from dataclasses import replace
            from ..core.design_contracts import DesignContextSnapshot
            from ..hands.design_quality import _repository_findings

            run = self._retained_design_run(design_run_id, commit)
            if self.design_service is None:
                raise SourceDeploymentError("retained candidate validation service is unavailable")
            policy = self.design_service.quality_policy_for_run(design_run_id)
            snapshot = run.get("context_snapshot")
            if snapshot and policy.approved_media_files:
                policy = replace(policy, approved_media_files=self.design_service._quality_media_files(
                    DesignContextSnapshot.from_dict(snapshot)))
            findings = _repository_findings(worktree, str(run["base_sha"]), commit, policy)
            if findings:
                raise SourceDeploymentError("candidate source boundary failed: " + str(findings[0]["message"]))
            return {"name": "presentation_source_boundary", "ok": True, "run_id": design_run_id}
        try:
            numeric_id = int(draft_id)
        except (TypeError, ValueError) as exc:
            raise SourceDeploymentError("compiled source preview requires its exact owner review draft") from exc
        draft = self.memory.get_draft(numeric_id) if self.memory is not None else None
        if not isinstance(draft, Mapping):
            raise SourceDeploymentError("compiled source preview has no persisted owner review draft")
        # The draft must still own this exact tree. Its lifecycle state does not
        # decide whether the tree may be rendered: a publish that failed, or a
        # release that finished while the preview was building, leaves the owner
        # with the same reviewed candidate to look at. Only a discarded draft is
        # a decision that the candidate should not be shown.
        if draft.get("kind") not in {"merge", "rollback", "design"} or draft.get("status") == "discarded":
            raise SourceDeploymentError("compiled source preview has no renderable owner review decision")
        meta = draft.get("meta") if isinstance(draft.get("meta"), Mapping) else {}
        base_sha = str(meta.get("base_sha") or "").strip().lower()
        candidate_sha = str(meta.get("candidate_sha") or meta.get("head_sha") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", base_sha):
            raise SourceDeploymentError("owner review draft has no immutable source base SHA")
        if candidate_sha != commit:
            raise SourceDeploymentError("owner review draft does not identify the exact compiled source commit")
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise SourceDeploymentError("compiled source boundary requires a full candidate SHA")

        built_from_sha = str(meta.get("built_from_sha") or "").strip().lower()

        try:
            from ..hands.repo_changes import source_path_allowed

            # Compare trees, not ancestry. The candidate may have been built on
            # the preview branch, and the release pipeline commits its own
            # platform files to both branches separately, so a merge-base diff
            # reports those commits as the owner's change even when the files
            # are byte-identical.
            paths = self._tree_diff(worktree, base_sha, commit)
            if (built_from_sha != commit
                    and re.fullmatch(r"[0-9a-f]{40}", built_from_sha)):
                # Keep only what this candidate changed relative to the commit
                # it was built on. A platform file that only differs because
                # the pipeline refreshed the other branch is not the builder's
                # edit and must not be attributed to the owner's change.
                authored = set(self._tree_diff(worktree, built_from_sha, commit))
                paths = [path for path in paths if path in authored]
        except SourceDeploymentError as exc:
            raise SourceDeploymentError(f"candidate source boundary could not be verified: {exc}") from exc
        if not paths:
            raise SourceDeploymentError("candidate has no presentation source changes relative to its reviewed base")
        # The preview boundary accepts exactly what the authoring gate accepted:
        # one ownership decision, so a reviewed change can never be refused here
        # after the agent already made it.
        prohibited = [path for path in paths if not source_path_allowed(self.config, path)]
        if prohibited:
            names = ", ".join(prohibited[:8])
            suffix = f" and {len(prohibited) - 8} more" if len(prohibited) > 8 else ""
            raise SourceDeploymentError(
                "candidate changed platform-owned or non-presentation files before build: " + names + suffix
            )
        return {"name": "presentation_source_boundary", "ok": True, "changed_files": len(paths)}

    def _tree_diff(self, worktree: Path, older: str, newer: str) -> list[str]:
        """Paths whose content differs between two revisions, ignoring ancestry."""
        output = self._run(
            ["git", "diff", "--name-only", "-z", older, newer],
            worktree,
            timeout=60,
        ).stdout
        return [path for path in output.split("\0") if path]

    def _preview_port(self) -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            return int(probe.getsockname()[1])

    def _localize_preview_bindings(self, worktree: Path, job: dict[str, Any]) -> None:
        """Point the disposable runtime at local bindings instead of production.

        The compiled output names its bindings; the values behind those names
        are what make a preview isolated. This half of the preview preparation
        never touches the build, so it applies to a candidate compiled here and
        to one compiled by the repository's own run.
        """
        worker_path = worktree / "wrangler.jsonc"
        worker = json.loads(worker_path.read_text(encoding="utf-8"))
        databases = [item for item in worker.get("d1_databases") or [] if item.get("binding") == "D1"]
        buckets = [item for item in worker.get("r2_buckets") or [] if item.get("binding") == "R2"]
        if len(databases) != 1 or len(buckets) != 1:
            raise SourceDeploymentError("compiled website preview requires the canonical D1 and R2 bindings")
        # This is the existing website-only OpenNext preview, not a second
        # deployment of Messages/AI/email. Never initialize remote side-effect
        # bindings while importing public content or rendering the candidate.
        local_worker = {key: worker[key] for key in ("name", "compatibility_date", "compatibility_flags") if key in worker}
        public_vars = {"HELLOADA_TENANT_ID", "HELLOADA_SITE_NAME", "HELLOADA_TEMPLATE_SCHEMA",
                       "HELLOADA_SHARED_RUNTIME_FINGERPRINT", "HELLOADA_PAYLOAD_CORE_VERSION",
                       "HELLOADA_PAYLOAD_SCHEMA_REVISION", "HELLOADA_CONTENT_CONTRACT_VERSION",
                       "HELLOADA_SCHEMA_IDENTITY", "HELLOADA_PAYLOAD_MIGRATION_HEAD", "HELLOADA_SITE_AGENT_VERSION"}
        local_worker.update({"main": ".open-next/worker.js", "assets": {"directory": ".open-next/assets", "binding": "ASSETS"},
                             "d1_databases": [{key: value for key, value in item.items() if key != "remote"} for item in databases],
                             "r2_buckets": [{key: value for key, value in item.items() if key != "remote"} for item in buckets],
                             "vars": {key: value for key, value in (worker.get("vars") or {}).items()
                                      if key in public_vars or key.startswith("NEXT_PUBLIC_")}})
        worker_path.write_text(json.dumps(local_worker, indent=2) + "\n", encoding="utf-8")
        public = worktree / "public"
        job["public_asset_roots"] = [f"/{item.name}" + ("/" if item.is_dir() else "")
                                    for item in sorted(public.iterdir()) if not item.is_symlink()] if public.is_dir() else []

    def _prepare_preview_runtime(self, worktree: Path, job: dict[str, Any]) -> None:
        """Prepare a preview this host compiles: local bindings only.

        No basePath is written. A candidate compiles as the site does, so its
        own links, its own ``fetch('/api/…')`` calls and its own redirects are
        already correct at the origin that serves it.
        """
        self._localize_preview_bindings(worktree, job)

    @staticmethod
    def _rewrite_runtime_assets(body: bytes, content_type: str, job: Mapping[str, Any]) -> bytes:
        """Return the runtime's bytes unchanged.

        This transport exists to forward, and a preview at its own origin needs
        nothing rewritten: every root-relative URL the build emits — a script,
        an image, a stylesheet, an API call — resolves against that origin
        exactly as it will on the live site. Rewriting here is what made a
        correct candidate render incorrectly.
        """
        return body

    @staticmethod
    def _preview_root_is_ready(status: int) -> bool:
        if int(status) == 404:
            raise SourceDeploymentError(
                "compiled preview homepage returned HTTP 404; refusing to mark an unrendered site ready"
            )
        return int(status) == 200

    def _preview_unavailable_reason(self, job: Mapping[str, Any], refusal: Exception) -> str:
        """Name why a preview cannot present its homepage, with the evidence.

        A 404 on the root is a real refusal and the reason must survive it: the
        route, the runtime's own last words, and — when it is true — the fact
        that the site has no published homepage for the preview to render.
        """
        message = str(refusal).strip() or "the preview did not render its homepage"
        # The cause the owner can act on comes first: the job error is stored
        # with a hard bound, and a runtime's environment banner is hundreds of
        # characters of noise that would otherwise push the reason out of it.
        message += self._unpublished_home_note()
        tail = self._runtime_log_tail(str(job.get("id") or ""), limit=400)
        if tail:
            message = f"{message}\npreview runtime log:\n{tail}"
        return message

    def _unpublished_home_note(self) -> str:
        """Why a homepage that reads Payload can render nothing.

        The runtime answers a public read from the published revision only, so
        a document that was saved but never published renders nothing and the
        route answers 404. State that as a fact when it is this site's state,
        and say nothing when it is not.
        """
        gateway = self.payload_gateway
        if gateway is None:
            return ""
        try:
            document = gateway.read(
                "pages", identifier="home", identifier_kind="slug", draft=False, locale=None,
            )
        except Exception:  # noqa: BLE001 - a note is never a reason to fail a preview
            return ""
        if not isinstance(document, Mapping) or document.get("_status") == "published":
            return ""
        return (
            "\nThis site has no published home document: its saved pages/home revision is still a "
            "draft, and a public read answers from the published revision only. Publishing that "
            "revision is the owner's decision; until it exists, no preview of this site can render "
            "a homepage."
        )

    def _runtime_log_tail(self, job_id: str, limit: int = 1_500) -> str:
        entry = self._runtime_logs.get(str(job_id))
        if entry is None:
            return ""
        _stream, path = entry
        try:
            return path.read_text(errors="replace")[-limit:].strip()
        except OSError:
            return ""

    def _stop_runtime(self, job_id: str, *, discard_worktree: bool = True) -> None:
        log_entry = self._runtime_logs.pop(str(job_id), None)
        if log_entry is not None:
            try:
                log_entry[0].close()
            except OSError:
                pass
        runtime = self._runtimes.pop(str(job_id), None)
        if runtime is None:
            return
        process, worktree = runtime
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except (OSError, ProcessLookupError):
                try:
                    process.terminate()
                except OSError:
                    pass
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (OSError, ProcessLookupError):
                    try:
                        process.kill()
                    except OSError:
                        pass
        if discard_worktree:
            shutil.rmtree(worktree, ignore_errors=True)

    def _start_runtime(
        self,
        job: dict[str, Any],
        worktree: Path,
        expected_commit: str | None = None,
        *,
        preview_secret: str,
        start_timeout: int | None = None,
        discard_on_failure: bool = True,
    ) -> dict[str, Any]:
        """Start the exact OpenNext build behind the tenant-scoped API proxy.

        The browser never receives the loopback address.  Keeping the process on
        the site-agent host gives the owner a stable preview URL without creating
        a second Worker, database, or public Cloudflare deployment.
        """
        # One preview runs at a time on this host, but a preview is not a
        # casualty of another one: the sibling's process stops and its compiled
        # tree stays, so its address comes back by starting that tree again
        # instead of paying for a whole build the owner already waited for.
        for other_id in list(self._runtimes):
            if other_id != str(job["id"]):
                self._stop_runtime(other_id, discard_worktree=False)

        port = self._preview_port()
        command = [
            "npx",
            "--no-install",
            "opennextjs-cloudflare",
            "preview",
            "--config",
            "wrangler.jsonc",
            "--port",
            str(port),
        ]
        # The sole preview invocation uses the exact locally locked executable;
        # missing dependencies are a failed build, never a registry download.
        # Keep the runtime's own output: a Worker that never binds its port is
        # invisible otherwise, and the boot error is the only useful evidence.
        log_path = self._preview_home / "tmp" / f"runtime-{job['id']}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_stream = log_path.open("wb")
        try:
            process = subprocess.Popen(
                command,
                cwd=str(worktree),
                env=self._preview_env(production=True, payload_secret=preview_secret),
                stdin=subprocess.DEVNULL,
                stdout=log_stream,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                text=True,
            )
        except (OSError, ValueError) as exc:
            log_stream.close()
            raise SourceDeploymentError(f"compiled preview could not start: {str(exc)[:300]}") from exc
        self._runtime_logs[str(job["id"])] = (log_stream, log_path)

        self._runtimes[str(job["id"])] = (process, worktree)
        timeout = max(30, int(
            start_timeout or self.settings.get("preview_start_timeout_seconds") or 180
        ))
        deadline = time.monotonic() + timeout
        ready = False
        while time.monotonic() < deadline:
            if process.poll() is not None:
                self._stop_runtime(str(job["id"]), discard_worktree=discard_on_failure)
                raise SourceDeploymentError("compiled preview process exited before it was ready")
            try:
                with urllib.request.urlopen(preview_runtime_url(port), timeout=3) as response:
                    if self._preview_root_is_ready(int(response.status)):
                        ready = True
                        break
            except urllib.error.HTTPError as exc:
                try:
                    self._preview_root_is_ready(exc.code)
                except SourceDeploymentError as refusal:
                    # The refusal names the route and the status; the HTTPError's
                    # own text is "HTTP Error 404: Not Found", which tells the
                    # owner and the agent nothing and was the only thing they
                    # received the last time a preview had an empty homepage.
                    message = self._preview_unavailable_reason(job, refusal)
                    self._stop_runtime(str(job["id"]), discard_worktree=discard_on_failure)
                    raise SourceDeploymentError(message) from exc
            except (OSError, urllib.error.URLError):
                pass
            time.sleep(1)
        if not ready:
            tail = self._runtime_log_tail(str(job["id"]))
            self._stop_runtime(str(job["id"]), discard_worktree=discard_on_failure)
            raise SourceDeploymentError(
                "compiled preview did not become ready in time" + (f"\n{tail}" if tail else "")
            )
        revision = self._verify_public_revision(
            f"http://127.0.0.1:{port}",
            str(expected_commit or job.get("commit") or ""),
            label="compiled preview",
        )
        try:
            # The home page is the site: a candidate that changes shared chrome
            # or a layout can break it while every authored route still renders,
            # so it is always part of the render gate even when the change
            # touched no Payload document on it.
            required_routes = self._required_preview_routes(job.get("preview_routes") or [])
            rendered, asset_warnings = self._verify_preview_routes(
                f"http://127.0.0.1:{port}",
                required_routes,
                job,
            )
        except SourceDeploymentError:
            self._stop_runtime(str(job["id"]), discard_worktree=discard_on_failure)
            raise
        return {
            "status": "ready",
            "mode": _COMPILED_PREVIEW,
            "preview_origin": self._preview_origin_for(str(job.get("id") or "")),
            "deployment_mode": "isolated_host_runtime",
            "runtime_port": port,
            "revision_verification": revision,
            "rendered_routes": rendered,
            # Files the pages name that the build does not serve. The preview is
            # still the page, and this is the defect list the owner can act on.
            "asset_warnings": asset_warnings[:20],
        }

    def _required_preview_routes(self, routes: Sequence[str]) -> list[str]:
        """Every authored route, plus the home page.

        The home page is the site. A candidate that changes shared chrome, a
        layout or a stylesheet can break it while every route it authored still
        renders, and the owner lands on it first.
        """
        required = list(routes)
        if "/" not in required:
            required.insert(0, "/")
        return required

    def _verify_preview_routes(
        self, base: str, routes: Sequence[str], job: Mapping[str, Any] | None = None,
    ) -> tuple[list[str], list[str]]:
        """Every page this candidate authored must render in its own preview.

        A build that compiles is not a page. A component can throw while
        rendering, and without this the owner is handed a "ready" draft whose
        page is a 500. The route list comes from the exact Payload documents
        this candidate saved, so it checks what the owner asked for rather than
        every route on the site.

        A page that returns 200 is still not evidence that its files exist, so
        the markup's same-origin references are requested too. What a missing
        file means depends on the file: without its stylesheet or its client
        chunks the page is not a page, and that withholds the preview. A missing
        icon, image or manifest is a defect the owner can see and fix, and it is
        reported as one — refusing the whole candidate over one decorative file
        is how a favicon came to cost a fifteen-minute rebuild and a preview.
        """
        base = str(base or "").rstrip("/")
        verified: list[str] = []
        assets: dict[str, tuple[str, bool]] = {}
        for route in routes:
            # Home is the base path itself; every other route is appended to it.
            url = base if route == "/" else f"{base}/{route.lstrip('/')}"
            try:
                with urllib.request.urlopen(url, timeout=20) as response:
                    status = int(response.status)
                    content_type = str(response.headers.get("Content-Type") or "")
                    body = response.read() if "html" in content_type else b""
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                content_type = ""
                body = b""
            except (OSError, urllib.error.URLError) as exc:
                raise SourceDeploymentError(
                    f"compiled preview route {route} could not be requested: {str(exc)[:200]}"
                ) from exc
            if not 200 <= status < 300:
                raise SourceDeploymentError(
                    f"compiled preview route {route} returned {status}; the candidate does not render"
                )
            verified.append(route)
            if body and job is not None:
                # Check the document the browser will actually receive: the
                # preview mounts the candidate's own asset URLs, and a reference
                # that only resolves unmounted is not what the owner sees.
                body = self._rewrite_runtime_assets(body, content_type, job)
            for reference, required in self._document_asset_references(body, url):
                if reference in assets and assets[reference][1]:
                    continue
                assets[reference] = (route, required)
        warnings: list[str] = []
        for reference, (route, required) in assets.items():
            try:
                with urllib.request.urlopen(reference, timeout=20) as response:
                    asset_status = int(response.status)
            except urllib.error.HTTPError as exc:
                asset_status = int(exc.code)
            except (OSError, urllib.error.URLError) as exc:
                if required:
                    raise SourceDeploymentError(
                        f"compiled preview page {route} references {reference}, which could not be "
                        f"requested: {str(exc)[:200]}"
                    ) from exc
                warnings.append(f"{route} names {reference}, which could not be requested")
                continue
            if 200 <= asset_status < 300:
                continue
            if required:
                raise SourceDeploymentError(
                    f"compiled preview page {route} references {reference}, which returned "
                    f"{asset_status}; the candidate names a file it cannot serve"
                )
            warnings.append(f"{route} names {reference}, which returned {asset_status}")
        return verified, warnings

    def _document_asset_references(self, body: bytes, page_url: str) -> list[tuple[str, bool]]:
        """Same-origin files this document names, deduplicated and bounded.

        Each entry says whether the document needs it to be a page at all:
        stylesheets, client chunks and module preloads do, and icons, images,
        media and manifests do not.
        """
        if not body:
            return []
        parser = _DocumentAssets()
        try:
            parser.feed(body.decode("utf-8", "replace"))
        except Exception:  # A malformed document still returns 200 above.
            return []
        page = urllib.parse.urlsplit(page_url)
        found: list[tuple[str, bool]] = []
        seen: dict[str, bool] = {}
        for raw, required in parser.urls:
            if raw.startswith(("data:", "mailto:", "tel:", "javascript:", "#")):
                continue
            absolute = urllib.parse.urljoin(page_url, raw)
            parts = urllib.parse.urlsplit(absolute)
            if parts.scheme not in ("http", "https"):
                continue
            if (parts.scheme, parts.netloc) != (page.scheme, page.netloc):
                continue  # Third-party fonts and scripts are not this preview's to serve.
            if absolute == page_url:
                continue
            if absolute in seen:
                if required:
                    seen[absolute] = True
                continue
            seen[absolute] = required
            found.append((absolute, required))
            if len(found) >= 80:
                break
        return found

    def _content_inventory(self, checkout: Path, worktree: Path, timeout: int,
                           preview_secret: str) -> dict[str, Any]:
        """Record the shared content-authority inventory without hiding evidence.

        The design quality gates turn these violations into Ada's repair brief;
        the preview still renders so browser behavior can be observed.
        """
        try:
            result = subprocess.run(
                self._inventory_command(checkout, worktree), cwd=str(worktree),
                env=self._preview_env(payload_secret=preview_secret),
                capture_output=True, text=True, timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {"status": "incomplete", "error": str(exc)[:400]}
        try:
            report = json.loads(result.stdout or "{}")
        except json.JSONDecodeError:
            report = None
        if not isinstance(report, Mapping):
            return {"status": "incomplete", "error": (result.stderr or "")[-600:],
                    "returncode": result.returncode}
        if result.returncode and not report.get("violations"):
            # A non-zero exit without violations is a tooling failure, never a
            # clean candidate. Keep the reason so the gate fails closed.
            return {"status": "incomplete", "returncode": result.returncode,
                    "error": (result.stderr or "")[-600:]}
        report = dict(report)
        report.setdefault("status", "failed" if report.get("violations") else "passed")
        return report

    def _seed_canonical_preview(self, worktree: Path, job: dict[str, Any], npm: str,
                                timeout: int, preview_secret: str) -> list[dict[str, Any]]:
        from .compiled_preview_content import canonical_preview_snapshot

        snapshot = canonical_preview_snapshot(self.payload_gateway, list(job.get("payload_effects") or []))
        job["preview_content_hash"] = hashlib.sha256(json.dumps(snapshot, sort_keys=True,
            separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
        fd, name = tempfile.mkstemp(prefix="canonical-content-", suffix=".json", dir=self._preview_home / "tmp")
        path = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(snapshot, stream)
            job["preview_routes"] = list(snapshot.get("routes") or [])
            checks = [self._check([npm, "run", "payload", "--", "migrate"], worktree,
                       "preview_schema", timeout, preview_secret=preview_secret, local_payload=True)]
            script = Path(__file__).with_name("seed_compiled_preview.mjs")
            # The seed initializes OpenNext's local dev context, which leaves a
            # Miniflare child running. Capture its output in a file instead of a
            # pipe so the step returns when the seed process exits rather than
            # waiting for that child to close an inherited descriptor.
            checks.append(self._check_to_file(
                [str(Path(str(self.settings["node_path"])) / "node"), "--import", "tsx",
                 str(script), str(worktree), str(path)], worktree, "preview_content", timeout,
                preview_secret=preview_secret, local_payload=True))
            return checks
        finally:
            path.unlink(missing_ok=True)

    def _check_to_file(
        self,
        command: list[str],
        cwd: Path,
        name: str,
        timeout: int,
        *,
        preview_secret: str | None = None,
        local_payload: bool = False,
    ) -> dict[str, Any]:
        """Run one preview step with file-backed output so a lingering child cannot block it."""
        log_path = self._preview_home / "tmp" / f"{name}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        child_env = self._preview_env(payload_secret=preview_secret)
        if local_payload:
            child_env.update({"NODE_ENV": "development", "PAYLOAD_CLI": "1"})
        try:
            with log_path.open("wb") as stream:
                result = subprocess.run(
                    command, cwd=str(cwd), env=child_env,
                    stdout=stream, stderr=subprocess.STDOUT, timeout=timeout,
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            tail = log_path.read_text(errors="replace")[-1_500:] if log_path.is_file() else ""
            raise SourceDeploymentError(
                f"command failed: {' '.join(command[:4])}: {str(exc)[:300]}" + (f"\n{tail}" if tail else "")
            ) from exc
        if result.returncode:
            tail = log_path.read_text(errors="replace")[-1_500:] if log_path.is_file() else ""
            raise SourceDeploymentError(f"{' '.join(command[:4])}: {tail}")
        return {"name": name, "ok": True}

    @staticmethod
    def _preview_secret_from(worktree: Path) -> str:
        try:
            for line in (worktree / ".dev.vars").read_text(encoding="utf-8").splitlines():
                name, _, value = line.partition("=")
                if name.strip() == "PAYLOAD_SECRET":
                    return str(json.loads(value.strip()))
        except (OSError, UnicodeError, ValueError):
            return ""
        return ""

    def _resume_build(
        self, job: dict[str, Any], branch: str, commit: str, mode: str,
    ) -> dict[str, Any] | None:
        """Restart an already-compiled preview instead of rebuilding it.

        A process restart used to discard the compiled output and pay the whole
        build again before the owner could look at their own candidate. The
        worktree and its OpenNext output survive on disk; only the runtime has
        to start.
        """
        if mode != _COMPILED_PREVIEW or not job.get("resume"):
            return None
        # A build compiled at a mount cannot be resumed at an origin: its own
        # links and API calls were emitted for a path this service no longer
        # serves. The origin itself needs nothing carried forward — it is
        # derived from this job's identity — so only the build is checked.
        try:
            self._preview_origin_for(str(job.get("id") or ""))
        except preview_host.PreviewHostError:
            return None
        raw = str(job.get("worktree_path") or "").strip()
        if not raw:
            return None
        worktree = Path(raw).expanduser().resolve()
        if not worktree.is_dir() or not (worktree / ".open-next").is_dir():
            return None
        try:
            head = self._run(["git", "rev-parse", "HEAD"], worktree, timeout=30).stdout.strip().lower()
        except SourceDeploymentError:
            return None
        if head != commit:
            return None
        preview_secret = self._preview_secret_from(worktree)
        if not preview_secret:
            return None
        self._mark_step(job, "runtime")
        # The compile is done here; a refusal at this point (a page that does
        # not render, a file it cannot serve) is not a reason to throw the
        # build away. Keeping it makes the next attempt seconds, not minutes.
        runtime = self._start_runtime(
            job, worktree, head, preview_secret=preview_secret, discard_on_failure=False,
        )
        return {
            "ok": True,
            "branch": branch,
            "commit": head,
            "checks": list(job.get("checks") or []),
            "worktree_path": str(worktree),
            "resumed": True,
            **runtime,
        }

    def _build(self, job: dict[str, Any], branch: str, commit: str, mode: str) -> dict[str, Any]:
        if mode != _COMPILED_PREVIEW:
            raise SourceDeploymentError("production builds and uploads are owned by the central VPS release pipeline")
        checkout = self._local_checkout()
        self._require_preview_capacity(checkout)
        run_id = str(job.get("design_run_id") or "")
        self._mark_step(job, "worktree")
        worktree, local_head = (self._worktree(checkout, branch, commit, retained=True)
                               if run_id else self._worktree(checkout, branch, commit))
        timeout = int(self.settings.get("build_timeout_seconds") or 1_800)
        checks: list[dict[str, Any]] = []
        keep_worktree = False
        preview_secret = secrets.token_urlsafe(48)
        try:
            checks.append(self._verify_candidate_source_boundary(worktree, local_head, job.get("draft_id"),
                          **({"design_run_id": run_id} if run_id else {})))
            # A tenant whose releases run in its own repository can compile the
            # candidate there. That build carries the signed mount the platform
            # already minted, so this host serves it instead of paying for a
            # second compile. Every failure falls back to the local build.
            self._mark_step(job, "candidate-build")
            adopted = False
            if not run_id and self._candidate_build_enabled():
                adopted = self._adopt_runner_candidate_build(worktree, job, commit, timeout)
            if adopted:
                checks.append({"name": "candidate_build", "ok": True, "source": "repository_run"})
                # The run compiled with the same overlay, but the source-level
                # steps below (schema, content, inventory) read this tree, so
                # the overlay is applied here too.
                from .shared_runtime import apply_preview_runtime_overlay

                payload_config = (self.config.get("site") or {}).get("payload") or {}
                activation = payload_config.get("runtime_activation") or {}
                runtime_fingerprint = str(activation.get("shared_runtime_fingerprint") or "").strip().lower()
                if not re.fullmatch(r"[0-9a-f]{64}", runtime_fingerprint):
                    raise SourceDeploymentError(
                        "the tenant has no activated shared runtime; release the site before previewing"
                    )
                apply_preview_runtime_overlay(
                    worktree,
                    package_root=Path(__file__).resolve().parents[1],
                    runtime_fingerprint=runtime_fingerprint,
                )
                self._write_revision_marker(worktree, local_head)
                self._write_built_revision_marker(worktree, job, local_head)
                self._localize_preview_bindings(worktree, job)
                npm = self._verify_toolchain(worktree)
                self._mark_step(job, "dependencies")
                checks.extend(self.ensure_dependencies(
                    worktree, timeout=timeout, preview_secret=preview_secret, npm=npm,
                ))
            else:
                # Compile exactly what the release will build: the shared runtime
                # copies replace tenant copies and the retired files are removed
                # before any typecheck, lint or Next build runs.
                self._mark_step(job, "overlay")
                from .shared_runtime import apply_preview_runtime_overlay

                payload_config = (self.config.get("site") or {}).get("payload") or {}
                activation = payload_config.get("runtime_activation") or {}
                runtime_fingerprint = str(activation.get("shared_runtime_fingerprint") or "").strip().lower()
                if not re.fullmatch(r"[0-9a-f]{64}", runtime_fingerprint):
                    raise SourceDeploymentError(
                        "the tenant has no activated shared runtime; release the site before previewing"
                    )
                runtime_overlay = apply_preview_runtime_overlay(
                    worktree,
                    package_root=Path(__file__).resolve().parents[1],
                    runtime_fingerprint=runtime_fingerprint,
                )
                checks.append({
                    "name": "shared_runtime_overlay",
                    "ok": True,
                    "copied": len(runtime_overlay["copied"]),
                    "removed": len(runtime_overlay["removed"]),
                })
                self._write_revision_marker(worktree, local_head)
                npm = self._verify_toolchain(worktree)
                self._mark_step(job, "dependencies")
                checks.extend(self.ensure_dependencies(
                    worktree, timeout=timeout, preview_secret=preview_secret, npm=npm,
                ))
                # The candidate compiles the same generated contract the release
                # ships: schema identity, Wrangler pins and the committed-route
                # inventory. This runs before the preview rewrites Wrangler for its
                # isolated local bindings.
                self._mark_step(job, "generate-payload-contract")
                contract_generator = (Path(__file__).resolve().parents[1]
                                      / "templates/next-payload/scripts/generate-payload-contract.mjs")
                checks.append(self._check(
                    ["node", "--import", "tsx", str(contract_generator), f"--site-root={worktree}"],
                    worktree, "generate_payload_contract", timeout, preview_secret=preview_secret,
                    env_extra={"HELLOADA_SHARED_RUNTIME_FINGERPRINT": runtime_fingerprint},
                ))
                self._prepare_preview_runtime(worktree, job)
            local_secrets = worktree / ".dev.vars"
            fd = os.open(local_secrets, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write("PAYLOAD_SECRET=" + json.dumps(preview_secret) + "\n")
            if self.payload_gateway is not None:
                self._mark_step(job, "content")
                checks.extend(self._seed_canonical_preview(worktree, job, npm, timeout, preview_secret))
            if not run_id:
                # Design candidates are checked by the design quality gates,
                # which reuse this same inventory and keep browser evidence for
                # Ada's bounded repair. Source-review previews keep the hard
                # pre-build gate.
                checks.append(self._check(self._inventory_command(checkout, worktree), worktree, "source_inventory", timeout, parse_json=True, preview_secret=preview_secret))
            else:
                job["content_authority"] = self._content_inventory(checkout, worktree, timeout, preview_secret)
            self._mark_step(job, "typecheck")
            if not adopted:
                checks.append(self._check([npm, "run", "typecheck"], worktree, "typecheck", timeout, preview_secret=preview_secret))
                # The release gate is typecheck plus the OpenNext build; it never
                # runs lint. Linting here would fail a preview on canonical runtime
                # files that ship unchanged, so keep the gates identical.
                # OpenNext invokes the managed Next build itself. A separate build
                # here compiles the same candidate twice before the owner sees it.
                self._mark_step(job, "build")
                checks.append(self._check(["npx", "--no-install", "opennextjs-cloudflare", "build"], worktree, "open_next_build", timeout, production=True, preview_secret=preview_secret))

            if run_id:
                store = getattr(self.design_service, "output_artifact_store", None)
                if store is None:
                    raise SourceDeploymentError("compiled candidate requires its existing immutable output store")
                artifact = dict(store.publish(worktree / ".open-next", profile="next_react", candidate_sha=local_head))
                artifact.pop("path", None)
                job["output_artifact"] = {"status": "passed", "mode": "compiled_runtime", **artifact}

            self._mark_step(job, "runtime")
            # The compile succeeded; the runtime gate runs against it. A refusal
            # here is not a reason to delete the build the owner already waited
            # for, and a later attempt can retest it in seconds.
            runtime = self._start_runtime(
                job, worktree, local_head, preview_secret=preview_secret, discard_on_failure=False,
            )
            keep_worktree = True
            result = {
                "ok": True,
                "branch": branch,
                "commit": local_head,
                "worktree_path": str(worktree),
                "checks": checks,
                **({"content_authority": job["content_authority"]} if job.get("content_authority") else {}),
                **({"output_artifact": job["output_artifact"]} if job.get("output_artifact") else {}),
                **runtime,
            }
            job.update(result)
            return result
        finally:
            if not keep_worktree:
                try:
                    self._run(["git", "worktree", "remove", "--force", str(worktree)], checkout, timeout=120)
                except SourceDeploymentError:
                    shutil.rmtree(worktree, ignore_errors=True)

    def _reconcile_preview_branch(self, draft_id: int, commit: str) -> None:
        """Point the candidate branch at the revision that just went live.

        After a release the preview branch still holds the tree the approved
        change started from. The next build would start there, reintroducing
        every derived file the release repaired — precisely the drift the
        presentation check exists to catch. Resetting is only safe while no
        newer change waits: a pending candidate is what preview is for.
        """
        branch = str(self.site.get("preview_branch") or "").strip()
        if not branch or not re.fullmatch(r"[0-9a-f]{40}", commit):
            return
        if self.memory is not None:
            pending = [
                row for row in self.memory.list_drafts(status="pending", limit=500)
                if int(row.get("id") or 0) != draft_id
                and row.get("kind") in {"merge", "rollback"}
            ]
            if pending:
                return
        try:
            outcome = self.adapter.reset_preview_branch(branch, sha=commit)
        except Exception as exc:  # noqa: BLE001 - the release is live regardless
            if self.memory is not None:
                self.memory.record_action("preview_reset_failed", f"{branch}: {str(exc)[:200]}")
            return
        if self.memory is not None:
            summary = (
                f"{branch} advanced to {commit[:8]}"
                if outcome.get("reset")
                else f"{branch} was not reset: {outcome.get('reason') or 'unknown'}"
            )
            self.memory.record_action("preview_reset", summary)

    def _record_production_publish(self, job: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        if self.memory is None:
            return
        raw_draft_id = job.get("draft_id")
        try:
            draft_id = int(raw_draft_id)
        except (TypeError, ValueError):
            return
        self.memory.log_publish(
            summary=str(job.get("publish_summary") or f"Published draft #{draft_id}"),
            path=str(job.get("publish_path") or "site"),
            commit_sha=str(result.get("commit") or ""),
            draft_id=draft_id,
            parent_sha=str(job.get("publish_parent_sha") or ""),
            actor="owner",
            version_type=str(job.get("publish_version_type") or "merge"),
            commit_message=str(job.get("publish_commit_message") or ""),
            idempotent=True,
        )
        self.memory.update_draft_status(draft_id, "live")
        self.memory.record_action("publish_live", f"#{draft_id} live at {str(result.get('commit') or '')[:8]}")
        self._retire_contained_failures(draft_id, str(result.get("commit") or ""))
        self._reconcile_preview_branch(draft_id, str(result.get("commit") or ""))
        draft = next((row for row in self.memory.list_drafts(limit=500) if int(row.get("id") or 0) == draft_id), None)
        package = (draft.get("meta") or {}).get("growth_package") if draft else None
        if isinstance(package, Mapping) and package.get("candidateType") == "source_code":
            source = package.get("source") if isinstance(package.get("source"), Mapping) else {}
            self.memory.record_strategy_publication_for_draft(
                draft_id,
                baseline={
                    "metric": str(package.get("metric") or "gsc.clicks"),
                    "scope": {"kind": "website_source", "paths": list(source.get("changedPaths") or [])},
                    "gsc": self.memory.latest_snapshot("gsc") or {},
                    "ga4": self.memory.latest_snapshot("ga4") or {},
                },
                published_revision=f"git:{str(result.get('verified_commit') or result.get('commit') or '')}",
                validation={
                    "status": "passed",
                    "liveVerification": {
                        "verified": True,
                        "commit": str(result.get("verified_commit") or result.get("commit") or ""),
                        "releaseId": str(result.get("release_id") or ""),
                    },
                },
            )
        from .growth_candidates import wake_growth_pending

        wake_growth_pending(self.memory)

    def _retire_contained_failures_for(self, job: Mapping[str, Any]) -> None:
        """Retire failures the live release in this job already carries.

        Restart reconciliation re-reads every job, so the nothing-to-do case has
        to be free: it only runs for a deployed release whose draft is the same
        one being reconciled.
        """
        if self.memory is None or job.get("status") != "deployed":
            return
        try:
            draft_id = int(job.get("draft_id"))
        except (TypeError, ValueError):
            return
        commit = str(job.get("verified_commit") or job.get("commit") or "").strip().lower()
        self._retire_contained_failures(draft_id, commit)

    def _retire_contained_failures(self, live_draft_id: int, released: str) -> None:
        """Retire failed attempts whose content this live release includes.

        An attempt that failed and was later re-applied by another approved
        change stays in the owner's list as a failure they cannot act on, while
        the site serves it. Retire it only when GitHub proves the released
        commit contains that attempt's commit; without that proof the failure
        stays exactly as it was.
        """
        if self.memory is None or not re.fullmatch(r"[0-9a-f]{40}", released):
            return
        attempts: dict[int, str] = {}
        for row in self.memory.list_drafts(limit=500):
            if (row.get("status") != "publish_failed"
                    or int(row.get("id") or 0) == live_draft_id
                    or str(row.get("kind") or "") not in {"merge", "rollback"}):
                continue
            approved = (row.get("meta") or {}).get("approved_release")
            commit = str(approved.get("commit") or "").strip().lower() if isinstance(approved, Mapping) else ""
            if re.fullmatch(r"[0-9a-f]{40}", commit):
                attempts[int(row["id"])] = commit
        if not attempts:
            return
        repository = self._github_repository()
        token = github_api_token(self.config, self._resolved_env())
        if not token:
            return
        for older_id, commit in attempts.items():
            comparison = self._github_json(
                f"https://api.github.com/repos/{repository}/compare/{commit}...{released}", token
            )
            merge_base = comparison.get("merge_base_commit") if isinstance(comparison, Mapping) else None
            merge_base_sha = str(merge_base.get("sha") or "") if isinstance(merge_base, Mapping) else ""
            if not comparison or comparison.get("status") != "ahead" or merge_base_sha != commit:
                continue
            self.memory.update_draft_status(older_id, "superseded")
            self.memory.record_action(
                "superseded", f"#{older_id}: its content is live in approved #{live_draft_id}"
            )

    def _sync_compiled_preview_draft(
        self,
        job: Mapping[str, Any],
        result: Mapping[str, Any] | None = None,
        *,
        error: str = "",
    ) -> None:
        """Publish asynchronous preview readiness back to its review draft.

        ``stage_build`` creates the draft before the compiled preview finishes.
        Without this reconciliation the owner-facing draft can remain marked
        ``building`` forever even though the exact runtime is ready (or can
        look reviewable after a failed build).  The deployment job remains the
        source of truth for the full check receipt; the draft stores the small
        status/candidate reference the workspace needs.
        """
        if self.memory is None or job.get("mode") != _COMPILED_PREVIEW:
            return
        try:
            draft_id = int(job.get("draft_id"))
        except (TypeError, ValueError):
            return
        draft = next(
            (
                item for item in self.memory.list_drafts(limit=200)
                if int(item.get("id") or 0) == draft_id
            ),
            None,
        )
        if not draft or draft.get("status") not in {"pending", "publishing", "publish_failed"}:
            return

        current_meta = dict(draft.get("meta") or {})
        preview = dict(current_meta.get("preview") or {})
        result = result or {}
        status = str(result.get("status") or "").strip().lower()
        preview.update({
            "job_id": str(job.get("id") or ""),
            "head_sha": str(result.get("commit") or job.get("commit") or preview.get("head_sha") or ""),
            "requires_build": status != "ready",
        })
        if status == "ready":
            preview.update({
                "status": "ready",
                "preview_url": self._with_preview_url(job).get("preview_url"),
                "deployment_mode": result.get("deployment_mode"),
            })
            preview.pop("error", None)
            title = str(draft.get("title") or "")
            for prefix in ("Preview preparing:", "Preview blocked:"):
                if title.startswith(prefix):
                    title = "Preview ready:" + title[len(prefix):]
                    break
        else:
            preview.update({
                "status": "blocked",
                "error": str(error or result.get("error") or "compiled preview failed")[:1_000],
            })
            title = str(draft.get("title") or "")
            if title.startswith("Preview preparing:"):
                title = "Preview blocked:" + title[len("Preview preparing:"):]

        current_meta["preview"] = preview
        current_meta["head_sha"] = preview.get("head_sha") or current_meta.get("head_sha") or ""
        self.memory.save_draft(
            title=title,
            body=str(draft.get("body") or ""),
            kind=str(draft.get("kind") or "merge"),
            meta=current_meta,
            draft_id=draft_id,
        )
        if current_meta.get("growth_initiative_id"):
            from .growth_candidates import wake_growth_pending

            wake_growth_pending(self.memory)

    def retry_release(self, draft_id: Any) -> dict[str, Any]:
        """Queue one more attempt for an approved change whose release failed.

        A failed release id is evidence, not a verdict: the pipeline never runs a
        terminal id again, so recovery means a new attempt for the same approved
        change. ``start`` resolves that to the exact commit to release and
        refuses if the site moved past it.
        """
        try:
            approval = int(draft_id)
        except (TypeError, ValueError) as exc:
            raise SourceDeploymentError("retrying a release needs the exact approval identity") from exc
        if approval < 1:
            raise SourceDeploymentError("retrying a release needs the exact approval identity")
        with self._lock:
            jobs = [
                job for job in self._jobs.values()
                if isinstance(job, Mapping)
                and job.get("mode") == _PRODUCTION
                and job.get("draft_id") == approval
            ]
            if not jobs:
                raise SourceDeploymentError("this change has no release attempt to retry")
            job = max(jobs, key=lambda item: str(item.get("created_at") or ""))
            if job.get("status") not in {"failed", "interrupted"}:
                raise SourceDeploymentError("only a failed release can be retried")
            commit = str(job.get("commit") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise SourceDeploymentError("the failed release has no exact source revision")
        if self.memory is not None:
            draft = self.memory.get_draft(approval)
            if isinstance(draft, Mapping) and draft.get("status") == "live":
                raise SourceDeploymentError("this change is already live")
        return self.start(
            {"mode": _PRODUCTION, "branch": "main", "commit": commit, "draft_id": approval, "retry": True},
            allow_production=True,
        )

    def _release_tip(self, approved: str, head: str) -> str:
        """The commit to release when main moved past the approved change.

        An approval merges its own change to main, and the platform's fleet sync
        then commits workflow bytes to the same branch. That sync decides
        nothing the owner sees, so the approved change is still contained in the
        tip and unchanged, and the release runs on the tip rather than asking
        the owner to re-apply a change that is already merged. Any other commit
        in between is a real edit: the site moved past what they approved, and
        this refuses instead of deploying a stale tree.
        """
        repository = self._github_repository()
        token = github_api_token(self.config, self._resolved_env())
        if not token:
            # Without the comparison there is no evidence that only the
            # platform's release material followed, and guessing is not a fix.
            raise self._main_moved_error()
        comparison = self._github_json(
            f"https://api.github.com/repos/{repository}/compare/{approved}...{head}", token
        )
        merge_base = comparison.get("merge_base_commit") if isinstance(comparison, Mapping) else None
        merge_base_sha = str(merge_base.get("sha") or "") if isinstance(merge_base, Mapping) else ""
        if not comparison or comparison.get("status") != "ahead" or merge_base_sha != approved:
            raise self._main_moved_error()
        files = comparison.get("files")
        if not isinstance(files, list) or not files or len(files) >= 300:
            raise self._main_moved_error()
        changed = [str(entry.get("filename") or "") for entry in files if isinstance(entry, Mapping)]
        from ..hands.repo_changes import is_release_material

        if len(changed) != len(files) or any(not is_release_material(name) for name in changed):
            raise self._main_moved_error()
        return head

    @staticmethod
    def _main_moved_error() -> SourceDeploymentError:
        return SourceDeploymentError(
            "the site changed after this change was approved; it must be re-applied before it can be released"
        )

    def _run_job(self, job_id: str, branch: str, requested_commit: str | None, mode: str) -> None:
        with self._lock:
            job = self._jobs[job_id]
            job.update({"status": "running", "phase": "building", "updated_at": _now()})
            self._persist()
        try:
            run_id = str(job.get("design_run_id") or "")
            if requested_commit and not re.fullmatch(r"[0-9a-f]{40}", requested_commit):
                raise SourceDeploymentError("requested source commit is invalid")
            # A job pins one exact commit and builds that tree. The branch may
            # have moved since the request—a later candidate, the platform's own
            # release-material commit, a release pointing preview at what is
            # live—and none of that makes the pinned tree unbuildable. Only a
            # retained design run is bound to a candidate that must still match.
            commit = requested_commit or self._head(branch)
            if run_id and str(self._retained_design_run(run_id, commit)["candidate_sha"]) != commit:
                raise SourceDeploymentError("the retained design run no longer points at this candidate")
            result = self._resume_build(job, branch, commit, mode) or self._build(job, branch, commit, mode)
            with self._lock:
                # The address is part of the finished job, not something a
                # reader re-derives: the draft sync, the status endpoint and the
                # workspace all hand out this one value.
                self._jobs[job_id] = self._with_preview_url({
                    **self._jobs[job_id], **result, "updated_at": _now(),
                })
                self._jobs[job_id].pop("error", None)
                self._persist()
            self._sync_compiled_preview_draft(self._jobs[job_id], result)
            if mode == _PRODUCTION:
                self._record_production_publish(self._jobs[job_id], result)
            else:
                # A finished preview is kept so its address can be served and
                # reopened, which is only safe while a bounded number exist.
                try:
                    self._prune_preview_worktrees()
                except Exception:  # noqa: BLE001 - a cache sweep never fails a build
                    pass
        except Exception as exc:  # noqa: BLE001 - persist a safe job failure
            self._fail_job(job_id, str(exc))
            self._sync_compiled_preview_draft(self._jobs[job_id], error=str(exc))

    def start(
        self,
        request: Mapping[str, Any] | None = None,
        *,
        allow_production: bool = False,
    ) -> dict[str, Any]:
        # Reservation, persistence and dispatch form one single-instance claim.
        with self._lock:
            return self._start_locked(request, allow_production=allow_production)

    def _start_locked(
        self,
        request: Mapping[str, Any] | None = None,
        *,
        allow_production: bool = False,
    ) -> dict[str, Any]:
        """Queue one exact revision.

        Production deployment is an application-level approval operation, not
        a mode a browser or route caller may request.  The workspace approval
        service is the only caller that passes ``allow_production=True``.
        """
        body = _mapping(request)
        branch = self._branch(body.get("branch"))
        requested_commit = str(body.get("commit") or body.get("sha") or "").strip().lower() or None
        mode = str(body.get("mode") or _COMPILED_PREVIEW).strip().lower()
        if mode not in {_COMPILED_PREVIEW, _PRODUCTION}:
            raise SourceDeploymentError("source deployment mode is invalid")
        if mode == _PRODUCTION and not allow_production:
            raise SourceDeploymentError("production deployment requires explicit owner approval")
        if mode == _PRODUCTION and not re.fullmatch(r"[0-9a-f]{40}", requested_commit or ""):
            raise SourceDeploymentError("production deployment requires an exact commit")
        if mode == _PRODUCTION and branch != "main":
            raise SourceDeploymentError("production release must reference the official main branch")
        if mode == _PRODUCTION:
            # An approved change merges to main and the platform's own fleet
            # sync may commit after it before the release runs. Releasing the
            # tip then is still releasing exactly what the owner approved.
            head = self._head(branch)
            if head != requested_commit:
                requested_commit = self._release_tip(requested_commit, head)
        draft_id = body.get("draft_id")
        publish = _mapping(body.get("publish"))
        design_run_id = str(body.get("design_run_id") or "")
        if design_run_id:
            if mode != _COMPILED_PREVIEW or draft_id is not None:
                raise SourceDeploymentError("retained design validation is a private preview, not an owner approval")
            run = self._retained_design_run(design_run_id, requested_commit or "")
            planning = _mapping(run.get("planning_json"))
            from ..core.payload_receipts import payload_revision_manifest
            payload_effects, payload_revision_set_hash = payload_revision_manifest(planning.get("payload_effects") or [])
            if not payload_effects or payload_revision_set_hash != planning.get("payload_revision_set_hash"):
                raise SourceDeploymentError("retained design has no exact canonical Payload revision receipts")
        else:
            payload_effects, payload_revision_set_hash = self._reviewed_payload_effects(draft_id, body)
        job_id = str(uuid.uuid4())
        if mode == _COMPILED_PREVIEW:
            # The origin names this tenant and this job and is signed over both,
            # so the service that answers it can resolve the request from the
            # Host alone. Minting it here proves the configuration works before
            # a build is queued; the value itself is derived from the identity.
            try:
                self._preview_origin_for(job_id)
            except preview_host.PreviewHostError as exc:
                raise SourceDeploymentError(f"compiled preview is not configured: {exc}") from exc
        with self._lock:
            for existing in self._jobs.values():
                if not isinstance(existing, Mapping):
                    continue
                if (
                    existing.get("branch") == branch
                    and existing.get("commit") == (requested_commit or existing.get("commit"))
                    and existing.get("mode") == mode
                    and existing.get("draft_id") == draft_id
                    and existing.get("design_run_id", "") == design_run_id
                    # The same source commit against different Payload revisions
                    # is a different preview: it renders different content.
                    and existing.get("payload_revision_set_hash", "") == payload_revision_set_hash
                    and existing.get("status") in (
                        # A preview's address is its identity, so a failed,
                        # interrupted or disk-retired attempt is rebuilt under the
                        # same address instead of being replaced by an address
                        # nobody has opened. "The next request rebuilds it" is
                        # this request.
                        {"queued", "running", "verifying", "ready", "deployed", "failed", "interrupted", "retired"}
                        if mode == _COMPILED_PREVIEW
                        # A release attempt is not an address: every retry is a
                        # new attempt with its own receipt.
                        else {"queued", "running", "verifying", "ready", "deployed"}
                    )
                ):
                    # ``ready`` only describes the build. An address whose
                    # process has exited is a failed preview, so the same deduped
                    # request restarts it rather than returning a dead one.
                    if existing.get("status") == "ready" and not self._runtime_alive(
                        str(existing.get("id") or "")
                    ):
                        self._restart_preview(existing)
                        return dict(existing)
                    if mode == _COMPILED_PREVIEW and existing.get("status") in {"failed", "interrupted", "retired"}:
                        # The address is this preview's identity, not one
                        # attempt's: a retry rebuilds the same identity so the
                        # tab the owner already has recovers in place.
                        return self._retry_preview(existing, branch, mode)
                    return dict(existing)
        job = {
            "id": job_id,
            "ok": True,
            "status": "queued",
            "branch": branch,
            "commit": requested_commit or "",
            "mode": mode,
            "created_at": _now(),
            "updated_at": _now(),
        }
        if draft_id is not None:
            job["draft_id"] = draft_id
        if design_run_id:
            job["design_run_id"] = design_run_id
        if payload_effects:
            job["payload_effects"] = payload_effects
            job["payload_revision_set_hash"] = payload_revision_set_hash
        for source_key, job_key in (
            ("summary", "publish_summary"),
            ("path", "publish_path"),
            ("parent_sha", "publish_parent_sha"),
            ("version_type", "publish_version_type"),
            ("commit_message", "publish_commit_message"),
        ):
            if publish.get(source_key) is not None:
                job[job_key] = str(publish.get(source_key) or "")[:8_000]
        if mode == _PRODUCTION:
            if draft_id is None:
                raise SourceDeploymentError("production release requires the exact approved decision identity")
            try:
                approval_id = int(draft_id)
            except (TypeError, ValueError) as exc:
                raise SourceDeploymentError("production release approval identity is invalid") from exc
            if approval_id < 1:
                raise SourceDeploymentError("production release approval identity is invalid")
            if self._head(branch) != requested_commit:
                raise SourceDeploymentError("approved source revision is no longer the exact main revision")
            if self._release_provider() == "github":
                self._require_github_release_lane(requested_commit)
                # The approval already merged this exact commit to main, and
                # that push is the deploy trigger. A retry asks the repository
                # to run the same commit again; nothing is queued here.
                if body.get("retry"):
                    self._dispatch_github_release(requested_commit)
                job.update({
                    "tenant_id": str(self.config.get("instance_name") or ""),
                    "provider": "github",
                    "status": "queued",
                    "phase": "awaiting_github_deploy",
                })
                self._jobs[job_id] = job
                self._persist()
                if self.memory is not None:
                    self.memory.update_draft_status(approval_id, "publishing")
                return dict(job)
            try:
                receipt = request_release(self.config, self.env, requested_commit, approval_id=approval_id)
                root = release_root(self.config)
            except ReleaseQueueError as exc:
                raise SourceDeploymentError(str(exc)) from exc
            job.update({
                "tenant_id": str(self.config.get("instance_name") or ""),
                "provider": "vps",
                "release_id": receipt["release_id"],
                "control_sha": receipt["control_sha"],
                "release_root": str(root),
                "status": "queued",
                "phase": "queued_on_vps",
            })
            self._jobs[job_id] = job
            self._persist()
            if self.memory is not None:
                self.memory.update_draft_status(approval_id, "publishing")
            return dict(job)
        with self._lock:
            self._jobs[job_id] = job
            self._persist()
        try:
            self._futures[job_id] = self._executor.submit(self._run_job, job_id, branch, requested_commit, mode)
        except Exception as exc:
            self._fail_job(job_id, str(exc))
            raise SourceDeploymentError("source deployment could not be dispatched") from exc
        return self.status(job_id)

    def ensure_design_preview(self, run: Mapping[str, Any]) -> dict[str, Any]:
        """Build once in the existing source-preview lane before browser gates."""
        job = self.start({"design_run_id": run["run_id"], "commit": run["candidate_sha"],
                          "branch": self.site.get("preview_branch") or "preview", "mode": _COMPILED_PREVIEW})
        future = self._futures.get(str(job["id"]))
        if future is not None:
            future.result(timeout=int(self.settings.get("build_timeout_seconds") or 1800) + 300)
        result = self.status(str(job["id"]))
        if result.get("status") != "ready" or result.get("commit") != run["candidate_sha"]:
            raise SourceDeploymentError(str(result.get("error") or "exact candidate preview did not become ready"))
        return result

    def status(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(str(job_id))
            if job is None:
                raise SourceDeploymentError("source deployment job not found")
            if job.get("mode") == _PRODUCTION:
                self._refresh_release_job(job)
            return self._with_preview_url(job)

    def _runtime_alive(self, job_id: str) -> bool:
        """Whether the process serving one job is still the one this service started.

        A preview is a real process on this host. It can die while the job record
        still says ``ready``: workerd exits, the machine drops it, or a restart
        leaves the durable record behind. The record must never outlive the
        process it describes, or the owner is handed an address that answers 409.
        """
        runtime = self._runtimes.get(str(job_id))
        if runtime is None:
            return False
        process, _worktree = runtime
        return process.poll() is None

    def _ready_preview(self, job_id: str) -> dict[str, Any]:
        """The exact built preview this address names, or a refusal.

        Only a build that finished can be served. A failed attempt has no tree
        of its own, so the address answers as failed until the owner's retry
        rebuilds the same identity.
        """
        with self._lock:
            job = self._jobs.get(str(job_id))
            if not isinstance(job, Mapping):
                raise SourceDeploymentError("compiled preview is not ready")
            if job.get("status") != "ready":
                raise SourceDeploymentError("compiled preview is not ready")
            return dict(job)

    def _preview_address(self, job_id: str) -> dict[str, Any]:
        """The job this address names, whatever state it is in."""
        with self._lock:
            job = self._jobs.get(str(job_id))
            if not isinstance(job, Mapping):
                raise SourceDeploymentError("this preview address does not name a build of this workspace")
            return dict(job)

    def _served_preview(self, job_id: str) -> dict[str, Any]:
        """The preview this address names, with the process behind it running.

        The address is the capability the owner holds, so serving it is how a
        preview comes back: from the tree that was built when it was handed out,
        and — when that tree is gone — by rebuilding that same address rather
        than asking the owner to find a button. One start at a time, so readers
        arriving together wait for one process instead of racing for a port.
        """
        job = self._preview_address(job_id)
        if str(job.get("status") or "") in {"queued", "running", "verifying"}:
            raise SourceDeploymentError("this preview is still being built")
        with self._runtime_start_lock:
            live = self._jobs.get(str(job_id))
            if self._runtime_alive(str(job_id)) and isinstance(live, Mapping):
                # Ready to forward: a running process is the answer, whatever
                # the stored status last said.
                return dict(live)
            if self._compiled_preview_tree(job) is not None:
                # A build that failed its own start is not retried on every
                # frame request: the reason is served until the window passes,
                # and the next attempt then starts the same tree again.
                failed_at = str(job.get("resume_failed_at") or "")
                if failed_at and _seconds_since(failed_at) < _PREVIEW_ADDRESS_RETRY_SECONDS:
                    raise SourceDeploymentError(
                        str(job.get("error") or "this preview did not start")
                    )
                try:
                    return self._resume_runtime(job)
                except SourceDeploymentError as exc:
                    with self._lock:
                        live = self._jobs.get(str(job_id))
                        if isinstance(live, dict):
                            live.update({"resume_failed_at": _now(), "error": str(exc)[:1_000]})
                            self._persist()
                    raise
            return self._rebuild_address(job)

    def _rebuild_address(self, job: Mapping[str, Any]) -> dict[str, Any]:
        """Rebuild a lost build for the address that names it, within a bound."""
        job_id = str(job.get("id") or "")
        reason = str(job.get("error") or "").strip()
        last = str(job.get("address_retry_at") or "")
        attempts = int(job.get("address_retries") or 0)
        if last and _seconds_since(last) < _PREVIEW_ADDRESS_RETRY_SECONDS:
            raise SourceDeploymentError(reason or "this preview is not available yet")
        if attempts >= _PREVIEW_ADDRESS_RETRIES:
            raise SourceDeploymentError(reason or "this preview could not be built")
        with self._lock:
            target = self._jobs.get(job_id)
            if not isinstance(target, dict):
                raise SourceDeploymentError("this preview address does not name a build of this workspace")
            target.update({"address_retries": attempts + 1, "address_retry_at": _now()})
            self._retry_preview(
                target,
                str(target.get("branch") or self.site.get("preview_branch") or "preview"),
                str(target.get("mode") or _COMPILED_PREVIEW),
            )
        raise SourceDeploymentError("this preview is being rebuilt from its last request")

    def _warm_preview(self, job: Mapping[str, Any]) -> None:
        """Start a kept preview while the reader is still rendering the page.

        The frame arrives a moment after the address does, so starting the
        process here means that request finds a server binding instead of
        waiting inside it.
        """
        job_id = str(job.get("id") or "")
        if not job_id or job.get("status") != "ready" or self._runtime_alive(job_id):
            return
        if self._compiled_preview_tree(job) is None:
            return
        with self._lock:
            warming = self._warming.get(job_id)
            if warming is not None and not warming.done():
                return
            self._warming[job_id] = self._warm_executor.submit(self._warm_runtime, job_id)

    def _warm_runtime(self, job_id: str) -> None:
        try:
            self._served_preview(job_id)
        except SourceDeploymentError:
            # The request that follows reports the failure with its context; a
            # warm start only ever removes waiting, it never decides an outcome.
            return

    def _resume_runtime(self, job: Mapping[str, Any]) -> dict[str, Any]:
        """Start the process for a build that is already on disk.

        This is the recovery path, not a rebuild: the compiled tree, its
        dependencies and its seeded content store are all still in the worktree,
        so the owner waits for a process to bind its port instead of for a
        fifteen-minute compile.
        """
        job_id = str(job.get("id") or "")
        worktree = self._compiled_preview_tree(job)
        commit = str(job.get("commit") or "").strip().lower()
        if worktree is None:
            raise SourceDeploymentError("compiled preview has no built tree to restart")
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise SourceDeploymentError("compiled preview has no exact source revision")
        preview_secret = self._preview_secret_from(worktree)
        if not preview_secret:
            raise SourceDeploymentError("compiled preview has no build secret to restart")
        head = self._run(["git", "rev-parse", "HEAD"], worktree, timeout=30).stdout.strip().lower()
        if head != commit:
            raise SourceDeploymentError("compiled preview tree is not the commit this address names")
        # A request waits for a process, not for a build: keep the bind bounded
        # so a broken tree answers quickly instead of hanging the frame.
        started = self._start_runtime(
            dict(job), worktree, head,
            preview_secret=preview_secret,
            start_timeout=_PREVIEW_RESUME_TIMEOUT_SECONDS,
            # A tree that was built is not a failed build: a process that will
            # not start keeps its compiled output for the next attempt instead
            # of throwing away the fifteen minutes it took.
            discard_on_failure=False,
        )
        with self._lock:
            live = self._jobs.get(job_id)
            if isinstance(live, dict):
                live.update({
                    "status": "ready",
                    "ok": True,
                    "updated_at": _now(),
                    **{key: value for key, value in started.items() if key != "status"},
                })
                live.pop("error", None)
                live.pop("resume_failed_at", None)
                self._persist()
                return dict(live)
        return {**job, **started}

    def _retry_preview(self, job: dict[str, Any], branch: str, mode: str) -> dict[str, Any]:
        """Rebuild one preview under the identity it already has.

        A preview's address names the reviewed tree, not one attempt at it. A
        failed attempt that is retried keeps its job id, its signed mount and
        its worktree, so the frame the owner is looking at serves the new build
        instead of being replaced by an address nobody has opened.
        """
        job_id = str(job.get("id") or "")
        commit = str(job.get("commit") or "").strip().lower()
        raw = str(job.get("worktree_path") or "").strip()
        worktree = Path(raw).expanduser().resolve() if raw else None
        job.update({
            "status": "queued",
            "ok": True,
            "phase": "queued",
            "resume": bool(worktree and (worktree / ".open-next").is_dir()),
            "updated_at": _now(),
        })
        job.pop("error", None)
        for stale in ("runtime_path", "preview_url", "runtime_port"):
            job.pop(stale, None)
        self._persist()
        self._futures[job_id] = self._executor.submit(self._run_job, job_id, branch, commit, mode)
        return self._with_preview_url(job)

    def _restart_preview(self, job: dict[str, Any]) -> None:
        """Queue the same reviewed commit again when its runtime is gone.

        The compiled worktree survives when only the runtime died, so the resume
        path restarts the exact build instead of paying for another compile; when
        the worktree is gone too, the normal build runs from the same commit.
        """
        job_id = str(job.get("id") or "")
        if not job_id:
            return
        running = self._futures.get(job_id)
        if running is not None and not running.done():
            return
        branch = str(job.get("branch") or self.site.get("preview_branch") or "preview")
        mode = str(job.get("mode") or _COMPILED_PREVIEW)
        commit = str(job.get("commit") or "").strip().lower()
        job.update({
            "status": "queued",
            "ok": True,
            "phase": "queued",
            "error": "the preview process stopped; restarting this exact build",
            "resume": bool(job.get("worktree_path")),
            "updated_at": _now(),
        })
        for stale_key in ("runtime_path", "preview_url", "runtime_port"):
            job.pop(stale_key, None)
        self._persist()
        self._futures[job_id] = self._executor.submit(self._run_job, job_id, branch, commit, mode)

    def _preview_origin_for(self, job_id: str) -> str:
        """The origin this exact preview is served at.

        The address is derived from the identity — this tenant, this job — and
        never stored as a fact of its own, so a retried or reloaded job has the
        address it always had without anything having to carry it forward.
        """
        return preview_host.origin(
            self.env, str(self.config.get("instance_name") or ""), str(job_id or ""),
        )

    def _with_preview_url(self, job: Mapping[str, Any]) -> dict[str, Any]:
        """Attach the address the workspace frames for this exact build.

        The origin is minted from the job's identity, so every reader — status,
        latest, the build result — hands out the same URL and no caller has to
        compose one from parts.
        """
        result = dict(job)
        job_id = str(result.get("id") or "")
        if not job_id or result.get("mode") != _COMPILED_PREVIEW:
            return result
        try:
            result["preview_origin"] = self._preview_origin_for(job_id)
        except preview_host.PreviewHostError:
            # Configuration is checked when a preview starts. A job without an
            # address must not take the whole status response down.
            result.pop("preview_origin", None)
            return result
        result["preview_url"] = result["preview_origin"] + "/"
        return result

    def latest_preview(self, branch: str | None = None, *, draft_id: int | None = None) -> dict[str, Any]:
        return self.latest(branch, mode=_COMPILED_PREVIEW, draft_id=draft_id)

    def preview_for_candidate(self, design_run_id: str, candidate_sha: str) -> dict[str, Any]:
        """Return an existing compiled-preview job for one exact candidate.

        Read-only: it never starts a build and never accepts a different commit.
        A retained candidate is viewable while its own validation is still
        running, so the owner is not asked to wait for a finished review before
        seeing what Ada produced.
        Prefer an available preview over a later unsuccessful compile of the
        same identity; otherwise report the latest compile's progress/failure.
        """
        run_id = str(design_run_id or "").strip()
        commit = str(candidate_sha or "").strip().lower()
        if not run_id or not re.fullmatch(r"[0-9a-f]{40}", commit):
            return {}
        with self._lock:
            matches = [
                dict(job) for job in self._jobs.values()
                if isinstance(job, Mapping)
                and job.get("mode") == _COMPILED_PREVIEW
                and str(job.get("design_run_id") or "") == run_id
                and str(job.get("commit") or "").lower() == commit
            ]
        if not matches:
            return {}
        return max(matches, key=lambda job: (job.get("status") == "ready", str(job.get("created_at") or "")))

    def for_draft(self, draft_id: int) -> dict[str, Any]:
        """The latest production receipt, independently of the review preview.

        This is the projection the workspace reads, so it must reflect the
        central VPS receipt: otherwise a successfully deployed approval keeps
        looking queued to the owner.
        """
        with self._lock:
            jobs = [j for j in self._jobs.values() if j.get("mode") == _PRODUCTION and j.get("draft_id") == draft_id]
            if not jobs:
                return {}
            job = max(jobs, key=lambda j: str(j.get("created_at") or ""))
            self._refresh_release_job(job)
            return dict(job)

    def reconcile_growth_delivery(self) -> list[dict[str, Any]]:
        """Explicit durable Growth-job hook; resume journal, never a release.

        Status/GET/receipt refresh do not call this method. A successful release
        remains deployed if journal recording fails, with a separate diagnostic.
        """
        if self.memory is None:
            raise SourceDeploymentError("Growth journal reconciliation requires tenant memory")
        from .growth_delivery import release_checkpoint

        context = {"memory": self.memory, "config": self.config, "env": self.env,
            "tenant_id": str(self.config.get("instance_name") or "")}
        drafts = {int(row["id"]): row for row in self.memory.list_drafts(limit=500)}
        with self._lock:
            jobs = [dict(row) for row in self._jobs.values() if row.get("mode") == _PRODUCTION]
        results = []
        for saved_job in jobs:
            draft = drafts.get(int(saved_job.get("draft_id") or 0))
            meta = (draft or {}).get("meta") or {}
            package = meta.get("growth_package") or {}
            if package.get("candidateType") != "source_code":
                continue
            initiative = next((row for row in self.memory.list_strategy_initiatives(limit=None)
                if int(row.get("draft_id") or 0) == int(draft["id"])), None)
            try:
                if initiative is None:
                    raise SourceDeploymentError("The released Growth initiative is missing")
                if package.get("tenant") != context["tenant_id"] or int(package.get("initiativeId") or 0) != int(initiative["id"]):
                    raise SourceDeploymentError("The released Growth scope does not match this tenant/work")
                receipt = self.status(str(saved_job["id"]))
                release_checkpoint(context, initiative, str(meta.get("review_package_hash") or ""), receipt)
                checkpoint = {"status": "recorded", "releaseId": receipt.get("release_id"),
                    "sourceSha": receipt.get("commit"), "executionStatus": receipt.get("status")}
                if receipt.get("status") == "deployed":
                    proof_path = release_root(self.config) / "runs" / context["tenant_id"] / str(receipt["release_id"]) / "browser-verification.json"
                    try:
                        proof = json.loads(proof_path.read_text(encoding="utf-8"))
                    except FileNotFoundError:
                        proof = None
                    if proof is None:
                        checkpoint["status"] = "acceptance_pending"
                    else:
                        checks = proof.get("technicalChecks") or []
                        if (proof.get("tenant") != context["tenant_id"] or proof.get("releaseId") != receipt["release_id"]
                            or proof.get("sourceSha") != receipt["commit"] or proof.get("packageHash") != meta.get("review_package_hash")
                            or proof.get("status") != "passed" or not proof.get("verifiedAt") or not checks
                            or any(not isinstance(check, Mapping) or check.get("status") != "passed" or not check.get("criterion") or not check.get("evidence") for check in checks)):
                            raise SourceDeploymentError("Source technical browser acceptance does not match the exact approved release")
                        self.memory.update_strategy_initiative(int(initiative["id"]), validation={
                            **(initiative.get("validation") or {}), "sourceTechnicalAcceptance": proof,
                        })
            except Exception as exc:
                checkpoint = {"status": "recording_pending", "error": type(exc).__name__,
                    "releaseId": saved_job.get("release_id"), "sourceSha": saved_job.get("commit")}
            with self._lock:
                self._jobs[str(saved_job["id"])]["growth_journal"] = checkpoint
                self._persist()
            results.append({"draftId": int(draft["id"]), **checkpoint})
        return results

    def latest_release(self) -> dict[str, Any]:
        """The most recently queued production release, by creation time.

        ``latest`` orders by last update, which can surface an older terminal
        release that happened to be refreshed later. The owner is asking about
        the newest release they approved, so order by when it was queued.
        """
        with self._lock:
            jobs = [dict(value) for value in self._jobs.values() if isinstance(value, Mapping) and value.get("mode") == _PRODUCTION]
            if not jobs:
                return {}
            job = max(jobs, key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")))
        self._refresh_release_job(job)
        return dict(job)

    def latest(
        self,
        branch: str | None = None,
        *,
        mode: str | None = None,
        draft_id: int | None = None,
    ) -> dict[str, Any]:
        """The preview a reader can actually open, optionally for one review.

        A reader asking for its draft's preview must not be handed another
        draft's newer one: the workspace frames the address only when it names
        the draft and revision it is showing, so a global "latest" made every
        second draft look unpreviewed and queued a build for one already built.

        Nor may it be handed a receipt that only records housekeeping. Pruning
        the oldest trees to free disk stamps the retired job as freshly updated,
        so "newest update wins" let a retired attempt outrank a build that was
        still on disk for the same review; the workspace then received a status
        it can never open, re-requested a build it already had, and disabled
        publication forever. A review's preview is the job that can be served,
        and when none can, the honest answer is that this review has no preview.
        """
        with self._lock:
            candidates = [
                value for value in self._jobs.values()
                if isinstance(value, Mapping) and (not branch or str(value.get("branch") or "") == branch)
                and (mode is None or value.get("mode") == mode)
                and (draft_id is None or str(value.get("draft_id")) == str(draft_id))
            ]
            serveable = [
                job for job in candidates
                if str(job.get("status") or "") != "retired"
                or self._compiled_preview_tree(job) is not None
            ]
            if not serveable:
                return {}
            job = max(serveable, key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""))
            result = self._with_preview_url(job)
        # A reader asking for a preview is asking for one it can open. Starting
        # the process here makes the frame's own request fast; the job stays
        # ``ready`` because the build it names is still on disk either way.
        self._warm_preview(job)
        return result

    def runtime(self, job_id: str, path: str, query: str = "", headers: Mapping[str, str] | None = None,
                *, method: str = "GET", body: bytes = b"",
                content_type: str = "") -> dict[str, Any]:
        """Proxy one authenticated browser request to an isolated preview.

        The address is the capability, and it outlives this process. A preview
        whose build succeeded comes back from its compiled tree when the
        process behind it stopped — a platform restart, a sibling preview, a
        dropped Worker — so a reader is never handed a dead address that only a
        rebuild could repair.

        The method and body are the browser's. A preview owns its origin, so its
        own POST endpoints — the assistant a design chats with, a form, a
        booking — are part of the page, and forwarding only GET made them answer
        405 in review while they worked live.
        """
        job = self._served_preview(job_id)
        port = int(job.get("runtime_port") or 0)
        raw_path = str(path or "")
        target = preview_runtime_url(
            port,
            raw_path,
            trailing=raw_path.endswith("/"),
        )
        if query:
            target = f"{target}?{query}"
        allowed = {"accept", "content-type", "cookie", "user-agent", *_PREVIEW_FLIGHT_REQUEST_HEADERS}
        request_headers = {
            key: value
            for key, value in (headers or {}).items()
            if key.lower() in allowed and value
        }
        verb = str(method or "GET").upper()
        if content_type and not any(key.lower() == "content-type" for key in request_headers):
            request_headers["Content-Type"] = content_type
        request = urllib.request.Request(
            target, headers=request_headers, method=verb, data=(body or None) if verb != "GET" else None,
        )
        try:
            response = urllib.request.build_opener(_BrowserOwnedRedirects()).open(request, timeout=60)
            with response:
                return {
                    "status": int(response.status),
                    "body": self._rewrite_runtime_assets(response.read(), response.headers.get("Content-Type", ""), job),
                    "content_type": response.headers.get("Content-Type", "application/octet-stream"),
                    "location": self._rewrite_runtime_location(response.headers.get("Location", ""), job),
                    "commit": str(job.get("commit") or ""),
                }
        except urllib.error.HTTPError as exc:
            return {
                "status": int(exc.code),
                "body": exc.read(),
                "content_type": exc.headers.get("Content-Type", "text/plain; charset=utf-8"),
                "location": self._rewrite_runtime_location(exc.headers.get("Location", ""), job) if exc.headers else "",
                "commit": str(job.get("commit") or ""),
            }
        except (OSError, urllib.error.URLError):
            # The process this service started can outlive the Worker inside it:
            # wrangler supervises workerd, and when workerd goes the port stops
            # answering while the parent still looks alive. The tree is what the
            # address actually needs, so start it once more and retry the one
            # request instead of handing the reader a dead address.
            job = self._restart_runtime(job_id)
            retry_target = preview_runtime_url(
                int(job.get("runtime_port") or 0),
                raw_path,
                trailing=raw_path.endswith("/"),
            )
            if query:
                retry_target = f"{retry_target}?{query}"
            retry = urllib.request.Request(
                retry_target, headers=request_headers, method=verb, data=(body or None) if verb != "GET" else None,
            )
            try:
                response = urllib.request.build_opener(_BrowserOwnedRedirects()).open(retry, timeout=60)
                with response:
                    return {
                        "status": int(response.status),
                        "body": self._rewrite_runtime_assets(response.read(), response.headers.get("Content-Type", ""), job),
                        "content_type": response.headers.get("Content-Type", "application/octet-stream"),
                        "location": self._rewrite_runtime_location(response.headers.get("Location", ""), job),
                        "commit": str(job.get("commit") or ""),
                    }
            except urllib.error.HTTPError as exc:
                return {
                    "status": int(exc.code),
                    "body": exc.read(),
                    "content_type": exc.headers.get("Content-Type", "text/plain; charset=utf-8"),
                    "location": self._rewrite_runtime_location(exc.headers.get("Location", ""), job) if exc.headers else "",
                    "commit": str(job.get("commit") or ""),
                }
            except (OSError, urllib.error.URLError) as exc:
                raise SourceDeploymentError(
                    f"compiled preview request failed after restarting its build: {str(exc)[:300]}"
                ) from exc

    def _restart_runtime(self, job_id: str) -> dict[str, Any]:
        """Replace a runtime that stopped answering, from the tree it was built on."""
        with self._runtime_start_lock:
            self._stop_runtime(str(job_id), discard_worktree=False)
            job = self._preview_address(str(job_id))
            if self._compiled_preview_tree(job) is None:
                raise SourceDeploymentError("compiled preview has no built tree to restart")
            return self._resume_runtime(job)

    @staticmethod
    def _rewrite_runtime_location(location: str, job: Mapping[str, Any]) -> str:
        """Pass a candidate redirect through untouched.

        A preview owns its origin, so a root-relative destination already lands
        on the preview that emitted it. Prepending a mount here is what sent the
        owner to an address that did not exist.
        """
        return str(location or "").strip()

    def close(self) -> None:
        """Stop queued preview work during tenant shutdown.

        Only the process stops. Its compiled worktree holds the build and the
        seeded content store, and a restarted API resumes that exact preview
        instead of compiling the site and importing its content again.
        """
        for job_id in list(self._runtimes):
            self._stop_runtime(job_id, discard_worktree=False)
        self._warm_executor.shutdown(wait=False, cancel_futures=True)
        self._executor.shutdown(wait=False, cancel_futures=True)
        shutil.rmtree(self._preview_home, ignore_errors=True)


__all__ = ["SourceDeploymentError", "SourceDeploymentService"]
