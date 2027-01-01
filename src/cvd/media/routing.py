"""Per-worker network constraints. All media still passes through yt-dlp's session."""

import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cvd.media.binaries import directory
from cvd.media.models import DownloadError, Reason
from cvd.network import Network


class Pacer:
    """One clock for the sequential inputs of a job, including fragments."""

    def __init__(
        self,
        rate: int,
        check: Callable[[], None],
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.rate = rate
        self.check = check
        self.clock = clock
        self.sleep = sleep
        self.block = min(65536, max(1, rate // 10))
        self.deadline = clock()

    def charge(self, size: int) -> None:
        # Accumulate at most one block of credit while the socket is idle.
        self.deadline = max(self.deadline, self.clock() - self.block / self.rate) + size / self.rate
        while (delay := self.deadline - self.clock()) > 0:
            self.check()
            self.sleep(min(0.05, delay))

    def read(self, reader: Callable[[int], bytes], amt: int | None = None) -> bytes:
        if amt is not None and amt >= 0:
            data = reader(min(amt, self.block))
            self.charge(len(data))
            return data
        parts = []
        while data := self.read(reader, self.block):
            parts.append(data)
        return b"".join(parts)


def restrict_worker(network: Network) -> None:
    """Called only inside a dedicated, one-attempt process after isolate()."""
    allowed: set[tuple[str, int]] = set()
    if network.address:
        proxy = urlsplit(network.address)
        assert proxy.hostname and proxy.port
        try:
            addresses = socket.getaddrinfo(proxy.hostname, proxy.port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise DownloadError(Reason.PROXY_DNS) from exc
        except OSError as exc:
            raise DownloadError(Reason.PROXY) from exc
        allowed = {(str(a[4][0]), proxy.port) for a in addresses}
        # Force urllib's Windows proxy_bypass to use an empty bypass list
        # instead of consulting the user's registry for every redirect.
        os.environ["no_proxy"] = " "

    def guard(event: str, args: tuple[Any, ...]) -> None:
        if event == "socket.connect" and network.address:
            address = args[1]
            if not isinstance(address, tuple) or address[:2] not in allowed:
                raise DownloadError(Reason.ROUTE)
        if event == "subprocess.Popen":
            command = str(args[1]).lower()
            executable = args[0] or (
                command.split('"')[1] if command.startswith('"') else command.split(" ", 1)[0]
            )
            name = Path(str(executable)).name.lower()
            # Reject native HLS fallback to an external network downloader.
            if name in ("ffmpeg.exe", "ffmpeg", "ffprobe.exe", "ffprobe"):
                remote = "https://" in command or "http://" in command
                if remote and (
                    name.startswith("ffmpeg")
                    or ((network.address or network.use_doh) and "http://127.0.0.1:" not in command)
                ):
                    raise DownloadError(Reason.ROUTE)
            elif name in ("deno.exe", "deno"):
                version = subprocess.list2cmdline(
                    [str(directory() / "deno.exe"), "--version"]
                ).lower()
                if (
                    command == version
                    and Path(str(executable)).resolve() == directory() / "deno.exe"
                ):
                    return
                if "--no-remote" not in command or not (
                    "--no-npm" in command or "--cached-only" in command
                ):
                    raise DownloadError(Reason.ROUTE)
            else:
                raise DownloadError(Reason.ROUTE)

    if network.constrained:
        sys.addaudithook(guard)
