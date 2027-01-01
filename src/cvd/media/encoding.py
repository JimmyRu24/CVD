"""H.264 backends. Only a working encode qualifies a device for use."""

import subprocess
from dataclasses import dataclass
from typing import Any

from cvd.media.binaries import directory
from cvd.media.models import DownloadError, Reason
from cvd.settings import Encoder

HARDWARE = (Encoder.NVENC, Encoder.AMF, Encoder.QSV)
NAMES = {
    Encoder.CPU: "libx264",
    Encoder.NVENC: "h264_nvenc",
    Encoder.AMF: "h264_amf",
    Encoder.QSV: "h264_qsv",
}


@dataclass(frozen=True, slots=True)
class Color:
    pixels: str = ""
    space: str = ""
    transfer: str = ""
    primaries: str = ""
    levels: str = ""

    @classmethod
    def read(cls, stream: dict[str, Any]) -> "Color":
        def known(key: str) -> str:
            value = stream.get(key)
            return (
                value
                if isinstance(value, str) and value not in ("unknown", "unspecified", "reserved")
                else ""
            )

        return cls(
            *(
                known(k)
                for k in (
                    "pix_fmt",
                    "color_space",
                    "color_transfer",
                    "color_primaries",
                    "color_range",
                )
            )
        )

    def options(self) -> list[str]:
        flags = ("-colorspace", "-color_trc", "-color_primaries", "-color_range")
        return [
            s
            for key, v in zip(
                flags, (self.space, self.transfer, self.primaries, self.levels), strict=True
            )
            if v
            for s in (key, v)
        ]

    def check(self, result: "Color") -> None:
        if any(
            before and before != after
            for before, after in (
                (self.space, result.space),
                (self.transfer, result.transfer),
                (self.primaries, result.primaries),
                # H.264 limited-range YUV may omit the VUI range flag.
                (self.levels, result.levels or ("tv" if result.pixels.startswith("yuv4") else "")),
            )
        ) or (self.deep and not result.deep):
            raise DownloadError(Reason.INVALID)

    @property
    def deep(self) -> bool:
        return any(bits in self.pixels for bits in ("10", "12", "14", "16"))

    def hardware(self, w: int, h: int) -> bool:
        return not (w % 2 or h % 2) and self.pixels in ("", "yuv420p", "nv12")

    def output(self, w: int, h: int, *, web: bool = False) -> str:
        kind = (
            "444"
            if w % 2 or h % 2 or "444" in self.pixels or "rgb" in self.pixels
            else "422"
            if "422" in self.pixels
            else "420"
        )
        depth = "12le" if web and "12" in self.pixels else "10le" if self.deep else ""
        return f"yuv{kind}p{depth}"


def options(backend: Encoder, quality: int) -> list[str]:
    q = str(quality)
    if backend == Encoder.NVENC:
        return [
            "-preset",
            "p6",
            "-tune",
            "hq",
            "-rc",
            "vbr",
            "-cq",
            str(quality + 8),
            "-b:v",
            "0",
            "-spatial-aq",
            "1",
        ]
    if backend == Encoder.AMF:
        return [
            "-quality",
            "quality",
            "-rc",
            "cqp",
            "-qp_i",
            str(quality - 2),
            "-qp_p",
            q,
            "-qp_b",
            str(quality + 2),
        ]
    if backend == Encoder.QSV:
        return ["-preset", "slow", "-global_quality", q]
    return ["-preset", "medium", "-crf", q]


def available(backend: Encoder) -> bool:
    if backend == Encoder.AUTO:
        return True
    cmd = [
        str(directory() / "ffmpeg.exe"),
        "-nostdin",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=size=320x240:rate=30",
        "-frames:v",
        "4",
        "-c:v",
        NAMES[backend],
        *options(backend, 18),
        "-abort_on",
        "empty_output_stream",
        "-f",
        "null",
        "-",
    ]
    try:
        return (
            subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            ).returncode
            == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        return False


def choose(preference: Encoder, compatible: bool) -> Encoder:
    if preference == Encoder.AUTO:
        if compatible:
            for candidate in HARDWARE:
                if available(candidate):
                    return candidate
        return Encoder.CPU
    if preference != Encoder.CPU and (not compatible or not available(preference)):
        raise DownloadError(Reason.ENCODER)
    return preference
