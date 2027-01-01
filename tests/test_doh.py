"""Offline resolution, isolation, transport and preferences."""

import asyncio
import hashlib
import importlib
import json
import multiprocessing
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import dns.message
import dns.rcode
import dns.rrset
import pytest
import trustme

from cvd.media import doh
from cvd.media.http_stream import transfer_http
from cvd.media.models import DownloadError, Failure, Reason, Stage, Stream
from cvd.media.source import Source, options
from cvd.network import DNS, Network, Proxy
from cvd.settings import Language, Settings, decode

HOST = "cvd-dns-unit.com"
IP = "93.184.216.34"


def test_psl_preserves_the_public_resolver_boundary() -> None:
    # Canonical set from the previous release, independent of file header and order.
    labels = "\n".join(sorted(doh.TLDS)) + "\n"
    expected = "6d44b0469ca01c6b5037a5f1597289cc2f7a20519bec4302e5136d31e14ce572"
    assert hashlib.sha256(labels.encode("ascii")).hexdigest() == expected
    assert doh.public_name("cdn.youtube.com")
    assert doh.public_name("site.xn--p1ai")
    assert not doh.public_name("printer.hotel")
    assert not doh.public_name("service.onion")
    assert not doh.public_name("server.home.arpa")


def answer(raw: bytes, ip: str = IP, ttl: int = 30) -> bytes:
    request = dns.message.from_wire(raw)
    reply = dns.message.make_response(request)
    q = request.question[0]
    if q.rdtype == dns.rdatatype.A:
        reply.answer.append(dns.rrset.from_text(q.name, ttl, "IN", "A", ip))
    return reply.to_wire()


def broken(host: str, port: int, *args: Any) -> Any:
    if host == IP:
        return socket.getaddrinfo(host, port, *args)
    raise socket.gaierror(11001, "offline")


@pytest.mark.parametrize("mode", list(DNS))
def test_modes(mode: DNS) -> None:
    called = []

    def exchange(provider: DNS, wire: bytes, timeout: float) -> bytes:
        called.append(provider)
        return answer(wire)

    resolver = doh.Resolver(mode, lambda: None, system=broken, send=exchange)
    if mode == DNS.SYSTEM:
        with pytest.raises(socket.gaierror):
            resolver.resolve(HOST, 443)
        assert not called
        return
    for _ in range(2):
        assert resolver.resolve(HOST, 443)[0][4][0] == IP
    assert called == [DNS.CLOUDFLARE if mode == DNS.AUTO else mode] * 2


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "print",
        "1.2.3.4",
        "::1",
        "192.168.10.8",
        "local.",
        "x.local",
        "a.home.arpa",
        "a.lan",
        "a.localhost",
        "example.com",
        "foo.corp",
        "a.officeinternal",
        "private.internal",
        "x.onion",
        "wpad",
        "foo.test",
        "a.invalid",
        "my.site.localdomain",
        "a.in-addr.arpa",
        "abc.priv",
    ],
)
def test_local(host: str) -> None:
    r = doh.Resolver(
        DNS.GOOGLE, lambda: None, system=lambda *_: ["local"], send=lambda *_: pytest.fail("leak")
    )
    assert r.resolve(host, 80) == ["local"]


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "169.254.1.1",
        "10.0.0.1",
        "192.168.1.2",
        "100.64.0.2",
        "224.1.1.1",
        "fc00::1",
        "fe80::2",
        "::1",
        "::ffff:127.0.0.1",
        "2002:7f00:1::",
        "ff02::1",
    ],
)
def test_unsafe_reply(address: str) -> None:
    q = dns.message.make_query(HOST, "AAAA" if ":" in address else "A")
    msg = dns.message.make_response(q)
    msg.answer.append(dns.rrset.from_text(HOST + ".", 60, "IN", q.question[0].rdtype, address))
    with pytest.raises(DownloadError) as failed:
        doh.parse(q, msg.to_wire())
    assert failed.value.reason == Reason.DOH_INVALID


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("nx", Reason.DOH_NXDOMAIN),
        ("fail", Reason.DOH_SERVFAIL),
        ("empty", Reason.DOH_EMPTY),
        ("bad", Reason.DOH_INVALID),
        ("name", Reason.DOH_INVALID),
        ("timeout", Reason.DOH_TIMEOUT),
        ("https", Reason.DOH),
    ],
)
def test_bad_answers(fault: str, reason: Reason) -> None:
    def exchange(provider: DNS, raw: bytes, timeout: float) -> bytes:
        assert provider == DNS.GOOGLE
        if fault == "timeout":
            raise TimeoutError
        if fault == "https":
            raise ssl.SSLError()
        if fault == "bad":
            return b"not dns"
        q = dns.message.from_wire(raw)
        if fault == "name":
            q = dns.message.make_query("wrong.com", "A", id=q.id)
        reply = dns.message.make_response(q)
        reply.set_rcode(
            {"nx": dns.rcode.NXDOMAIN, "fail": dns.rcode.SERVFAIL}.get(fault, dns.rcode.NOERROR)
        )
        return reply.to_wire()

    r = doh.Resolver(DNS.GOOGLE, lambda: None, system=lambda *_: pytest.fail("leak"), send=exchange)
    with pytest.raises(doh.ResolverError) as error:
        r.resolve(HOST, 443, socket.AF_INET)
    assert error.value.failure == reason


def test_fallback_cache_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    called = []

    def exchange(provider: DNS, raw: bytes, timeout: float) -> bytes:
        called.append(provider)
        if provider == DNS.CLOUDFLARE:
            raise OSError
        request = dns.message.from_wire(raw)
        reply = dns.message.make_response(request)
        reply.answer.extend(
            [
                dns.rrset.from_text(HOST + ".", 1, "IN", "CNAME", "alias.com."),
                dns.rrset.from_text("alias.com.", 60, "IN", "A", IP),
            ]
        )
        return reply.to_wire()

    r = doh.Resolver(DNS.AUTO, lambda: None, system=broken, send=exchange)
    assert r.resolve(HOST, 443, socket.AF_INET)[0][4][0] == IP
    assert called == [DNS.CLOUDFLARE, DNS.GOOGLE]
    clock = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: clock() + 2)
    assert r.resolve(HOST, 443, socket.AF_INET)[0][4][0] == IP
    assert called == [DNS.CLOUDFLARE, DNS.GOOGLE] * 2


def test_cancel_and_proxy() -> None:
    def cancel() -> None:
        raise DownloadError(Reason.CANCELLED)

    with pytest.raises(DownloadError) as failure:
        doh.Resolver(DNS.AUTO, cancel, system=broken).resolve(HOST, 443)
    assert failure.value.reason == Reason.CANCELLED
    for scheme in ("http", "socks5"):
        network = Network(Proxy.MANUAL, scheme + "://gateway.com:8080", dns=DNS.GOOGLE)
        before = socket.getaddrinfo
        with doh.install(network, cancel):
            assert not network.use_doh and socket.getaddrinfo is before
    assert Network(dns=DNS.AUTO).fingerprint != Network().fingerprint == ""
    assert Network(dns=DNS.GOOGLE).fingerprint != Network(dns=DNS.CLOUDFLARE).fingerprint


def test_legacy_and_invalid(configured: Settings) -> None:
    raw = json.loads(configured.encode())
    del raw["network"]["dns"]
    assert decode(json.dumps(raw).encode()) == configured
    for value in (True, 0, "", "public", None):
        raw["network"]["dns"] = value
        with pytest.raises(ValueError):
            decode(json.dumps(raw).encode())


@pytest.mark.parametrize("language", list(Language))
def test_settings_and_return(language: Language, configured: Settings, data_root: Path) -> None:
    from dataclasses import replace

    from cvd.tui import CvdApp
    from cvd.tui.download import DownloadPanel
    from cvd.tui.forms import SettingsPanel
    from cvd.tui.transfer import View

    path = data_root / "settings.json"
    path.write_bytes(replace(configured, language=language).encode())

    async def run() -> None:
        app = CvdApp()
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.press(
                "end", "up", "up", "enter", "end", "up", "up", "up", "enter", "end", "enter", "down"
            )
            panel = app.screen.query_one(SettingsPanel)
            assert panel.submenu == "dns"
            assert all(p in panel.listing.render().plain for p in ("Cloudflare", "Google"))
            await pilot.press("escape")
            assert decode(path.read_bytes()).network.dns == DNS.SYSTEM
            await pilot.press("enter", "down")
            await pilot.resize_terminal(26, 7)
            assert ">" in panel.listing.render().plain
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert decode(path.read_bytes()).network.dns == DNS.AUTO
            await pilot.resize_terminal(110, 34)
            await pilot.press("enter", "home", "enter")
            await app.workers.wait_for_complete()
            assert app.settings.network.dns == DNS.SYSTEM
            await pilot.press("escape", "escape", "home", "enter")
            download = app.screen.query_one(DownloadPanel)
            url = "https://" + HOST + "/clip"
            download.editor.value = url
            download.failure = DownloadError(Reason.DNS)
            download.switch(View.FAILED)
            await pilot.press("enter")
            assert app.screen.query_one(SettingsPanel).submenu == "dns"
            await pilot.press("end", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert decode(path.read_bytes()).network.dns == DNS.GOOGLE
            assert (
                download.view == View.ENTRY
                and download.editor.value == url
                and download.editor.has_focus
            )
            assert not app.session.draft

    asyncio.run(run())


CDN = "cdn." + HOST
WRONG = "wrong." + HOST
PAYLOAD = bytes(range(256)) * 256


def peer(port: int, backend: str, ca: str, folder: Path) -> None:
    from unittest.mock import patch

    from cvd.media.source import isolate

    isolate()
    original = socket.getaddrinfo
    failed = []

    def system(host: str, number: int, *args: Any) -> Any:
        if host in ("cloudflare-dns.com", "dns.google"):
            assert number == 443
            return original("127.0.0.1", port, *args)
        if host == IP:
            return original("127.0.0.1", number, *args)
        failed.append(host)
        raise socket.gaierror(11001, "offline")

    network = Network(dns=DNS.AUTO if backend == "Requests" else DNS.GOOGLE)
    module = importlib.import_module("yt_dlp")
    source = Source(lambda _: None, network)
    context = ssl.create_default_context(cafile=ca)
    with (
        patch.object(socket, "getaddrinfo", system),
        patch("certifi.where", return_value=ca),
        patch.object(ssl, "create_default_context", return_value=context),
    ):
        with (
            doh.install(network, lambda: None),
            module.YoutubeDL(options(source.progress, False, network)) as session,
        ):
            handlers = session._request_director.handlers
            for name in list(handlers):
                if name != backend:
                    handlers.pop(name)
            assert list(handlers) == [backend]
            root = f"https://{HOST}:{port}/"
            transfer_http(
                session,
                {"url": root + "start?private=1"},
                Stage.VIDEO,
                folder / "direct",
                None,
                lambda _: None,
            )
            assert (folder / "direct").read_bytes() == PAYLOAD
            for protocol in ("http_dash_segments", "m3u8_native"):
                fmt: dict[str, Any] = {
                    "url": root + "list.m3u8",
                    "protocol": protocol,
                    "ext": "mp4",
                    "format_id": "x",
                }
                if protocol == "http_dash_segments":
                    fmt["fragments"] = [{"url": root + "a.ts"}, {"url": root + "b.ts"}]
                source.session = session
                source.raw = {"id": "local", "title": "local", "formats": [fmt]}
                target = folder / protocol
                source.download(Stream(0, "x", "mp4", "h264", "aac"), Stage.VIDEO, target)
                assert target.read_bytes() == PAYLOAD * 2
            with pytest.raises(Exception) as rejected:
                session.urlopen(f"https://{WRONG}:{port}/untrusted")
            assert "certificate" in str(rejected.value).lower()
        assert socket.getaddrinfo is system
        if network.dns == DNS.AUTO:
            assert sorted(failed) == sorted([HOST, CDN, WRONG])
        else:
            assert not failed
    assert socket.getaddrinfo is original


def test_tls_workers(tmp_path: Path) -> None:
    import base64
    import subprocess
    import sys
    from urllib.parse import urlsplit

    ca = trustme.CA()
    ca_path = tmp_path / "test-cert.pem"
    ca.cert_pem.write_to_path(ca_path)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    providers = ("cloudflare-dns.com", "dns.google")
    ca.issue_cert(HOST, CDN, *providers).configure_cert(ctx)
    names: list[str] = []

    def sni(sock: Any, name: str | None, context: Any) -> None:
        assert name
        names.append(name)

    ctx.set_servername_callback(sni)
    requests: list[tuple[str, str, str]] = []
    lookups: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            host = self.headers["Host"].split(":")[0]
            key = urlsplit(self.path).path
            kind = "video/mp4"
            if host in providers:
                assert key == "/dns-query" and self.headers["Accept"] == "application/dns-message"
                assert not self.headers.get("Cookie") and not self.headers.get("Authorization")
                raw = base64.urlsafe_b64decode(self.path.partition("?dns=")[2] + "===")
                q = dns.message.from_wire(raw).question[0]
                lookups.append((host, str(q.name).rstrip(".")))
                kind = "application/dns-message"
                payload = answer(raw)
            else:
                requests.append((host, self.path, self.headers.get("Range", "")))
                if key == "/start":
                    self.send_response(302)
                    self.send_header("Location", f"https://{CDN}:{server.server_port}/movie?key=ok")
                    self.end_headers()
                    return
                payload = PAYLOAD
                if key == "/list.m3u8":
                    payload = (
                        b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\na.ts\n"
                        b"#EXTINF:1,\nb.ts\n#EXT-X-ENDLIST\n"
                    )
            self.send_response(206 if key == "/movie" else 200)
            if key == "/movie":
                self.send_header("Content-Range", f"bytes 0-{len(payload) - 1}/{len(payload)}")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Content-Type", kind)
            self.end_headers()
            self.wfile.write(payload)

    before = socket.getaddrinfo
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            procs = []
            for backend in ("Requests", "Urllib"):
                target = tmp_path / backend
                target.mkdir()
                procs.append(
                    subprocess.Popen(
                        [
                            sys.executable,
                            __file__,
                            str(server.server_port),
                            backend,
                            ca_path,
                            target,
                        ],
                        cwd=target,
                    )
                )
            for p in procs:
                assert p.wait(timeout=45) == 0
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait()
            server.shutdown()
            thread.join()
    assert socket.getaddrinfo is before
    for provider in providers:
        assert provider in names
        assert {host for p, host in lookups if p == provider} == {HOST, CDN, WRONG}
    assert {HOST, CDN, WRONG} <= set(names)
    assert requests.count((HOST, "/start?private=1", "bytes=0-")) == 2
    assert requests.count((CDN, "/movie?key=ok", "bytes=0-")) == 2
    assert all(host != WRONG for host, _, _ in requests)


def test_family_fallback_and_cache_limit() -> None:
    def system(host: str, port: int, *args: Any) -> Any:
        if ":" in host:
            raise socket.gaierror(socket.EAI_FAMILY, "disabled")
        assert host == IP or host == "8.8.8.8"
        return socket.getaddrinfo(host, port, *args)

    def exchange(provider: DNS, wire: bytes, timeout: float) -> bytes:
        query = dns.message.from_wire(wire)
        reply = dns.message.make_response(query)
        q = query.question[0]
        ips = [IP, "8.8.8.8"] if q.rdtype == dns.rdatatype.A else ["2606:4700:4700::1111"]
        reply.answer.append(dns.rrset.from_text(q.name, 3600, "IN", q.rdtype, *ips))
        return reply.to_wire()

    r = doh.Resolver(DNS.GOOGLE, lambda: None, system=system, send=exchange)
    assert {row[4][0] for row in r.resolve(HOST, 443)} == {IP, "8.8.8.8"}
    for i in range(129):
        r.lookup(f"test{i}." + HOST, socket.AF_INET)
    assert len(r.cache) == 128 and (HOST, 0) not in r.cache
    assert max(expiry for expiry, _ in r.cache.values()) <= time.monotonic() + 300


def test_system_success_no_doh_and_no_invalid_fallback() -> None:
    r = doh.Resolver(
        DNS.AUTO, lambda: None, system=lambda *_: ["ok"], send=lambda *_: pytest.fail("leak")
    )
    assert r.resolve(HOST, 443) == ["ok"]

    def invalid(provider: DNS, wire: bytes, timeout: float) -> bytes:
        assert provider == DNS.CLOUDFLARE
        return answer(wire, "127.0.0.1")

    r = doh.Resolver(DNS.AUTO, lambda: None, system=broken, send=invalid)
    with pytest.raises(doh.ResolverError) as error:
        r.resolve(HOST, 443, socket.AF_INET)
    assert error.value.failure == Reason.DOH_INVALID


def test_bounded_wait_and_cancel() -> None:
    release = threading.Event()
    started = threading.Event()

    def blocked() -> bool:
        started.set()
        return release.wait(2)

    def check() -> None:
        if started.is_set():
            raise DownloadError(Reason.CANCELLED)

    try:
        with pytest.raises(TimeoutError):
            doh.bounded([blocked], 0.04, lambda: None)
        started.clear()
        with pytest.raises(DownloadError) as error:
            doh.bounded([blocked], 1, check)
        assert error.value.reason == Reason.CANCELLED
    finally:
        release.set()


def test_no_storyboard_quality_error() -> None:
    from cvd.media.source import extract

    class Session:
        def urlopen(self) -> None:
            raise DownloadError(Reason.FORBIDDEN, detail=Failure(Reason.FORBIDDEN, status=403))

        def extract_info(self, url: str, **kwargs: Any) -> dict[str, Any]:
            with pytest.raises(DownloadError):
                self.urlopen()
            return {"formats": [{"protocol": "mhtml"}]}

    session = Session()
    original = session.urlopen
    with pytest.raises(DownloadError) as rejected:
        extract(session, "unused")
    assert rejected.value.reason == Reason.FORBIDDEN and session.urlopen == original


if __name__ == "__main__":
    import sys

    proc = multiprocessing.get_context("spawn").Process(
        target=peer, args=(int(sys.argv[1]), sys.argv[2], sys.argv[3], Path(sys.argv[4]))
    )
    proc.start()
    proc.join(35)
    if proc.is_alive():
        proc.kill()
        proc.join()
    assert proc.exitcode == 0
