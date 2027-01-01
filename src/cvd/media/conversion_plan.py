"""Typed local recipes. Only these choices become FFmpeg arguments."""

from dataclasses import dataclass
from enum import StrEnum, auto
from pathlib import Path

from cvd.media import encoding, ffmpeg
from cvd.media.files import safe_stem
from cvd.media.local import Audio, Clip, Source, local_input
from cvd.media.models import DownloadError, Reason
from cvd.settings import Encoder


class Operation(StrEnum):
    VIDEO_FORMAT = auto()
    AUDIO_FORMAT = auto()
    EXTRACT = auto()
    COMPRESS = auto()
    RESOLUTION = auto()
    FPS = auto()


ENCODERS = {
    "mp3": ("mp3", "libmp3lame"),
    "m4a": ("aac", "aac"),
    "flac": ("flac", "flac"),
    "wav": ("pcm_s16le", "pcm_s16le"),
    "opus": ("opus", "libopus"),
}
ORIGINAL = {
    "mp3": "mp3",
    "aac": "m4a",
    "flac": "flac",
    "vorbis": "ogg",
    "opus": "opus",
    "alac": "m4a",
    "pcm_s16le": "wav",
    "pcm_s24le": "wav",
    "pcm_s32le": "wav",
}
MUX = {"m4a": "ipod", "mkv": "matroska", "mka": "matroska"}
RATES = (320, 256, 192, 128)


@dataclass(frozen=True, slots=True)
class Sound:
    track: Audio
    codec: str
    encoder: str
    channels: int
    rate: int


def sound(track: Audio, ext: str = "") -> Sound:
    if not ext:
        return Sound(track, track.codec, "copy", track.channels, track.rate)
    codec, encoder = ENCODERS[ext]
    channels = track.channels
    rate = track.rate
    if ext == "mp3":
        channels = min(channels, 2)
        rates = (32000, 44100, 48000)
        if rate not in rates:
            rate = min(rates, key=lambda n: abs(n - track.rate))
    if ext == "opus":
        rate = 48000
    return Sound(track, codec, encoder, channels, rate)


@dataclass(frozen=True, slots=True)
class Recipe:
    source: Clip
    operation: Operation
    ext: str
    sounds: tuple[Sound, ...]
    video: str = ""
    encoder: str = ""
    crf: int = 18
    dimensions: tuple[int, int] | None = None
    fps: int = 0
    bitrate: int = 0
    original: bool = False
    preference: Encoder = Encoder.AUTO
    device_dir: Path | None = None

    @property
    def tag(self) -> str:
        if self.dimensions:
            return f"{min(self.dimensions)}p"
        if self.fps:
            return f"{self.fps} FPS"
        if self.operation == Operation.COMPRESS:
            return f"CRF {self.crf}" if self.preference == Encoder.CPU else f"H264 Q{self.crf}"
        if self.bitrate:
            return f"MP3 {self.bitrate}"
        if self.operation == Operation.EXTRACT:
            return f"Audio {self.sounds[0].track.index} {self.ext.upper()}"
        return self.ext.upper()

    @property
    def filename(self) -> str:
        return f"{safe_stem(self.source.path.stem)[:140]} ({self.tag}).{self.ext}"

    @property
    def recode(self) -> bool:
        return self.encoder not in ("", "copy") or any(s.encoder != "copy" for s in self.sounds)

    @property
    def warnings(self) -> tuple[str, ...]:
        src = self.source
        result = []
        if src.extras or (len(src.audio) > 1 and not self.video):
            result.append("extras")
        if src.hdr and self.encoder not in ("", "copy"):
            result.append("hdr")
        if self.fps and (self.fps > src.fps or src.variable):
            result.append("duplicate")
        if any(s.channels != s.track.channels or s.rate != s.track.rate for s in self.sounds):
            result.append("sampling")
        return tuple(result)


def dimensions(clip: Clip) -> list[tuple[int, int]]:
    ratio = clip.aspect
    sizes = []
    for short in (2160, 1440, 1080, 720, 480, 360):
        width, height = (
            (round(short * ratio / 2) * 2, short)
            if ratio >= 1
            else (short, round(short / ratio / 2) * 2)
        )
        if short < min(clip.width, clip.height) and width <= clip.width and height <= clip.height:
            sizes.append((width, height))
    return sizes


def recipes(source: Source, op: Operation, audio_index: int = 0) -> list[Recipe]:
    c = source.clip
    output = []

    def add(r: Recipe) -> None:
        needed = {r.encoder, *(s.encoder for s in r.sounds)} - {"copy", ""}
        if needed <= source.encoders and MUX.get(r.ext, r.ext) in source.muxers:
            output.append(r)

    if op in (Operation.EXTRACT, Operation.AUDIO_FORMAT):
        if not c.audio:
            raise DownloadError(Reason.NO_AUDIO)
        if op == Operation.EXTRACT and not c.video:
            raise DownloadError(Reason.NO_VIDEO)
        if op == Operation.AUDIO_FORMAT and c.video:
            raise DownloadError(Reason.INVALID)
        a = c.audio[audio_index]
        for ext, (codec, _) in ENCODERS.items():
            same = c.container == ext and a.codec == codec and not c.video
            if ext == "mp3":
                for rate in RATES:
                    if not same or abs(a.bitrate - rate * 1000) > 2000:
                        copy_mp3 = a.codec == "mp3" and abs(a.bitrate - rate * 1000) <= 2000
                        add(Recipe(c, op, ext, (sound(a, "" if copy_mp3 else ext),), bitrate=rate))
            elif not same:
                add(Recipe(c, op, ext, (sound(a, "" if a.codec == codec else ext),)))
        if op == Operation.EXTRACT:
            add(Recipe(c, op, ORIGINAL.get(a.codec, "mka"), (sound(a),), original=True))
        return output
    if not c.video:
        raise DownloadError(Reason.NO_VIDEO)
    if op == Operation.VIDEO_FORMAT:
        for ext in ("mp4", "mkv", "webm"):
            web = ext == "webm"
            compatible = ext == "mkv" or (
                c.video in {"vp8", "vp9", "av1"} if web else c.video == "h264"
            )
            # Matroska cannot carry the MP4 edit that suppresses negative-PTS frames.
            copy = compatible and (ext == "mp4" or not (c.rotation or c.preroll))
            audio = tuple(
                sound(
                    a,
                    ""
                    if ext == "mkv" or (a.codec in {"opus", "vorbis"} if web else a.codec == "aac")
                    else "opus"
                    if web
                    else "m4a",
                )
                for a in c.audio
            )
            r = Recipe(
                c,
                op,
                ext,
                audio,
                c.video if copy else "vp9" if web else "h264",
                "copy" if copy else "libvpx-vp9" if web else "libx264",
                30 if web else 18,
            )
            if ext != c.container or r.recode:
                add(r)
        return output
    ext = "mp4" if all(a.codec == "aac" for a in c.audio) else "mkv"
    tracks = tuple(sound(a) for a in c.audio)
    if op == Operation.COMPRESS:
        for crf in (20, 24, 28):
            add(Recipe(c, op, ext, tracks, "h264", "libx264", crf))
    elif op == Operation.RESOLUTION:
        for pair in dimensions(c):
            add(Recipe(c, op, ext, tracks, "h264", "libx264", dimensions=pair))
    elif op == Operation.FPS:
        for fps in (24, 25, 30, 50, 60):
            if c.variable or c.fps != fps:
                add(Recipe(c, op, ext, tracks, "h264", "libx264", fps=fps))
    return output


def arguments(r: Recipe, out: Path, backend: Encoder = Encoder.CPU) -> list[str]:
    cmd = ffmpeg.base_command() + local_input(r.source.path)
    if r.video:
        cmd += [
            "-map",
            "0:V:0",
            "-c:v",
            encoding.NAMES[backend] if r.encoder == "libx264" else r.encoder,
        ]
        if r.encoder != "copy":
            w, h = r.dimensions or (r.source.width, r.source.height)
            color = r.source.color
            cmd += ["-pix_fmt", color.output(w, h, web=r.encoder == "libvpx-vp9"), *color.options()]
            if r.encoder == "libx264":
                cmd += encoding.options(backend, r.crf)
            else:
                cmd += ["-crf", str(r.crf), "-b:v", "0", "-cpu-used", "4", "-row-mt", "1"]
            if r.dimensions:
                cmd += ["-vf", f"scale={w}:{h}:flags=lanczos,setsar=1"]
            if r.fps:
                cmd += ["-vf", f"fps={r.fps}"]
            elif r.source.variable:
                cmd += ["-enc_time_base", "demux"]
            cmd += ["-fps_mode", "passthrough"]
    for i, s in enumerate(r.sounds):
        cmd += ["-map", f"0:{s.track.index}", f"-c:a:{i}", s.encoder]
        if s.encoder != "copy":
            if s.channels and s.channels != s.track.channels:
                cmd += [f"-ac:a:{i}", str(s.channels)]
            if s.rate and s.rate != s.track.rate:
                cmd += [f"-ar:a:{i}", str(s.rate)]
            if s.codec in ("aac", "opus", "mp3"):
                cmd += [f"-b:a:{i}", f"{r.bitrate or 192}k"]
    return [*cmd, "-map_metadata", "-1", "-map_chapters", "-1", str(out)]


def verify(r: Recipe, result: Clip) -> None:
    c = r.source
    duration = c.duration if r.video else r.sounds[0].track.duration or c.duration
    # Encoder delay, container ticks and rounding to the final video frame.
    tolerance = max(0.25, 2 / float(r.fps or c.fps or 25))
    if (
        result.size <= 0
        or result.container != r.ext
        or r.video != result.video
        or len(result.audio) != len(r.sounds)
        or (duration and abs(duration - result.duration) > tolerance)
    ):
        raise DownloadError(Reason.INVALID)
    if r.video:
        c.color.check(result.color)
        rate = r.fps or c.fps
        if (
            (result.width, result.height) != (r.dimensions or (c.width, c.height))
            or result.rotation != (c.rotation if r.encoder == "copy" else 0)
            or abs(result.aspect / c.aspect - 1) > 0.005
            or (rate and (r.fps or not c.variable) and abs(float(result.fps - rate)) > 0.012)
            or (r.fps and result.variable)
        ):
            raise DownloadError(Reason.INVALID)
    for expected, got in zip(r.sounds, result.audio, strict=True):
        if (
            got.codec != expected.codec
            or (expected.channels and got.channels != expected.channels)
            or (expected.rate and expected.rate != got.rate)
            or (
                expected.track.duration
                and got.duration
                and abs(expected.track.duration - got.duration) > tolerance
            )
            or (r.bitrate and abs(got.bitrate - r.bitrate * 1000) > 2500)
        ):
            raise DownloadError(Reason.INVALID)
