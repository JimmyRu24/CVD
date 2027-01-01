"""Small messages shared between the engine, adapters and presenters."""

from dataclasses import dataclass, field
from enum import StrEnum, auto
from pathlib import Path

from cvd.domain import Job
from cvd.network import DIRECT, DNS, Network, Proxy
from cvd.settings import Encoder


class Stage(StrEnum):
    ANALYSIS = auto()
    METADATA = auto()
    CHOICE = auto()
    PREPARE = auto()
    VIDEO = auto()
    AUDIO = auto()
    MERGE = auto()
    ENCODE = auto()
    VERIFY = auto()
    PUBLISH = auto()
    DONE = auto()
    CANCELLED = auto()
    FAILED = auto()


class Reason(StrEnum):
    ENCODER = auto()
    URL = auto()
    SITE = auto()
    REMOVED = auto()
    UNAVAILABLE = auto()
    LOGIN = auto()
    RESTRICTED = auto()
    PLAYLIST = auto()
    LIVE = auto()
    DNS = auto()
    DOH = auto()
    DOH_TIMEOUT = auto()
    DOH_INVALID = auto()
    DOH_NXDOMAIN = auto()
    DOH_SERVFAIL = auto()
    DOH_EMPTY = auto()
    RESET = auto()
    TLS = auto()
    FORBIDDEN = auto()
    NOT_FOUND = auto()
    SERVER = auto()
    EXTRACT = auto()
    INCOMPLETE = auto()
    PROXY = auto()
    PROXY_DNS = auto()
    PROXY_AUTH = auto()
    ROUTE = auto()
    SYSTEM_PROXY = auto()
    NETWORK = auto()
    TIMEOUT = auto()
    RATE = auto()
    QUALITY = auto()
    NO_AUDIO = auto()
    NO_VIDEO = auto()
    SPACE = auto()
    PERMISSION = auto()
    FOLDER = auto()
    FFMPEG = auto()
    JS = auto()
    STREAM = auto()
    MERGE = auto()
    ENCODE = auto()
    INVALID = auto()
    CANCELLED = auto()
    DUPLICATE = auto()
    PUBLISH = auto()
    EXPIRED = auto()
    CHOICE = auto()
    TRANSCODE = auto()
    WORKER = auto()
    SETUP = auto()
    CONFLICT = auto()
    UNVERIFIED_RANGE = auto()
    RESUME = auto()
    STORAGE = auto()


class Transport(StrEnum):
    HTTP = auto()
    RANGE = auto()
    FRAGMENTS = auto()


class RequestKind(StrEnum):
    PAGE = auto()
    PLAYER = auto()
    MANIFEST = auto()
    MEDIA = auto()
    AUXILIARY = auto()


class Resolution(StrEnum):
    RESOLVED = auto()
    LITERAL = auto()
    FAILED = auto()
    VIA_PROXY = auto()
    UNKNOWN = auto()


class Platform(StrEnum):
    YOUTUBE = auto()
    VIMEO = auto()
    TIKTOK = auto()
    RUTUBE = auto()
    VK = auto()
    DAILYMOTION = auto()
    SOUNDCLOUD = auto()


@dataclass(frozen=True, slots=True)
class Failure:
    reason: Reason
    stage: Stage | None = None
    platform: Platform | None = None
    transport: Transport | None = None
    status: int | None = None
    code: int | None = None
    retry_after: int | None = None
    downloaded: int | None = None
    total: int | None = None
    speed: int | None = None
    request_kind: RequestKind | None = None
    route: Proxy | None = None
    dns: DNS | None = None
    resolution: Resolution | None = None
    formats: int | None = None
    offset: int | None = None


class DownloadError(Exception):
    def __init__(
        self, reason: Reason, recovery: Path | None = None, *, detail: Failure | None = None
    ) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.recovery = recovery
        self.video: Path | None = None
        self.detail = detail


@dataclass(frozen=True, slots=True)
class Request:
    url: str = field(repr=False)
    audio: bool = False
    quality: str | None = None
    original: bool = False
    list_only: bool = False
    network: Network = DIRECT
    encoder: Encoder = Encoder.AUTO


@dataclass(frozen=True, slots=True)
class Size:
    bytes: int
    approximate: bool = False


@dataclass(frozen=True, slots=True)
class Stream:
    index: int
    format_id: str
    container: str
    video: str
    audio: str
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    size: Size | None = None
    bitrate: float = 0
    preference: float = 0
    delivery: str = ""

    @property
    def codec_label(self) -> str:
        name = self.video.split(".")[0].lower()
        return {
            "avc1": "H264",
            "avc3": "H264",
            "av01": "AV1",
            "vp09": "VP9",
            "hvc1": "HEVC",
            "hev1": "HEVC",
            "unknown": "?",
        }.get(name, name.upper()[:8])

    @property
    def resolution(self) -> int | None:
        if self.width and self.height:
            return min(self.width, self.height)
        return self.height


@dataclass(frozen=True, slots=True)
class Media:
    identifier: str
    title: str
    author: str | None
    source: str
    duration: float | None
    streams: tuple[Stream, ...]
    direct: bool = False


@dataclass(frozen=True, slots=True)
class Start:
    url: str = field(repr=False)
    cached: Media | None
    network: Network


@dataclass(frozen=True, slots=True)
class Quality:
    primary: Stream
    sound: Stream | None = None

    @property
    def size(self) -> Size | None:
        first = self.primary.size
        if not self.sound:
            return first
        second = self.sound.size
        if not first or not second:
            return None
        return Size(first.bytes + second.bytes, first.approximate or second.approximate)

    @property
    def audio_codec(self) -> str:
        return (self.sound or self.primary).audio


@dataclass(frozen=True, slots=True)
class Plan:
    quality: Quality
    extension: str
    audio_only: bool = False
    mp3_rate: int | None = None
    encode_video: bool = False
    encode_audio: bool = False
    encoder: Encoder = Encoder.AUTO
    device_dir: Path | None = None

    @property
    def transcode(self) -> bool:
        return bool(self.mp3_rate or self.encode_audio or self.encode_video)


@dataclass(frozen=True, slots=True)
class Point:
    name: str
    device: int
    inode: int
    offset: int
    digest: str
    total: int
    etag: str = field(default="", repr=False)
    endpoint: str = ""
    complete: bool = False
    modified: str = field(default="", repr=False)
    representation: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class Facts:
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    kbps: int | None = None
    video: str = ""
    audio: str = ""


@dataclass(frozen=True, slots=True)
class Processing:
    operation: str
    seconds: float | None = None
    duration: float | None = None
    speed: float | None = None
    elapsed: float = 0
    encoder: str = ""
    byte_units: bool = False

    @property
    def fraction(self) -> float | None:
        if self.seconds is None or not self.duration or self.duration <= 0:
            return None
        return min(0.999, max(0.0, self.seconds / self.duration))

    @property
    def eta(self) -> float | None:
        if (
            self.seconds is not None
            and self.speed
            and self.duration
            and self.seconds < self.duration
        ):
            return (self.duration - self.seconds) / self.speed
        return None


@dataclass(frozen=True, slots=True)
class Update:
    stage: Stage
    downloaded: int | None = None
    total: Size | None = None
    speed: float | None = None
    eta: float | None = None
    point: Point | None = None
    resumable: bool = False
    facts: Facts | None = None
    local_bytes: int | None = None
    copying: bool = False
    track: int = 0
    other_bytes: int | None = None
    processing: Processing | None = None
    draft: Point | None = None

    @property
    def amounts(self) -> tuple[int | None, Size | None]:
        if not self.track:
            return self.downloaded, self.total
        if (
            not self.other_bytes
            or not self.total
            or self.total.approximate
            or self.downloaded is None
        ):
            return self.downloaded, None
        done = self.downloaded + (self.other_bytes if self.track == 2 else 0)
        return done, Size(self.total.bytes + self.other_bytes)

    @property
    def fraction(self) -> float | None:
        done, total = self.amounts
        return done / total.bytes if total and done is not None else None

    def __post_init__(self) -> None:
        # Keep every presentation of the same snapshot consistent, including restored rows.
        if self.stage not in (Stage.AUDIO, Stage.VIDEO):
            for name in ("downloaded", "total", "speed", "eta"):
                object.__setattr__(self, name, None)
            return
        total = self.total
        if total and (
            total.bytes <= 0
            or (
                self.downloaded is not None
                and (
                    self.downloaded > total.bytes
                    or (total.approximate and self.downloaded == total.bytes)
                )
            )
        ):
            object.__setattr__(self, "total", None)
        if not self.total:
            object.__setattr__(self, "eta", None)


@dataclass(frozen=True, slots=True)
class Progress:
    job: Job
    update: Update


@dataclass(frozen=True, slots=True)
class Result:
    path: Path
    size: int
    job: Job
    history_error: str = ""
