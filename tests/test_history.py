"""Isolated publication, pagination, trust boundary and retention checks."""

import asyncio
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from cvd import windows
from cvd.domain import Job, JobKind, JobState
from cvd.history import (
    PAGE,
    History,
    HistoryError,
    details,
    make_entry,
    open_entry,
    published,
)
from cvd.media.models import Facts, Media, Result
from cvd.settings import Language, Settings, SettingsStore, Theme
from cvd.tui import CvdApp
from cvd.tui.download import DownloadPanel
from cvd.tui.history import HistoryPanel, Mode
from cvd.tui.history_view import day_label


def sample(path: Path) -> Result:
    path.write_bytes(b"isolated test data")
    return Result(path, path.stat().st_size, Job(JobKind.VIDEO_DOWNLOAD, state=JobState.COMPLETED))


def test_publication(data_root: Path, tmp_path: Path) -> None:
    db = History(data_root / "history.db")
    assert not db.page().rows and not db.path.exists()
    result = sample(tmp_path / "[A] Ёлка_100%.mp4")
    facts = Facts(1280, 720, 29.97, 128, "h264", "aac")
    media = Media("abcdefghijk", "private08", None, "Youtube", None, ())
    assert not published(result, facts, media=media).history_error
    assert not published(result, facts, media=media).history_error
    (item,) = db.page("ёЛКА_100%").rows
    assert item.facts == facts and db.page("YOUTUBE").total == db.page("ВиДеО").total == 1
    assert details(item).url == "https://www.youtube.com/watch?v=abcdefghijk"
    assert details(item).result == result
    for secret in ("private08", "abcdefghijk"):
        assert secret.encode() not in db.path.read_bytes()
    db.remove(item.uid)
    published(result, facts, media=media)
    assert db.snapshot().count == 0
    other = sample(tmp_path / "[A] Ёлка_100% (1).mp4")
    published(other, facts, media=replace(media, source="Generic", identifier="private08"))
    assert not details(db.page().rows[0]).url
    snap = db.snapshot()
    last = sample(tmp_path / "fresh.mp4")
    published(last, facts)
    db.remove(snap)
    assert db.page().rows[0].name == "fresh.mp4" and db.page().total == 1
    for saved in (result, other, last):
        assert saved.path.read_bytes() == b"isolated test data"


def test_access(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "[bold]clip.mp4"
    item = make_entry(sample(path), Facts())
    opened = []
    monkeypatch.setattr(windows, "launch", lambda *args: opened.append(args))
    monkeypatch.setattr(windows, "open_directory", lambda path: opened.append(path))
    assert open_entry(item, False) and open_entry(item, True)
    stamp = path.stat()
    path.write_bytes(b"x" * stamp.st_size)
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert not open_entry(item, False)
    path.unlink()
    assert not open_entry(item, False) and open_entry(item, True)
    for forged in (
        replace(item, name="other.mp4"),
        replace(item, name="app.exe"),
        replace(item, proof=b"corrupt"),
        replace(item, uid=str(uuid4())),
    ):
        with pytest.raises(HistoryError):
            open_entry(forged, False)
    folder = tmp_path / "moved"
    folder.mkdir()
    moved = make_entry(sample(folder / "clip.mp4"), Facts())
    folder.rename(tmp_path / "offline")
    assert not details(moved).folder and not open_entry(moved, True)
    assert opened == [(path, False), tmp_path, tmp_path]


def test_busy_and_damaged(data_root: Path, tmp_path: Path) -> None:
    db = History(data_root / "history.db")
    result = sample(tmp_path / "result.mp4")
    db.append(make_entry(result, Facts()))
    with closing(sqlite3.connect(db.path)) as owner:
        owner.execute("BEGIN EXCLUSIVE")
        with pytest.raises(HistoryError, match="busy"):
            db.page()
        assert published(result, Facts()).history_error == "busy"
        owner.rollback()
        owner.execute("PRAGMA user_version=9")
    for problem in ("newer", "damaged"):
        if problem == "damaged":
            db.path.write_bytes(b"broken history")
        old = db.path.read_bytes()
        with pytest.raises(HistoryError, match=problem):
            db.page()
        assert published(result, Facts()).history_error == problem
        assert db.path.read_bytes() == old and result.path.is_file()
    blocked = History(result.path / "history.db")
    with pytest.raises(HistoryError):
        blocked.append(make_entry(result, Facts()))


def test_parallel_and_large(tmp_path: Path, data_root: Path) -> None:
    db = History(data_root / "history.db")
    row = make_entry(sample(tmp_path / "name.mp4"), Facts())
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(db.append, [replace(row, uid=str(uuid4())) for _ in range(12)]))
    assert db.page().total == 12
    db.remove(db.snapshot())
    names = [f"пример-{n:05d}.mp4" for n in range(10000)]
    names[3] = "  ЁЛКА [тест] (2) '50%_'.mp4"
    with db.connection(write=True) as conn:
        conn.executemany(
            "INSERT INTO results(uid,utc,name,kind,source,size,proof,video,audio,terms) "
            "VALUES(?,?,?,'video','web',1,x'00','','',?)",
            ((str(uuid4()), row.utc, name, name.casefold()) for name in names),
        )
    start = time.monotonic()
    page = db.page()
    assert page.total == 10000 and len(page.rows) == PAGE and page.rows[0].name == names[-1]
    assert db.page(cursor=9999).rows[-1].name == names[0]
    matches = [name for name in reversed(names) if "пример-0" in name]
    for cursor in (4900, 5100, 8200, 9998):
        found = db.page("пример-0", cursor=cursor, position=3)
        assert found.cursor == cursor and found.total == len(matches)
        assert [r.name for r in found.rows] == matches[found.start : found.start + PAGE]
    assert db.page("  ёЛкА [тест] (2) '50%_'").total == 1
    assert db.page("_").total == db.page("%").total == 1 and not db.page("xx").rows
    print("10k, first, last and four searches ms", round(1000 * (time.monotonic() - start), 1))


def test_days() -> None:
    today = date(2027, 1, 1)
    assert day_label(today, today) == "today"
    assert day_label(today - timedelta(days=1), today) == "yesterday"
    assert day_label(today - timedelta(days=2), today) == "30.12.2026"


@pytest.mark.parametrize(
    ("language", "theme"), [(Language.RU, Theme.SYSTEM), (Language.EN, Theme.BLACK)]
)
def test_history_ui(
    configured: Settings,
    data_root: Path,
    tmp_path: Path,
    language: Language,
    theme: Theme,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SettingsStore(data_root / "settings.json")
    store.load()
    store.save(replace(configured, language=language, theme=theme))
    if language == Language.RU:
        monkeypatch.setenv("NO_COLOR", "1")
    db = History(data_root / "history.db")
    media = Media("abcdefghijk", "title", None, "Youtube", None, ())
    files = [
        sample(tmp_path / (f"Track [{i}].mp4" if i else "Ёлка_100% [1].mp4")) for i in range(54)
    ]
    for f in files:
        db.append(
            make_entry(
                f, Facts(1280, 720, 30, 192, "h264", "aac"), media=media, utc=1700000000000000
            )
        )
    late = sample(tmp_path / "late.mp4")
    new = sample(tmp_path / "new.mp4")
    before = {f.path: f.path.read_bytes() for f in (*files, late, new)}
    copies: list[str] = []
    monkeypatch.setattr(windows, "clipboard", lambda url: copies.append(url))

    async def run() -> None:
        app = CvdApp()
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.press("end", "up", "up", "up", "enter")
            panel = app.screen.query_one(HistoryPanel)

            async def ready() -> None:
                await pilot.pause(0.05)
                if panel.pending:
                    await panel.pending
                await pilot.pause()

            await ready()
            assert (
                panel.page.total == 54
                and panel.current
                and panel.current.name == files[53].path.name
            )
            await pilot.press("end")
            await ready()
            assert panel.cursor == 53 and "Ёлка" in panel.body.render().plain
            await pilot.press("home")
            await ready()
            await pilot.press("pagedown")
            assert panel.cursor > 0
            active = panel.current.uid
            await asyncio.to_thread(db.append, await asyncio.to_thread(make_entry, late, Facts()))
            app.history_changed(late)
            await ready()
            assert panel.current.uid == active
            await pilot.press("slash", "q", "x", "r", "c")
            await ready()
            assert (
                panel.editor.value == "qxrc" and app.t("history.none") in panel.body.render().plain
            )
            panel.editor.value = "ёлКа_100%"
            await ready()
            assert panel.page.total == 1
            await pilot.press("enter", "enter")
            assert panel.detail and panel.detail.result.path == files[0].path
            assert panel.mode == Mode.DETAIL
            await pilot.press("down", "down", "enter")
            assert copies == ["https://www.youtube.com/watch?v=abcdefghijk"]

            def fail(text: str) -> str:
                raise OSError

            monkeypatch.setattr(windows, "clipboard", fail)
            await pilot.press("enter")
            assert panel.note == "history.clipboard"
            await pilot.press("down", "enter")
            download = app.screen.query_one(DownloadPanel)
            assert download.editor.value == copies[0] and not app.session.draft
            await pilot.press("escape")
            assert panel.editor.value == "ёлКа_100%" and panel.current.uid == str(files[0].job.id)
            await pilot.press("escape", "escape")
            await ready()
            assert panel.cursor == 54
            await pilot.press("delete", "enter")
            assert panel.current.uid == str(files[0].job.id)
            await pilot.press("delete", "down", "enter")
            await ready()
            assert panel.current.uid == str(files[1].job.id)
            await pilot.press("slash")
            panel.editor.value = "Track"
            await pilot.press("enter")
            await ready()
            await pilot.resize_terminal(26, 7)
            await pilot.press("c")
            assert panel.snapshot.count == 54 and panel.choice == 0
            assert "54" in panel.body.render().plain
            await asyncio.to_thread(db.append, await asyncio.to_thread(make_entry, new, Facts()))
            await pilot.press("down", "enter")
            await ready()
            assert not panel.current
            await pilot.press("escape")
            await ready()
            assert panel.page.total == 1 and panel.current and panel.current.name == new.path.name
            await pilot.press("enter")
            assert "history.copy" not in panel.actions()
            await pilot.press("escape", "escape")

    asyncio.run(run())
    assert before == {path: path.read_bytes() for path in before}


def test_busy_retry(configured: Settings, data_root: Path, tmp_path: Path) -> None:
    store = History(data_root / "history.db")
    store.append(make_entry(sample(tmp_path / "film.mp4"), Facts()))

    async def run() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            with closing(sqlite3.connect(store.path)) as lock:
                lock.execute("BEGIN EXCLUSIVE")
                await pilot.press("end", "up", "up", "up", "enter")
                panel = app.screen.query_one(HistoryPanel)
                assert panel.pending
                await panel.pending
                assert panel.error == "busy"
            await pilot.press("r")
            assert panel.pending
            await panel.pending
            assert not panel.error and panel.page.total == 1

    asyncio.run(run())


def test_history_permission_and_space(
    tmp_path: Path, data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "test 🎥\u200d🎤.mp4"
    result = sample(path)
    media = Media("abcdefghijk", "title", None, "Vimeo", None, ())
    db = History(data_root / "history.db")
    db.append(make_entry(result, Facts(), media=media))
    assert not details(db.page("VIMEO").rows[0]).url
    saved = db.path.read_bytes()
    for failure in (PermissionError(), sqlite3.OperationalError("disk is full")):

        def unavailable(*args: object, error: Exception = failure, **kwargs: object) -> None:
            raise error

        monkeypatch.setattr(sqlite3, "connect", unavailable)
        assert published(result, Facts()).history_error == "storage"
        with pytest.raises(HistoryError, match="storage"):
            db.page()
        assert db.path.read_bytes() == saved and path.read_bytes() == b"isolated test data"
