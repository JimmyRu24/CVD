"""Profile lock, non-destructive recovery and durable decisions."""

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path
from uuid import uuid4

import pytest

from cvd.history import History, details
from cvd.media.checkpoint import Work, check_folder, identity, receipt
from cvd.media.models import DownloadError, Media, Reason, Request, Stream
from cvd.settings import Language, Settings, Theme
from cvd.storage import QueueDB
from cvd.tui import CvdApp
from cvd.tui.archive import Archive, reconcile
from cvd.tui.queue import QueuePanel
from cvd.tui.session import Item
from cvd.tui.transfer import Intent, Transfer, View
from cvd.tui.widgets import Menu


def paused(app: CvdApp, folder: Path) -> Item:
    intent = Intent(180, 25, None, "mp4", False, False, True)
    request = Request("https://example.invalid/clip?token=private62")
    transfer = Transfer(request, folder, app.session.deliver, intent=intent)
    item = Item(transfer, View.PAUSED, title="clip", intent=intent)
    app.session.items[item.id] = item
    app.session.changed()
    return item


def test_second_tui(configured: Settings) -> None:
    folder = configured.download_directory
    assert folder

    async def run() -> None:
        first = CvdApp()
        async with first.run_test():
            item = paused(first, folder)
            other = paused(first, folder)
            assert first.session.archive and await first.session.archive.flush(first.session)
            second = CvdApp()
            async with second.run_test(size=(40, 12)):
                assert second.queue_problem == "busy" and not second.session.items
                assert second.screen.query_one(QueuePanel).dialog == "problem"
            assert first.session.items[item.id] is item
        again = CvdApp()
        async with again.run_test(size=(40, 12)) as pilot:
            menu = again.screen.query_one(Menu)
            assert again.focused is menu and menu.selected == 0
            assert again.session.pending == 2 and not again.session.active
            assert again.session.items[other.id].view == View.PAUSED
            assert again.session.items[item.id].view == View.PAUSED
            await pilot.press("down", "down", "down", "enter")
            assert again.screen.query_one(QueuePanel).dialog == "restore"
            await pilot.press("end", "enter")
            assert item.id in again.session.items and not again.session.active

    asyncio.run(run())


@pytest.mark.parametrize("problem", ["damaged", "newer"])
def test_unreadable(configured: Settings, data_root: Path, problem: str) -> None:
    db = data_root / "queue.db"
    if problem == "damaged":
        db.write_bytes(b"untouchable bytes")
    else:
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("PRAGMA user_version=9")
    original = db.read_bytes()

    async def run() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            assert app.queue_problem == problem
            await pilot.press("enter")
            assert app.queue_problem == problem and not app.session.items

    asyncio.run(run())
    assert db.read_bytes() == original


def test_save_error(configured: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = configured.download_directory
    assert folder

    def fail(*args: object) -> None:
        raise sqlite3.OperationalError("disk full")

    async def run() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            archive = app.session.archive
            assert archive
            item = paused(app, folder)
            assert await archive.flush(app.session)
            with monkeypatch.context() as patch:
                patch.setattr(archive.db, "save", fail)
                await pilot.press("q", "down", "enter")
                await pilot.pause()
                q = app.screen.query_one(QueuePanel)
                assert q.dialog == "save_error" and not q.confirm and not app.session.closing
                assert app.session.items[item.id] is item
            await pilot.press("down", "enter")
            assert app._exit_task
            await app._exit_task
            assert not archive.error

    asyncio.run(run())


def workspace(folder: Path) -> Work:
    root = folder / ".cvd-sample"
    root.mkdir()
    track = root / "primary.bin"
    track.write_bytes(b"video")
    media = Media("clip", "clip", None, "http", 1, (Stream(0, "1", "mp4", "avc", "aac"),))
    return Work(
        root.name,
        check_folder(folder),
        identity(root, directory=True),
        media,
        "clip.mp4",
        (receipt(track),),
    )


def test_device_and_ownership(tmp_path: Path) -> None:
    folder = tmp_path / "device"
    folder.mkdir()
    work = workspace(folder)
    moved = folder.rename(tmp_path / "offline")
    state: dict[str, object] = {"view": View.HELD}
    assert reconcile(folder, state, work)
    assert state["view"] == View.FAILED and state["reason"] == Reason.FOLDER
    moved.rename(folder)
    work.check(folder)
    root = folder / work.name
    original = root / "primary.bin"
    original.rename(root / "old")
    original.write_bytes(b"foreign")
    with pytest.raises(DownloadError):
        work.check(folder)
    work.cleanup(folder)
    assert original.read_bytes() == b"foreign"
    original.unlink()
    original.hardlink_to(root / "old")
    work.cleanup(folder)
    assert original.read_bytes() == b"video"
    foreign = folder / ".cvd-foreign"
    foreign.mkdir()
    other = foreign / "primary.bin"
    other.write_bytes(b"third party")
    replace(work, name=foreign.name, points=(receipt(other),)).cleanup(folder)
    assert other.read_bytes() == b"third party"


def test_reconcile_publication(tmp_path: Path) -> None:
    work = workspace(tmp_path)
    root = tmp_path / work.name
    ready = root / "ready-1.mp4"
    ready.write_bytes(b"verified")
    work = replace(work, ready=receipt(ready), publishing=work.target)
    state: dict[str, object] = {"view": View.HELD}
    assert reconcile(tmp_path, state, work) and state["view"] == View.COPY
    dest = ready.rename(tmp_path / work.target)
    assert not reconcile(tmp_path, state, work)
    assert dest.read_bytes() == b"verified" and not root.exists()


def test_compact_recovery_after_setup(
    configured: Settings, data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    folder = configured.download_directory
    assert folder
    prefs = data_root / "settings.json"

    async def run() -> None:
        first = CvdApp()
        async with first.run_test():
            item = paused(first, folder)
        await asyncio.to_thread(prefs.write_bytes, Settings(Language.EN, Theme.BLACK).encode())
        app = CvdApp()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("end", "enter", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.screen.query_one(Menu).has_focus
            await pilot.press("down", "down", "down", "enter")
            assert (
                app.language == Language.EN and app.screen.query_one(QueuePanel).dialog == "restore"
            )
            await pilot.resize_terminal(26, 7)
            await pilot.pause()
            assert app.t("resume.open") in app.screen.query_one(QueuePanel).render().plain
            await pilot.press("enter")
            q = app.screen.query_one(QueuePanel)
            assert q.current and q.current.id == item.id and "Paused" in q.render().plain
            assert not app.session.active and q.current.transfer.folder == folder

    asyncio.run(run())


@pytest.mark.parametrize("publication", [0, 1700000000000000])
def test_interrupted_publication(configured: Settings, data_root: Path, publication: int) -> None:
    folder = configured.download_directory
    assert folder
    work = workspace(folder)
    ready = folder / work.name / "ready-1.mp4"
    ready.write_bytes(b"verified")
    work = replace(work, ready=receipt(ready), publishing=work.target, publication=publication)
    uid = str(uuid4())
    queue = QueueDB(data_root / "queue.db")
    queue.open()
    queue.save(
        {
            uid: {
                "folder": str(folder),
                "view": View.HELD,
                "audio": False,
                "url": "https://example.invalid/?token=private08",
            }
        }
    )
    queue.checkpoint(uid, asdict(work))
    queue.close()
    dest = ready.rename(folder / work.target)
    history = History(data_root / "history.db")
    for attempt in range(3):
        archive = Archive(queue.path)
        try:
            assert not archive.load() and not archive.history_error
        finally:
            archive.db.close()
            archive.pool.shutdown()
        if publication and attempt < 2:
            (entry,) = history.page().rows
            assert entry.uid == uid and entry.utc == publication and not details(entry).url
            assert b"private08" not in history.path.read_bytes()
            if attempt == 1:
                history.remove(uid)
        else:
            assert history.page().total == 0
        assert dest.read_bytes() == b"verified"


@pytest.mark.parametrize("kind", ["blob", "fields", "checkpoint"])
def test_isolated_row_survives_changes(configured: Settings, data_root: Path, kind: str) -> None:
    from cvd.storage import pack

    db = data_root / "queue.db"
    folder = configured.download_directory
    assert folder

    async def run() -> None:
        app = CvdApp()
        async with app.run_test():
            a, b, c = (paused(app, folder) for _ in range(3))
            assert app.session.archive and await app.session.archive.flush(app.session)
        uid = str(b.id)
        with closing(sqlite3.connect(db)) as conn, conn:
            if kind == "checkpoint":
                conn.execute("UPDATE jobs SET work=? WHERE id=?", (b"", uid))
            else:
                bad = (
                    b"not a DPAPI record" if kind == "blob" else pack(uid, {"folder": str(folder)})
                )
                conn.execute("UPDATE jobs SET state=? WHERE id=?", (bad, uid))
            before = conn.execute("SELECT * FROM jobs ORDER BY position").fetchall()
        app = CvdApp()
        async with app.run_test() as pilot:
            assert not app.queue_problem and list(app.session.items) == [a.id, c.id]
            assert not app.session.active and app.session.archive
            assert app.session.archive.db.isolated == {uid}
            await pilot.press("down", "down", "down", "enter")
            assert app.t("queue.isolated", n=1) in app.screen.query_one(QueuePanel).render().plain
            app.session.items[a.id].title = "updated"
            assert await app.session.archive.flush(app.session)
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("SELECT * FROM jobs WHERE id=?", (uid,)).fetchone() == before[1]
            assert conn.execute("SELECT state FROM jobs WHERE id=?", (str(c.id),)).fetchone() == (
                before[2][2],
            )
        (saved,) = await asyncio.to_thread(lambda: list(data_root.glob("backup-*/queue.db")))
        with closing(sqlite3.connect(saved)) as conn:
            assert conn.execute("SELECT * FROM jobs ORDER BY position").fetchall() == before
        again = CvdApp()
        async with again.run_test():
            assert list(again.session.items) == [a.id, c.id]
            assert again.session.items[a.id].title == "updated"

    asyncio.run(run())
