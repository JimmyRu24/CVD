"""Receive one resource, tolerating bounded responses to an open-ended range."""

import hashlib
import importlib
import os
import re
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from http.client import RemoteDisconnected
from pathlib import Path
from typing import Any

from cvd.media.checkpoint import LocalProgress, check_identity, identity, read_prefix
from cvd.media.diagnostics import causes, classify
from cvd.media.files import require_space
from cvd.media.models import DownloadError, Failure, Point, Reason, Size, Stage, Update
from cvd.media.routing import Pacer

MAX_BLOCKS = 65536
OVERLAP = 1024 * 1024
DELAYS = (1.0, 2.0, 4.0)


@dataclass(frozen=True, slots=True)
class Block:
    end: int  # exclusive, or zero for an indeterminate first 200
    total: int
    etag: str
    endpoint: str
    modified: str
    representation: str


def _validate(
    response: Any,
    start: int,
    prior: Point | Block | None,
    *,
    refresh: bool = False,
    initial_range: bool = True,
) -> Block:
    headers = response.headers
    if headers.get("Content-Encoding", "identity").lower() != "identity":
        raise DownloadError(Reason.RESUME if prior else Reason.STREAM)
    raw = headers.get("Content-Length")
    if raw is not None and not re.fullmatch(r"[0-9]{1,19}", raw):
        raise DownloadError(Reason.RESUME)
    length = int(raw) if raw is not None else None
    endpoint = hashlib.sha256(response.url.encode()).hexdigest()
    tag = headers.get("ETag", "")
    if not re.fullmatch(r'"[!#-~]+"', tag):
        tag = ""
    modified = headers.get("Last-Modified", "")
    representation = headers.get("Repr-Digest", "")
    if len(modified) > 128 or len(representation) > 1024:
        raise DownloadError(Reason.RESUME)
    if response.status == 200 and not prior and not headers.get("Content-Range"):
        if length == 0:
            raise DownloadError(Reason.INCOMPLETE)
        return Block(
            length or 0,
            length or 0,
            tag if length and not initial_range else "",
            endpoint,
            modified,
            representation,
        )
    match = re.fullmatch(
        r"bytes ([0-9]{1,19})-([0-9]{1,19})/([0-9]{1,19})", headers.get("Content-Range", ""), re.I
    )
    if response.status != 206 or not match:
        raise DownloadError(
            Reason.RESUME if prior or response.status in (206, 416) else Reason.STREAM
        )
    first, last, total = map(int, match.groups())
    end = last + 1
    if first != start or not start < end <= total or (length is not None and length != end - start):
        raise DownloadError(Reason.RESUME)
    if end < total and not tag:
        raise DownloadError(Reason.RESUME if prior else Reason.UNVERIFIED_RANGE)
    if prior and (
        not tag
        or tag != prior.etag
        or total != prior.total
        or (endpoint != prior.endpoint and not refresh)
        or (prior.modified and modified != prior.modified)
        or (prior.representation and representation != prior.representation)
    ):
        raise DownloadError(Reason.RESUME)
    return Block(end, total, tag, endpoint, modified, representation)


@contextmanager
def _open(
    session: Any,
    fmt: dict[str, Any],
    start: int,
    prior: Point | Block | None,
    same_route: bool,
    *,
    refresh: bool = False,
    initial_range: bool = True,
    until: int | None = None,
) -> Iterator[tuple[Any, Block]]:
    request = importlib.import_module("yt_dlp.networking").Request
    headers = {
        k: v
        for k, v in (fmt.get("http_headers") or {}).items()
        if k.lower() not in ("range", "if-range", "accept-encoding")
    }
    headers["Accept-Encoding"] = "identity"
    if start or initial_range or prior:
        headers["Range"] = f"bytes={start}-" + (str(until - 1) if until else "")
    if prior and same_route and hashlib.sha256(fmt["url"].encode()).hexdigest() == prior.endpoint:
        headers["If-Range"] = prior.etag
    try:
        req = request(fmt["url"], headers=headers)
        req.extensions["timeout"] = 30
        response = session.urlopen(req)
    except Exception as exc:
        with suppress(Exception):
            close = getattr(getattr(exc, "response", exc), "close", None)
            if close:
                close()
        status = getattr(exc, "status", None)
        if status in (400, 412, 416) and (prior or status == 416):
            raise DownloadError(
                Reason.RESUME, detail=Failure(Reason.RESUME, status=status, offset=start)
            ) from exc
        raise
    try:
        try:
            block = _validate(response, start, prior, refresh=refresh, initial_range=initial_range)
            expected = fmt.get("filesize")
            if type(expected) is int and expected > 0:
                if block.total and block.total != expected:
                    raise DownloadError(Reason.RESUME if prior else Reason.INCOMPLETE)
                if not block.total:
                    block = replace(block, end=expected, total=expected)
        except DownloadError as exc:
            status = response.status
            exc.detail = Failure(
                exc.reason,
                status=status if type(status) is int and 100 <= status <= 599 else None,
                offset=start,
            )
            raise
        yield response, block
    finally:
        with suppress(Exception):
            response.close()


def _interrupted(exc: Exception) -> bool:
    failure = classify(exc, Reason.STREAM)
    if failure.status is not None:
        return False
    return failure.reason in (Reason.TIMEOUT, Reason.RESET, Reason.INCOMPLETE) or (
        failure.reason in (Reason.NETWORK, Reason.STREAM)
        and any(
            isinstance(item, (RemoteDisconnected, ConnectionAbortedError, BrokenPipeError))
            for item in causes(exc)
        )
    )


def transfer_http(
    session: Any,
    fmt: dict[str, Any],
    stage: Stage,
    path: Path,
    previous: Point | None,
    send: Callable[[Update], None],
    *,
    pacer: Pacer | None = None,
    same_route: bool = True,
    refresh: bool = False,
    initial_range: bool = True,
    retries: int = 0,
    budget: Callable[[int, int], int] | None = None,
    check: Callable[[], None] = lambda: None,
) -> None:
    start = previous.offset if previous else 0
    check()
    if previous:
        check_identity(path, previous)
        if not previous.etag or previous.complete or start >= previous.total:
            raise DownloadError(Reason.RESUME)
    elif path.exists() or path.is_symlink():
        raise DownloadError(Reason.RESUME)

    remaining = iter(DELAYS[:retries])

    def retry(error: Exception, pos: int, size: Size | None) -> None:
        if not _interrupted(error):
            raise error
        delay = next(remaining, None)
        if delay is None:
            raise error
        check()
        send(Update(stage, pos, size, resumable=bool(pos)))
        deadline = time.monotonic() + delay
        while (left := deadline - time.monotonic()) > 0:
            check()
            time.sleep(min(left, 0.05))
        check()
        # A long request plus the next read must not consume two watchdog intervals.
        send(Update(stage, pos, size, resumable=bool(pos)))

    digest = hashlib.sha256()
    with ExitStack() as handles, ExitStack() as initial_response:
        if previous:
            file = handles.enter_context(path.open("r+b"))
            read_prefix(file, previous, digest.update, check, LocalProgress(send))
            if digest.hexdigest() != previous.digest:
                raise DownloadError(Reason.RESUME)
            verified = os.fstat(file.fileno())
            check()
        while True:
            try:
                response, block = initial_response.enter_context(
                    _open(
                        session,
                        fmt,
                        start,
                        previous,
                        same_route,
                        refresh=refresh,
                        initial_range=initial_range,
                    )
                )
                if previous and block.endpoint != previous.endpoint:
                    # A URL change needs both the persisted media/track match and
                    # the original strong validator, plus a byte-for-byte overlap.
                    send(Update(stage, start, Size(previous.total), resumable=True))
                    last_overlap = time.monotonic()
                    pos = max(0, start - OVERLAP)
                    file.seek(pos)
                    count = 0
                    while pos < start:
                        check()
                        count += 1
                        if count > MAX_BLOCKS:
                            raise DownloadError(Reason.RESUME)
                        with _open(session, fmt, pos, block, False, until=start) as (
                            overlap,
                            piece,
                        ):
                            if piece.end > start:
                                raise DownloadError(Reason.RESUME)
                            while pos < piece.end:
                                check()
                                length = min(8192, piece.end - pos)
                                data = (
                                    pacer.read(overlap.read, length)
                                    if pacer
                                    else overlap.read(length)
                                )
                                if not data:
                                    raise DownloadError(Reason.INCOMPLETE)
                                if len(data) > length or file.read(len(data)) != data:
                                    raise DownloadError(Reason.RESUME)
                                pos += len(data)
                                if time.monotonic() - last_overlap >= 10:
                                    send(Update(stage, start, Size(previous.total), resumable=True))
                                    last_overlap = time.monotonic()
                            if overlap.read(1):
                                raise DownloadError(Reason.RESUME)
                break
            except Exception as exc:
                initial_response.close()
                retry(exc, start, Size(previous.total) if previous else None)
        total = block.total
        if total:
            require_space(path.parent, budget(total, start) if budget else total - start)
        if not previous:
            file = handles.enter_context(path.open("x+b"))
        st = os.fstat(file.fileno())
        if previous:
            check_identity(path, previous)
            if (st.st_size, st.st_mtime_ns, st.st_nlink) != (
                verified.st_size,
                verified.st_mtime_ns,
                1,
            ):
                raise DownloadError(Reason.RESUME)
            file.truncate(start)
        point = Point(
            path.name,
            st.st_dev,
            st.st_ino,
            start,
            digest.hexdigest(),
            total,
            block.etag,
            block.endpoint,
            modified=block.modified,
            representation=block.representation,
        )
        size = Size(total) if total else None
        send(Update(stage, start, size, point=point, resumable=bool(previous)))
        begin = last_sent = last_sync = time.monotonic()

        def checkpoint() -> Point:
            file.flush()
            os.fsync(file.fileno())
            return replace(
                point, offset=file.tell(), total=total or file.tell(), digest=digest.hexdigest()
            )

        def preserve() -> None:
            if (
                (point.etag or path.name == "sound.bin")
                and point.offset < file.tell()
                and (not total or file.tell() < total)
            ):
                saved = checkpoint()
                send(Update(stage, saved.offset, size, point=saved, resumable=bool(point.etag)))

        def consume(reply: Any, end: int) -> None:
            nonlocal point, last_sent, last_sync, digest
            initial = file.tell()
            before = digest.copy()
            while True:
                check()
                data = pacer.read(reply.read, 8192) if pacer else reply.read(8192)
                if not data:
                    break
                if end and file.tell() + len(data) > end:
                    # Revoke any in-flight checkpoint from this malformed block.
                    file.seek(initial)
                    file.truncate()
                    digest = before
                    point = checkpoint()
                    send(
                        Update(
                            stage,
                            initial,
                            size,
                            point=point,
                            resumable=bool(point.etag and initial),
                        )
                    )
                    raise DownloadError(Reason.STREAM)
                if file.write(data) != len(data):
                    raise DownloadError(Reason.SPACE)
                digest.update(data)
                pos = file.tell()
                now = time.monotonic()
                durable = None
                if (
                    (point.etag or path.name == "sound.bin")
                    and (point.offset == start or now - last_sync >= 0.7)
                    and (not total or pos < total)
                ):
                    point = checkpoint()
                    durable = point
                    last_sync = now
                if pos != total and (durable or now - last_sent >= 0.2 or last_sent == begin):
                    speed = (pos - start) / max(0.001, now - begin)
                    eta = (total - pos) / speed if total and speed else None
                    send(
                        Update(
                            stage,
                            pos,
                            size,
                            speed,
                            eta,
                            durable,
                            bool(point.etag and point.offset),
                        )
                    )
                    last_sent = now
            if file.tell() <= initial or (end and file.tell() != end):
                raise DownloadError(Reason.INCOMPLETE)

        try:
            count = 0
            while True:
                check()
                if count >= MAX_BLOCKS:
                    raise DownloadError(Reason.INCOMPLETE)
                count += 1
                try:
                    if count == 1:
                        with initial_response:
                            consume(response, block.end)
                    else:
                        pos = file.tell()
                        with _open(
                            session,
                            fmt,
                            pos,
                            block if pos else None,
                            True,
                            initial_range=initial_range,
                        ) as (reply, more):
                            if (
                                more.total != total
                                or more.endpoint != block.endpoint
                                or more.etag != block.etag
                            ):
                                raise DownloadError(Reason.RESUME)
                            consume(reply, more.end)
                except Exception as exc:
                    pos = file.tell()
                    if not _interrupted(exc) or (
                        pos and (not block.etag or not total or pos >= total)
                    ):
                        raise
                    if pos > point.offset:
                        point = checkpoint()
                        send(Update(stage, pos, size, point=point, resumable=True))
                    retry(exc, pos, size)
                    continue
                if file.tell() >= total:
                    break
            check()
        except Exception:
            preserve()
            raise
        pos = file.tell()
        point = replace(checkpoint(), total=pos, complete=True)
    if identity(path) != (point.device, point.inode):
        raise DownloadError(Reason.RESUME)
    send(Update(stage, pos, Size(pos), point=point))
