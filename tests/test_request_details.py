"""Safe metadata attribution and explicit one-operation DNS selection."""

import asyncio
import json
from contextlib import suppress
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cvd import cli
from cvd.download_cli import Console
from cvd.media import engine
from cvd.media.diagnostics import category, explanation, report, route_facts
from cvd.media.models import (
    DownloadError,
    Failure,
    Reason,
    Request,
    RequestKind,
    Stage,
)
from cvd.media.source import extract
from cvd.network import DNS, Network, Proxy
from cvd.settings import Language, Settings, SettingsStore, decode
from cvd.tui import CvdApp
from cvd.tui.archive import restored_detail
from cvd.tui.download import DownloadPanel
from cvd.tui.forms import SettingsPanel
from cvd.tui.transfer import View

URL = "https://example.test/watch?v=id&token=secret13"
PLAYER = "https://example.test/youtubei/v1/player?key=secret13"
AUX = "https://example.test/youtubei/v1/next?name=secret13"


class Denied(OSError):
    status = 403


class Provider:
    def __init__(self, path: str, result: str) -> None:
        self.path = path
        self.result = result
        self.failed = False

    def urlopen(self, request: Any) -> object:
        if request.url == self.path and not self.failed:
            self.failed = True
            error = Denied("C:\\Users\\secret13\\profile " + self.path)
            raise error
        return object()

    def extract_info(self, url: str, **kwargs: Any) -> dict[str, Any]:
        for path in (url, AUX, PLAYER):
            with suppress(OSError):
                self.urlopen(SimpleNamespace(url=path))
        if self.result == "login":
            raise ValueError("Sign in to continue")
        if self.result == "recovered":
            self.urlopen(SimpleNamespace(url=self.path))
        if self.result == "ok":
            return {"formats": [{"vcodec": "avc1"}]}
        return {"formats": [{"protocol": "mhtml"}]}


@pytest.mark.parametrize(
    ("path", "result", "expected"),
    [
        (PLAYER, "empty", Reason.FORBIDDEN),
        (AUX, "empty", Reason.UNAVAILABLE),
        (PLAYER, "recovered", Reason.UNAVAILABLE),
        (PLAYER, "login", Reason.LOGIN),
        (AUX, "ok", None),
        (PLAYER, "ok", None),
    ],
)
def test_final_provider_request(path: str, result: str, expected: Reason | None) -> None:
    provider = Provider(path, result)
    original = provider.urlopen
    if not expected:
        assert extract(provider, URL)["formats"] and provider.urlopen == original
        return
    with pytest.raises(DownloadError) as failure:
        extract(provider, URL)
    assert provider.urlopen == original
    assert failure.value.reason == expected
    detail = failure.value.detail
    assert detail
    if expected == Reason.FORBIDDEN:
        assert (
            detail.request_kind == RequestKind.PLAYER
            and detail.status == 403
            and detail.formats == 0
        )
    else:
        assert detail.status is None and detail.request_kind is None


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        (URL, RequestKind.PAGE),
        (PLAYER, RequestKind.PLAYER),
        ("https://example.test/list.m3u8?secret13", RequestKind.MANIFEST),
        ("https://example.test/manifest/dash/id", RequestKind.MANIFEST),
        ("https://example.test/videoplayback?token=secret13", RequestKind.MEDIA),
    ],
)
def test_safe_details(path: str, kind: RequestKind) -> None:
    assert category(path) == kind
    base = Failure(
        Reason.FORBIDDEN, stage=Stage.METADATA, status=403, formats=0, offset=0, request_kind=kind
    )
    for route in (Network(dns=DNS.AUTO), Network(Proxy.MANUAL, "http://secret13.test:8123")):
        detail = route_facts(base, route)
        assert restored_detail(Reason.FORBIDDEN, json.loads(json.dumps(asdict(detail)))) == detail
        error = DownloadError(Reason.FORBIDDEN, Path(r"C:\Users\secret13"), detail=detail)
        error.__cause__ = Exception(path + " Authorization: Bearer secret13")
        info = report(error, False)
        assert all(
            k in info.splitlines()
            for k in (
                "request=" + kind.value,
                "network=" + route.mode.value,
                "http=403",
                "media_formats=0",
                "stage=metadata",
                "offset_bytes=0",
            )
        )
        assert not any(
            token in info
            for token in (
                "secret13",
                "Users",
                "example.test",
                "://",
                "token",
                "8123",
                "Authorization",
            )
        )
        if route.mode == Proxy.DIRECT:
            assert "dns_mode=auto" in info and "dns_result=resolved" in info
        else:
            assert "dns_mode=" not in info and "dns_result=via_proxy" in info
        for language in Language:
            console = Console(language, False)
            text = explanation(error, console.t, console.t("reason.forbidden"))
            assert "403" in text and console.t("diagnostic." + kind.value) in text
            assert "Cloudflare" not in text
    untrusted: Any = path
    forged = replace(
        base, request_kind=untrusted, dns=untrusted, formats=untrusted, offset=untrusted
    )
    assert "secret13" not in report(DownloadError(base.reason, detail=forged), False)


def refuse(calls: list[Network], request: Request) -> None:
    network = request.network
    calls.append(network)
    if network.mode == Proxy.DIRECT and network.dns == DNS.SYSTEM:
        fail = Failure(Reason.DNS, request_kind=RequestKind.PAGE)
    else:
        fail = Failure(Reason.FORBIDDEN, status=403, request_kind=RequestKind.PLAYER, formats=0)
    detail = route_facts(replace(fail, stage=Stage.METADATA, offset=0), network)
    raise DownloadError(fail.reason, detail=detail)


@pytest.mark.parametrize("language", list(Language))
def test_cli_once_explicit_save_and_proxy(
    configured: Settings,
    data_root: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    language: Language,
) -> None:
    path = data_root / "settings.json"
    initial = replace(configured, language=language).encode()
    path.write_bytes(initial)
    calls: list[Network] = []

    def run(request: Request, *args: Any, **kwargs: Any) -> None:
        refuse(calls, request)

    monkeypatch.setattr(engine, "run", run)
    assert cli.main(["--list", "--details", URL]) == 1
    text = capsys.readouterr().err
    assert "--auto-once" in text and "--save-auto" in text and "dns_result=failed" in text
    assert len(calls) == 1 and calls[0].dns == DNS.SYSTEM
    assert cli.main(["--list", "--auto-once", "--details", URL]) == 1
    text = capsys.readouterr().err
    assert "403" in text and "request=player" in text and "secret13" not in text
    assert "--auto-once" not in text and path.read_bytes() == initial
    assert cli.main(["--list", "--save-auto", URL]) == 1
    assert decode(path.read_bytes()).network.dns == DNS.AUTO
    assert [n.dns for n in calls] == [DNS.SYSTEM, DNS.AUTO, DNS.AUTO]
    proxy = replace(
        configured, language=language, network=Network(Proxy.MANUAL, "http://secret13.test:3128")
    )
    path.write_bytes(proxy.encode())
    capsys.readouterr()
    assert cli.main(["--list", "--save-auto", URL]) == 2
    text = capsys.readouterr().err
    assert Console(language, False).t("net.dns_proxy") in text
    assert path.read_bytes() == proxy.encode() and len(calls) == 3 and "secret13" not in text


@pytest.mark.parametrize("language", list(Language))
def test_once_tui(
    configured: Settings, data_root: Path, monkeypatch: pytest.MonkeyPatch, language: Language
) -> None:
    path = data_root / "settings.json"
    initial = replace(configured, language=language).encode()
    path.write_bytes(initial)
    calls: list[Network] = []
    copied: list[str] = []

    def run(request: Request, *args: Any, **kwargs: Any) -> None:
        refuse(calls, request)

    monkeypatch.setattr(engine, "run", run)
    monkeypatch.setattr("cvd.tui.download.windows.clipboard", copied.append)

    async def trial() -> None:
        app = CvdApp()
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.press("enter")
            panel = app.screen.query_one(DownloadPanel)
            panel.editor.value = URL
            await pilot.press("enter")
            await pilot.pause()
            assert panel.view == View.FAILED and panel.options()[0] == "dns"
            await pilot.press("enter")
            settings = app.screen.query_one(SettingsPanel)
            assert settings.options[settings.selected] == "once"
            assert "Cloudflare" in settings.listing.render().plain and len(calls) == 1
            await pilot.press("enter")
            await pilot.pause()
            assert [n.dns for n in calls] == [DNS.SYSTEM, DNS.AUTO]
            assert panel.view == View.FAILED and "dns" not in panel.options()
            assert "403" in panel.explanation() and "player" in panel.explanation().lower()
            assert path.read_bytes() == initial and app.settings.network.dns == DNS.SYSTEM
            await pilot.press("end", "up", "enter")
            assert (
                len(copied) == 1 and "request=player" in copied[0] and "secret13" not in copied[0]
            )
            assert "dns_mode=auto" in copied[0]
            await pilot.press("home", "enter")
            await pilot.pause()
            assert len(calls) == 3 and calls[-1].dns == DNS.SYSTEM

    asyncio.run(trial())


@pytest.mark.parametrize("version", [1, 2, 3])
def test_migration_backup_before_commit(
    version: int, configured: Settings, data_root: Path
) -> None:
    path = data_root / "settings.json"
    raw = json.loads(path.read_bytes())
    raw["schema_version"] = version
    del raw["encoder"], raw["motion"], raw["record_history"]
    if version == 3:
        raw["eye"] = {"motion": "full", "tracking": True, "glitch": False}
    if version < 2:
        del raw["network"]
    before = json.dumps(raw).encode()
    path.write_bytes(before)
    store = SettingsStore(path)
    original = store.load()
    assert not list(path.parent.glob("settings-*.bak"))
    store.save(replace(original, language=Language.EN))
    backups = list(path.parent.glob("settings-*.bak"))
    assert [file.read_bytes() for file in backups] == [before]
    assert decode(path.read_bytes()) == replace(configured, language=Language.EN)


@pytest.mark.parametrize("address", ["127.0.0.1", "[::1]"])
def test_failed_page_has_no_invented_dns_or_count(address: str) -> None:
    from cvd.media.diagnostics import request_facts
    from cvd.media.models import Resolution

    url = f"http://{address}:8123/watch?signature=secret13"
    base = Failure(Reason.FORBIDDEN, stage=Stage.METADATA, status=403, offset=0)
    fact = request_facts(base, SimpleNamespace(url=url), RequestKind.PAGE)
    direct = route_facts(fact, Network())
    assert direct.resolution == Resolution.LITERAL
    info = report(DownloadError(base.reason, detail=direct), False)
    assert "dns_result=literal" in info and "media_formats=unknown" in info
    assert not any(x in info for x in (address, "8123", "secret13", "signature"))
    assert (
        route_facts(fact, Network(Proxy.MANUAL, "http://example.test:3128")).resolution
        == Resolution.VIA_PROXY
    )
    assert restored_detail(base.reason, asdict(direct)) == direct
