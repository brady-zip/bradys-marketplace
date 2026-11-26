#!/usr/bin/env python3
"""Apply the version-controlled mem0ai patches to the INSTALLED SDK.

Why this exists
---------------
mem0ai 2.0.14 scopes inferred writes by user/agent/run only. ``app_id`` — the
partition every mem0-brady writer sets — rides in metadata, and the SDK's
inference pipeline ignores it in two places:

* the prior-message transcript (``get_last_messages(session_scope)``) is keyed
  without app, so app B's extraction prompt is fed app A's conversation;
* the existing-memory candidate search drops app from its filters, so app B's
  extraction sees (and deduplicates against, and links entities to) app A's
  memories — the same fact stored in two apps lands in only the first.

Adding app metadata at the MCP boundary cannot fix that: the leak is beneath
the wrapper. The fix (``mem0ai-2.0.14-app-scoped-inference.patch``) is the
upstream-shaped change from a local checkout of mem0 ``v2.0.14`` — not
published to PyPI — so it is applied here, after install, to whichever
interpreter runs this script.

Why a patch + applier, not a wheel or a fork URL
------------------------------------------------
A one-off wheel on a developer machine leaves every rebuild and fresh install
uncovered. A git-URL dependency on a fork needs a published fork. A patch
against the EXACT pinned release, guarded by the SHA-256 of both the pristine
and the patched file, is reproducible from a clean checkout and fails loudly
(exit 1) if the pin and the patch ever drift — the install that calls this
then dies rather than shipping an unpatched SDK silently.

Run it with the interpreter whose site-packages holds mem0:

    <tool-venv>/bin/python patches/apply.py          # apply (idempotent)
    <tool-venv>/bin/python patches/apply.py --check  # verify only, no writes

Callers: stack/Dockerfile (the MCP service image) and scripts/setup.sh (the
host tool, when it installs the ``direct`` extra). A host in MCP mode has no
mem0 installed and does no inference, so it has nothing to patch — that case
exits 0 with a note rather than failing.

Stdlib only: it runs before anything else is guaranteed importable.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import importlib.util
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent

# One entry per patch. Bumping the mem0ai pin in pyproject.toml means rebasing
# each patch onto the new release and re-recording BOTH hashes — the pristine
# hash is what proves the patch is being applied to the file it was written
# against, not merely to one where its context lines happen to match.
PATCHES = [
    {
        "patch": "mem0ai-2.0.14-app-scoped-inference.patch",
        "distribution": "mem0ai",
        "version": "2.0.14",
        "package": "mem0",
        "target": "memory/main.py",
        "pristine_sha256": "7aa1a0026056abaea7b3a7653ea0d175a3a461d90b83a66c33c680fdac7cb46e",
        "patched_sha256": "cd45ce18b7eafd671c0eeafc9272627bbd52014406ecf3f7e485c56af55e3287",
    },
]


class PatchError(RuntimeError):
    pass


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hunks(patch_text: str) -> list[tuple[str, str]]:
    """Return (old, new) text blocks for each hunk of a single-file diff.

    Deliberately strict and minimal: context and removed lines form ``old``,
    context and added lines form ``new``. Line numbers in the ``@@`` header are
    ignored; each ``old`` block must instead occur EXACTLY once in the target,
    and the final SHA-256 check is the real guarantee of correctness.
    """
    hunks: list[tuple[list[str], list[str]]] = []
    for line in patch_text.splitlines(keepends=True):
        if line.startswith("@@"):
            hunks.append(([], []))
            continue
        if not hunks or line.startswith(("---", "+++", "\\")):
            continue
        old, new = hunks[-1]
        tag, body = line[:1], line[1:]
        if tag == " ":
            old.append(body)
            new.append(body)
        elif tag == "-":
            old.append(body)
        elif tag == "+":
            new.append(body)
        elif line.strip() == "":
            # A blank context line whose leading space an editor stripped.
            old.append("\n")
            new.append("\n")
        else:
            raise PatchError(f"unrecognised diff line: {line!r}")
    if not hunks:
        raise PatchError("patch has no hunks")
    return [("".join(o), "".join(n)) for o, n in hunks]


def _apply_text(source: str, patch_text: str) -> str:
    for index, (old, new) in enumerate(_hunks(patch_text), start=1):
        count = source.count(old)
        if count != 1:
            raise PatchError(f"hunk {index}: context found {count} times, expected exactly 1")
        source = source.replace(old, new, 1)
    return source


def _target_path(spec: dict) -> Path:
    found = importlib.util.find_spec(spec["package"])
    if found is None or not found.submodule_search_locations:
        raise PatchError(f"package {spec['package']!r} not importable from {sys.executable}")
    return Path(list(found.submodule_search_locations)[0]) / spec["target"]


def process(spec: dict, check_only: bool) -> str:
    """Apply (or verify) one patch. Returns a one-line status; raises PatchError."""
    installed = importlib.metadata.version(spec["distribution"])
    if installed != spec["version"]:
        raise PatchError(
            f"{spec['distribution']} {installed} is installed but {spec['patch']} targets "
            f"{spec['version']}: re-pin pyproject.toml or rebase the patch"
        )
    path = _target_path(spec)
    data = path.read_bytes()
    digest = _sha256(data)
    label = f"{spec['patch']} -> {path}"

    if digest == spec["patched_sha256"]:
        return f"already applied: {label}"
    if digest != spec["pristine_sha256"]:
        raise PatchError(
            f"{path} matches neither the pristine nor the patched hash (sha256 {digest}); "
            "it was modified by something else — reinstall mem0ai and re-run"
        )
    if check_only:
        raise PatchError(f"NOT applied: {label}")

    patched = _apply_text(data.decode("utf-8"), (HERE / spec["patch"]).read_text("utf-8")).encode("utf-8")
    if _sha256(patched) != spec["patched_sha256"]:
        raise PatchError(f"{label}: result hash {_sha256(patched)} != recorded patched hash")

    # Atomic replace so a killed install never leaves a half-written module.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".mem0-brady-patch-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(patched)
        os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return f"applied: {label}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="verify only; exit 1 if any patch is missing")
    args = parser.parse_args(argv)

    try:
        importlib.metadata.version("mem0ai")
    except importlib.metadata.PackageNotFoundError:
        print(f"mem0ai is not installed for {sys.executable}; nothing to patch (MCP-only install)")
        return 0

    failed = False
    for spec in PATCHES:
        try:
            print(process(spec, args.check))
        except (PatchError, OSError) as exc:
            print(f"mem0-brady SDK patch error: {exc}", file=sys.stderr)
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
