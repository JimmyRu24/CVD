"""Fetch only the two pinned release assets, in a disposable network worker."""

import http.client
import importlib
import os
import ssl
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from threading import Event
from urllib.parse import urljoin, urlsplit

import certifi

from cvd.media import doh
from cvd.media.binaries import DENO, FFMPEG, Archive
from cvd.media.models import DownloadError, Reason
from cvd.media.process import Port, worker
from cvd.media.routing import Pacer, restrict_worker
from cvd.media.source import isolate
from cvd.network import Network

HOSTS = frozenset(
    {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
)
LIMIT = 256 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Status:
    action: str
    name: str = ""
    done: int = 0
    size: int = 0
    attempt: int = 1


Report = Callable[[Status], None]


def trusted(url: str) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc not in HOSTS
        or not parsed.path.startswith("/")
        or "\\" in url
        or any(ord(char) < 33 for char in url)
    ):
        raise ValueError("untrusted release URL")
    return url


def connection(host: str, network: Network) -> http.client.HTTPSConnection:
    tls = ssl.create_default_context(cafile=certifi.where())
    if not network.address:
        return http.client.HTTPSConnection(host, timeout=18, context=tls)
    proxy = urlsplit(network.address)
    assert proxy.hostname and proxy.port
    if proxy.scheme == "http":
        tunnel = http.client.HTTPSConnection(proxy.hostname, proxy.port, timeout=18, context=tls)
        tunnel.set_tunnel(host, 443)
        return tunnel
    helper = importlib.import_module("yt_dlp.networking._helper")
    opts = helper.make_socks_proxy_opts(network.address.replace("socks5://", "socks5h://", 1))
    sock = helper.create_connection(
        (proxy.hostname, proxy.port),
        timeout=18,
        _create_socket_func=partial(helper.create_socks_proxy_socket, (host, 443), opts),
    )
    conn = http.client.HTTPSConnection(host, timeout=18, context=tls)
    try:
        conn.sock = tls.wrap_socket(sock, server_hostname=host)
    except BaseException:
        sock.close()
        raise
    return conn


def fetch(package: Archive, target: Path, network: Network, report: Report, attempt: int) -> None:
    url = trusted(package.url)
    pacer = Pacer(network.rate, lambda: None) if network.rate else None
    for _ in range(5):
        endpoint = urlsplit(url)
        assert endpoint.hostname
        with closing(connection(endpoint.hostname, network)) as conn:
            path = endpoint.path + ("?" + endpoint.query if endpoint.query else "")
            conn.request(
                "GET", path, headers={"Accept-Encoding": "identity", "User-Agent": "CVD-Setup"}
            )
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    if not location:
                        raise ValueError("missing redirect")
                    url = trusted(urljoin(url, location))
                    continue
                if response.status in (408, 500, 502, 503, 504):
                    raise ConnectionError
                if response.status != 200 or response.getheader("Content-Range"):
                    raise ValueError("release unavailable")
                total = int(response.getheader("Content-Length") or 0)
                if (
                    total < 0
                    or total > LIMIT
                    or response.getheader("Content-Encoding", "identity") != "identity"
                ):
                    raise ValueError("invalid release size")
                last = 0.0
                done = 0
                with target.open("xb") as file:
                    while data := response.read(pacer.block if pacer else 128 * 1024):
                        done += len(data)
                        if done > LIMIT or (total and done > total):
                            raise ValueError("oversized release")
                        if file.write(data) != len(data):
                            raise OSError
                        if pacer:
                            pacer.charge(len(data))
                        if time.monotonic() - last >= 0.15 or done == total:
                            last = time.monotonic()
                            report(
                                Status(
                                    "download", package.url.rsplit("/", 1)[1], done, total, attempt
                                )
                            )
                    if not done or (total and done != total):
                        raise ConnectionError
                    file.flush()
                    os.fsync(file.fileno())
                return
    raise ValueError("too many redirects")


def download(package: Archive, folder: Path, network: Network, report: Report) -> None:
    name = package.url.rsplit("/", 1)[1]
    for attempt in range(1, 4):
        report(Status("download", name, attempt=attempt))
        partial_path = folder / f"{name}.{attempt}.part"
        try:
            fetch(package, partial_path, network, report, attempt)
        except (ssl.SSLError, PermissionError, FileExistsError):
            raise
        except (OSError, http.client.HTTPException) as error:
            if attempt == 3 or (
                not isinstance(error, (ConnectionError, TimeoutError, http.client.HTTPException))
                and getattr(error, "winerror", None) not in (10053, 10054, 10060, 11002)
            ):
                raise
            partial_path.unlink(missing_ok=True)
            time.sleep(attempt)
        else:
            partial_path.rename(folder / name)
            return


def child(port: Port) -> None:
    try:
        request = port.recv()
        if not isinstance(request, tuple):
            raise ValueError
        folder, settings = request
        isolate()
        network = settings.resolve()
        restrict_worker(network)
        with doh.install(network, lambda: None):
            for package in (FFMPEG, DENO):
                download(package, folder, network, port.send)
        port.send(True)
    except Exception:
        port.send(False)


def obtain(folder: Path, network: Network, stop: Event, report: Report) -> None:
    with worker(child) as port:
        port.send((folder, network))
        last = time.monotonic()
        while not stop.is_set():
            if time.monotonic() - last > 65:
                raise DownloadError(Reason.TIMEOUT)
            if not port.poll(0.08):
                continue
            result = port.recv()
            if result is True:
                return
            if not isinstance(result, Status):
                raise DownloadError(Reason.NETWORK)
            last = time.monotonic()
            report(result)
    raise DownloadError(Reason.CANCELLED)
