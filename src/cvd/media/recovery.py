"""Receipts for verified CLI and converter outputs outside the TUI queue."""

import os
import re
import time
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID, uuid4

from cvd.domain import Job, JobKind, JobState
from cvd.history import published
from cvd.media.checkpoint import check_folder, identity, validate_part
from cvd.media.models import DownloadError, Facts, Point, Reason, Result
from cvd.paths import AppPaths
from cvd.settings import parse_directory
from cvd.storage import pack, regular_file, unpack


@dataclass
class Publication:
    source: Path
    point: Point
    job: Job
    facts: Facts
    operation: str = ""
    marker: Path | None = None
    payload: bytes = b""

    def record(self, dest: Path) -> None:
        """Publish the new receipt before retiring any previous candidate."""
        root = self.source.parent
        try:
            if dest.parent != root.parent or self.point.name != self.source.name:
                raise ValueError
            folder_id = check_folder(dest.parent)
            root_id = identity(root, directory=True)
            if identity(self.source) != (self.point.device, self.point.inode):
                raise ValueError
            directory = AppPaths.discover().root / "recovery"
            directory.mkdir(parents=True, exist_ok=True)
            check_folder(directory)
            token = uuid4().hex
            raw = pack(
                "publication:" + token,
                {
                    "source": str(self.source),
                    "target": dest.name,
                    "folder_id": folder_id,
                    "root_id": root_id,
                    "point": asdict(self.point),
                    "uid": str(self.job.id),
                    "kind": self.job.kind.value,
                    "operation": self.operation,
                    "facts": asdict(self.facts),
                    "utc": time.time_ns() // 1000,
                },
            )
            temp = directory / (token + ".tmp")
            with temp.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            marker = temp.rename(directory / (token + ".cvd"))
        except Exception as exc:
            raise DownloadError(Reason.PUBLISH, self.source) from exc
        self.finish()
        self.marker = marker
        self.payload = raw

    def finish(self) -> None:
        marker = self.marker
        if marker:
            with suppress(OSError, DownloadError):
                check_folder(marker.parent)
                if regular_file(marker) and marker.read_bytes() == self.payload:
                    marker.unlink()
            self.marker = None


def recover_files() -> tuple[list[Path], str]:
    """Only recognize a result by matching both object identity and content."""
    directory = AppPaths.discover().root / "recovery"
    paths: list[Path] = []
    problem = ""
    if not directory.is_dir():
        return paths, problem
    try:
        check_folder(directory)
        markers = list(directory.iterdir())
    except (DownloadError, OSError):
        return paths, ""
    for marker in markers:
        if not re.fullmatch(r"[a-f0-9]{32}\.cvd", marker.name):
            continue
        try:
            if not regular_file(marker) or marker.stat().st_size > 131072:
                continue
            raw = marker.read_bytes()
            data = unpack("publication:" + marker.stem, raw)
            source = parse_directory(data["source"])
            root = source.parent
            folder = root.parent
            target = folder / data["target"]
            point = Point(**data["point"])
            if (
                source.anchor.startswith("\\\\")
                or target.parent != folder
                or not re.fullmatch(r"\.cvd-[a-z0-9_]+", root.name)
                or point.name != source.name
                or not point.complete
                or point.total != point.offset
                or check_folder(folder) != tuple(data["folder_id"])
            ):
                continue
            job = Job(JobKind(data["kind"]), UUID(data["uid"]), JobState.COMPLETED)
            record = Publication(
                source, point, job, Facts(**data["facts"]), data["operation"], marker, raw
            )
            if regular_file(source):
                if identity(root, directory=True) != tuple(data["root_id"]):
                    continue
                validate_part(source, point)
                if source not in paths:
                    paths.append(source)
            elif regular_file(target):
                validate_part(target, point)
                event = published(
                    Result(target, point.offset, job),
                    record.facts,
                    operation=record.operation,
                    digest=point.digest,
                    utc=data["utc"],
                )
                problem = event.history_error or problem
                record.finish()
        except Exception:
            # Offline device, untrusted record, or changed output. Never delete or publish.
            continue
    return paths, problem
