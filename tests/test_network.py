"""No personal settings, proxy, DNS resolution or account involved."""

import asyncio
import json
import socket
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pytest

from cvd.media.models import DownloadError, Reason
from cvd.media.routing import Pacer
from cvd.network import KIB, MIB, Network, Proxy, endpoint, parse_rate
from cvd.settings import Language, Settings, SettingsStore, Theme, decode
from cvd.tui import CvdApp
from cvd.tui.forms import SettingsPanel


@pytest.mark.parametrize(
    "value",
    [
        "http://localhost:3128",
        "http://[::1]:65535",
        "socks5://127.0.0.1:1",
        "socks5://[2001:db8::1]:1080",
        "http://proxy.example:123",
    ],
)
def test_endpoint(value: str) -> None:
    assert endpoint(value) == value
    assert value not in repr(Network(Proxy.MANUAL, value))


@pytest.mark.parametrize(
    "value",
    [
        "",
        "localhost:8080",
        "https://host:8080",
        "socks://host:1",
        "http://host",
        "http://:123",
        "http://a:p@host:80",
        "http://a@host:80",
        "http://host:80/",
        "http://host:80#",
        "http://host:80?",
        "http://host:80/path",
        "http://host:0",
        "http://host:65536",
        "http://::1:80",
        "http://256.0.0.1:80",
        "http://-test:123",
        "http://ho\tst:80",
        "http://a:10\n",
        "http://localhost: 1",
        "http://[::1]end:23",
        "http://a..b:8",
    ],
)
def test_bad_endpoint(value: str) -> None:
    with pytest.raises(ValueError):
        Network(Proxy.MANUAL, value)


@pytest.mark.parametrize(
    "value",
    [
        "0",
        "1",
        "-1 KiB/s",
        "1 kb/s",
        "0.5 KiB/s",
        "10000 MiB/s",
        "NaN",
        "1.0001 MiB/s",
        "1e5 KiB/s",
    ],
)
def test_bad_rate(value: str) -> None:
    with pytest.raises(ValueError):
        parse_rate(value)


def test_network_settings(configured: Settings, data_root: Path) -> None:
    assert parse_rate("1,5 МиБ/\u0441") == parse_rate("1.5 MiB/s") == 1536 * KIB
    assert parse_rate("1 KiB/s") == 1024
    assert parse_rate("1024 MiB/s") == 1024 * MIB
    path = data_root / "settings.json"
    old = json.loads(path.read_bytes())
    del old["network"]
    old["schema_version"] = 1
    old.pop("encoder")
    old.pop("motion")
    old.pop("record_history")
    assert parse_rate("1,1 МиБ/\u0441") == 1153434
    assert parse_rate("1.1 KiB/s") == 1126
    raw = json.dumps(old).encode()
    path.write_bytes(raw)
    store = SettingsStore(path)
    assert store.load() == configured and configured.setup_complete
    assert path.read_bytes() == raw
    new = replace(configured, network=Network(Proxy.MANUAL, "http://[::1]:8080", 2 * MIB))
    store.save(new)
    assert SettingsStore(path).load() == new
    for change in (
        {"mode": "bad"},
        {"rate": True},
        {"rate": -1},
        {"address": "http://user:pass@proxy:1"},
        {"mode": "system"},
        {"extra": "value"},
    ):
        data = json.loads(path.read_bytes())
        data["network"].update(change)
        with pytest.raises(ValueError):
            decode(json.dumps(data).encode())


def test_system(monkeypatch: pytest.MonkeyPatch) -> None:
    net = Network(Proxy.SYSTEM, rate=MIB)
    monkeypatch.setattr("cvd.network.windows_proxy", lambda: "localhost:1234")
    assert net.resolve() == Network(Proxy.MANUAL, "http://localhost:1234", MIB)
    for entry in (
        "",
        "http=local:80;https=other:85",
        "https://invalid:443",
        "socks5://local:123",
        "http://user:pass@proxy:9",
    ):
        monkeypatch.setattr("cvd.network.windows_proxy", lambda value=entry: value)
        with pytest.raises(ValueError):
            net.resolve()


def test_pacing() -> None:
    now = 0.0
    ticks = []

    def sleep(delay: float) -> None:
        nonlocal now
        ticks.append(delay)
        now += delay

    def check() -> None:
        if now >= 13:
            raise DownloadError(Reason.CANCELLED)

    pacer = Pacer(KIB, check, lambda: now, sleep)
    assert len(pacer.read(BytesIO(b"a" * KIB).read)) == KIB
    assert now == pytest.approx(1)
    now += 10
    pacer.charge(KIB)
    assert 11.89 < now < 12 and max(ticks) <= 0.05
    with pytest.raises(DownloadError, match="cancelled"):
        pacer.charge(4 * KIB)
    assert now < 13.06


@pytest.mark.parametrize(
    ("language", "theme"), [(Language.RU, Theme.SYSTEM), (Language.EN, Theme.BLACK)]
)
def test_menu(
    configured: Settings,
    data_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    language: Language,
    theme: Theme,
) -> None:
    path = data_root / "settings.json"
    saved = replace(configured, language=language, theme=theme).encode()
    path.write_bytes(saved)

    def denied(*args: object, **kwargs: object) -> None:
        pytest.fail("No network or Windows setting read expected")

    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr("cvd.network.windows_proxy", denied)
    if language == Language.EN:
        monkeypatch.setenv("NO_COLOR", "1")

    async def run() -> None:
        app = CvdApp()
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.press("end", "up", "up", "enter", "end", "up", "up", "up", "enter")
            panel = app.screen.query_one(SettingsPanel)
            assert panel.editor and panel.options == ("parallel", "proxy", "speed", "dns")
            await pilot.press("down", "enter", "end", "enter", "q")
            assert bool(panel.manual) and panel.editor.value == "q"
            panel.editor.value = "http://user:private92@host:8080"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert str(panel.error) == "bad_address" and path.read_bytes() == saved
            panel.editor.value = "http://localhost:80"
            await pilot.press("escape")
            assert not panel.manual and path.read_bytes() == saved
            await pilot.press("enter")
            panel.editor.value = "socks5://[::1]:1080"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert decode(path.read_bytes()).network == Network(Proxy.MANUAL, "socks5://[::1]:1080")
            await pilot.press("down", "enter", "end", "enter")
            panel.editor.value = "0 MiB/s"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert panel.error == "bad_rate" and not app.settings.network.rate
            panel.editor.value = "1.5 MiB/s"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert decode(path.read_bytes()).network.rate == 1536 * KIB
            await pilot.resize_terminal(26, 7)
            await pilot.press("up", "enter", "home", "down", "enter")
            await app.workers.wait_for_complete()
            assert app.settings.network.mode == Proxy.SYSTEM
            await pilot.press("escape", "down", "enter")
            privacy = app.screen.query_one(SettingsPanel)
            assert privacy.options == ("record", "private") and privacy.active == "record"
            await pilot.press("down", "enter")
            await app.workers.wait_for_complete()
            assert not app.settings.record_history and not decode(path.read_bytes()).record_history
            await pilot.press("enter")
            await pilot.resize_terminal(110, 34)
            await pilot.press("escape", "down", "down", "enter", "down", "enter")
            await app.workers.wait_for_complete()
            assert decode(path.read_bytes()) == Settings()

    asyncio.run(run())
