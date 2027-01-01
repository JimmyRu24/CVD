"""Published media only. No queue access, input URLs or widget dependencies."""

import ctypes
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from cvd import windows
from cvd.domain import Job, JobKind, JobState
from cvd.i18n import tr
from cvd.media.checkpoint import check_folder, receipt
from cvd.media.ffmpeg import CONTAINERS
from cvd.media.local import local_path
from cvd.media.models import DownloadError, Facts, Media, Platform, Result
from cvd.paths import AppPaths
from cvd.settings import Language
from cvd.storage import database_files, pack, unpack

PAGE = 40
OPERATIONS = frozenset(
    ("video", "audio", "video_format", "audio_format", "extract", "compress", "resolution", "fps")
)
PLATFORMS = frozenset(p.value for p in Platform)
VIDEO_ID = re.compile("[A-Za-z0-9_-]{11}")


class HistoryError(Exception):
    """Only a fixed translation key may cross the UI boundary."""


@dataclass(frozen=True, slots=True)
class Entry:
    uid: str
    utc: int
    name: str
    kind: str
    source: str
    size: int
    facts: Facts
    proof: bytes

    @property
    def local(self) -> datetime:
        return datetime.fromtimestamp(self.utc / 1_000_000, UTC).astimezone()

    @property
    def ext(self) -> str:
        return Path(self.name).suffix[1:].upper()

    def terms(self) -> str:
        parts = [self.name, self.ext, self.kind]
        for lang in Language:
            parts.extend((tr(lang, "title." + self.kind), tr(lang, "history." + self.source)))
            if self.source == "local":
                parts.append(tr(lang, "title.converter"))
        return "\n".join(parts).casefold()

    def fields(self) -> list[object]:
        return [self.utc, self.name, self.kind, self.source, self.size, *astuple(self.facts)]


@dataclass(frozen=True, slots=True)
class Page:
    rows: tuple[Entry, ...] = ()
    total: int = 0
    start: int = 0
    cursor: int = 0


@dataclass(frozen=True, slots=True)
class Snapshot:
    count: int
    last: int


@dataclass(frozen=True, slots=True)
class Detail:
    result: Result
    identity: windows.FileStamp
    digest: str
    url: str
    folder: bool
    available: bool


def directory_ok(path: Path) -> bool:
    try:
        if os.name == "nt" and (
            len(path.drive) != 2
            or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 5, 6)
        ):
            return False
        check_folder(path)
        return True
    except (DownloadError, OSError):
        return False


def details(entry: Entry) -> Detail:
    try:
        meta = unpack("history:" + entry.uid, entry.proof)
        path = local_path(meta["path"])
        if (
            entry.fields() != meta["fields"]
            or path.name != entry.name
            or entry.ext.lower() not in CONTAINERS
        ):
            raise ValueError
        raw = meta["identity"]
        stamp = (raw[0], raw[1], raw[2], raw[3])
        identifier = meta["youtube"]
        url = ""
        if identifier:
            if (
                entry.kind not in ("video", "audio")
                or entry.source != "youtube"
                or not VIDEO_ID.fullmatch(identifier)
            ):
                raise ValueError
            url = "https://www.youtube.com/watch?v=" + identifier
        kind = {"video": JobKind.VIDEO_DOWNLOAD, "audio": JobKind.AUDIO_DOWNLOAD}.get(
            entry.kind, JobKind.CONVERSION
        )
        result = Result(path, entry.size, Job(kind, UUID(entry.uid), JobState.COMPLETED))
        folder = directory_ok(path.parent)
        available = folder and windows.stamp(result) == stamp
        return Detail(result, stamp, meta["digest"], url, folder, available)
    except Exception as exc:
        raise HistoryError("damaged") from exc


def open_entry(entry: Entry, folder: bool) -> bool:
    detail = details(entry)
    path = detail.result.path
    if folder:
        if detail.folder:
            windows.open_directory(path.parent)
        return detail.folder
    if detail.available:
        try:
            if receipt(path).digest == detail.digest:
                return windows.open_result(detail.result, detail.identity, folder)
        except (DownloadError, OSError):
            pass
    return False


def make_entry(
    result: Result,
    facts: Facts,
    operation: str = "",
    media: Media | None = None,
    digest: str = "",
    utc: int = 0,
) -> Entry:
    uid = str(result.job.id)
    stamp = windows.stamp(result)
    if result.job.state != JobState.COMPLETED or not stamp:
        raise HistoryError("write")
    source = "local"
    identifier = ""
    if result.job.kind != JobKind.CONVERSION:
        operation = "audio" if result.job.kind == JobKind.AUDIO_DOWNLOAD else "video"
        source = "web"
        if media and not media.direct and media.source.casefold() in PLATFORMS:
            source = media.source.casefold()
            if source == "youtube" and VIDEO_ID.fullmatch(media.identifier):
                identifier = media.identifier
    if operation not in OPERATIONS:
        raise HistoryError("write")
    row = Entry(
        uid,
        utc or time.time_ns() // 1000,
        result.path.name,
        operation,
        source,
        result.size,
        facts,
        b"",
    )
    proof = pack(
        "history:" + uid,
        {
            "fields": row.fields(),
            "path": str(result.path),
            "identity": stamp,
            "digest": digest or receipt(result.path).digest,
            "youtube": identifier,
        },
    )
    return replace(row, proof=proof)


_SCHEMA = (
    """CREATE TABLE results(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT NOT NULL UNIQUE,
        utc INTEGER NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, source TEXT NOT NULL,
        size INTEGER NOT NULL, width INTEGER, height INTEGER, fps REAL, kbps INTEGER,
        video TEXT NOT NULL, audio TEXT NOT NULL, proof BLOB NOT NULL, terms TEXT NOT NULL)""",
    "CREATE INDEX recent ON results(utc DESC,seq DESC)",
    "CREATE TABLE removed(uid TEXT PRIMARY KEY) WITHOUT ROWID",
    "PRAGMA user_version=1",
)
_COLS = "uid,utc,name,kind,source,size,width,height,fps,kbps,video,audio,proof"


def decode(row: sqlite3.Row | tuple[Any, ...]) -> Entry:
    try:
        item = Entry(row[0], row[1], row[2], row[3], row[4], row[5], Facts(*row[6:12]), row[12])
        if (
            str(UUID(item.uid)) != item.uid
            or item.kind not in OPERATIONS
            or item.source not in PLATFORMS | {"web", "local"}
            or not 0 < item.size < 2**63
            or not 0 < item.utc < 253402214400000000
            or Path(item.name).name != item.name
            or len(item.name) > 255
            or not item.name.replace("\u200d", "").replace("\u200c", "").isprintable()
            or item.ext.lower() not in CONTAINERS
            or any(v is not None and not 0 < v < 10**9 for v in row[6:10])
            or not all(
                isinstance(s, str) and len(s) <= 64 and (not s or s.isprintable())
                for s in row[10:12]
            )
        ):
            raise ValueError
        return item
    except Exception as exc:
        raise HistoryError("damaged") from exc


class History:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            self.exists()
            if write:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=0.4)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version > 1:
                    raise HistoryError("newer")
                if version < 0:
                    raise HistoryError("damaged")
                if not version:
                    if not write or db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                        raise HistoryError("damaged")
                    for statement in _SCHEMA:
                        db.execute(statement)
                yield db
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 255
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise HistoryError("busy") from exc
            if code in (sqlite3.SQLITE_ERROR, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                raise HistoryError("damaged") from exc
            raise HistoryError("storage") from exc
        except OSError as exc:
            raise HistoryError("storage") from exc

    def append(self, row: Entry) -> None:
        fields = (row.uid, *row.fields(), row.proof)
        decode(fields)
        values = (*fields, row.terms(), row.uid)
        with self.connection(write=True) as db:
            db.execute(
                f"INSERT INTO results({_COLS},terms) "
                "SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,? WHERE NOT EXISTS "
                "(SELECT 1 FROM removed WHERE uid=?) ON CONFLICT(uid) DO NOTHING",
                values,
            )

    def exists(self) -> bool:
        try:
            return bool(database_files(self.path))
        except OSError as exc:
            raise HistoryError("storage") from exc

    def page(self, query: str = "", cursor: int = 0, focus: str = "", position: int = 0) -> Page:
        if not self.exists():
            return Page()
        where = "instr(terms,?)>0" if query else "1"
        args = (query.casefold(),) if query else ()
        with self.connection() as db:
            count = db.execute(f"SELECT count(*) FROM results WHERE {where}", args).fetchone()[0]
            if not count:
                return Page()
            if focus:
                key = db.execute(
                    f"SELECT utc,seq FROM results WHERE uid=? AND {where}", (focus, *args)
                ).fetchone()
                if key:
                    cursor = db.execute(
                        f"SELECT count(*) FROM results WHERE {where} AND (utc,seq)>(?,?)",
                        (*args, *key),
                    ).fetchone()[0]
            cursor = min(max(0, cursor), count - 1)
            start = max(0, min(cursor - position, count - PAGE))
            # Visit the nearest end of the ordered index for deep pages.
            tail = max(0, count - start - PAGE)
            order = "ASC" if tail < start else "DESC"
            rows = db.execute(
                f"SELECT {_COLS} FROM results WHERE {where} "
                f"ORDER BY utc {order},seq {order} LIMIT ? OFFSET ?",
                (*args, PAGE, min(start, tail)),
            )
            entries = tuple(decode(r) for r in rows)
            return Page(entries[::-1] if tail < start else entries, count, start, cursor)

    def snapshot(self) -> Snapshot:
        if not self.exists():
            return Snapshot(0, 0)
        with self.connection() as db:
            return Snapshot(
                *db.execute("SELECT count(*),coalesce(max(seq),0) FROM results").fetchone()
            )

    def remove(self, selection: str | Snapshot) -> None:
        clause, arg = (
            ("uid=?", selection) if isinstance(selection, str) else ("seq<=?", selection.last)
        )
        with self.connection(write=True) as db:
            db.execute(
                f"INSERT OR IGNORE INTO removed SELECT uid FROM results WHERE {clause}", (arg,)
            )
            db.execute(f"DELETE FROM results WHERE {clause}", (arg,))


def published(
    result: Result,
    facts: Facts,
    *,
    operation: str = "",
    media: Media | None = None,
    digest: str = "",
    utc: int = 0,
) -> Result:
    """Best effort after atomic publication. Never turn a saved file into a failed job."""
    from cvd.settings import SettingsStore

    try:
        paths = AppPaths.discover()
        preferences = SettingsStore(paths.settings)
        prefs = preferences.load()
        if preferences.problem:
            return replace(result, history_error="write")
        if not prefs.record_history:
            return result
        row = make_entry(result, facts, operation, media, digest, utc)
        History(paths.history).append(row)
        return result
    except Exception as exc:
        return replace(result, history_error=str(exc) if isinstance(exc, HistoryError) else "write")
