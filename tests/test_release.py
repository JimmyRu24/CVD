"""Regression cases for the Windows release boundary."""

import hashlib
import importlib
import json
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def pack(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / "packaging"))
    return importlib.import_module("minimal")


@pytest.mark.parametrize("old", ["Minimal-RU.md", "Minimal-EN.md", "RELEASE-NOTES.md", "notices"])
def test_candidate_documents_are_not_stable(pack: ModuleType, old: str) -> None:
    docs = {}
    for key in ["Minimal-RU.md", "Minimal-EN.md", "RELEASE-NOTES.md", "notices"]:
        if key == "notices":
            line = "CVD 1.0.0 / Windows x64 / Minimal (external tools not bundled)"
        elif key == "RELEASE-NOTES.md":
            line = "# CVD 1.0.0 · Windows x64"
        else:
            line = "# CVD\n\n[EN](README-EN.md) · **Minimal 1.0.0** · Windows x64 · Notes"
        docs[key] = (line + "\n\nHistory 1.0.0-rc.7\n").encode()
    pack.check_documents(docs, "1.0.0")
    docs[old] = docs[old].replace(b"1.0.0", b"1.0.0-rc.7", 1)
    with pytest.raises(ValueError, match="Stale version"):
        pack.check_documents(docs, "1.0.0")


def test_no_arbitrary_executable(pack: ModuleType, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="completed build"):
        pack.verify_minimal(tmp_path, b"old binary")


@pytest.mark.parametrize("tamper", ["Minimal", "notices", "identity", "version", "inputs"])
def test_reject_stale_build(pack: ModuleType, tmp_path: Path, tamper: str) -> None:
    checks = importlib.import_module("release_checks")
    stage = tmp_path / "work/production"
    stage.mkdir(parents=True)
    for name in ("uv.lock", "LICENSE"):
        (tmp_path / name).touch()
    (tmp_path / "pyproject.toml").write_text('[project]\nversion="1.0.0"\nlicense="GPL-3.0-only"\n')
    inputs = checks.inputs(tmp_path)
    identity = json.dumps({"inputs": inputs}).encode()
    (stage / "CVD-BUILD.json").write_bytes(identity)
    receipt = {
        "identity": hashlib.sha256(identity).hexdigest(),
        "version": "1.0.0",
        "Minimal": hashlib.sha256(b"image").hexdigest(),
        "notices": hashlib.sha256(b"notes").hexdigest(),
    }
    if tamper == "inputs":
        (tmp_path / "uv.lock").write_text("different")
    else:
        receipt[tamper] = "stale"
    (stage / "verified.json").write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match="changed"):
        pack.verify_minimal(tmp_path, b"image", b"notes")


def test_release_follows_candidate(pack: ModuleType) -> None:
    windows_version = importlib.import_module("release_checks").windows_version
    assert (
        (1, 0, 0, 7)
        < windows_version("1.0.0-rc.8")
        < windows_version("1.0.0")
        < windows_version("1.0.1-alpha.1")
        < windows_version("1.0.1-beta.1")
        < windows_version("1.0.1-rc.1")
    )
    for invalid in ("1.0.0-rc.20000", "1.0.65536", "1.0.0-rc.0"):
        with pytest.raises(ValueError):
            windows_version(invalid)
