"""Local processing and independent container/stream verification."""

import ctypes
import json
import math
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from typing import Any

from cvd.media import encoding
from cvd.media.binaries import directory
from cvd.media.checkpoint import check_folder, identity
from cvd.media.diagnostics import http_failure
from cvd.media.models import DownloadError, Facts, Plan, Point, Processing, Reason, Stage, Update
from cvd.settings import Encoder

CONTAINERS = {
    "mp4": "mp4",
    "m4a": "m4a",
    "mp3": "mp3",
    "webm": "webm",
    "mkv": "matroska",
    "mka": "matroska",
    "opus": "ogg",
    "ogg": "ogg",
    "flac": "flac",
    "wav": "wav",
}


def probe(path: Path | str) -> dict[str, Any]:
    remote = isinstance(path, str)
    cmd = [str(directory() / "ffprobe.exe"), "-v", "error"]
    if remote:
        cmd += [
            "-format_whitelist",
            "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,asf,flv,mpeg,mpegts,ogg,wav,flac,mp3,aac,aiff,ape,wv,ac3,eac3,dts,opus",
            "-show_error",
            "-protocol_whitelist",
            "http,https,tcp,tls",
            "-rw_timeout",
            "15000000",
            "-probesize",
            "1048576",
            "-analyzeduration",
            "2000000",
        ]
    else:
        cmd += ["-protocol_whitelist", "file"]
    cmd += [
        "-show_entries",
        "format=format_name,duration,size,bit_rate:stream=codec_type,codec_name,width,height,"
        "avg_frame_rate,channels,bit_rate,duration,pix_fmt,color_range,color_space,color_transfer,color_primaries:stream_disposition=attached_pic",
        "-of",
        "json",
        "-i",
        str(path),
    ]
    return probe_json(cmd, Reason.STREAM if remote else Reason.INVALID)


def probe_json(cmd: list[str], failure: Reason) -> dict[str, Any]:
    try:
        result = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            timeout=25,
            check=True,
        )
        data: dict[str, Any] = json.loads(result.stdout)
        return data
    except subprocess.TimeoutExpired as exc:
        raise DownloadError(Reason.TIMEOUT) from exc
    except subprocess.CalledProcessError as exc:
        if failure == Reason.STREAM:
            # FFprobe -show_error returns an AVERROR tag, sometimes just 5XX.
            try:
                code = json.loads(exc.stdout)["error"]["code"]
                tag = (-code).to_bytes(4, "little")
            except (TypeError, KeyError, ValueError, OverflowError):
                tag = b""
            if tag == b"\xf85XX":
                raise DownloadError(Reason.SERVER) from exc
            if tag[:1] == b"\xf8" and tag[1:2] in (b"4", b"5") and tag[1:].isdigit():
                detail = http_failure(int(tag[1:]), exc)
                raise DownloadError(detail.reason, detail=detail) from exc
        raise DownloadError(failure) from exc
    except ValueError as exc:
        raise DownloadError(failure) from exc


def tracks(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        s["codec_type"]: s
        for s in data.get("streams", [])
        if s.get("codec_type") in {"video", "audio"}
        and not s.get("disposition", {}).get("attached_pic")
    }


def enrich(info: dict[str, Any], fmt: dict[str, Any], *, probe_url: str = "") -> None:
    """Generic/direct URLs may have no codec, resolution or duration in yt-dlp."""
    data = probe(probe_url or str(fmt["url"]))
    streams = tracks(data)
    video = streams.get("video", {})
    details = data.get("format", {})
    try:
        fps = float(Fraction(video.get("avg_frame_rate", "0/1")))
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    fmt.update(
        vcodec=video.get("codec_name", "none"),
        acodec=streams.get("audio", {}).get("codec_name", "none"),
        width=video.get("width"),
        height=video.get("height"),
        fps=fps,
        filesize=int(details.get("size") or 0) or fmt.get("filesize"),
        tbr=float(details.get("bit_rate") or 0) / 1000 or fmt.get("tbr"),
    )
    info["duration"] = float(details.get("duration") or 0) or info.get("duration")


def base_command() -> list[str]:
    return [
        str(directory() / "ffmpeg.exe"),
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-n",
        "-xerror",
        "-nostats",
        "-progress",
        "pipe:1",
    ]


DEFAULT_COLOR = encoding.Color()


def command(
    plan: Plan,
    inputs: list[Path],
    output: Path,
    backend: Encoder = Encoder.CPU,
    color: encoding.Color = DEFAULT_COLOR,
) -> list[str]:
    cmd = base_command()
    for path in inputs:
        cmd += ["-protocol_whitelist", "file", "-i", str(path)]
    if not plan.audio_only:
        cmd += ["-map", "0:V:0"]
        if plan.encode_video:
            src = plan.quality.primary
            cmd += [
                "-c:v",
                encoding.NAMES[backend],
                *encoding.options(backend, 18),
                "-pix_fmt",
                color.output(src.width or 0, src.height or 0),
                *color.options(),
                "-fps_mode",
                "passthrough",
            ]
        else:
            cmd += ["-c:v", "copy"]
    if plan.quality.audio_codec:
        cmd += ["-map", f"{len(inputs) - 1}:a:0"]
        if plan.mp3_rate:
            cmd += ["-c:a", "libmp3lame", "-b:a", f"{plan.mp3_rate}k", "-ac", "2"]
        elif plan.encode_audio:
            cmd += ["-c:a", "aac", "-b:a", "192k"]
        else:
            cmd += ["-c:a", "copy"]
    if plan.extension in {"mp4", "m4a"}:
        cmd[cmd.index("-loglevel") + 1] = "info"
        cmd += ["-movflags", "+faststart"]
    return [*cmd, "-map_metadata", "-1", "-map_chapters", "-1", str(output)]


def _duration(value: object) -> float | None:
    try:
        seconds = float(str(value))
    except (ValueError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _check_end(plan: Plan, path: Path, duration: float | None) -> None:
    """Decode a local tail, requiring packets for every expected output stream."""
    cmd = [
        str(directory() / "ffmpeg.exe"),
        "-nostdin",
        "-hide_banner",
        "-v",
        "error",
        "-xerror",
        "-abort_on",
        "empty_output_stream",
        "-protocol_whitelist",
        "file",
        "-threads",
        "2",
    ]
    if duration and duration > 8:
        cmd += ["-sseof", "-5"]
    cmd += ["-i", str(path)]
    if not plan.audio_only:
        cmd += ["-map", "0:V:0"]
    if plan.quality.audio_codec:
        cmd += ["-map", "0:a:0"]
    cmd += ["-f", "null", "-"]
    try:
        subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise DownloadError(Reason.TIMEOUT) from exc
    except subprocess.CalledProcessError as exc:
        raise DownloadError(Reason.INVALID) from exc


def verify(plan: Plan, path: Path, expected_seconds: float | None = None) -> Facts:
    if not path.is_file() or path.is_symlink() or not path.stat().st_size:
        raise DownloadError(Reason.INVALID)
    data = probe(path)
    kinds = tracks(data)
    formats = data.get("format", {}).get("format_name", "").split(",")
    if (
        CONTAINERS[plan.extension] not in formats
        or ("video" in kinds) == plan.audio_only
        or bool(plan.quality.audio_codec) != ("audio" in kinds)
    ):
        raise DownloadError(Reason.INVALID)
    video = kinds.get("video", {})
    audio = kinds.get("audio", {}).get("codec_name")
    if (
        (plan.extension == "mp4" and video.get("codec_name") != "h264")
        or (plan.extension == "mp4" and audio and audio != "aac")
        or (plan.extension == "mp3" and audio != "mp3")
        or (plan.extension == "opus" and audio != "opus")
    ):
        raise DownloadError(Reason.INVALID)
    if not plan.audio_only:
        for key in ("width", "height"):
            expected = getattr(plan.quality.primary, key)
            if expected and video.get(key) not in {
                expected,
                expected + (expected % 2 if plan.encode_video else 0),
            }:
                raise DownloadError(Reason.INVALID)

    try:
        fps = float(Fraction(video.get("avg_frame_rate", "0/1"))) or None
    except (ValueError, TypeError, ZeroDivisionError):
        fps = None
    duration = _duration(data.get("format", {}).get("duration"))
    expected_seconds = _duration(expected_seconds)
    if expected_seconds:
        # Use timestamps, never a constant-frame-rate assumption. Allow rounding
        # of extractor metadata, a long final VFR frame and encoder priming.
        floor = 1.25 if video else (0.65 if plan.extension in {"mp3", "m4a", "opus"} else 0.5)
        tolerance = min(
            max(floor, min(5.0, expected_seconds * 0.02)), max(0.25, expected_seconds / 4)
        )
        for actual in [duration, *(_duration(t.get("duration")) for t in kinds.values())]:
            if actual and actual + tolerance < expected_seconds:
                raise DownloadError(Reason.INVALID)
    _check_end(plan, path, duration)
    rate = str(kinds.get("audio", {}).get("bit_rate", ""))
    return Facts(
        video.get("width"),
        video.get("height"),
        fps,
        round(int(rate) / 1000) or None if rate.isdecimal() else None,
        video.get("codec_name", ""),
        audio or "",
    )


def process(
    plan: Plan,
    inputs: list[Path],
    output: Path,
    send: Callable[[Update], None],
    expected_seconds: float | None = None,
    draft: Point | None = None,
) -> Facts:
    info = probe(inputs[0]) if plan.encode_video or plan.mp3_rate or not expected_seconds else {}
    if plan.mp3_rate:
        audio = tracks(info).get("audio", {})
        if (
            audio.get("codec_name") == "mp3"
            and audio.get("channels") == 2
            and str(audio.get("bit_rate")) == str(plan.mp3_rate * 1000)
        ):
            plan = replace(plan, mp3_rate=None)
    stage = Stage.ENCODE if plan.transcode else Stage.MERGE
    operation = (
        "video"
        if plan.encode_video
        else "audio"
        if plan.transcode
        else "merge"
        if len(inputs) > 1
        else "remux"
    )
    video = tracks(info).get("video", {})
    color = encoding.Color.read(video)
    duration = _duration(info.get("format", {}).get("duration")) or _duration(expected_seconds)

    def report(data: Processing) -> None:
        send(Update(stage, processing=data))

    def build(path: Path, backend: Encoder) -> list[str]:
        cmd = command(plan, inputs, path, backend, color)
        if draft:
            # Only the exclusively created file still held by transfer() may be reused.
            if (
                path != output
                or path.name != draft.name
                or identity(path) != (draft.device, draft.inode)
            ):
                raise DownloadError(Reason.RESUME)
            cmd[cmd.index("-n")] = "-y"
        return cmd

    execute(
        build,
        output,
        report,
        operation,
        duration,
        plan.encoder if plan.encode_video else None,
        color.hardware(video.get("width", 0), video.get("height", 0)),
        plan.device_dir,
        reserved=draft is not None,
    )
    send(Update(Stage.VERIFY, processing=Processing("verify")))
    facts = verify(plan, output, expected_seconds)
    if plan.encode_video:
        color.check(encoding.Color.read(tracks(probe(output)).get("video", {})))
    return facts


@contextmanager
def scratch(output: Path, preference: Encoder | None) -> Iterator[Path | None]:
    """The parent owns scratch storage so forced worker cancellation also cleans up."""
    if preference != Encoder.AUTO:
        yield None
        return
    folder = Path(tempfile.mkdtemp(dir=output.parent, prefix=".device-"))
    owner = check_folder(folder)
    candidate = folder / output.name
    try:
        yield folder
    finally:
        # Windows can keep a device output open briefly after job termination.
        # Preserve unrelated files and never hide the caller's cancellation.
        stamp = None
        with suppress(DownloadError, OSError):
            for _ in range(60):
                if check_folder(folder) != owner:
                    break
                try:
                    if candidate.exists():
                        stamp = stamp or identity(candidate)
                        if identity(candidate) != stamp:
                            break
                        candidate.unlink()
                    folder.rmdir()
                    break
                except PermissionError:
                    time.sleep(0.025)


def execute(
    build: Callable[[Path, Encoder], list[str]],
    output: Path,
    report: Callable[[Processing], None],
    operation: str,
    duration: float | None,
    preference: Encoder | None = None,
    compatible: bool = True,
    device_dir: Path | None = None,
    *,
    reserved: bool = False,
) -> None:
    """A failed device attempt cannot overwrite the CPU output or the original input."""
    backend = Encoder.CPU
    if preference is not None:
        report(Processing("probe"))
        backend = encoding.choose(preference, compatible)

    def attempt(target: Path, device: Encoder, fallback: bool = False) -> None:
        name = ("fallback" if fallback else device.value) if preference is not None else ""
        report(Processing(operation, duration=duration, encoder=name))
        run_progress(
            build(target, device),
            report,
            Reason.MERGE if operation in ("merge", "remux") else Reason.ENCODE,
            operation,
            duration,
            name,
        )

    if backend == Encoder.CPU or preference != Encoder.AUTO:
        attempt(output, backend)
        return
    if reserved:
        try:
            attempt(output, backend)
        except DownloadError as exc:
            if exc.reason != Reason.ENCODE:
                raise
            attempt(output, Encoder.CPU, True)
        return
    with nullcontext(device_dir) if device_dir else scratch(output, preference) as tmp:
        assert tmp
        candidate = tmp / output.name
        try:
            attempt(candidate, backend)
        except DownloadError as exc:
            if exc.reason != Reason.ENCODE:
                raise
        else:
            candidate.rename(output)
            return
    attempt(output, Encoder.CPU, True)


MOVE_POLL = 2.0


def _written(proc: subprocess.Popen[bytes]) -> int | None:
    if sys.platform == "win32" and (native := vars(proc).get("_handle")) is not None:
        counters = (ctypes.c_uint64 * 6)()
        handle = ctypes.c_void_p(int(native))
        if ctypes.windll.kernel32.GetProcessIoCounters(handle, ctypes.byref(counters)):
            return int(counters[4])
    return None


def _activity(proc: subprocess.Popen[bytes], path: Path) -> tuple[int, int, int]:
    # Some systems don't account cached writes in GetProcessIoCounters.
    written = _written(proc) or 0
    try:
        info = path.lstat()
        return written, info.st_size, info.st_mtime_ns
    except OSError:
        return written, 0, 0


def _lines(proc: subprocess.Popen[bytes], output: Path | None) -> Iterator[bytes | None]:
    """FFmpeg stops emitting -progress while relocating moov in place."""
    stream = proc.stdout
    assert stream
    while line := stream.readline(4096):
        yield line
        if (
            output
            and line.startswith((b"[mp4 @", b"[ipod @", b"[mov @"))
            and b"Starting second pass: moving the moov atom" in line
        ):
            break
    else:
        return
    previous = _activity(proc, output)
    # Keep draining the pipe. A stalled muxer must never get artificial heartbeats.
    lines: Queue[bytes] = Queue()

    def drain() -> None:
        try:
            while line := stream.readline(4096):
                lines.put(line)
        finally:
            lines.put(b"")

    thread = Thread(target=drain, daemon=True)
    thread.start()
    while True:
        try:
            line = lines.get(timeout=MOVE_POLL)
        except Empty:
            current = _activity(proc, output)
            if current > previous:
                previous = current
                yield None
        else:
            if not line:
                thread.join()
                return
            yield line


def run_progress(
    cmd: list[str],
    report: Callable[[Processing], None],
    failure: Reason,
    operation: str,
    duration: float | None,
    encoder: str = "",
) -> None:
    start = time.monotonic()
    with subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    ) as proc:
        assert proc.stdout
        full = False
        seconds = speed = None
        try:
            for line in _lines(proc, Path(cmd[-1]) if "+faststart" in cmd else None):
                if line is None:
                    report(Processing("faststart", elapsed=time.monotonic() - start))
                    continue
                key, _, raw = line.strip().partition(b"=")
                if key == b"out_time_us":
                    value = raw.strip()
                    seconds = (
                        int(value) / 1_000_000 if value.isdigit() and len(value) <= 19 else None
                    )
                elif key == b"speed":
                    speed = _duration(raw.strip().removesuffix(b"x").decode("ascii", "ignore"))
                elif key == b"progress":
                    report(
                        Processing(
                            operation, seconds, duration, speed, time.monotonic() - start, encoder
                        )
                    )
                    seconds = speed = None
                if b"no space left" in line.lower():
                    full = True
        except BaseException:
            proc.kill()
            raise
        if proc.wait() != 0:
            raise DownloadError(Reason.SPACE if full else failure)
