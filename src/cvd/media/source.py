"""Isolated adapter for the pinned yt-dlp Python API."""

import importlib
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from functools import partial
from http.client import RemoteDisconnected
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from cvd.media import ffmpeg, probe_bridge
from cvd.media.binaries import DENO, FFMPEG, directory, installed
from cvd.media.checkpoint import LocalProgress, Work, receipt
from cvd.media.diagnostics import category, causes, classify, request_facts
from cvd.media.http_stream import transfer_http
from cvd.media.models import (
    DownloadError,
    Failure,
    Media,
    Platform,
    Reason,
    RequestKind,
    Size,
    Stage,
    Stream,
    Transport,
    Update,
)
from cvd.media.routing import Pacer
from cvd.media.selection import normalize, positive, youtube
from cvd.network import DIRECT, Network, Proxy


def failure(error: BaseException, default: Reason) -> Reason:
    return classify(error, default).reason


def provider_error(exc: Exception, default: Reason) -> DownloadError:
    detail = classify(exc, default)
    return DownloadError(detail.reason, detail=detail)


class NetworkTrace:
    """Optional test trace. Never forward provider messages, hostnames or URLs."""

    def debug(self, message: str) -> None:
        pass

    def warning(self, message: str) -> None:
        if not sys.__stderr__:
            return
        text = message.lower()
        for marker in (
            "retrying",
            "challenge",
            "js runtime",
            "po token",
            "only images",
            "sign in",
            "sabr",
            "http error 403",
            "http error 429",
            "timed out",
            "unable to download",
            "requested format",
            "drm",
            "proxy",
            "dns",
        ):
            if marker in text:
                print("CVD provider", marker, file=sys.__stderr__, flush=True)
                break

    error = warning


def options(
    hook: Callable[[dict[str, Any]], None], deno: bool, network: Network = DIRECT
) -> dict[str, Any]:
    root = directory()
    if network.mode == Proxy.SYSTEM:
        raise DownloadError(Reason.SYSTEM_PROXY)
    return {
        **({"logger": NetworkTrace()} if os.getenv("CVD_DNS_TRACE") == "1" else {}),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "playlist_items": "1",
        "extract_flat": "in_playlist",
        "cachedir": False,
        "proxy": network.address.replace("socks5://", "socks5h://", 1),
        "geo_bypass": False,
        "enable_file_urls": False,
        "retries": 0,
        "fragment_retries": 0,
        "file_access_retries": 0,
        "extractor_retries": 0,
        "skip_unavailable_fragments": False,
        "concurrent_fragment_downloads": 1,
        "socket_timeout": 15,
        "ignoreerrors": False,
        "check_formats": False,
        "overwrites": False,
        "continuedl": False,
        "hls_prefer_native": True,
        "ffmpeg_location": str(root),
        "remote_components": [],
        "js_runtimes": {"deno": {"path": str(root / "deno.exe")}} if deno else {},
        "format": "bestvideo*/bestaudio/best",
        "progress_hooks": [hook],
    }


def format_count(raw: dict[str, Any]) -> int:
    return sum(
        f.get("protocol") not in {"mhtml", "images"}
        and not (f.get("vcodec") == f.get("acodec") == "none")
        for f in (raw.get("formats") or ())
    )


def extract(session: Any, url: str) -> dict[str, Any]:
    """Attribute a terminal failure only to a relevant, unresolved request."""
    failed: dict[RequestKind, Failure] = {}
    original = session.urlopen

    def observe(*args: Any, **kwargs: Any) -> Any:
        request = args[0] if args else kwargs.get("req", url)
        kind = category(
            request,
            RequestKind.PAGE if getattr(request, "url", request) == url else RequestKind.AUXILIARY,
        )
        try:
            response = original(*args, **kwargs)
        except Exception as exc:
            detail = classify(exc, Reason.EXTRACT)
            if kind != RequestKind.AUXILIARY:
                failed[kind] = request_facts(detail, request, kind)
            raise
        failed.pop(kind, None)
        return response

    def relevant() -> Failure | None:
        for kind in (RequestKind.MANIFEST, RequestKind.PLAYER, RequestKind.MEDIA, RequestKind.PAGE):
            if kind in failed:
                return failed[kind]
        return None

    session.urlopen = observe
    try:
        raw: dict[str, Any] = session.extract_info(url, download=False, process=False)
    except Exception as exc:
        detail = classify(exc, Reason.EXTRACT)
        cause = relevant()
        if cause and (detail.reason == cause.reason or detail.reason == Reason.EXTRACT):
            detail = cause
        raise DownloadError(detail.reason, detail=detail) from exc
    finally:
        session.urlopen = original
    count = format_count(raw)
    if os.getenv("CVD_DNS_TRACE") == "1" and sys.__stderr__:
        print("CVD provider media formats", count, file=sys.__stderr__, flush=True)
    if (
        not count
        and raw.get("_type", "video") == "video"
        and not raw.get("url")
        and "formats" in raw
        and not raw.get("_has_drm")
    ):
        detail = replace(relevant() or Failure(Reason.UNAVAILABLE), formats=0)
        raise DownloadError(detail.reason, detail=detail)
    return raw


def download_segments(session: Any, path: Path, data: dict[str, Any]) -> bool:
    """Match YoutubeDL.dl for one native track, owning its partial output on errors."""
    factory = importlib.import_module("yt_dlp.downloader").get_suitable_downloader
    fd = factory(data, session.params)(session, session.params)
    for hook in session._progress_hooks:
        fd.add_progress_hook(hook)
    info = session._copy_infodict(data)
    if info.get("http_headers") is None:
        info["http_headers"] = session._calc_headers(info)
    with ExitStack() as stack:
        # In the pinned FragmentFD, errors escaping HttpFD bypass _finish_frag_download.
        prepare = fd._prepare_frag_download

        def prepare_owned(ctx: dict[str, Any]) -> None:
            prepare(ctx)
            stack.callback(ctx["dest_stream"].close)

        fd._prepare_frag_download = prepare_owned
        ok, _ = fd.download(str(path), info)
        return bool(ok)


class Source:
    def __init__(
        self,
        emit: Callable[[Update], None],
        network: Network = DIRECT,
        check: Callable[[], None] = lambda: None,
    ) -> None:
        self.network = network
        self.check = check
        self.pacer = Pacer(network.rate, check) if network.rate else None
        self.emit = emit
        self.raw: dict[str, Any] = {}
        self.expected: Size | None = None
        self.stage = Stage.METADATA
        self.snapshot = Update(self.stage)
        self.last = 0.0
        self.exact: Size | None = None
        self.unreliable = False
        self.session: Any = None
        self.metadata_failure: Failure | None = None
        self.request_kind: RequestKind | None = None
        self.formats: int | None = None
        self.platform: Platform | None = None
        self.transport: Transport | None = None

    def progress(self, event: dict[str, Any]) -> None:
        finished = event.get("status") == "finished"
        if not finished and event.get("status") != "downloading":
            return
        # FragmentFD publishes cumulative bytes + fragment_index. A nested fragment
        # event and a multi-format aggregate have a different denominator.
        if ("fragment_info_dict" in event and "fragment_index" not in event) or event.get(
            "max_progress", 1
        ) not in (None, 1):
            return
        now = time.monotonic()
        done = int(positive(event.get("downloaded_bytes")) or 0)
        total = positive(event.get("total_bytes"))
        approx = positive(event.get("total_bytes_estimate"))
        if "fragment_index" in event and not finished:
            total = None
        if total:
            self.exact = Size(int(total))
        elif self.expected and not self.expected.approximate and not self.exact:
            self.exact = self.expected
        if approx and int(approx) <= done:
            self.unreliable = True
        size = self.exact
        if not size and not self.unreliable:
            size = Size(int(approx), True) if approx else self.expected
        if not finished and self.last and now - self.last < 0.2:
            return
        if (
            "fragment_index" in event
            and not finished
            and self.last
            and done < (self.snapshot.downloaded or 0)
        ):
            return
        self.last = now
        speed = positive(event.get("speed"))
        eta = positive(event.get("eta"))
        if self.exact and not finished:
            eta = (self.exact.bytes - done) / speed if speed and done < self.exact.bytes else None
        self.snapshot = Update(self.stage, done, size, speed, eta)
        self.emit(self.snapshot)

    @contextmanager
    def open(self, url: str, cached: Media | None = None) -> Iterator[Media]:
        if not installed(FFMPEG):
            raise DownloadError(Reason.FFMPEG)
        deno = installed(DENO)
        if youtube(urlsplit(url).hostname or ""):
            self.platform = Platform.YOUTUBE
            if not deno:
                raise DownloadError(Reason.JS)
        module = importlib.import_module("yt_dlp")
        with module.YoutubeDL(options(self.progress, deno, self.network)) as session:
            self.session = session
            if cached:
                self.raw = {
                    "duration": cached.duration,
                    "id": cached.identifier,
                    "extractor_key": cached.source,
                    "formats": [
                        {"url": url, "protocol": urlsplit(url).scheme, "format_id": track.format_id}
                        for track in cached.streams
                    ],
                }
                yield cached
                return
            try:
                raw = extract(session, url)
                self.formats = format_count(raw) if raw.get("formats") else None
                if raw.get("is_live") or raw.get("live_status") in {"is_live", "is_upcoming"}:
                    raise DownloadError(Reason.LIVE)
                if raw.get("_type") in {"playlist", "multi_video", "compat_list"}:
                    raise DownloadError(Reason.PLAYLIST)
                self.raw = session.process_ie_result(raw, download=False)
                self.formats = format_count(self.raw)
                if self.raw.get("direct") and len(self.raw.get("formats", ())) == 1:
                    fmt = self.raw["formats"][0]
                    self.validate_stream(fmt)
                    self.request_kind = RequestKind.MEDIA
                    self.transport = Transport.HTTP
                    if self.network.address or self.network.use_doh:
                        probe_bridge.enrich(session, self.raw, fmt)
                    else:
                        ffmpeg.enrich(self.raw, fmt)
                    self.transport = None
                media = normalize(self.raw)
                if self.raw.get("duration_approx") or self.raw.get("duration_is_estimate"):
                    media = replace(media, duration=None)
                self.platform = next(
                    (p for p in Platform if p.value == media.source.casefold()), self.platform
                )
                if (
                    self.raw.get("direct")
                    and len(self.raw.get("formats", ())) == 1
                    and self.raw["formats"][0].get("url") == url
                ):
                    media = replace(media, direct=True)
            except Exception as exc:
                self.metadata_failure = classify(exc, Reason.EXTRACT)
                raise DownloadError(
                    self.metadata_failure.reason, detail=self.metadata_failure
                ) from exc
            yield media

    @staticmethod
    def validate_stream(fmt: dict[str, Any]) -> None:
        url = fmt.get("url", "")
        parts = urlsplit(url)
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or fmt.get("has_drm")
            or fmt.get("protocol")
            not in {
                "http",
                "https",
                "m3u8",
                "m3u8_native",
                "http_dash_segments",
                "http_dash_segments_generator",
                "ism",
            }
        ):
            raise DownloadError(Reason.STREAM)
        expires = parse_qs(parts.query).get("expire", [""])[0]
        if expires.isdecimal() and len(expires) == 10 and int(expires) <= time.time():
            raise DownloadError(Reason.EXPIRED)

    def download(
        self,
        stream: Stream,
        stage: Stage,
        path: Path,
        work: Work | None = None,
        *,
        budget: Callable[[int, int], int] | None = None,
    ) -> None:
        point = work.point(path.name) if work else None
        if point and point.complete:
            return
        fmt = self.raw["formats"][stream.index]
        direct = fmt.get("protocol") in {"http", "https"} and not fmt.get("fragments")
        self.stage = stage
        self.request_kind = RequestKind.MEDIA
        self.transport = (
            (Transport.RANGE if work else Transport.HTTP) if direct else Transport.FRAGMENTS
        )
        self.validate_stream(fmt)
        if os.getenv("CVD_DNS_TRACE") == "1" and sys.__stderr__:
            print("CVD transport", stage.value, fmt["protocol"], file=sys.__stderr__, flush=True)
        if direct:
            if point and point.offset:
                self.emit(Update(stage, point.offset, Size(point.total)))
            try:
                transfer_http(
                    self.session,
                    fmt,
                    stage,
                    path,
                    point,
                    self.emit,
                    pacer=self.pacer,
                    budget=budget,
                    check=self.check,
                    same_route=not work or work.route == self.network.fingerprint,
                    initial_range=work is not None,
                    retries=3,
                    refresh=bool(
                        work
                        and point
                        and work.media.identifier
                        and work.media.source
                        and stream.format_id
                        and stream.container
                        and self.raw.get("id") == work.media.identifier
                        and (self.raw.get("extractor_key") or self.raw.get("extractor"))
                        == work.media.source
                        and fmt.get("format_id") == stream.format_id
                        and path.name in ("primary.bin", "sound.bin")
                        and work.matches_track(path.name, stream)
                    ),
                )
            except Exception as exc:
                detail = request_facts(classify(exc, Reason.STREAM), fmt["url"], RequestKind.MEDIA)
                raise DownloadError(detail.reason, detail=detail) from exc
            return
        if point or (work and (path.exists() or path.is_symlink())):
            raise DownloadError(Reason.RESUME)
        self.exact = None
        self.unreliable = False
        self.expected = stream.size
        self.last = 0
        self.snapshot = Update(stage, total=stream.size)
        self.emit(self.snapshot)
        data = {
            **fmt,
            "id": self.raw["id"],
            "title": self.raw.get("title"),
            "duration": self.raw.get("duration"),
        }
        # yt-dlp's RetryManager may stringify even the first (final) HTTP
        # failure before report_error. Observe only this worker's stream request.
        original = self.session.urlopen
        first: Failure | None = None

        def capture(call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            nonlocal first
            try:
                return call(*args, **kwargs)
            except Exception as exc:
                failure = request_facts(
                    classify(exc, Reason.STREAM),
                    args[0] if args and hasattr(args[0], "url") else fmt["url"],
                )
                if close := getattr(getattr(exc, "response", None), "close", None):
                    close()
                if first is None or first.reason == Reason.STREAM:
                    first = failure
                if failure.status == 416:
                    raise DownloadError(failure.reason, detail=failure) from exc
                if segmented:
                    # HttpFD otherwise retries 5xx and transport setup failures,
                    # and can issue an extra unbounded fallback request on 416.
                    interrupted = failure.reason in {
                        Reason.TIMEOUT,
                        Reason.RESET,
                        Reason.INCOMPLETE,
                    } or (
                        failure.reason in {Reason.NETWORK, Reason.STREAM}
                        and any(
                            isinstance(
                                link, (RemoteDisconnected, BrokenPipeError, ConnectionAbortedError)
                            )
                            for link in causes(exc)
                        )
                    )
                    if failure.status or not interrupted:
                        raise DownloadError(failure.reason, detail=failure) from exc
                raise

        segmented = fmt.get("protocol") in {"http_dash_segments", "m3u8_native"}
        params = getattr(self.session, "params", {}) if segmented else {}
        missing = object()
        old_retries = params.get("retries", missing)

        announced = time.monotonic()
        responses = ExitStack()

        def observe(*args: Any, **kwargs: Any) -> Any:
            nonlocal first, announced
            responses.close()
            self.request_kind = category(args[0], RequestKind.MEDIA) if args else RequestKind.MEDIA
            if segmented:
                self.check()
                first = None
                if time.monotonic() - max(self.last, announced) > 10:
                    announced = time.monotonic()
                    self.emit(replace(self.snapshot, speed=None, eta=None))
            if (
                self.transport == Transport.FRAGMENTS
                and args
                and hasattr(args[0], "extensions")
                and not (
                    fmt.get("protocol") == "m3u8_native"
                    and getattr(args[0], "url", None) == fmt["url"]
                )
            ):
                args[0].extensions.setdefault("timeout", 30)
            response = capture(original, *args, **kwargs)
            if hasattr(response, "close"):
                responses.callback(response.close)
            # Pinned networking.Response wraps transport errors in read(), too.
            reader = partial(capture, response.read)
            response.read = partial(self.pacer.read, reader) if self.pacer else reader
            return response

        # Native DASH/HLS creates one HttpFD per fragment. Do not retry the whole stream.
        if segmented:
            params["retries"] = 3
        self.session.urlopen = observe
        try:
            with responses:
                if segmented and isinstance(
                    self.session, importlib.import_module("yt_dlp").YoutubeDL
                ):
                    ok = download_segments(self.session, path, data)
                else:
                    ok, _ = self.session.dl(str(path), data)
        except DownloadError:
            raise
        except Exception as exc:
            if first and first.reason != Reason.STREAM:
                raise DownloadError(first.reason, detail=first) from exc
            raise provider_error(exc, Reason.STREAM) from exc
        finally:
            self.session.urlopen = original
            if segmented:
                if old_retries is missing:
                    params.pop("retries", None)
                else:
                    params["retries"] = old_retries
        if not ok or not path.is_file() or not path.stat().st_size:
            raise DownloadError(first.reason if first else Reason.STREAM, detail=first)

        if work or stage == Stage.VIDEO:
            with path.open("rb+") as f:
                os.fsync(f.fileno())
            size = path.stat().st_size
            self.emit(
                Update(stage, size, Size(size), point=receipt(path, LocalProgress(self.emit)))
            )


def isolate() -> None:
    """Set only in the worker, before importing yt-dlp or starting a tool."""
    for name in tuple(os.environ):
        if name.lower().endswith("_proxy") or name.upper() in {"FFREPORT", "DENO_AUTH_TOKENS"}:
            del os.environ[name]
    # The offline solver does not use Node. On PCs without node.exe Deno
    # would create a hard link to itself and invalidate the verified install.
    os.environ.update(
        YTDLP_NO_PLUGINS="1",
        DENO_NO_UPDATE_CHECK="1",
        DENO_NO_PROMPT="1",
        DENO_DISABLE_NODE_SHIM="1",
        NO_COLOR="1",
    )
