"""Keep application data and process working directories inside pytest's sandbox."""

import sys
from pathlib import Path

import pytest

from cvd.settings import Settings, SettingsStore


@pytest.fixture(autouse=True)
def data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / "Тестовый профиль"
    profile.mkdir()
    local = profile / "Локальные данные"
    monkeypatch.chdir(profile)
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("APPDATA", str(profile / "Roaming"))
    monkeypatch.setenv("XDG_DATA_HOME", str(local))
    monkeypatch.setenv("XDG_CACHE_HOME", str(profile / "cache"))
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.delenv("TEXTUAL", raising=False)
    monkeypatch.setenv("WIN_PD_OVERRIDE_DOWNLOADS", str(profile / "Загрузки"))

    def unavailable(*args: object) -> None:
        raise OSError

    monkeypatch.setattr("cvd.folders.choose_file", unavailable)
    monkeypatch.setattr("cvd.folders.choose_directory", lambda *_: pytest.fail("Unexpected picker"))
    if sys.platform == "darwin":
        return profile / "Library" / "Application Support" / "CVD"
    return local / "CVD"


@pytest.fixture
def configured(data_root: Path, tmp_path: Path) -> Settings:
    folder = tmp_path / "Мои файлы"
    folder.mkdir()
    prefs = Settings(download_directory=folder)
    store = SettingsStore(data_root / "settings.json")
    store.load()
    store.save(prefs)
    return prefs
