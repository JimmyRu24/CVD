"""RFC 8484 wire messages for one isolated media worker."""

import base64
import ipaddress
import os
import re
import socket
import ssl
import sys
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
from importlib.resources import files
from queue import Empty, Queue
from threading import Lock, Thread, local
from typing import Any, TypeVar

import dns.exception
import dns.flags
import dns.message
import dns.rcode
import dns.rdatatype

from cvd.media.models import DownloadError, Reason
from cvd.network import DNS, Network

# Reviewed PSL subset. Do not send unknown search suffixes to public resolvers.
TLDS = frozenset(
    files("cvd.media").joinpath("tlds.txt").read_text("ascii").lower().splitlines()[1:]
)
LOCAL = (
    "localhost",
    "local",
    "internal",
    "localdomain",
    "lan",
    "corp",
    "home",
    "intranet",
    "private",
    "onion",
    "arpa",
    "example",
    "invalid",
    "test",
    "alt",
    "home.arpa",
    "localnet",
    "example.org",
    "example.net",
    "example.com",
    "svc.cluster.local",
)
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
T = TypeVar("T")


def public_name(name: str) -> bool:
    parts = name.split(".")
    return (
        len(name) <= 253
        and len(parts) > 1
        and parts[-1] in TLDS
        and not any(name == zone or name.endswith("." + zone) for zone in LOCAL)
        and all(LABEL.fullmatch(p) for p in parts)
    )


def public_ip(value: str) -> bool:
    ip = ipaddress.ip_address(value)
    if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        return not (ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip.is_site_local)
    return True


@dataclass(frozen=True)
class Answer:
    addresses: tuple[str, ...]
    ttl: int
    alias: str = ""


def parse(query: dns.message.Message, wire: bytes) -> Answer:
    try:
        msg = dns.message.from_wire(wire)
        if (
            not query.is_response(msg)
            or msg.question != query.question
            or msg.flags & dns.flags.TC
            or not isinstance(msg, dns.message.QueryMessage)
        ):
            raise DownloadError(Reason.DOH_INVALID)
        if msg.rcode() == dns.rcode.NXDOMAIN:
            raise DownloadError(Reason.DOH_NXDOMAIN)
        if msg.rcode() == dns.rcode.SERVFAIL:
            raise DownloadError(Reason.DOH_SERVFAIL)
        if msg.rcode() != dns.rcode.NOERROR:
            raise DownloadError(Reason.DOH_INVALID)
        result = msg.resolve_chaining()
        for link in result.cnames:
            if len(link) != 1 or not public_name(
                link[0].target.to_text(omit_final_dot=True).lower()
            ):
                raise DownloadError(Reason.DOH_INVALID)
        if result.answer is None:
            alias = (
                result.canonical_name.to_text(omit_final_dot=True).lower() if result.cnames else ""
            )
            return Answer((), result.minimum_ttl, alias)
        ips = tuple(str(record.address) for record in result.answer)
        if not all(public_ip(ip) for ip in ips):
            raise DownloadError(Reason.DOH_INVALID)
        return Answer(ips[:4], result.minimum_ttl)
    except (dns.exception.DNSException, ValueError, IndexError, AttributeError) as exc:
        raise DownloadError(Reason.DOH_INVALID) from exc


def exchange(provider: DNS, wire: bytes, timeout: float) -> bytes:
    host = {DNS.CLOUDFLARE: "cloudflare-dns.com", DNS.GOOGLE: "dns.google"}[provider]
    conn = HTTPSConnection(host, timeout=timeout, context=ssl.create_default_context())
    token = base64.urlsafe_b64encode(wire).rstrip(b"=").decode("ascii")
    try:
        conn.request(
            "GET", "/dns-query?dns=" + token, headers={"Accept": "application/dns-message"}
        )
        with conn.getresponse() as reply:
            if reply.status != 200:
                raise DownloadError(Reason.DOH)
            data = reply.read(65536)
            if (
                reply.headers.get_content_type() != "application/dns-message"
                or not 12 <= len(data) <= 65535
            ):
                raise DownloadError(Reason.DOH_INVALID)
            return data
    finally:
        conn.close()


def trace(state: str, host: str, mode: DNS) -> None:
    if os.getenv("CVD_DNS_TRACE") == "1" and sys.__stderr__:
        group = "other"
        for zone in ("youtube.com", "googlevideo.com"):
            if host == zone or host.endswith("." + zone):
                group = zone
        print(f"CVD DNS {mode.value} {group} {state}", file=sys.__stderr__, flush=True)


def bounded(calls: Sequence[Callable[[], T]], seconds: float, check: Callable[[], None]) -> list[T]:
    """Bound even getaddrinfo and TLS bootstrap. A late thread cannot publish a result."""
    deadline = time.monotonic() + seconds
    queue: Queue[tuple[int, T | Exception]] = Queue()

    def task(index: int, call: Callable[[], T]) -> None:
        try:
            queue.put((index, call()))
        except Exception as exc:
            queue.put((index, exc))

    check()
    for i, call in enumerate(calls):
        Thread(target=task, args=(i, call), daemon=True).start()
    answers: dict[int, T] = {}
    errors = []
    for _ in calls:
        while True:
            check()
            left = deadline - time.monotonic()
            if left <= 0:
                if answers:
                    return [answers[i] for i in sorted(answers)]
                raise TimeoutError
            try:
                index, value = queue.get(timeout=min(0.05, left))
                break
            except Empty:
                continue
        if isinstance(value, Exception):
            if isinstance(value, DownloadError) and value.reason in (
                Reason.DOH_INVALID,
                Reason.DOH_NXDOMAIN,
            ):
                raise value
            errors.append(value)
        else:
            answers[index] = value
    if not answers:
        raise errors[0]
    return [answers[i] for i in sorted(answers)]


class Resolver:
    """One cache per route and lifetime of a single worker, never persisted."""

    def __init__(
        self,
        mode: DNS,
        check: Callable[[], None],
        *,
        system: Callable[..., Any],
        send: Callable[[DNS, bytes, float], bytes] = exchange,
    ) -> None:
        self.mode = mode
        self.check = check
        self.system = system
        self.send = send
        self.local = local()
        self.lock = Lock()
        self.cache: OrderedDict[tuple[str, int], tuple[float, tuple[str, ...]]] = OrderedDict()

    def query(self, provider: DNS, host: str, kind: dns.rdatatype.RdataType) -> Answer:
        seen = set()
        ttl = 300
        self.local.bootstrap = True
        try:
            for _ in range(6):
                if host in seen or not public_name(host):
                    break
                seen.add(host)
                question = dns.message.make_query(host + ".", kind, id=0)
                answer = parse(question, self.send(provider, question.to_wire(), 3.5))
                ttl = min(ttl, answer.ttl)
                if answer.addresses:
                    return Answer(answer.addresses, ttl)
                if not answer.alias:
                    raise DownloadError(Reason.DOH_EMPTY)
                host = answer.alias
            raise DownloadError(Reason.DOH_INVALID)
        except TimeoutError as exc:
            raise DownloadError(Reason.DOH_TIMEOUT) from exc
        except (HTTPException, OSError) as exc:
            raise DownloadError(Reason.DOH) from exc
        finally:
            self.local.bootstrap = False

    def lookup(self, host: str, family: int) -> tuple[str, ...]:
        from functools import partial

        key = (host, family)
        with self.lock:
            cached = self.cache.get(key)
            if cached and time.monotonic() < cached[0]:
                self.cache.move_to_end(key)
                return cached[1]
        kinds = [dns.rdatatype.A, dns.rdatatype.AAAA]
        if family == socket.AF_INET:
            kinds = kinds[:1]
        elif family == socket.AF_INET6:
            kinds = kinds[1:]
        providers = (DNS.CLOUDFLARE, DNS.GOOGLE) if self.mode == DNS.AUTO else (self.mode,)
        for provider in providers:
            try:
                calls = [partial(self.query, provider, host, k) for k in kinds]
                try:
                    answers = bounded(calls, 5, self.check)
                except TimeoutError as exc:
                    raise DownloadError(Reason.DOH_TIMEOUT) from exc
            except DownloadError as exc:
                trace(exc.reason.value, host, provider)
                if provider == providers[-1] or exc.reason not in (Reason.DOH, Reason.DOH_TIMEOUT):
                    raise
                continue
            ips = tuple(ip for data in answers for ip in data.addresses)
            ttl = min(a.ttl for a in answers)
            if ttl:
                with self.lock:
                    self.cache[key] = (time.monotonic() + ttl, ips)
                    if len(self.cache) > 128:
                        self.cache.popitem(last=False)
            trace("answer", host, provider)
            return ips
        raise DownloadError(Reason.DOH)

    def resolve(
        self, host: Any, port: Any, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
    ) -> Any:
        def system() -> Any:
            return self.system(host, port, family, type, proto, flags)

        if (
            self.mode == DNS.SYSTEM
            or getattr(self.local, "bootstrap", False)
            or flags & socket.AI_NUMERICHOST
        ):
            return system()
        if not isinstance(host, (bytes, str)) or family not in (0, socket.AF_INET, socket.AF_INET6):
            return system()
        try:
            name = (
                (
                    host.decode("ascii")
                    if isinstance(host, bytes)
                    else host.encode("idna").decode("ascii")
                )
                .lower()
                .removesuffix(".")
            )
        except UnicodeError:
            return system()
        if not public_name(name):
            return system()
        self.check()
        with self.lock:
            entry = self.cache.get((name, family))
            hit = entry is not None and time.monotonic() < entry[0]
        if self.mode == DNS.AUTO and not hit:
            try:
                result = bounded([system], 4, self.check)[0]
                if result:
                    trace("resolved", name, DNS.SYSTEM)
                    return result
            except (socket.gaierror, TimeoutError):
                pass
            trace("fallback", name, DNS.AUTO)
        try:
            ips = self.lookup(name, family)
        except DownloadError as exc:
            if exc.reason == Reason.CANCELLED:
                raise
            raise ResolverError(exc.reason) from exc
        rows = []
        for ip in ips:
            try:
                rows.extend(
                    self.system(ip, port, family, type, proto, flags | socket.AI_NUMERICHOST)
                )
            except socket.gaierror:
                # A disabled address family must not discard usable numeric peers.
                continue
        if not rows:
            raise ResolverError(Reason.DOH_EMPTY)
        self.check()
        return rows


class ResolverError(socket.gaierror):
    def __init__(self, reason: Reason) -> None:
        super().__init__(socket.EAI_FAIL, reason.value)
        self.failure = reason


@contextmanager
def install(network: Network, check: Callable[[], None]) -> Iterator[None]:
    """Only the disposable process owning one operation may use this adapter."""
    import multiprocessing

    if not network.use_doh:
        yield
        return
    if multiprocessing.parent_process() is None:
        raise DownloadError(Reason.ROUTE)
    original = socket.getaddrinfo
    resolver = Resolver(network.dns, check, system=original)
    try:
        socket.getaddrinfo = resolver.resolve
        yield
    finally:
        socket.getaddrinfo = original
