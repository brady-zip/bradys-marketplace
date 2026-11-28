"""patches/apply.py: the hash guards are what make the SDK patch safe to ship.

No mem0 needed — these drive the applier's pure functions against the patch
file in the repo and synthetic targets, so they run in any test interpreter.
"""

import hashlib
import importlib.util
from pathlib import Path

import pytest

PATCH_DIR = Path(__file__).resolve().parents[2] / "patches"
_spec = importlib.util.spec_from_file_location("sdk_patch_apply", PATCH_DIR / "apply.py")
apply = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(apply)

SPEC = apply.PATCHES[0]


def _patch_text():
    return (PATCH_DIR / SPEC["patch"]).read_text("utf-8")


def test_every_listed_patch_file_exists():
    for spec in apply.PATCHES:
        assert (PATCH_DIR / spec["patch"]).is_file()


def test_hunk_with_ambiguous_context_is_refused():
    old, _ = apply._hunks(_patch_text())[0]
    with pytest.raises(apply.PatchError, match="found 2 times"):
        apply._apply_text(old + old, _patch_text())


def test_hunk_with_missing_context_is_refused():
    with pytest.raises(apply.PatchError, match="found 0 times"):
        apply._apply_text("def unrelated():\n    pass\n", _patch_text())


def _fake_install(tmp_path, monkeypatch, content: bytes, version="2.0.14"):
    target = tmp_path / "mem0" / "memory" / "main.py"
    target.parent.mkdir(parents=True)
    target.write_bytes(content)
    monkeypatch.setattr(apply, "_target_path", lambda spec: target)
    monkeypatch.setattr(apply.importlib.metadata, "version", lambda dist: version)
    return target


def test_version_drift_fails_before_touching_the_file(tmp_path, monkeypatch):
    target = _fake_install(tmp_path, monkeypatch, b"x", version="2.0.15")
    with pytest.raises(apply.PatchError, match="2.0.15 is installed"):
        apply.process(SPEC, check_only=False)
    assert target.read_bytes() == b"x"


def test_file_matching_neither_hash_is_left_alone(tmp_path, monkeypatch):
    target = _fake_install(tmp_path, monkeypatch, b"locally edited\n")
    with pytest.raises(apply.PatchError, match="neither the pristine nor the patched"):
        apply.process(SPEC, check_only=False)
    assert target.read_bytes() == b"locally edited\n"


def test_already_patched_file_is_recognised_by_hash(tmp_path, monkeypatch):
    # Any bytes with the patched digest stand in for the patched file: the
    # applier must decide from the hash alone and never rewrite.
    content = b"stand-in"
    monkeypatch.setitem(SPEC, "patched_sha256", hashlib.sha256(content).hexdigest())
    _fake_install(tmp_path, monkeypatch, content)
    assert apply.process(SPEC, check_only=True).startswith("already applied")
