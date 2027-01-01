import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from cvd.errors import StorageError
from cvd.logging_setup import application_log
from cvd.paths import AppPaths


def test_data_paths_and_idempotent_creation(data_root: Path) -> None:
    paths = AppPaths.discover()
    assert paths.root == data_root
    assert paths.logs == data_root / "logs"
    assert paths.cache == data_root / "cache"
    assert paths.settings == data_root / "settings.json"
    assert paths.history == data_root / "history.db"
    assert not paths.root.exists()

    paths.ensure_directories()
    assert paths.logs.is_dir() and paths.cache.is_dir()
    assert not paths.settings.exists() and not paths.history.exists()
    document = paths.cache / "Тестовый файл.txt"
    document.write_text("данные", encoding="utf-8")
    paths.ensure_directories()
    assert document.read_text(encoding="utf-8") == "данные"


def test_platformdirs_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    def locate(name: str, *, appauthor: bool, roaming: bool) -> Path:
        assert name == "CVD" and appauthor is False and roaming is False
        return tmp_path / "Данные" / name

    monkeypatch.setattr("cvd.paths.user_data_path", locate)
    assert AppPaths.discover().root == tmp_path / "Данные" / "CVD"


def test_reject_relative_data_directory() -> None:
    with pytest.raises(StorageError):
        AppPaths(Path("CVD"))
    assert not Path("CVD").exists()


def test_directory_conflict_preserves_file(data_root: Path) -> None:
    data_root.parent.mkdir(parents=True)
    data_root.write_bytes(b"untouched")
    with pytest.raises(StorageError):
        AppPaths.discover().ensure_directories()
    assert data_root.read_bytes() == b"untouched"


def test_log_rotation_and_cleanup(data_root: Path) -> None:
    paths = AppPaths(data_root)
    paths.ensure_directories()
    root_handlers = logging.getLogger().handlers.copy()
    with application_log(paths.logs) as log:
        (handler,) = log.handlers
        assert isinstance(handler, RotatingFileHandler)
        assert handler.maxBytes == 1024 * 1024 and handler.backupCount == 3
        handler.maxBytes = 80
        for number in range(6):
            log.info("Проверка ротации журнала %d", number)
    assert not log.handlers
    assert logging.getLogger().handlers == root_handlers
    assert {file.name for file in paths.logs.iterdir()} == {
        "cvd.log",
        "cvd.log.1",
        "cvd.log.2",
        "cvd.log.3",
    }
    assert "журнала 5" in (paths.logs / "cvd.log").read_text(encoding="utf-8")
    assert "журнала 4" in (paths.logs / "cvd.log.1").read_text(encoding="utf-8")
    (paths.logs / "cvd.log").rename(paths.logs / "closed.log")


def test_log_open_failure_is_safe(tmp_path: Path) -> None:
    (tmp_path / "cvd.log").mkdir()
    with pytest.raises(StorageError), application_log(tmp_path):
        pytest.fail("A directory cannot be opened for logging")


def test_log_write_failure_does_not_dump_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_rollover() -> None:
        raise OSError("private diagnostic")

    with application_log(tmp_path) as log:
        (handler,) = log.handlers
        assert isinstance(handler, RotatingFileHandler)
        log.info("initial event")
        handler.maxBytes = 1
        monkeypatch.setattr(handler, "doRollover", fail_rollover)
        with pytest.raises(StorageError):
            log.info("private message")
    assert capsys.readouterr().err == ""
    assert "private" not in (tmp_path / "cvd.log").read_text(encoding="utf-8")
