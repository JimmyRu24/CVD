"""Reduce provider errors to bounded, typed facts at the worker boundary."""

import ipaddress
import math
import re
import socket
import ssl
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import replace
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
from importlib.metadata import PackageNotFoundError, version
from urllib.parse import urlsplit

from cvd import __version__
from cvd.media.files import file_error
from cvd.media.models import (
    DownloadError,
    Failure,
    Platform,
    Reason,
    RequestKind,
    Resolution,
    Stage,
    Transport,
)
from cvd.network import DNS, Network, Proxy


def causes(error: BaseException) -> Iterator[BaseException]:
    """Visit explicit wrapper links, including yt-dlp's saved exc_info."""
    todo = deque([(error, 0)])
    seen: set[int] = set()
    while todo and len(seen) < 32:
        node, depth = todo.popleft()
        if id(node) in seen:
            continue
        seen.add(id(node))
        yield node
        if depth >= 8:
            continue
        info = getattr(node, "exc_info", None)
        links = [getattr(node, k, None) for k in ("source_error", "cause", "reason", "__cause__")]
        if isinstance(info, tuple) and len(info) >= 2:
            links.append(info[1])
        for attr in ("unexpected_errors", "exceptions", "args"):
            group = getattr(node, attr, None)
            if isinstance(group, (list, tuple)):
                links.extend(group[:8])
        links.append(node.__context__)
        todo.extend((link, depth + 1) for link in links if isinstance(link, BaseException))


def wait_seconds(error: BaseException) -> int | None:
    with suppress(ValueError, TypeError, OverflowError, AttributeError, OSError):
        response = getattr(error, "response", None)
        headers = getattr(response, "headers", None) or getattr(error, "headers", None)
        if headers:
            raw = headers.get("Retry-After", "").strip()
            if re.fullmatch(r"[0-9]{1,9}", raw):
                return int(raw)
            if len(raw) <= 64 and raw.endswith(" GMT"):
                value = parsedate_to_datetime(raw)
                if value.tzinfo:
                    return max(0, math.ceil(value.timestamp() - time.time()))
    return None


def http_failure(status: int, error: BaseException) -> Failure:
    reason = {
        401: Reason.LOGIN,
        403: Reason.FORBIDDEN,
        407: Reason.PROXY_AUTH,
        404: Reason.NOT_FOUND,
        408: Reason.TIMEOUT,
        429: Reason.RATE,
        451: Reason.RESTRICTED,
    }.get(status, Reason.SERVER if status >= 500 else Reason.NETWORK)
    return Failure(
        reason, status=status, retry_after=wait_seconds(error) if status == 429 else None
    )


def classify(error: BaseException, default: Reason) -> Failure:
    fallback = Failure(default)
    for exc in causes(error):
        if isinstance(exc, DownloadError):
            return exc.detail or Failure(exc.reason)
        status = getattr(exc, "status", None) or getattr(exc, "code", None)
        if isinstance(status, int) and 400 <= status <= 599:
            return http_failure(int(status), exc)
        name = type(exc).__name__
        code = None
        if isinstance(exc, OSError):
            number = getattr(exc, "winerror", None) or exc.errno
            if type(number) is int and -(2**31) <= number < 2**31:
                code = number
        if isinstance(exc, socket.gaierror) or code == 11001 or name == "NameResolutionError":
            for node in causes(exc):
                failure = getattr(node, "failure", None)
                if isinstance(node, socket.gaierror) and isinstance(failure, Reason):
                    return Failure(failure)
            return Failure(Reason.DNS, code=code)
        if (
            isinstance(exc, TimeoutError)
            or code == 10060
            or name in ("ReadTimeout", "ConnectTimeout", "ReadTimeoutError", "ConnectTimeoutError")
        ):
            return Failure(Reason.TIMEOUT, code=code)
        if isinstance(exc, ConnectionResetError) or code == 10054:
            return Failure(Reason.RESET, code=code)
        if isinstance(exc, ssl.SSLError) or name in ("SSLError", "CertificateVerifyError"):
            # Requests wraps an interrupted TLS stream as an SSL error as well.
            # Keep certificate failures and all ambiguous handshakes terminal.
            chain = tuple(causes(exc))
            if not any(
                isinstance(node, ssl.SSLCertVerificationError)
                or type(node).__name__ == "CertificateVerifyError"
                for node in chain
            ) and any(isinstance(node, ssl.SSLEOFError) for node in chain):
                return Failure(Reason.INCOMPLETE, code=code)
            return Failure(Reason.TLS, code=code)
        if isinstance(exc, IncompleteRead) or name in ("IncompleteRead", "ContentTooShortError"):
            fallback = Failure(Reason.INCOMPLETE)
        elif isinstance(exc, ConnectionError) and fallback.reason != Reason.INCOMPLETE:
            fallback = Failure(Reason.NETWORK, code=code)
        elif isinstance(exc, OSError):
            kind = file_error(exc, default)
            if kind != default:
                return Failure(kind, code=code)
        if name in ("ProxyError", "Socks5Error"):
            if "tunnel connection failed: 407" in str(exc).casefold() or (
                name == "Socks5Error" and getattr(exc, "code", None) in (2, 255)
            ):
                return Failure(Reason.PROXY_AUTH)
            return Failure(Reason.PROXY)
        if name == "UnsupportedError":
            return Failure(Reason.SITE)
        if name == "GeoRestrictedError":
            return Failure(Reason.RESTRICTED)
        if name == "ExtractorError" and fallback.reason == default:
            fallback = Failure(Reason.EXTRACT)
    # RetryManager can flatten the final error into text. Match known markers
    # locally only. Never copy a substring of the message into the result.
    if fallback.reason in (Reason.INCOMPLETE, Reason.NETWORK) and fallback.reason != default:
        return fallback
    try:
        text = str(error)[:4096].lower()
    except Exception:
        return fallback
    # Do not interpret arbitrary URL components as a provider message.
    text = re.sub(r"https?://\S+", "", text)
    if re.search(r"\[(?:winerror|errno) 11001\]", text):
        return Failure(Reason.DNS, code=11001)
    if re.search(r"\[(?:winerror|errno) 10054\]", text):
        return Failure(Reason.RESET, code=10054)
    match = re.search(r"\bhttp error ([45]\d\d)\b", text)
    if match:
        return http_failure(int(match[1]), error)
    for reason, markers in (
        (Reason.REMOVED, ("has been removed", "has been deleted", "removed by the uploader")),
        (Reason.SITE, ("unsupported url",)),
        (Reason.LOGIN, ("sign in", "login required", "private video", "requires authentication")),
        (Reason.RESTRICTED, ("drm protected", "not available in your country")),
        (Reason.QUALITY, ("requested format is not available", "requested format not available")),
        (Reason.TIMEOUT, ("timed out", "timeout error")),
        (Reason.DNS, ("failed to resolve", "getaddrinfo failed")),
        (Reason.RESET, ("connection reset by peer",)),
        (Reason.INCOMPLETE, ("content too short", "more expected")),
        (Reason.TLS, ("certificate_verify_failed", "certificate verify failed")),
        (Reason.NETWORK, ("network is unreachable",)),
        (Reason.RATE, ("too many requests",)),
        (Reason.SPACE, ("no space left on device", "errno 28")),
        (Reason.JS, ("no supported javascript runtime", "no js runtime")),
    ):
        if any(m in text for m in markers):
            return Failure(reason)
    return fallback


def category(request: object, default: RequestKind = RequestKind.PAGE) -> RequestKind:
    url = getattr(request, "url", request)
    if not isinstance(url, str):
        return default
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        return RequestKind.AUXILIARY
    if path.startswith("/youtubei/") and path.rstrip("/").endswith("/player"):
        return RequestKind.PLAYER
    if path.endswith((".m3u8", ".mpd", ".ism")) or "/manifest/" in path:
        return RequestKind.MANIFEST
    if path.endswith((".mp4", ".webm", ".m4a", ".mp3", ".ts", ".m4s")) or "/videoplayback" in path:
        return RequestKind.MEDIA
    if path in ("/watch", "/") or path.startswith(("/shorts/", "/embed/")):
        return RequestKind.PAGE
    return default


def request_facts(detail: Failure, request: object, kind: RequestKind | None = None) -> Failure:
    """Distinguish IP literals without retaining the request or guessing a DNS service."""
    result = replace(detail, request_kind=kind) if kind else detail
    value = getattr(request, "url", request)
    if isinstance(value, str):
        with suppress(ValueError):
            ipaddress.ip_address(urlsplit(value).hostname or "")
            result = replace(result, resolution=Resolution.LITERAL)
    return result


def route_facts(detail: Failure, network: Network) -> Failure:
    if network.mode != Proxy.DIRECT:
        resolution = Resolution.VIA_PROXY
    elif detail.resolution == Resolution.LITERAL:
        resolution = Resolution.LITERAL
    elif detail.reason == Reason.DNS or detail.reason.value.startswith("doh"):
        resolution = Resolution.FAILED
    elif detail.status is not None:
        resolution = Resolution.RESOLVED
    else:
        resolution = Resolution.UNKNOWN
    return replace(
        detail,
        route=network.mode,
        dns=network.dns if network.mode == Proxy.DIRECT else None,
        resolution=resolution,
    )


def explanation(error: DownloadError, t: Callable[[str], str], message: str) -> str:
    detail = error.detail
    if not detail:
        return message
    if detail.status == 429 and detail.retry_after is not None:
        message = f"{t('diagnostic.wait')} {detail.retry_after} {t('download.second')}"
    if detail.request_kind and detail.status:
        message = t("diagnostic." + detail.request_kind.value) + " · " + message
    if (
        detail.route
        and detail.route != Proxy.DIRECT
        and error.reason
        in {
            Reason.PROXY,
            Reason.FORBIDDEN,
            Reason.PROXY_AUTH,
            Reason.PROXY_DNS,
            Reason.NETWORK,
            Reason.DNS,
            Reason.TIMEOUT,
        }
    ):
        message += " " + t("net.dns_proxy")
    if detail.stage in (
        Stage.METADATA,
        Stage.AUDIO,
        Stage.VIDEO,
        Stage.MERGE,
        Stage.ENCODE,
        Stage.VERIFY,
        Stage.PUBLISH,
    ):
        return t("stage." + detail.stage.value) + " · " + message
    return message


def report(error: DownloadError, audio: bool) -> str:
    """A fixed vocabulary, independent of provider messages and filesystem paths."""
    detail = error.detail or Failure(error.reason)
    lines = ["CVD " + __version__]
    with suppress(PackageNotFoundError):
        release = version("yt-dlp")
        if re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,4}", release):
            lines.append("yt-dlp " + release)
    lines.append("mode=" + ("audio" if audio else "video"))
    for name, value, kind in (
        ("platform", detail.platform, Platform),
        ("stage", detail.stage, Stage),
        ("category", detail.reason, Reason),
        ("transport", detail.transport, Transport),
        ("request", detail.request_kind, RequestKind),
        ("network", detail.route, Proxy),
        ("dns_mode", detail.dns, DNS),
        ("dns_result", detail.resolution, Resolution),
    ):
        if isinstance(value, kind):
            lines.append(f"{name}={value.value}")
        elif name in {"stage", "request", "network", "dns_result"}:
            lines.append(f"{name}=unknown")
    for name, n in (
        ("http", detail.status),
        ("system", detail.code),
        ("retry_after_s", detail.retry_after),
        ("media_formats", detail.formats),
        ("offset_bytes", detail.offset),
        ("bytes", detail.downloaded),
        ("total_bytes", detail.total),
        ("bytes_per_s", detail.speed),
    ):
        if type(n) is int and -(2**31) <= n < 2**63:
            lines.append(f"{name}={n}")
        elif name in {"http", "media_formats", "offset_bytes"}:
            lines.append(f"{name}=unknown")
    return "\n".join(lines)
