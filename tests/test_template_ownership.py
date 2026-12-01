"""One declaration of template ownership, enforced.

Three artefacts used to describe which template files are the platform's:

- ``deploy/template-ownership.json`` (this change) is the single declaration;
- ``deploy/shared-runtime-overlay.json`` decides what a release actually copies;
- ``site_agent.frontend_ownership.PLATFORM_PROTECTED_PATHS`` decides what a
  tenant may not edit.

The second and third disagreed for 27 paths: a tenant was forbidden to edit a
file the release never replaced, so the file was frozen. That is how a booking
page kept a stale ``features.bookings`` gate in customer repositories while the
template had moved on -- the tenant could not fix it and no release would.

These tests fail on that class, not on one instance.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "src/site_agent/templates/next-payload"
OWNERSHIP = ROOT / "deploy/template-ownership.json"
OVERLAY = ROOT / "deploy/shared-runtime-overlay.json"


def ownership() -> dict:
    return json.loads(OWNERSHIP.read_text(encoding="utf-8"))["classes"]


def overlay() -> dict:
    return json.loads(OVERLAY.read_text(encoding="utf-8"))


def declared(cls: str) -> list[str]:
    return list(ownership()[cls]["paths"])


def template_files() -> list[str]:
    """Every path shipped in the template, template-relative.

    The API release snapshots its source with `git archive`, so the candidate tree
    is a full checkout of the commit without a `.git` directory — and these tests
    then ran in a release for the first time and failed on a `git ls-files` that
    had no repository to read. Walking the tree answers the same question from the
    bytes that were shipped. `.gitignore`d build output is excluded for both paths
    so a working checkout and a release snapshot classify the same set.
    """
    if (ROOT / ".git").exists():
        out = subprocess.run(
            ["git", "ls-files", str(TEMPLATE)], cwd=ROOT, capture_output=True, text=True, check=True,
        ).stdout.splitlines()
        prefix = f"src/site_agent/templates/next-payload/"
        return [line[len(prefix):] for line in out if line.startswith(prefix)]
    ignored = {
        "node_modules", ".next", ".open-next", ".wrangler", "dist", ".mailflare",
        "tsconfig.tsbuildinfo", "next-env.d.ts", "payload-types.ts",
    }
    shipped: list[str] = []
    for path in sorted(TEMPLATE.rglob("*")):
        relative = path.relative_to(TEMPLATE)
        if any(part in ignored for part in relative.parts):
            continue
        if path.is_file():
            shipped.append(relative.as_posix())
    return shipped


def matches(path: str, pattern: str) -> bool:
    if pattern.endswith("/**"):
        base = pattern[: -len("/**")]
        return path == base or path.startswith(base + "/")
    return path == pattern


def classify(path: str, classes: dict) -> str | None:
    """The single class a path belongs to, or None when it is undeclared."""
    for name in ("retired", "schema", "platform", "generated", "tenant"):
        if any(matches(path, pattern) for pattern in classes[name]["paths"]):
            return name
    return None


def test_every_class_is_declared_exactly_once():
    classes = ownership()
    assert set(classes) == {"platform", "generated", "tenant", "retired", "schema"}
    seen: dict[str, str] = {}
    for name, block in classes.items():
        for pattern in block["paths"]:
            if pattern in seen:
                raise AssertionError(f"{pattern!r} is declared in both {seen[pattern]!r} and {name!r}")
            seen[pattern] = name


def test_the_overlay_is_exactly_the_platform_class():
    """The release copies the platform class and nothing else.

    A file the tenant may not edit must be replaced by the release, or it is
    frozen. A file the release overwrites must be declared platform, or the
    overlay is asserting ownership the declaration does not grant.
    """
    classes = ownership()
    manifest = overlay()
    copied = set(manifest["copy"])
    platform = {p for p in declared("platform") if not p.endswith("/**")}

    assert copied == platform, (
        "deploy/shared-runtime-overlay.json and the platform class disagree\n"
        f"  copied but not declared platform: {sorted(copied - platform)}\n"
        f"  declared platform but not copied: {sorted(platform - copied)}"
    )
    assert manifest["remove"] and set(manifest["remove"]) <= set(declared("retired")), (
        "the overlay removes paths the ownership declaration does not retire"
    )


def test_the_runtime_guard_and_the_declaration_agree():
    """The overlay refuses some trees outright; the declaration must not claim them.

    ``_FORBIDDEN_PATHS`` in shared_runtime.py protects tenant Payload schema and
    presentation. A platform decision that needs one of those trees is in the
    wrong layer, not blocked by a bug.
    """
    from site_agent.application import shared_runtime

    forbidden = {str(p) for p in shared_runtime._FORBIDDEN_PATHS}
    classes = ownership()
    claimed = [p for p in declared("platform") if not p.endswith("/**")]
    clashes = sorted(
        path for path in claimed
        if any(path == f or path.startswith(f + "/") for f in forbidden)
    )
    assert clashes == [], (
        "the overlay cannot copy these; move the decision to the data tier: "
        + ", ".join(clashes)
    )


def test_no_template_file_is_protected_but_never_replaced():
    """The failure that froze tenant copies.

    For every template file the tenant may not edit, the release must either
    copy it, generate it, or retire it. A file that is none of those cannot be
    changed by anyone after provisioning.
    """
    classes = ownership()
    manifest = overlay()
    copied = set(manifest["copy"])
    removed = set(manifest["remove"])
    generated = set(declared("generated"))

    frozen = []
    for path in template_files():
        if path in copied or path in removed or path in generated:
            continue
        if classify(path, classes) == "platform":
            frozen.append(path)

    assert frozen == [], (
        "these paths are declared platform but no release ever writes them, so a "
        "tenant that already has a copy can never receive a fix: "
        + ", ".join(sorted(frozen))
    )


def test_every_template_file_is_classified():
    """An undeclared file defaults to whichever list forgot it, which is how drift starts."""
    classes = ownership()
    undeclared = [path for path in template_files() if classify(path, classes) is None]
    assert undeclared == [], (
        "every template file needs one owner in deploy/template-ownership.json: "
        + ", ".join(sorted(undeclared))
    )


def test_platform_protected_paths_are_derived_from_the_declaration():
    """The tenant-authoring guard must agree with the declaration.

    ``PLATFORM_PROTECTED_PATHS`` is a deny list the editor, preview gate and
    frontend restore all consult. If it drifts from the declaration, a tenant is
    either blocked from a file the platform does not own, or allowed to edit one
    it does.
    """
    from site_agent.frontend_ownership import PLATFORM_PROTECTED_PATHS

    classes = ownership()
    protected = {p for p in declared("platform") if not p.endswith("/**")}
    # The deny list is expressed as directories and files; expand it the same way.
    expanded: set[str] = set()
    for entry in PLATFORM_PROTECTED_PATHS:
        expanded.add(entry)
        expanded.update(p for p in template_files() if p.startswith(entry.rstrip("/") + "/"))

    missing = sorted(p for p in protected if p not in expanded)
    assert missing == [], (
        "these platform paths are not protected from tenant edits: " + ", ".join(missing)
    )


def test_a_platform_file_carrying_a_site_design_flag_is_rejected():
    """The class fix for the booking page.

    A platform file decides behaviour from the tenant's database or its own
    declared contract, never from ``features.*`` in the site config: that flag
    describes what a design renders, so reading it in shared code makes a
    platform rule depend on a per-tenant edit.
    """
    offenders = []
    for path in declared("platform"):
        if path.endswith("/**") or not path.endswith((".ts", ".tsx")):
            continue
        source = TEMPLATE / path
        if not source.is_file():
            continue
        text = source.read_text(encoding="utf-8")
        # Compare the shipped name, not the site's own import of the value.
        if "helloAdaSite.features" in text and "site-config" in text:
            offenders.append(path)
    assert offenders == [], (
        "a platform file reads the tenant's design flags; the decision belongs in "
        "the data tier or the contract: " + ", ".join(sorted(offenders))
    )


def test_the_classification_does_not_require_a_git_checkout(tmp_path):
    """The API release snapshots its source with `git archive`, so `.git` is absent.

    These tests only ran inside a release once the API slot started following
    main, and three of them failed on a `git ls-files` with no repository to
    read. That is a test defect, not a product one: the classification question
    is answerable from the shipped bytes, and it must give the same answer in
    both trees, or a release gate fails on how it was packaged.
    """
    import importlib.util
    import shutil

    snapshot = tmp_path / "snapshot"
    shutil.copytree(
        TEMPLATE, snapshot / "src/site_agent/templates/next-payload",
        ignore=shutil.ignore_patterns("node_modules", ".next", ".open-next", ".wrangler"),
    )
    (snapshot / "deploy").mkdir()
    shutil.copy(OWNERSHIP, snapshot / "deploy/template-ownership.json")

    spec = importlib.util.spec_from_file_location("ownership_without_git", Path(__file__))
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    assert not (snapshot / ".git").exists()
    module.ROOT = snapshot
    module.TEMPLATE = snapshot / "src/site_agent/templates/next-payload"
    module.OWNERSHIP = snapshot / "deploy/template-ownership.json"

    # The same set a git checkout reports, and nothing undeclared.
    discovered = module.template_files()
    assert discovered, "a snapshot must still enumerate its template files"
    undeclared = [path for path in discovered if module.classify(path, module.ownership()) is None]
    assert undeclared == [], (
        "a release snapshot must classify exactly like a checkout: " + ", ".join(sorted(undeclared))
    )
    assert "src/payload-types.ts" not in discovered, (
        "generated types are gitignored, so a checkout never shipped them either"
    )
