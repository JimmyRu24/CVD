"""Local-only probe and build capabilities for conversion."""

import ctypes
import os
import stat
import subprocess
from dataclasses import dataclass, field
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from typing import Any

from cvd.media import ffmpeg
from cvd.media.binaries import directory
from cvd.media.checkpoint import check_folder
from cvd.media.encoding import Color
from cvd.media.files import reserved
from cvd.media.models import DownloadError, Reason
from cvd.settings import parse_directory

# No playlist, concat, image sequence, external reference or network demuxers.
FORMATS = (
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,asf,flv,mpeg,mpegts,"
    "ogg,wav,flac,mp3,aac,aiff,ape,wv,ac3,eac3,dts,opus"
)


@dataclass(frozen=True, slots=True)
class Audio:
    index: int
    codec: str
    channels: int
    rate: int
    bitrate: int
    language: str
    duration: float


@dataclass(frozen=True, slots=True)
class Clip:
    path: Path
    stamp: tuple[int, int, int, int]
    container: str
    duration: float
    video: str
    width: int
    height: int
    rotation: int
    sar: Fraction
    fps: Fraction
    variable: bool
    audio: tuple[Audio, ...]
    extras: bool
    hdr: bool
    color: Color = field(default_factory=Color)
    preroll: bool = False

    @property
    def size(self) -> int:
        return self.stamp[2]

    @property
    def aspect(self) -> Fraction:
        return Fraction(self.width, self.height) * self.sar


@dataclass(frozen=True, slots=True)
class Source:
    clip: Clip
    encoders: frozenset[str]
    muxers: frozenset[str]


def fingerprint(path: Path) -> tuple[int, int, int, int]:
    try:
        if os.name == "nt" and (
            len(path.drive) != 2
            or any(reserved(p) for p in path.parts[1:])
            or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 5, 6)
        ):
            raise ValueError
        check_folder(path.parent)
        st = path.lstat()
        if (
            not stat.S_ISREG(st.st_mode)
            or not st.st_size
            or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns
    except (OSError, ValueError, DownloadError) as exc:
        raise DownloadError(Reason.INVALID) from exc


def local_path(value: str) -> Path:
    raw = value.strip()
    if raw[:1] in ('"', "'") and raw[-1:] == raw[:1]:
        raw = raw[1:-1]
    try:
        path = parse_directory(raw)
        if ".." in path.parts or path.anchor.startswith("\\\\"):
            raise ValueError
        return path
    except ValueError as exc:
        raise DownloadError(Reason.INVALID) from exc


def fraction(value: object) -> Fraction:
    try:
        return max(Fraction(), Fraction(str(value).replace(":", "/")))
    except (ValueError, ZeroDivisionError):
        return Fraction()


def local_input(path: Path) -> list[str]:
    return ["-protocol_whitelist", "file", "-format_whitelist", FORMATS, "-i", str(path)]


def read_probe(path: Path, options: list[str]) -> dict[str, Any]:
    return ffmpeg.probe_json(
        [
            str(directory() / "ffprobe.exe"),
            "-v",
            "error",
            "-of",
            "json",
            *options,
            *local_input(path),
        ],
        Reason.INVALID,
    )


def variable_rate(path: Path, duration: float) -> bool:
    # Bound decoded frames even for long, high-resolution sources.
    offsets = [0.0] if duration < 10 else [0.0, duration / 2, max(0, duration - 4)]
    return any(variable_sample(path, start) for start in offsets)


def variable_sample(path: Path, start: float) -> bool:
    data = read_probe(
        path,
        [
            "-select_streams",
            "V:0",
            "-read_intervals",
            f"{start:.3f}%+#180" if start else "%+#180",
            "-show_entries",
            "frame=best_effort_timestamp_time",
        ],
    )
    times = [
        fraction(f["best_effort_timestamp_time"])
        for f in data.get("frames", [])
        if "best_effort_timestamp_time" in f
    ]
    gaps = [b - a for a, b in pairwise(times) if b > a]
    return bool(gaps and max(gaps) - min(gaps) > max(Fraction(11, 10000), min(gaps) / 20))


def discarded_start(path: Path) -> bool:
    """An MP4 edit may hide an entire GOP before the first displayed frame."""
    packets = read_probe(
        path,
        [
            "-select_streams",
            "V:0",
            "-read_intervals",
            "%+#1",
            "-show_entries",
            "packet=pts_time,flags",
        ],
    ).get("packets", [])
    return bool(
        packets
        and "D" in packets[0].get("flags", "")
        and str(packets[0].get("pts_time", "")).startswith("-")
    )


def inspect(path: Path) -> Clip:
    mark = fingerprint(path)
    data = read_probe(
        path,
        [
            "-show_entries",
            "format=format_name,duration:format_tags=major_brand:stream=index,"
            "codec_type,codec_name,duration,"
            "width,height,avg_frame_rate,r_frame_rate,sample_aspect_ratio,channels,sample_rate,"
            "color_space,color_range,color_transfer,color_primaries,pix_fmt,bit_rate:stream_disposition=attached_pic:"
            "stream_side_data=rotation:stream_tags=language,rotate:chapter=id",
        ],
    )
    fmt = data.get("format", {})
    streams = data.get("streams", [])
    videos = [
        s
        for s in streams
        if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")
    ]
    v = videos[0] if videos else {}
    audio = tuple(
        Audio(
            s["index"],
            s["codec_name"],
            int(s.get("channels", 0)),
            int(fraction(s.get("sample_rate"))),
            int(fraction(s.get("bit_rate"))),
            str(s.get("tags", {}).get("language", ""))[:8],
            float(fraction(s.get("duration"))),
        )
        for s in streams
        if s.get("codec_type") == "audio" and s.get("codec_name")
    )
    if not v and not audio:
        raise DownloadError(Reason.INVALID)
    rotation = next(
        (x["rotation"] for x in v.get("side_data_list", []) if "rotation" in x),
        v.get("tags", {}).get("rotate", 0),
    )
    angle = int(rotation) % 360
    w, h = int(v.get("width", 0)), int(v.get("height", 0))
    sar = fraction(v.get("sample_aspect_ratio")) or Fraction(1)
    if v and (not w or not h or angle % 90 or not v.get("codec_name")):
        raise DownloadError(Reason.INVALID)
    if angle in (90, 270):
        w, h, sar = h, w, 1 / sar
    fps = fraction(v.get("avg_frame_rate")) or fraction(v.get("r_frame_rate"))
    formats = fmt.get("format_name", "").split(",")
    container = formats[0]
    if "mp4" in formats:
        container = "mp4" if v else "m4a"
        if fmt.get("tags", {}).get("major_brand", "").strip() == "qt":
            container = "mov"
    elif "webm" in formats:
        with path.open("rb") as file:
            container = "webm" if b"webm" in file.read(128) else "mkv" if v else "mka"
    elif container == "ogg" and audio and audio[0].codec == "opus":
        container = "opus"
    hdr = (
        v.get("color_transfer") in ("smpte2084", "arib-std-b67")
        or v.get("color_primaries") == "bt2020"
        or "10" in v.get("pix_fmt", "")
    )
    duration = float(fraction(v.get("duration")) or fraction(fmt.get("duration")))
    return Clip(
        path,
        mark,
        container,
        duration,
        v.get("codec_name", ""),
        w,
        h,
        angle,
        sar,
        fps,
        bool(v and variable_rate(path, duration)),
        audio,
        len(streams) > len(audio) + bool(v) or bool(data.get("chapters")),
        hdr,
        Color.read(v),
        bool(v and container in ("mp4", "mov") and discarded_start(path)),
    )


def capabilities(option: str) -> frozenset[str]:
    result = subprocess.run(
        [directory() / "ffmpeg.exe", "-hide_banner", option],
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        timeout=10,
        check=True,
    )
    return frozenset(
        words[1]
        for line in result.stdout.decode(errors="replace").splitlines()
        if len(words := line.split()) >= 2 and words[0][0] in "AVE"
    )
