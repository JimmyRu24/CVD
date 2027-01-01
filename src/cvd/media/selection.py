"""Validate input and select real streams without depending on yt-dlp or the UI."""

import math
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from cvd.media.models import DownloadError, Media, Plan, Quality, Reason, Request, Size, Stream

RATES = (320, 256, 192, 128)
DELIVERY = {"http": "HTTP", "https": "HTTPS", "m3u8_native": "HLS", "http_dash_segments": "DASH"}


def youtube(host: str) -> bool:
    return any(
        host == domain or host.endswith("." + domain)
        for domain in ("youtube.com", "youtu.be", "youtube-nocookie.com")
    )


def validate(request: Request) -> str | None:
    url = request.url
    if (
        not url
        or re.search(r'[\s\\<>"\x00-\x1f\x7f]', url)
        or re.search(r"(?i)(?:,|;|\|)https?://", url)
        or re.search("%(?![0-9a-fA-F]{2})", url)
    ):
        raise DownloadError(Reason.URL)
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
        if (
            parts.scheme not in ("http", "https")
            or not host
            or parts.username is not None
            or parts.port == 0
            or parts.netloc.endswith(":")
            or host.startswith("-")
            or any(
                not part or part.startswith("-") or part.endswith("-")
                for part in host.encode("idna").decode().split(".")
            )
            or re.search(r"[,%|;!$'(){}=+~]", host)
        ):
            raise ValueError
    except ValueError as exc:
        raise DownloadError(Reason.URL) from exc
    if youtube(host):
        path = parts.path.strip("/")
        if (
            path.startswith("@")
            or path.split("/")[0]
            in {"playlist", "channel", "c", "user", "feed", "results", "playlists", "hashtag"}
            or (not path and not host.endswith("youtu.be"))
        ):
            raise DownloadError(Reason.PLAYLIST)
        route, _, tail = path.partition("/")
        identifier = None
        if host == "youtu.be" or host.endswith(".youtu.be"):
            identifier = unquote(path)
        elif route == "watch":
            values = parse_qs(parts.query, keep_blank_values=True)
            keys = values.get("v", [])
            if len(keys) != 1 or tail:
                raise DownloadError(
                    Reason.PLAYLIST if not keys and "list" in values else Reason.URL
                )
            identifier = keys[0]
        elif route in ("shorts", "embed", "live", "v"):
            identifier = unquote(tail)
        if identifier is not None and not re.fullmatch(r"[a-zA-Z0-9_-]+", identifier):
            raise DownloadError(Reason.URL)
    if request.list_only and (request.quality is not None or request.original):
        raise DownloadError(Reason.CONFLICT)
    if request.quality is None:
        return None
    if request.audio and request.original:
        raise DownloadError(Reason.CONFLICT)
    value = request.quality.lower()
    if request.audio:
        if value not in {str(n) for n in RATES}:
            raise DownloadError(Reason.QUALITY)
        return value
    if value == "best":
        return value
    value = {"4k": "2160", "8k": "4320"}.get(value, value.removesuffix("p"))
    if not re.fullmatch("[1-9][0-9]{0,4}", value):
        raise DownloadError(Reason.QUALITY)
    return value


def positive(value: object) -> float | None:
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    ):
        return float(value)
    return None


def clean(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", value)
    return re.sub(r"(?i)https?://\S+", "…", text).strip()[:512]


def estimate(raw: Mapping[str, Any], duration: float | None) -> Size | None:
    for key in ("filesize", "filesize_approx"):
        if amount := positive(raw.get(key)):
            return Size(int(amount), key != "filesize")
    rate = positive(raw.get("tbr"))
    if not rate:
        video_rate = positive(raw.get("vbr")) if raw.get("vcodec") != "none" else 0
        audio_rate = positive(raw.get("abr")) if raw.get("acodec") != "none" else 0
        if video_rate is not None and audio_rate is not None:
            rate = video_rate + audio_rate
    if duration and rate:
        return Size(max(1, round(duration * rate * 125)), True)
    return None


def codec(value: object) -> str:
    if value == "none":
        return ""
    return clean(value).lower() or "unknown"


def normalize(raw: Mapping[str, Any]) -> Media:
    if raw.get("_type", "video") != "video" or "entries" in raw:
        raise DownloadError(Reason.PLAYLIST)
    if raw.get("is_live") or raw.get("live_status") in {"is_live", "is_upcoming"}:
        raise DownloadError(Reason.LIVE)
    if raw.get("availability") in {"private", "premium_only", "subscriber_only", "needs_auth"}:
        raise DownloadError(Reason.LOGIN)
    duration = positive(raw.get("duration"))
    streams = []
    for i, fmt in enumerate(raw.get("formats") or ()):
        if fmt.get("has_drm") or fmt.get("protocol") in {"mhtml", "images"}:
            continue
        v, a = codec(fmt.get("vcodec")), codec(fmt.get("acodec"))
        if not v and not a:
            continue
        streams.append(
            Stream(
                i,
                clean(fmt.get("format_id")),
                clean(fmt.get("ext")),
                v,
                a,
                int(positive(fmt.get("width")) or 0) or None,
                int(positive(fmt.get("height")) or 0) or None,
                positive(fmt.get("fps")),
                estimate(fmt, duration),
                positive(fmt.get("tbr")) or positive(fmt.get("abr")) or 0,
                float(fmt.get("language_preference") or 0),
                DELIVERY.get(str(fmt.get("protocol")), ""),
            )
        )
    if not streams:
        raise DownloadError(
            Reason.RESTRICTED if raw.get("_has_drm") or raw.get("formats") else Reason.UNAVAILABLE
        )
    return Media(
        clean(raw.get("id")),
        clean(raw.get("title")) or "CVD",
        clean(raw.get("uploader") or raw.get("channel") or raw.get("creator")) or None,
        clean(raw.get("extractor_key") or raw.get("extractor")),
        duration,
        tuple(streams),
    )


def h264(name: str) -> bool:
    return name.startswith(("avc1", "avc3", "h264"))


def aac(name: str) -> bool:
    return name.startswith(("mp4a.40", "aac"))


def audio_stream(media: Media, compatible: bool = False) -> Stream | None:
    # Some manifests have no audio codec, language or size. A missing language
    # rank (zero) must not displace a described track with a default rank (-1).
    return max(
        (s for s in media.streams if s.audio),
        key=lambda s: (
            not s.video,
            s.preference > 0,
            s.audio != "unknown",
            s.preference,
            compatible and aac(s.audio),
            s.bitrate,
            s.index,
        ),
        default=None,
    )


def qualities(media: Media, original: bool = False) -> tuple[Quality, ...]:
    sound = audio_stream(media, compatible=not original)
    variants: list[Quality] = []

    def rank(q: Quality) -> tuple[bool, bool, bool, float, bool, float, int]:
        video = q.primary
        return (
            bool(q.audio_codec),
            not original and h264(video.video),
            not original and aac(q.audio_codec),
            video.fps or 0,
            # HLS peak bandwidth and a file's mean bitrate are not comparable.
            # Prefer a measured input size when the leading attributes match.
            bool(video.delivery in ("HTTP", "HTTPS") and video.size and not video.size.approximate),
            video.bitrate,
            video.index,
        )

    for stream in media.streams:
        if not stream.video:
            continue
        # A muxed stream is also usable as the audio input.
        extra = None if stream.audio else sound
        if (
            not original
            and stream.audio
            and not aac(stream.audio)
            and sound
            and not sound.video
            and aac(sound.audio)
        ):
            extra = sound
        variants.append(Quality(stream, extra))
    # Offer one recommendation while retaining every real variant.
    return tuple(
        sorted(
            variants,
            key=lambda q: (q.primary.resolution or 0, max(30, round(q.primary.fps or 0)), rank(q)),
            reverse=True,
        )
    )


def video_plan(quality: Quality, original: bool) -> Plan:
    video = quality.primary.video
    audio = quality.audio_codec
    video_copy = h264(video)
    audio_copy = not audio or aac(audio)
    if original:
        ext = "mkv"
        if video_copy and audio_copy:
            ext = "mp4"
        elif video.startswith(("vp9", "vp09", "vp8", "av01", "av1")) and audio in {
            "",
            "opus",
            "vorbis",
        }:
            ext = "webm"
        return Plan(quality, ext)
    return Plan(quality, "mp4", encode_video=not video_copy, encode_audio=not audio_copy)


def audio_plan(media: Media, rate: int | None) -> Plan:
    sound = audio_stream(media)
    if sound is None:
        raise DownloadError(Reason.NO_AUDIO)
    if rate is not None:
        if rate not in RATES:
            raise DownloadError(Reason.QUALITY)
        return Plan(Quality(sound), "mp3", audio_only=True, mp3_rate=rate)
    kind = sound.audio
    ext = (
        "m4a"
        if aac(kind) or kind == "alac"
        else {"opus": "opus", "vorbis": "ogg", "mp3": "mp3", "flac": "flac"}.get(kind, "mka")
    )
    return Plan(Quality(sound), ext, audio_only=True)
