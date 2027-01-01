"""Exclusive Windows profile store. All SQLite calls run on one dedicated thread."""

import ctypes
import hashlib
import json
import os
import sqlite3
import stat
from contextlib import ExitStack, closing
from copy import deepcopy
from pathlib import Path
from typing import Any
from uuid import uuid4


class StorageProblem(Exception):
    pass


def regular_file(path: Path) -> bool:
    """Reject alternate names and reparse points before opening profile files."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise OSError
    return True


def database_files(path: Path) -> list[Path]:
    parts = []
    for suffix in ("", "-journal", "-wal", "-shm"):
        part = path.with_name(path.name + suffix)
        if regular_file(part):
            parts.append(part)
    if parts and parts[0] != path:
        raise OSError
    return parts


def _exclusive(name: str, flags: int) -> int:
    # Block writers and renames for the duration of a cold SQLite backup.
    if os.name != "nt":
        raise OSError
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    create.restype = ctypes.c_void_p
    handle = create(name, 0x80000000, 0, None, 3, 0x00200000, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise OSError
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        kernel.CloseHandle(ctypes.c_void_p(handle))
        raise


def backup_database(path: Path) -> bool:
    """Explicit byte-for-byte rescue, even when SQLite cannot parse the database."""
    try:
        parts = database_files(path)
        if not parts:
            return False
        with ExitStack() as stack:
            sources = [stack.enter_context(open(p, "rb", opener=_exclusive)) for p in parts]
            if parts != database_files(path):
                return False
            token = uuid4().hex
            staging = path.parent / (".backup-" + token)
            staging.mkdir()
            for part, source in zip(parts, sources, strict=True):
                target = staging / part.name
                digest = hashlib.sha256()
                with target.open("xb") as out:
                    while chunk := source.read(1024 * 1024):
                        out.write(chunk)
                        digest.update(chunk)
                    out.flush()
                    os.fsync(out.fileno())
                with target.open("rb") as copy:
                    if hashlib.file_digest(copy, "sha256").digest() != digest.digest():
                        return False
            if parts != database_files(path):
                return False
            staging.rename(path.parent / ("backup-" + token))
        return True
    except OSError:
        return False


class Blob(ctypes.Structure):
    _fields_ = (("size", ctypes.c_uint32), ("data", ctypes.c_void_p))


def protect(data: bytes, *, decrypt: bool = False) -> bytes:
    buf = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buf))
    out = Blob()
    crypt = ctypes.windll.crypt32
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(out)):
        raise StorageProblem("damaged")
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(out.data))


def pack(uid: str, value: dict[str, Any]) -> bytes:
    return protect(json.dumps([uid, value], ensure_ascii=False).encode())


def unpack(uid: str, raw: bytes) -> dict[str, Any]:
    stored, value = json.loads(protect(raw, decrypt=True))
    if stored != uid or not isinstance(value, dict):
        raise StorageProblem("damaged")
    return value


Rows = dict[str, dict[str, Any]]


class QueueDB:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.db: sqlite3.Connection | None = None
        self.isolated: set[str] = set()
        self._states: Rows = {}
        self._positions: dict[str, int] = {}
        self._backed_up = False

    def _before_write(self) -> None:
        """Retain a complete snapshot before any changes to a partly readable queue."""
        if not self.isolated or self._backed_up:
            return
        assert self.db
        folder = self.path.parent / ("backup-" + uuid4().hex)
        folder.mkdir()
        target = folder / self.path.name
        with closing(sqlite3.connect(target)) as backup:
            self.db.backup(backup)
            query = "SELECT id,position,state,work FROM jobs ORDER BY rowid"
            if backup.execute("PRAGMA quick_check").fetchall() != [("ok",)] or any(
                a != b for a, b in zip(self.db.execute(query), backup.execute(query), strict=True)
            ):
                raise StorageProblem("storage")
        self._backed_up = True

    def open(self) -> list[tuple[str, dict[str, Any], dict[str, Any] | None]]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            new = not database_files(self.path)
        except OSError as exc:
            raise StorageProblem("storage") from exc
        try:
            self.db = db = sqlite3.connect(self.path, timeout=0)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA locking_mode=EXCLUSIVE")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("BEGIN EXCLUSIVE")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version > 1:
                    raise StorageProblem("newer")
                if new and not version:
                    db.execute(
                        "CREATE TABLE jobs (id TEXT PRIMARY KEY, position INTEGER NOT NULL, "
                        "state BLOB NOT NULL, work BLOB)"
                    )
                    db.execute("PRAGMA user_version=1")
                elif version != 1:
                    raise StorageProblem("damaged")
                if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise StorageProblem("damaged")
                self._states.clear()
                self._positions.clear()
                self.isolated.clear()
                self._backed_up = False
                records = []
                for uid, position, state, work in db.execute(
                    "SELECT id,position,state,work FROM jobs ORDER BY position"
                ):
                    try:
                        if not isinstance(state, bytes) or (
                            work is not None and not isinstance(work, bytes)
                        ):
                            raise StorageProblem("damaged")
                        data = unpack(uid, state)
                        detail = unpack(uid, work) if work is not None else None
                    except (StorageProblem, ValueError, TypeError, RecursionError):
                        self.isolated.add(uid)
                        continue
                    self._states[uid] = deepcopy(data)
                    self._positions[uid] = position
                    records.append((uid, data, detail))
                return records
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 255
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise StorageProblem("busy") from exc
            if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_ERROR):
                raise StorageProblem("damaged") from exc
            raise StorageProblem("storage") from exc

    def save(self, rows: Rows) -> None:
        if not self.db:
            raise StorageProblem("storage")
        if self.isolated.intersection(rows):
            raise StorageProblem("storage")
        removed = self._states.keys() - rows.keys() - self.isolated
        positions = dict(zip(rows, range(len(rows)), strict=True))
        changed = {uid: state for uid, state in rows.items() if self._states.get(uid) != state}
        moved = [
            uid for uid in rows if uid not in changed and positions[uid] != self._positions[uid]
        ]
        if not removed and not moved and not changed:
            return
        self._before_write()
        with self.db as db:
            db.executemany("DELETE FROM jobs WHERE id=?", ((uid,) for uid in removed))
            db.executemany(
                "UPDATE jobs SET position=? WHERE id=?", ((positions[u], u) for u in moved)
            )
            for uid, state in changed.items():
                db.execute(
                    "INSERT INTO jobs(id,position,state) VALUES(?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET "
                    "position=excluded.position,state=excluded.state",
                    (uid, positions[uid], pack(uid, state)),
                )
        for uid in removed:
            del self._states[uid]
        self._states.update(deepcopy(changed))
        self._positions = positions

    def checkpoint(self, uid: str, work: dict[str, Any] | None) -> None:
        if not self.db or uid in self.isolated:
            raise StorageProblem("storage")
        self._before_write()
        with self.db as db:
            if (
                db.execute(
                    "UPDATE jobs SET work=? WHERE id=?", (pack(uid, work) if work else None, uid)
                ).rowcount
                != 1
            ):
                raise StorageProblem("storage")

    def close(self) -> None:
        if self.db:
            self.db.close()
            self.db = None
