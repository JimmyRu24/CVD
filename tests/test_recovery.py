import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from cvd.history import History, HistoryError
from cvd.settings import Problem, Settings, SettingsStore
from cvd.storage import QueueDB, StorageProblem


@pytest.mark.parametrize("filename", ["queue.db", "history.db"])
@pytest.mark.parametrize("suffix", ["-wal", "-journal", "-shm"])
def test_missing_main_preserves_sidecars(data_root: Path, filename: str, suffix: str) -> None:
    data_root.mkdir(parents=True)
    path = data_root / filename
    side = data_root / (filename + suffix)
    side.write_bytes(b"untouched")
    if filename == "queue.db":
        db = QueueDB(path)
        try:
            with pytest.raises(StorageProblem, match="storage"):
                db.open()
        finally:
            db.close()
    else:
        with pytest.raises(HistoryError, match="storage"), History(path).connection(write=True):
            pytest.fail("orphaned journal accepted")
    assert side.read_bytes() == b"untouched" and not path.exists()


def test_settings_link(data_root: Path) -> None:
    data_root.mkdir(parents=True)
    other = data_root / "foreign"
    other.write_bytes(Settings().encode())
    path = data_root / "settings.json"
    path.hardlink_to(other)
    store = SettingsStore(path)
    store.load()
    assert store.problem == Problem.UNREADABLE


def test_queue_hardlink(data_root: Path) -> None:
    data_root.mkdir(parents=True)
    original = data_root / "other.db"
    db = QueueDB(original)
    db.open()
    db.close()
    path = data_root / "queue.db"
    path.hardlink_to(original)
    db = QueueDB(path)
    try:
        with pytest.raises(StorageProblem, match="storage"):
            db.open()
    finally:
        db.close()


def test_directory_not_corruption(data_root: Path) -> None:
    path = data_root / "history.db"
    path.mkdir(parents=True)
    with pytest.raises(HistoryError, match="storage"):
        History(path).page()


def test_cold_backup(data_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cvd.storage import backup_database

    data_root.mkdir(parents=True)
    db = data_root / "queue.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE sample (n INTEGER)")
        conn.execute("INSERT INTO sample VALUES (42)")
        conn.commit()
        assert not backup_database(db)
    original = {db.name: db.read_bytes()}
    for suffix in ("-wal", "-shm", "-journal"):
        side = data_root / (db.name + suffix)
        side.write_bytes(b"untouched")
        original[side.name] = side.read_bytes()
    assert backup_database(db)
    (folder,) = data_root.glob("backup-*")
    assert {f.name: f.read_bytes() for f in folder.iterdir()} == original

    def fail(*args: object) -> None:
        raise PermissionError

    monkeypatch.setattr("os.fsync", fail)
    assert not backup_database(db)
    assert {name: (data_root / name).read_bytes() for name in original} == original
    assert list(data_root.glob("backup-*")) == [folder]


@pytest.mark.parametrize("filename", ["queue.db", "history.db"])
def test_backup_ui(configured: Settings, data_root: Path, filename: str) -> None:
    import asyncio

    from cvd.tui import CvdApp
    from cvd.tui.history import HistoryPanel
    from cvd.tui.queue import QueuePanel

    path = data_root / filename
    raw = b"private-invalid-database"
    path.write_bytes(raw)

    async def run() -> None:
        app = CvdApp()
        async with app.run_test(size=(80, 24)) as pilot:
            if filename == "queue.db":
                assert app.queue_problem == "damaged"
                panel = app.screen.query_one(QueuePanel)
                assert panel.dialog == "problem"
                await pilot.press("b")
                assert panel.backup == "backup.done"
            else:
                await pilot.press("down", "down", "down", "down", "enter")
                page = app.screen.query_one(HistoryPanel)
                async with asyncio.timeout(3):
                    while page.reading:
                        await pilot.pause(0.02)
                assert page.error == "damaged"
                await pilot.press("b")
                assert page.note == "backup.done"

    asyncio.run(run())
    assert path.read_bytes() == raw
    (backup,) = data_root.glob("backup-*")
    assert (backup / filename).read_bytes() == raw


def test_outside_queue_recovery(
    configured: Settings, data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import socket

    from cvd.domain import Job, JobKind
    from cvd.media.checkpoint import receipt
    from cvd.media.models import Facts
    from cvd.media.recovery import Publication, recover_files
    from cvd.tui import CvdApp
    from cvd.tui.queue import QueuePanel

    folder = configured.download_directory
    assert folder
    root = folder / ".cvd-example"
    root.mkdir()
    source = root / "ready.mp4"
    source.write_bytes(b"finished")
    target = folder / "owner.mp4"
    target.write_bytes(b"owner")
    record = Publication(source, receipt(source), Job(JobKind.VIDEO_DOWNLOAD), Facts())
    record.record(target)
    assert record.marker and str(folder).encode() not in record.marker.read_bytes()
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("Unexpected DNS"))

    async def run() -> None:
        app = CvdApp()
        async with app.run_test(size=(26, 7)) as pilot:
            panel = app.screen.query_one(QueuePanel)
            assert panel.dialog == "recovered" and app.recovered == [source]
            await pilot.press("end")
            assert "mp4" in panel.render().plain
            await pilot.press("enter")
            assert len(app.screen_stack) == 1 and not app.session.active

    asyncio.run(run())
    assert recover_files() == ([source], "")
    assert target.read_bytes() == b"owner"
    target = folder / "finished.mp4"
    record.record(target)
    source.rename(target)
    assert recover_files() == ([], "")
    assert recover_files() == ([], "")
    db = History(data_root / "history.db")
    assert db.page().total == 1 and db.page().rows[0].uid == str(record.job.id)
    assert target.read_bytes() == b"finished"
    assert not list((data_root / "recovery").glob("*.cvd"))


def test_recovery_rejects_replaced_result(configured: Settings, data_root: Path) -> None:
    from cvd.domain import Job, JobKind
    from cvd.media.checkpoint import receipt
    from cvd.media.models import Facts
    from cvd.media.recovery import Publication, recover_files

    folder = configured.download_directory
    assert folder
    root = folder / ".cvd-example"
    root.mkdir()
    source = root / "ready.mp4"
    source.write_bytes(b"verified")
    target = folder / "movie.mp4"
    record = Publication(source, receipt(source), Job(JobKind.VIDEO_DOWNLOAD), Facts())
    record.record(target)
    source.write_bytes(b"changed!")
    assert recover_files() == ([], "")
    assert source.read_bytes() == b"changed!" and record.marker and record.marker.is_file()
    assert not (data_root / "history.db").exists()


@pytest.mark.parametrize("raw", [b"", b"broken", b'{"schema_version": 44}'])
def test_bad_backup_preserves_profile(
    data_root: Path, raw: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cvd import settings

    data_root.mkdir(parents=True)
    file = data_root / "settings.json"
    file.write_bytes(raw)
    store = SettingsStore(file)
    store.load()
    assert store.problem in (Problem.INVALID, Problem.NEWER)
    original = settings._write

    def damaged(path: Path, payload: bytes, suffix: str) -> Path:
        return original(path, b"wrong" if suffix == ".bak" else payload, suffix)

    monkeypatch.setattr(settings, "_write", damaged)
    with pytest.raises(settings.SaveError):
        store.save(Settings(), recover=True)
    assert file.read_bytes() == raw


def test_replaced_workspace_is_not_cleaned(tmp_path: Path) -> None:
    import time

    from cvd.media.files import workspace

    moved = tmp_path / "moved"
    with workspace(tmp_path) as root:
        (root / "primary.bin").write_bytes(b"partial")
        # Give Windows time to release the freshly created fixture. This only
        # arranges the swap, cleanup itself runs exactly once.
        deadline = time.monotonic() + 2
        while True:
            try:
                root.rename(moved)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.025)
        root.mkdir()
        (root / "primary.bin").write_bytes(b"foreign")
    assert (root / "primary.bin").read_bytes() == b"foreign"
    assert (moved / "primary.bin").read_bytes() == b"partial"


def test_recovered_wal_contains_committed_row(data_root: Path, tmp_path: Path) -> None:
    from cvd.storage import backup_database

    data_root.mkdir(parents=True)
    live = tmp_path / "history.db"
    with closing(sqlite3.connect(live)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE sample (n INTEGER)")
        conn.execute("INSERT INTO sample VALUES (77)")
        conn.commit()
        for suffix in ("", "-wal", "-shm"):
            name = live.name + suffix
            (data_root / name).write_bytes((tmp_path / name).read_bytes())
    db = data_root / live.name
    assert backup_database(db)
    (backup,) = data_root.glob("backup-*")
    with closing(sqlite3.connect(backup / live.name)) as recovered:
        assert recovered.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert recovered.execute("SELECT n FROM sample").fetchall() == [(77,)]


def test_undecided_output_is_not_published_or_deleted(tmp_path: Path) -> None:
    from cvd.media.checkpoint import Work, identity, receipt
    from cvd.media.models import Media, Stream
    from cvd.tui.archive import reconcile
    from cvd.tui.transfer import View

    root = tmp_path / ".cvd-shared"
    root.mkdir()
    track = root / "primary.bin"
    track.write_bytes(b"verified-input")
    output = root / "ready-unchecked.mp4"
    output.write_bytes(b"interrupted encode")
    media = Media("clip", "clip", None, "http", 1, (Stream(0, "1", "mp4", "avc", "aac"),))
    work = Work(
        root.name,
        identity(tmp_path, directory=True),
        identity(root, directory=True),
        media,
        "clip.mp4",
        (receipt(track),),
    )
    for _ in range(2):
        state: dict[str, object] = {"view": View.HELD}
        assert reconcile(tmp_path, state, work)
        assert state["view"] == View.HELD and not (tmp_path / work.target).exists()
        assert output.read_bytes() == b"interrupted encode"
    track.write_bytes(b"replaced-input")
    work.cleanup(tmp_path)
    assert track.read_bytes() == b"replaced-input" and output.exists()
