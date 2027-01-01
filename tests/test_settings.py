"""Storage, version handling, read-only operations and folder safety."""

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from cvd import folders
from cvd.settings import Language, Problem, SaveError, Settings, SettingsStore, Theme, decode
from cvd.tui.forms import path_rows
from cvd.tui.widgets import shorten


def test_atomic_unicode_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "профиль" / "settings.json"
    store = SettingsStore(path)
    assert store.load() == Settings() and store.problem is None
    assert not path.parent.exists()
    directory = tmp_path / "[bold] Видео 東京"
    prefs = Settings(Language.EN, Theme.BLACK, directory)
    calls = []
    original = Path.replace

    def inspect(source: Path, target: Path) -> Path:
        assert source.parent == target.parent and source != target
        assert target == path
        calls.append(decode(source.read_bytes()))
        return original(source, target)

    monkeypatch.setattr(Path, "replace", inspect)
    store.save(prefs)
    store.save(prefs)
    assert calls == [prefs] and not directory.exists()
    assert "Видео 東京".encode() in path.read_bytes()
    assert SettingsStore(path).load() == prefs
    assert json.loads(path.read_bytes()) == {
        "schema_version": 5,
        "encoder": "auto",
        "motion": "full",
        "record_history": True,
        "network": {"mode": "direct", "address": "", "rate": 0, "dns": "system"},
        "concurrent_downloads": 3,
        "setup_complete": True,
        "language": "en",
        "theme": "black",
        "download_directory": str(directory),
    }
    store.save(Settings())
    assert calls == [prefs, Settings()]
    assert not SettingsStore(path).load().setup_complete
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b" ",
        b"[",
        b"[]",
        b"null",
        b"\xff\x80",
        b"{}",
        b'{"schema_version":1,"schema_version":1}',
    ],
)
def test_invalid_file_is_preserved_byte_for_byte(raw: bytes, tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_bytes(raw)
    store = SettingsStore(path)
    assert store.load() == Settings() and store.problem is Problem.INVALID
    with pytest.raises(SaveError):
        store.save(Settings())
    assert path.read_bytes() == raw and [p for p in tmp_path.iterdir() if p.is_file()] == [path]
    store.save(Settings(), recover=True)
    (backup,) = tmp_path.glob("settings-*.bak")
    assert backup.read_bytes() == raw
    assert decode(path.read_bytes()) == Settings()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("language", "fr"),
        ("language", True),
        ("theme", ["black"]),
        ("theme", "blue"),
        ("schema_version", 0),
        ("schema_version", True),
        ("schema_version", 1.0),
        ("schema_version", "1"),
        ("download_directory", "relative"),
        ("download_directory", None),
        ("download_directory", "X:\\bad\x1b[31m"),
        ("download_directory", 42),
        ("setup_complete", False),
        ("setup_complete", 1),
        ("extra", "unknown"),
    ],
)
def test_bad_values_and_missing_fields(key: str, value: object, tmp_path: Path) -> None:
    data = json.loads(Settings(download_directory=tmp_path).encode())
    with pytest.raises(ValueError):
        decode(json.dumps({**data, key: value}).encode())
    if key in data:
        del data[key]
        with pytest.raises(ValueError):
            decode(json.dumps(data).encode())


def test_newer_version_and_external_changes(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    raw = b'{"schema_version":12,"future_data":"preserve"}'
    path.write_bytes(raw)
    store = SettingsStore(path)
    store.load()
    assert store.problem is Problem.NEWER
    with pytest.raises(SaveError):
        store.save(Settings())
    assert path.read_bytes() == raw
    path.write_bytes(Settings().encode())
    with pytest.raises(SaveError):
        store.save(Settings(), recover=True)
    assert not list(tmp_path.glob("*.bak"))
    assert path.read_bytes() == Settings().encode()


@pytest.mark.parametrize("fault", ["locked", "full", "no temp"])
def test_failed_commit_keeps_old_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    path = tmp_path / "settings.json"
    old = Settings(download_directory=tmp_path)
    path.write_bytes(old.encode())
    store = SettingsStore(path)
    store.load()

    def fail(*args: object, **kwargs: object) -> None:
        if fault == "full":
            raise OSError(28, "out of space")
        raise PermissionError("locked")

    if fault == "locked":
        monkeypatch.setattr(Path, "replace", fail)
    elif fault == "full":
        monkeypatch.setattr(os, "fsync", fail)
    else:
        monkeypatch.setattr("tempfile.NamedTemporaryFile", fail)
    with pytest.raises(SaveError):
        store.save(replace(old, language=Language.EN))
    assert path.read_bytes() == old.encode()
    assert [p for p in tmp_path.iterdir() if p.is_file()] == [path]


def test_unreadable_cannot_be_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "settings.json"
    path.write_bytes(b"untouched")
    store = SettingsStore(path)

    def denied(self: Path) -> bytes:
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", denied)
        store.load()
        assert store.problem is Problem.UNREADABLE
        with pytest.raises(SaveError):
            store.save(Settings(), recover=True)
    assert path.read_bytes() == b"untouched"


def test_relocated_downloads_and_safe_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moved = tmp_path / "Мой диск [blue]"
    monkeypatch.setattr(folders, "user_downloads_path", lambda: moved)
    target = folders.default_directory()
    assert target == moved / "CVD Downloaded files" and not moved.exists()
    folders.check_directory(target, create=True)
    original = target / "file.bin"
    original.write_bytes(b"keep")
    folders.check_directory(target)
    with pytest.raises(OSError):
        folders.check_directory(original, create=True)
    absent = target / "not here"
    with pytest.raises(OSError):
        folders.check_directory(absent)
    assert list(target.iterdir()) == [original] and original.read_bytes() == b"keep"


def test_shortening_and_wrapping_are_literal_and_lossless(tmp_path: Path) -> None:
    from textual.content import Content

    name = str(tmp_path / ("東京 [red] Видео " * 24) / "Movies")
    for width in (12, 24, 32, 48):
        shortened = shorten(name, width)
        assert Content(shortened).cell_length <= width and "…" in shortened
        assert name.endswith(shortened.split("…")[1])
        chunks = path_rows(name, width)
        assert "".join(chunks) == name
        assert all(Content(line).cell_length <= width for line in chunks)
    assert shorten("[red]", 5) == "[red]"


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing rules")
def test_real_windows_lock_allows_retry(tmp_path: Path) -> None:
    file = tmp_path / "settings.json"
    store = SettingsStore(file)
    store.load()
    store.save(Settings())
    new = Settings(download_directory=tmp_path)
    with file.open("rb") as reader, pytest.raises(SaveError):
        assert reader.read() == Settings().encode()
        store.save(new)
    assert file.read_bytes() == Settings().encode()
    assert not list(tmp_path.glob("settings-*.tmp"))
    store.save(new)
    assert decode(file.read_bytes()) == new


def test_legacy_and_limits(tmp_path: Path) -> None:
    prefs = Settings(download_directory=tmp_path)
    raw = json.loads(prefs.encode())
    del raw["concurrent_downloads"]
    legacy = json.dumps(raw).encode()
    file = tmp_path / "legacy.json"
    file.write_bytes(legacy)
    loaded = SettingsStore(file).load()
    assert loaded == prefs and loaded.setup_complete and loaded.concurrent_downloads == 3
    assert file.read_bytes() == legacy
    for n in (1, 10):
        assert decode(Settings(concurrent_downloads=n).encode()).concurrent_downloads == n
    for invalid in (True, "3", 0, 11, 2.1, None):
        raw["concurrent_downloads"] = invalid
        with pytest.raises(ValueError):
            decode(json.dumps(raw).encode())


def test_eye_schema_upgrade_and_validation() -> None:
    data = json.loads(Settings().encode())
    data.pop("encoder")
    data.pop("motion")
    data.pop("record_history")
    data["schema_version"] = 2
    assert decode(json.dumps(data).encode()) == Settings()
    for bad in (
        None,
        {},
        {"motion": "fast", "tracking": True, "glitch": True},
        {"motion": "full", "tracking": 1, "glitch": True},
    ):
        with pytest.raises(ValueError):
            decode(json.dumps({**data, "schema_version": 3, "eye": bad}).encode())
