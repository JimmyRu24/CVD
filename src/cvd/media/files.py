"""Windows-safe filenames and publication on the same volume."""

import errno
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Lock

from cvd.media.checkpoint import check_folder, identity, validate_part
from cvd.media.models import DownloadError, Failure, Plan, Point, Reason, Stage

_RESERVED = re.compile(r"(?i)^(con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³])$")


def file_error(exc: OSError, fallback: Reason = Reason.FOLDER) -> Reason:
    if exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in (39, 112):
        return Reason.SPACE
    if isinstance(exc, PermissionError):
        return Reason.PERMISSION
    return fallback


def file_failure(
    exc: OSError, fallback: Reason, stage: Stage, recovery: Path | None = None
) -> DownloadError:
    reason = file_error(exc, fallback)
    number = getattr(exc, "winerror", None) or exc.errno
    code = number if type(number) is int and -(2**31) <= number < 2**32 else None
    return DownloadError(reason, recovery, detail=Failure(reason, stage=stage, code=code))


def require_space(folder: Path, amount: int) -> None:
    if amount > 0 and shutil.disk_usage(folder).free < amount:
        raise DownloadError(Reason.SPACE)


class SpaceBudget:
    """Track remaining estimates per volume for this app's concurrent jobs."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._jobs: dict[object, tuple[int, int]] = {}

    @contextmanager
    def reserve(self, folder: Path, amount: int) -> Iterator[Callable[[int], None]]:
        volume = folder.stat().st_dev
        key = object()

        def adjust(remaining: int) -> None:
            with self._lock:
                previous = self._jobs.get(key)
                if remaining > 0 and (not previous or remaining > previous[1]):
                    other = sum(
                        size
                        for job, (device, size) in self._jobs.items()
                        if job is not key and device == volume
                    )
                    require_space(folder, other + remaining)
                self._jobs[key] = volume, max(0, remaining)

        adjust(amount)
        try:
            yield adjust
        finally:
            with self._lock:
                del self._jobs[key]


def planned_space(plan: Plan, duration: float | None, received: int = 0, *, known: int = 0) -> int:
    """Budget for coexisting inputs and output. Encoded sizes are estimates."""
    inputs = sum(s.size.bytes for s in (plan.quality.primary, plan.quality.sound) if s and s.size)
    inputs = max(known if known > 0 else inputs, received)
    output = inputs
    if plan.mp3_rate and duration:
        output = round(duration * plan.mp3_rate * 125)
    elif plan.transcode:
        output = round(inputs * 1.25)
    if not inputs and not output:
        return 0
    return max(0, inputs - received) + output + max(1024 * 1024, output // 50)


def reserved(name: str) -> bool:
    return bool(_RESERVED.fullmatch(name.split(".")[0].rstrip()))


def safe_stem(title: str) -> str:
    stem = re.sub(r'[\x00-\x1f\x7f-\x9f<>:"/\\|?*\u202a-\u202e\u2066-\u2069]+', "_", title)
    stem = " ".join(stem.split()).strip(" .")
    stem = stem.encode("utf-16-le", "ignore")[:360].decode("utf-16-le", "ignore").rstrip(" .")
    if reserved(stem):
        stem = "_" + stem
    return stem or "CVD"


def destination(folder: Path, title: str, extension: str) -> Path:
    if not re.fullmatch("[a-z0-9]{2,5}", extension):
        raise DownloadError(Reason.INVALID)
    if not folder.is_absolute() or not folder.is_dir():
        raise DownloadError(Reason.FOLDER)
    return folder / f"{safe_stem(title)}.{extension}"


def occupied(path: Path) -> bool:
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def publish(
    source: Path, target: Path, copy: bool, *, before: Callable[[Path], None] | None = None
) -> Path:
    """Claim the name atomically. Windows rename fails if the destination exists."""
    for i in range(1, 10000) if copy else range(1):
        dest = target if not i else target.with_name(f"{target.stem} ({i}){target.suffix}")
        try:
            if copy and occupied(dest):
                continue
            if before:
                before(dest)
        except OSError as exc:
            raise file_failure(exc, Reason.PUBLISH, Stage.PUBLISH, source) from exc
        try:
            if os.name == "nt":
                source.rename(dest)
            else:
                os.link(source, dest)
            return dest
        except FileExistsError:
            continue
        except OSError as exc:
            raise file_failure(exc, Reason.PUBLISH, Stage.PUBLISH, source) from exc
    raise DownloadError(Reason.DUPLICATE, source)


@contextmanager
def fragment_files(root: Path) -> Iterator[None]:
    """Reserve yt-dlp scratch names for this attempt only, never on recovery cleanup."""
    owner = check_folder(root)
    names = re.compile(r"(?:primary|sound)\.bin(?:\.ytdl|\.part(?:-Frag[0-9]+(?:\.part)?)?)", re.I)
    # A previous attempt or a stranger may already own a file in a restored folder.
    if any(names.fullmatch(p.name) for p in root.iterdir()):
        raise DownloadError(Reason.RESUME)
    try:
        yield
    finally:
        # The worker is already stopped. Never follow links or remove a replaced folder.
        with suppress(DownloadError, OSError):
            if check_folder(root) == owner:
                for path in root.iterdir():
                    if names.fullmatch(path.name):
                        with suppress(DownloadError, OSError):
                            stamp = identity(path)
                            if check_folder(root) == owner and identity(path) == stamp:
                                path.unlink()


@contextmanager
def workspace(
    folder: Path, points: dict[str, Point] | None = None, video: Path | None = None
) -> Iterator[Path]:
    parent = check_folder(folder)
    root = Path(tempfile.mkdtemp(prefix=".cvd-", dir=folder))
    owner = identity(root, directory=True)
    keep = False
    keep_primary = False
    try:
        yield root
    except KeyboardInterrupt:
        keep = True
        raise
    except DownloadError as exc:
        keep = exc.recovery is not None
        if (
            video
            and exc.detail
            and exc.detail.stage == Stage.AUDIO
            and exc.reason != Reason.CANCELLED
        ):
            # Never sweep a possible replacement or lose the track if publication fails.
            keep_primary = True
            part = points.get("primary.bin") if points else None
            if part and part.complete and part.offset == part.total:
                primary = root / "primary.bin"
                with suppress(DownloadError, OSError):
                    if check_folder(folder) == parent and identity(root, directory=True) == owner:
                        validate_part(primary, part)
                        if (
                            identity(primary) == (part.device, part.inode)
                            and check_folder(root) == owner
                        ):
                            exc.video = primary
                            exc.video = publish(primary, video, occupied(video))
                            if os.name != "nt" and primary.samefile(exc.video):
                                primary.unlink()
        raise
    finally:
        # A replaced workspace or unrelated files never belong to this operation.
        with suppress(DownloadError, OSError):
            if check_folder(folder) == parent and identity(root, directory=True) == owner:
                for path in root.iterdir():
                    if keep_primary and path.name == "primary.bin":
                        continue
                    if re.fullmatch(r"(?:primary|sound)\.bin(?:\.part)?", path.name) or (
                        not keep and re.fullmatch(r"ready\.[a-z0-9]{2,5}", path.name)
                    ):
                        with suppress(DownloadError, OSError):
                            stamp = identity(path)
                            point = points.get(path.name) if points else None
                            if point and stamp != (point.device, point.inode):
                                continue
                            if identity(root, directory=True) == owner:
                                path.unlink()
                root.rmdir()
