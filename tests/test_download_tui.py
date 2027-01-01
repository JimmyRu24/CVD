"""Drive the real Textual controls with a deterministic blocking engine peer."""

import asyncio
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from queue import Empty, Queue
from threading import Event

import pytest
from textual import events
from textual.pilot import Pilot

from cvd import windows
from cvd.domain import Job, JobState
from cvd.media import engine
from cvd.media.models import (
    DownloadError,
    Media,
    Progress,
    Reason,
    Request,
    Result,
    Size,
    Stage,
    Stream,
    Update,
)
from cvd.settings import Language, Theme
from cvd.tui import CvdApp
from cvd.tui.download import DownloadPanel
from cvd.tui.transfer import Transfer, View

pytestmark = pytest.mark.usefixtures("configured")
URL = "https://example.invalid/watch?v=qQ&token=private52"
SIZES = ((160, 50), (120, 40), (80, 24), (72, 24), (71, 24), (60, 20), (40, 15), (26, 7))
SAMPLE = Media(
    "id",
    "[bold] Длинное название " + "пример " * 23 + "終",
    None,
    "Sample",
    125,
    tuple(
        Stream(i, "internal", "mp4", "avc1", "aac", height, 3840, fps, Size(height * 100000, True))
        for i, (height, fps) in enumerate(
            [
                (2160, 60),
                (2160, 30),
                (1440, 60),
                (1080, 30),
                (720, 30),
                (480, 30),
                (360, 30),
                (240, 25),
                (144, 25),
            ]
        )
    ),
)


class Peer:
    def __init__(self) -> None:
        self.media = SAMPLE
        self.calls: list[Request] = []
        self.wait = False
        self.early = False
        self.failure: Reason | None = None
        self.steps: Queue[Update | Reason | View | None] = Queue()
        self.stopped = Event()
        self.release = Event()
        self.release.set()

    def run(
        self,
        request: Request,
        folder: Path,
        client: Transfer,
        progress: Callable[[Progress], None],
        stop: Event,
        *,
        job: Job,
    ) -> Result:
        self.calls.append(request)

        def send(update: Update) -> None:
            progress(Progress(replace(job, state=JobState.RUNNING), update))

        try:
            send(Update(Stage.METADATA))
            if self.wait:
                assert stop.wait(10)
                raise DownloadError(Reason.CANCELLED)
            if self.failure:
                raise DownloadError(self.failure)
            send(Update(Stage.CHOICE))
            plan = engine.select(self.media, request, None, client)
            client.selected(self.media, plan)
            path = folder / ("Пример [video]." + plan.extension)
            if self.early:
                client.copy(path)
            send(Update(Stage.AUDIO if request.audio else Stage.VIDEO))
            while not stop.is_set():
                try:
                    step = self.steps.get(timeout=0.03)
                except Empty:
                    continue
                if isinstance(step, Update):
                    send(step)
                elif isinstance(step, Reason):
                    raise DownloadError(step)
                elif step is View.COPY:
                    try:
                        client.copy(path)
                    except DownloadError as exc:
                        ready = folder / ".cvd-test" / "ready.mp4"
                        ready.parent.mkdir()
                        ready.write_bytes(b"sample")
                        raise DownloadError(exc.reason, ready) from exc
                else:
                    path.write_bytes(b"sample")
                    return Result(path, 6, replace(job, state=JobState.COMPLETED))
            assert self.release.wait(5)
            raise DownloadError(Reason.CANCELLED)
        finally:
            self.stopped.set()


@pytest.fixture
def peer(monkeypatch: pytest.MonkeyPatch) -> Peer:
    adapter = Peer()
    monkeypatch.setattr(engine, "run", adapter.run)
    return adapter


async def enter(app: CvdApp, pilot: Pilot[None], audio: bool = False) -> DownloadPanel:
    if audio:
        await pilot.press("down")
    await pilot.press("enter")
    panel = app.screen.query_one(DownloadPanel)
    assert app.focused is panel.editor and not bool(app.animation.busy)
    panel.editor.value = URL
    return panel


async def expect(panel: DownloadPanel, view: View) -> None:
    for _ in range(100):
        if panel.view == view:
            return
        await asyncio.sleep(0.02)
    pytest.fail(f"{view} expected, got {panel.view}, {panel.failure}")


async def expect_active(app: CvdApp, panel: DownloadPanel) -> None:
    for _ in range(150):
        if panel.update.stage in (Stage.AUDIO, Stage.VIDEO) and app.animation.busy:
            return
        await asyncio.sleep(0.02)
    pytest.fail(f"Expected active playback animation during transfer, got {panel.update.stage}")


def progress(app: CvdApp) -> str:
    """The gyroscope can contain percent glyphs. Inspect the complete download panel."""
    panel = app.screen.query_one(DownloadPanel).region
    rows = app.screen._compositor.render_strips()
    return "\n".join(line.crop(panel.x, panel.right).text for line in rows[panel.y : panel.bottom])


def screen(app: CvdApp) -> str:
    return "\n".join(line.text for line in app.screen._compositor.render_strips())


def test_editor(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def paste() -> str:
        calls.append("read")
        return "  " + URL + "\r\n"

    monkeypatch.setattr(windows, "clipboard", paste)

    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(26, 7)) as pilot:
            p = await enter(app, pilot)
            await pilot.press("ctrl+a", "backspace", "enter")
            assert not calls and not p.editor.value and p.message == "invalid"
            p.editor.post_message(events.Paste(URL + "\n" + URL))
            await pilot.pause()
            assert p.message == "multiple" and not p.editor.value
            p.editor.post_message(events.Paste(" " + URL + "a" * 600 + "\n"))
            await pilot.pause()
            assert p.editor.value == URL + "a" * 600 and p.editor.size.width < 26
            for key in ("ctrl+v", "ctrl+shift+v", "shift+insert"):
                await pilot.press("ctrl+a", key)
                assert p.editor.value == URL
            assert len(calls) == 3
            await pilot.press("home", "delete", "end", "left", "right", "q", "Q", "backspace")
            assert p.editor.value == URL[1:] + "q" and not peer.calls
            await pilot.press("escape")
            assert len(app.screen_stack) == 1

    asyncio.run(check())


def test_analysis_stop_and_stale_messages(peer: Peer) -> None:
    peer.wait = True

    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            p = await enter(app, pilot)
            await pilot.press("enter", "enter", "enter")
            old = p.transfer
            assert len(peer.calls) == 1 and old and not bool(app.animation.busy)
            assert "Получение информации" in screen(app) and "%" not in progress(app)
            await pilot.press("escape")
            await expect(p, View.ENTRY)
            assert p.editor.value == URL and old.stop.is_set()
            peer.wait = False
            await pilot.press("enter")
            await expect(p, View.VIDEO)
            app.session.deliver(old, Update(Stage.AUDIO))
            assert not bool(app.animation.busy) and len(peer.calls) == 2
            await pilot.press("escape")
            await expect(p, View.ENTRY)
            assert p.item is None and app.session.draft is None

    asyncio.run(check())


@pytest.mark.parametrize("language", list(Language))
def test_choose_progress_and_resize(
    peer: Peer, language: Language, monkeypatch: pytest.MonkeyPatch
) -> None:
    if language == Language.EN:
        monkeypatch.setenv("NO_COLOR", "1")
        monkeypatch.setenv("COLORFGBG", "0;15")

    async def check() -> None:
        app = CvdApp()
        app.language = language
        app.set_appearance(Theme.BLACK if language == Language.RU else Theme.SYSTEM)
        async with app.run_test(size=(120, 40)) as pilot:
            p = await enter(app, pilot)
            await pilot.press("enter")
            await expect(p, View.VIDEO)
            text = screen(app)
            assert text.count("2160p") == 2 and "60 FPS" in text and "30 FPS" in text
            assert "[bold]" in text and "internal" not in text and "~" in text
            assert not bool(app.animation.busy)
            for size in SIZES:
                await pilot.resize_terminal(*size)
                await pilot.press("end")
                assert "144p" in screen(app) and ">" in screen(app)
                await pilot.press("home")
                assert app.t("download.best") in screen(app)
            await pilot.press("down", "down", "enter")
            await expect(p, View.WORK)
            data = p.transfer
            assert (
                data and data.plan and data.plan.quality.primary.fps == 30 and len(peer.calls) == 1
            )
            assert bool(app.animation.busy)
            peer.steps.put(Update(Stage.VIDEO, 1099, None, 300000))
            await pilot.pause(0.22)
            assert "%" not in progress(app)
            peer.steps.put(Update(Stage.VIDEO, 1024, Size(1024, True), 477, 13))
            await pilot.pause(0.22)
            text = screen(app)
            assert "1.0 KB" in text and f"477 B/{app.t('download.second')}" in text
            assert "%" not in progress(app) and "~1.0 KB" not in text and "00:13" not in text
            for i in range(6241):
                peer.steps.put(Update(Stage.VIDEO, i, Size(10000), 12400000, 16))
            await pilot.pause(0.4)
            assert peer.steps.empty() and p.update.downloaded == 6240
            for size in reversed(SIZES):
                await pilot.resize_terminal(*size)
                await pilot.pause(0.07)
                text = screen(app)
                assert "62.4%" in text and app.t("stage.video") in text
                assert p.transfer is data
            assert f"12.4 MB/{app.t('download.second')}" in text and "00:16" in text
            for stage in (Stage.AUDIO, Stage.MERGE, Stage.ENCODE, Stage.VERIFY):
                peer.steps.put(Update(stage))
                await pilot.pause(0.1)
                assert p.update.stage == stage and bool(app.animation.busy)
                assert "%" not in progress(app) and "MB/s" not in screen(app)
            await pilot.press("X")
            await expect(p, View.CONFIRM)
            peer.steps.put(None)
            await expect(p, View.DONE)
            assert not bool(app.animation.busy)
            assert p.result and p.result.path.name in screen(app) and "6 B" in screen(app)

    asyncio.run(check())


@pytest.mark.parametrize(("keys", "rate"), [((), 320), (("down", "down"), 192), (("end",), None)])
def test_audio(peer: Peer, keys: tuple[str, ...], rate: int | None) -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(120, 40)) as pilot:
            p = await enter(app, pilot, True)
            await pilot.press("enter")
            await expect(p, View.AUDIO)
            assert "M4A" in screen(app) and "~5.0 MB" in screen(app)
            await pilot.press(*keys, "enter")
            await expect_active(app, p)
            assert p.transfer and p.transfer.plan and p.transfer.plan.mp3_rate == rate
            assert bool(app.animation.busy)
            await pilot.press("ctrl+c")
            assert app._exit_task
            await app._exit_task
            assert peer.stopped.is_set() and app.return_code == 130

    asyncio.run(check())


@pytest.mark.parametrize(
    "choice", ["original", "compatible", "cancel", "silent", "no_audio", "early", "late"]
)
def test_decisions(peer: Peer, choice: str) -> None:
    async def check() -> None:
        if choice in ("original", "compatible", "cancel"):
            peer.media = replace(
                SAMPLE, streams=(replace(SAMPLE.streams[0], video="vp9", audio="opus"),)
            )
        if choice in ("silent", "no_audio"):
            peer.media = replace(SAMPLE, streams=(replace(SAMPLE.streams[0], audio=""),))
        peer.early = choice == "early"
        app = CvdApp()
        async with app.run_test(size=(120, 40)) as pilot:
            p = await enter(app, pilot, choice == "no_audio")
            await pilot.press("enter")
            if choice == "no_audio":
                await expect(p, View.FAILED)
                assert (
                    p.options()[0] == "edit" and p.failure and p.failure.reason == Reason.NO_AUDIO
                )
                return
            await expect(p, View.VIDEO)
            await pilot.press("enter")
            if choice in ("original", "compatible", "cancel"):
                await expect(p, View.TRANSCODE)
                assert not bool(app.animation.busy)
                if choice == "cancel":
                    await pilot.press("escape")
                    await expect(p, View.ENTRY)
                    return
                if choice == "original":
                    await pilot.press("down")
                await pilot.press("enter")
                assert (
                    p.transfer
                    and p.transfer.plan
                    and p.transfer.plan.transcode == (choice == "compatible")
                )
            elif choice == "silent":
                await expect(p, View.SILENT)
                await pilot.press("enter")
            else:
                if choice == "late":
                    peer.steps.put(View.COPY)
                    await pilot.pause(0.1)
                await expect(p, View.COPY)
                assert p.selected == 0 and not bool(app.animation.busy)
                if choice == "late":
                    await pilot.press("enter")
                    await expect(p, View.CANCELLED)
                    assert (
                        p.failure and p.failure.recovery and p.failure.recovery.name == "ready.mp4"
                    )
                    assert "ready.mp4" in p.body.render().plain.replace("\n", "")
                    return
                await pilot.press("down", "enter")
            await expect_active(app, p)
            assert (
                bool(app.animation.busy)
                and p.transfer
                and p.transfer.choice == p.transfer.choices[0]
            )
            await pilot.press("x", "enter", "x", "down")
            peer.release.clear()
            await pilot.press("enter")
            await expect(p, View.STOPPING)
            assert p.transfer.stop.is_set()
            peer.release.set()
            await expect(p, View.CANCELLED)
            assert not bool(app.animation.busy)
            await pilot.press("enter")
            await expect(p, View.ENTRY)

    asyncio.run(check())


def test_failed_retry_and_redaction(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    peer.failure = Reason.NETWORK
    copied: list[str] = []
    monkeypatch.setattr(windows, "clipboard", copied.append)

    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            p = await enter(app, pilot)
            await pilot.press("enter")
            await expect(p, View.FAILED)
            await pilot.press("down", "down", "enter")
            assert (
                len(copied) == 1 and "category=network" in copied[0] and "mode=video" in copied[0]
            )
            assert "private52" not in screen(app) + copied[0] and URL not in copied[0]
            await pilot.press("up", "enter")
            assert p.editor.value == URL
            peer.failure = Reason.LOGIN
            await pilot.press("enter")
            await expect(p, View.FAILED)
            peer.failure = None
            await pilot.press("enter")
            await expect(p, View.VIDEO)
            assert len(peer.calls) == 3 and all(r.url == URL for r in peer.calls)
            await pilot.press("enter")
            peer.steps.put(Update(Stage.ENCODE))
            peer.steps.put(Reason.ENCODE)
            await expect(p, View.FAILED)
            assert not bool(app.animation.busy)
            await pilot.press("end", "enter")
            assert len(app.screen_stack) == 1

    asyncio.run(check())


def test_success_actions(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[tuple[Path, bool]] = []

    def launch(path: Path, folder: bool) -> None:
        opened.append((path, folder))
        if len(opened) == 2:
            raise OSError

    monkeypatch.setattr(windows, "launch", launch)

    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(120, 40)) as pilot:
            p = await enter(app, pilot)
            await pilot.press("enter", "enter")
            peer.steps.put(None)
            await expect(p, View.DONE)
            assert p.result
            file = p.result.path
            await pilot.press("enter", "down", "enter")
            assert opened == [(file, False), (file, True)] and str(p.message) == "open_error"
            await asyncio.to_thread(file.unlink)
            await pilot.press("enter")
            assert p.message == "missing" and len(opened) == 2
            await pilot.press("down", "enter")
            assert not p.editor.value and app.focused is p.editor

    asyncio.run(check())


def test_close_during_choice(peer: Peer) -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            p = await enter(app, pilot)
            await pilot.press("enter")
            await expect(p, View.VIDEO)
        assert peer.stopped.is_set() and app.session.draft is None

    asyncio.run(check())


def test_folder_recovery_and_details(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    peer.failure = Reason.FOLDER

    def unavailable(*args: str) -> str:
        raise OSError

    monkeypatch.setattr(windows, "clipboard", unavailable)

    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(26, 7)) as pilot:
            p = await enter(app, pilot)
            await pilot.press("ctrl+v")
            assert p.message == "clipboard"
            await pilot.press("enter")
            await expect(p, View.FAILED)
            assert p.options()[0] == "settings"
            await pilot.press("enter")
            assert len(app.screen_stack) == 3
            await pilot.press("escape")
            assert app.focused is p.body
            await pilot.press("end", "up", "enter")
            assert p.message == "clipboard"
            p.message = ""
            path = Path("Мои файлы", "Данные" * 28, "ready.mp4")
            p.failure = DownloadError(Reason.PUBLISH, path)
            p.redraw()
            for size in SIZES:
                await pilot.resize_terminal(*size)
                await pilot.pause(0.08)
                assert ">" in screen(app)
            assert p.pages and "PgUp/Dn" in screen(app)
            await pilot.press(*(["pagedown"] * p.pages))
            assert p.first_row == p.pages and "ready.mp4" in screen(app).replace("\n", "").replace(
                " ", ""
            )
            await pilot.press("pageup")
            assert p.first_row < p.pages

    asyncio.run(check())


def test_throttle_and_foreign_events() -> None:
    async def check() -> None:
        updates: list[Stage] = []
        data = Transfer(
            Request(URL),
            None,
            lambda task, event: updates.append(event.stage) if isinstance(event, Update) else None,
        )
        data.progress(Progress(Job(data.job.kind), Update(Stage.VERIFY)))
        for n in range(25000):
            data.progress(Progress(data.job, Update(Stage.VIDEO, n)))
        await asyncio.sleep(0)
        assert updates == [Stage.VIDEO]
        assert data.take() == Update(Stage.VIDEO, 24999) and data.take() is None
        data.stop.set()
        data.progress(Progress(data.job, Update(Stage.ENCODE)))
        await asyncio.sleep(0)
        assert updates == [Stage.VIDEO]

    asyncio.run(check())


def test_tiny_success_and_progress_width(peer: Peer) -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(26, 7)) as pilot:
            p = await enter(app, pilot)
            await pilot.press("enter", "enter")
            await expect(p, View.WORK)
            for amount, label in [(99, "9.9%"), (100, "10.0%"), (999, "99.9%"), (1000, "100.0%")]:
                peer.steps.put(Update(Stage.VIDEO, amount, Size(1000)))
                await pilot.pause(0.2)
                bar = next(line for line in screen(app).splitlines() if "%" in line)
                assert bar.rstrip().endswith(label) and len(bar.rstrip()) == 25
            peer.steps.put(None)
            await expect(p, View.DONE)
            for size in SIZES:
                await pilot.resize_terminal(*size)
                await pilot.press("end")
                assert "> Главное меню" in screen(app)
            await pilot.press("escape")
            assert len(app.screen_stack) == 1

    asyncio.run(check())


def test_result_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cvd.domain import JobKind

    monkeypatch.setattr(windows, "launch", lambda *_: pytest.fail("Unexpected file launch"))
    path = tmp_path / "test.mp4"
    path.write_bytes(b"test")
    result = Result(path, 4, Job(JobKind.VIDEO_DOWNLOAD))
    identity = windows.stamp(result)
    assert identity
    path.rename(path.with_suffix(".bak"))
    path.write_bytes(b"else")
    assert not windows.open_result(result, identity, False)
    unsafe = path.rename(path.with_suffix(".exe"))
    assert not windows.stamp(replace(result, path=unsafe))


def test_network_action_keeps_input_and_cause(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*args: object) -> None:
        raise RuntimeError("private clipboard")

    monkeypatch.setattr(windows, "clipboard", unavailable)
    peer.failure = Reason.PROXY_AUTH

    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(26, 7)) as pilot:
            panel = await enter(app, pilot)
            await pilot.press("enter")
            await expect(panel, View.FAILED)
            issue = panel.failure
            assert issue and issue.reason == Reason.PROXY_AUTH
            await pilot.press("down", "down", "enter")
            assert panel.failure is issue and panel.message == "clipboard"
            await pilot.press("down", "enter")
            assert len(app.screen_stack) == 3
            await pilot.press("escape")
            assert panel.failure is issue and panel.editor.value == URL
            assert "private clipboard" not in screen(app)

    asyncio.run(check())


def test_cancel_after_conpty_escape(peer: Peer) -> None:
    from textual.events import Key

    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(80, 24)) as pilot:
            panel = await enter(app, pilot)
            await panel.on_key(Key("alt+x", "x"))
            await expect(panel, View.ENTRY)
            assert panel.editor.value == URL
            await pilot.press("enter")
            await expect(panel, View.VIDEO)
            await pilot.press("enter")
            await expect(panel, View.WORK)
            await pilot.press("x", "escape")
            await expect(panel, View.WORK)
            await panel.on_key(Key("alt+x", "x"))
            assert panel.view == View.CONFIRM and panel.selected == 0
            assert not peer.stopped.is_set()
            await pilot.press("down", "enter")
            await expect(panel, View.CANCELLED)
            assert peer.stopped.is_set()

    asyncio.run(check())
