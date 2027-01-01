"""Event-driven queue tests with a blocking engine and no network."""

import asyncio
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from queue import Empty, Queue
from threading import Event

import pytest

from cvd.domain import Job, JobState
from cvd.media import engine, files
from cvd.media.models import (
    DownloadError,
    Media,
    Progress,
    Reason,
    Request,
    Result,
    Stage,
    Stream,
    Update,
)
from cvd.settings import Language, Settings, Theme
from cvd.tui import CvdApp
from cvd.tui.download import DownloadPanel
from cvd.tui.queue import QueuePanel
from cvd.tui.session import Item, Session
from cvd.tui.transfer import Transfer, View
from cvd.tui.widgets import Menu, Shortcuts

MEDIA = Media(
    "example",
    "Example",
    None,
    "Local",
    100,
    (Stream(0, "id", "mp4", "avc1", "aac", 1920, 1080, 60),),
)


class Driver:
    def __init__(self) -> None:
        self.changed = asyncio.Event()
        self.session = Session(3, self.changed.set)
        self.steps: dict[str, Queue[Reason | View | None]] = {}
        self.started: list[str] = []
        self.media = MEDIA
        self.hold = Event()
        self.hold.set()
        self.calls = 0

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
        self.calls += 1
        key = request.url.rsplit("/", 1)[1]
        media = replace(self.media, title="Sample " + key)
        plan = engine.select(media, request, None, client)
        client.selected(media, plan)
        self.started.append(key)
        steps = self.steps.setdefault(key, Queue())
        progress(Progress(job, Update(Stage.AUDIO if request.audio else Stage.VIDEO, 50)))
        while not stop.is_set():
            try:
                step = steps.get(timeout=0.03)
            except Empty:
                continue
            if isinstance(step, Reason):
                raise DownloadError(step)
            if step == View.FAILED:
                raise RuntimeError
            target = folder / (key + "." + plan.extension)
            if step == View.COPY:
                target.write_bytes(b"other")
                ready = folder / (".cvd-" + key) / "ready.mp4"
                ready.parent.mkdir()
                ready.write_bytes(b"result")
                try:
                    client.copy(target)
                except DownloadError as exc:
                    raise DownloadError(exc.reason, ready) from exc
            target.write_bytes(b"result")
            return Result(target, 6, replace(job, state=JobState.COMPLETED))
        assert self.hold.wait(5)
        raise DownloadError(Reason.CANCELLED)

    async def until(self, condition: Callable[[], bool]) -> None:
        while not condition():
            self.changed.clear()
            await asyncio.wait_for(self.changed.wait(), 5)

    async def add(self, n: int, folder: Path, audio: bool = False) -> Item:
        item = self.session.analyse(Request(f"https://example.invalid/{n}", audio=audio), folder)
        await self.until(lambda: item.question is not None)
        assert item.question
        self.session.answer(item, item.question, 2 if audio else 0)
        await self.until(
            lambda: (
                item.update.downloaded is not None
                or (item.view == View.QUEUED and item.operation is None)
            )
        )
        return item


@pytest.fixture
def driver(monkeypatch: pytest.MonkeyPatch) -> Driver:
    d = Driver()
    monkeypatch.setattr(engine, "run", d.run)
    return d


def test_slots_and_shutdown(driver: Driver, tmp_path: Path) -> None:
    async def run() -> None:
        s = driver.session
        try:
            a, b, c, d = [await driver.add(i, tmp_path, i == 1) for i in range(4)]
            assert driver.calls == 4 and driver.started == ["0", "1", "2"]
            assert s.active == {a, b, c} and list(s.waiting) == [d] and len(s.running()) == 3
            assert b.intent and b.intent.rate == 192
            driver.hold.clear()
            s.cancel(a)
            assert a in s.active and a.view == View.STOPPING and d not in s.active
            driver.steps["1"].put(None)
            await driver.until(lambda: d.update.downloaded is not None)
            assert driver.started[-1] == "3" and len(s.active) == 3 and b.result
            driver.hold.set()
            await driver.until(lambda: a.finished)
            s.set_limit(1)
            assert s.active == {c, d}
            pending = [await driver.add(i, tmp_path) for i in range(4, 26)]
            assert len(s.waiting) == 22 and all(
                i.operation is None and not i.transfer.media for i in pending
            )
            s.cancel(pending[2])
            s.set_limit(10)
            assert len(s.active) == 10 and next(iter(s.waiting)) is pending[9]
            await driver.until(lambda: all(i.update.downloaded is not None for i in s.active))
            assert "6" not in driver.started
            draft = s.analyse(Request("https://example.invalid/30"), tmp_path)
            await driver.until(lambda: draft.question is not None)
            calls = driver.calls
            await s.shutdown()
            assert driver.calls == calls and not s.pending and not s.active and not s.draft
            assert not any(i.operation for i in s.items.values())
        finally:
            driver.hold.set()
            await s.shutdown()

    asyncio.run(run())


def test_fifo_retry_and_review(driver: Driver, tmp_path: Path) -> None:
    async def run() -> None:
        s = driver.session
        try:
            s.set_limit(1)
            first, second, third = [await driver.add(i, tmp_path) for i in range(3)]
            old = first.transfer
            driver.steps["0"].put(Reason.NETWORK)
            await driver.until(lambda: second.update.downloaded is not None)
            assert first.view == View.FAILED and len(s.waiting) == 1
            s.retry(first)
            assert first.id == old.job.id and old.attempt != first.transfer.attempt
            assert first.transfer.stop is not old.stop and list(s.waiting) == [third, first]
            driver.steps["1"].put(View.FAILED)
            await driver.until(lambda: third.update.downloaded is not None)
            assert second.failure and second.failure.reason == Reason.WORKER
            driver.media = replace(MEDIA, streams=(replace(MEDIA.streams[0], fps=30),))
            driver.steps["2"].put(None)
            await driver.until(lambda: first.view == View.REVIEW)
            assert (
                driver.started == ["0", "1", "2"]
                and not s.active
                and first.intent
                and first.intent.fps == 60
            )
            s.analyse(old.request, old.folder, first)
            await driver.until(lambda: first.question is not None)
            prompt = first.question
            assert prompt
            s.deliver(old, Update(Stage.ENCODE))
            assert first.update.stage != Stage.ENCODE
            s.answer(first, prompt, 0)
            await driver.until(lambda: first.update.downloaded is not None)
            s.answer(first, prompt, 1)
            assert first.intent.fps == 30 and first.transfer.folder == tmp_path
        finally:
            await s.shutdown()

    asyncio.run(run())


def test_late_conflict_does_not_consume_slot(driver: Driver, tmp_path: Path) -> None:
    async def run() -> None:
        s = driver.session
        try:
            s.set_limit(1)
            item = await driver.add(1, tmp_path)
            next_item = await driver.add(2, tmp_path)
            driver.steps["1"].put(View.COPY)
            await driver.until(lambda: next_item.update.downloaded is not None)
            assert item.view == View.COPY and item.question and item.ready
            s.answer(item, item.question, 1)
            assert item in s.waiting
            driver.steps["2"].put(None)
            await driver.until(lambda: item.finished)
            assert (
                item.result
                and item.result.path.name == "1 (1).mp4"
                and driver.started == ["1", "2"]
            )
        finally:
            await s.shutdown()

    asyncio.run(run())
    assert (tmp_path / "1.mp4").read_bytes() == b"other"
    assert (tmp_path / "1 (1).mp4").read_bytes() == b"result"


@pytest.mark.parametrize("language", list(Language))
def test_session_pilot(
    driver: Driver, configured: Settings, language: Language, monkeypatch: pytest.MonkeyPatch
) -> None:
    if language == Language.EN:
        monkeypatch.setenv("NO_COLOR", "1")

    async def run() -> None:
        app = CvdApp()
        app.accept(
            replace(
                configured,
                language=language,
                theme=Theme.BLACK if language == Language.RU else Theme.SYSTEM,
            )
        )
        session = app.session

        def changed() -> None:
            app.refresh_jobs()
            driver.changed.set()

        session.notify = changed
        async with app.run_test(size=(120, 40)) as pilot:

            async def submit(n: int) -> DownloadPanel:
                await pilot.press("home")
                if n == 2:
                    await pilot.press("down")
                await pilot.press("enter")
                panel = app.screen.query_one(DownloadPanel)
                assert app.focused is panel.editor
                panel.editor.value = f"https://example.invalid/{n}"
                return panel

            p = await submit(1)
            await pilot.press("enter", "enter")
            first = p.item
            assert first
            await driver.until(lambda: first.update.downloaded is not None)
            await pilot.press("escape")
            assert app.screen.query_one(QueuePanel).selected == first.id
            await pilot.press("escape")
            assert "(1)" in app.screen.query_one(Menu).render().plain
            p = await submit(2)
            await pilot.press("enter")
            assert p.view == View.AUDIO
            driver.steps["1"].put(Reason.NETWORK)
            await driver.until(lambda: first.finished)
            assert p.body.has_focus and p.view == View.AUDIO
            await pilot.press("enter")
            second = p.item
            assert second
            await driver.until(lambda: second.update.downloaded is not None)
            await pilot.press("escape", "home")
            queue = app.screen.query_one(QueuePanel)
            assert queue.current is first and "R" in app.screen.query_one(Shortcuts).render().plain
            await pilot.press("r")
            await driver.until(lambda: first.update.downloaded is not None)
            assert len(session.active) == 2
            timer = app._logo_timer
            assert timer is not None
            for size in [(120, 40), (80, 24), (60, 20), (26, 7)]:
                await pilot.resize_terminal(*size)
                await pilot.press("end", "enter")
                assert app.screen.query_one(DownloadPanel).item is second
                assert app.t("stage.audio") in "\n".join(
                    line.text for line in app.screen._compositor.render_strips()
                )
                await pilot.press("escape")
                assert (
                    queue.current is second
                    and "X" in app.screen.query_one(Shortcuts).render().plain
                )
                assert ">" in queue.render().plain
                if size[0] >= 72:
                    assert timer is app._logo_timer
                else:
                    assert app._logo_timer is None and app.animation.gyro is None
                    assert not any(t.get_name() == "logo-frames" for t in asyncio.all_tasks())
            await pilot.press("x")
            assert queue.dialog and not queue.confirm
            driver.steps["2"].put(None)
            await driver.until(lambda: second.finished)
            assert not queue.dialog and app.animation.busy and second.result
            file = second.result.path
            await pilot.press("delete", "enter")
            assert queue.current is second
            await pilot.press("delete", "down", "enter")
            assert queue.current is first and await asyncio.to_thread(file.exists)
            await pilot.press("escape")
            p = await submit(3)
            driver.steps["1"].put(View.COPY)
            await driver.until(lambda: first.view == View.COPY)
            assert app.focused is p.editor and p.editor.value.endswith("/3")
            await pilot.press("escape", "home", "down", "down", "down", "enter", "enter")
            assert app.screen.query_one(DownloadPanel).view == View.COPY
            await pilot.press("escape", "escape", "Q")
            dialog = app.screen.query_one(QueuePanel)
            assert dialog.dialog == "exit" and not dialog.confirm
            assert app.t("queue.stay") in dialog.render().plain
            await pilot.press("enter", "escape")
            assert app.screen.query_one(QueuePanel).dialog == "exit"
            await pilot.press("escape", "end", "up", "enter", "down", "enter")
            assert app._exit_task
            await app._exit_task
            assert app.return_code == 0 and session.pending == 1 and first.ready
            assert await asyncio.to_thread(first.ready.path.exists)
        restored = CvdApp()
        async with restored.run_test() as pilot:
            await pilot.press("down", "down", "down", "enter")
            await pilot.press("enter", "enter")
            panel = restored.screen.query_one(DownloadPanel)
            assert panel.view == View.COPY
            await pilot.press("enter")
            assert panel.failure and panel.failure.recovery
            assert await asyncio.to_thread(panel.failure.recovery.exists)
        retained = CvdApp()
        async with retained.run_test() as pilot:
            await pilot.press("down", "down", "down", "enter")
            await pilot.press("enter", "enter")
            saved = retained.screen.query_one(DownloadPanel)
            assert saved.view == View.CANCELLED and "ready.mp4" in saved.body.render().plain

    asyncio.run(run())


def test_limit_from_menu(driver: Driver, configured: Settings) -> None:
    async def run() -> None:
        app = CvdApp()
        async with app.run_test(size=(26, 7)) as pilot:
            await pilot.press("end", "up", "up", "enter", "end", "up", "up", "up", "enter")
            assert app.t("queue.limit") in "\n".join(
                line.text for line in app.screen._compositor.render_strips()
            )
            await pilot.press("enter", "end", "enter")
            await app.workers.wait_for_complete()
            assert app.session.limit == 10 and CvdApp().settings.concurrent_downloads == 10
            await pilot.press("enter", "home", "enter")
            await app.workers.wait_for_complete()
            assert int(app.session.limit) == 1 and CvdApp().settings.concurrent_downloads == 1

    asyncio.run(run())


def test_publication_retry_retains_name(
    driver: Driver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(source: Path, target: Path, copy: bool) -> Path:
        raise DownloadError(Reason.PERMISSION, source)

    monkeypatch.setattr("cvd.tui.transfer.publish", denied)

    async def run() -> None:
        s = driver.session
        try:
            item = await driver.add(7, tmp_path)
            driver.steps["7"].put(View.COPY)
            await driver.until(lambda: item.view == View.COPY)
            assert item.question
            s.answer(item, item.question, 1)
            await driver.until(lambda: item.finished)
            assert item.failure and item.failure.recovery
            monkeypatch.setattr("cvd.tui.transfer.publish", files.publish)
            s.retry(item)
            await driver.until(lambda: item.finished)
            assert item.result and item.result.path == tmp_path / "7 (1).mp4" and driver.calls == 1
        finally:
            await s.shutdown()

    asyncio.run(run())


def test_interrupt_and_folder_snapshot(
    driver: Driver, configured: Settings, tmp_path: Path
) -> None:
    other = tmp_path / "Other"
    other.mkdir()

    async def run() -> None:
        app = CvdApp()
        app.accept(replace(configured, concurrent_downloads=1))
        s = driver.session = app.session

        def changed() -> None:
            app.refresh_jobs()
            driver.changed.set()

        s.notify = changed
        async with app.run_test() as pilot:
            for n in range(3):
                await pilot.press("home", "enter")
                panel = app.screen.query_one(DownloadPanel)
                panel.editor.value = f"https://example.invalid/{n}"
                await pilot.press("enter", "enter")
                await driver.until(lambda: s.draft is None)
                assert len(s.items) == n + 1
                await pilot.press("escape", "escape")
                if n == 1:
                    app.accept(replace(app.settings, download_directory=other))
            a, b, c = s.items.values()
            assert a.transfer.folder == b.transfer.folder == configured.download_directory
            assert c.transfer.folder == other and s.pending == 3
            await pilot.press("enter")
            assert app.screen.query_one(QueuePanel).selected == c.id
            await pilot.press("ctrl+c")
            assert app._exit_task
            await app._exit_task
            assert app.return_code == 130 and driver.started == ["0"]
            assert (
                not s.active
                and list(s.waiting) == [b, c]
                and not any(i.operation for i in s.items.values())
            )

    asyncio.run(run())


def test_pause_waiting_fifo(driver: Driver, tmp_path: Path) -> None:
    async def run() -> None:
        s = driver.session
        s.set_limit(1)
        try:
            a, b, c = [await driver.add(i, tmp_path) for i in range(3)]
            old = b.transfer
            s.toggle(b)
            s.toggle(b)
            await driver.until(lambda: b.view == View.PAUSED)
            assert list(s.waiting) == [c] and s.active == {a}
            s.toggle(b)
            assert list(s.waiting) == [c, b] and old.attempt != b.transfer.attempt
            driver.steps["0"].put(None)
            await driver.until(lambda: c.update.downloaded is not None)
            assert driver.started == ["0", "2"]
            driver.steps["2"].put(None)
            await driver.until(lambda: b.update.downloaded is not None)
            s.deliver(old, Update(Stage.MERGE))
            assert b.update.stage == Stage.VIDEO
        finally:
            await s.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("event", ["pause", "cancel", "save"])
def test_finish_wins_race(
    driver: Driver, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event: str
) -> None:
    published = Event()
    release = Event()

    def finish(
        request: Request,
        folder: Path,
        client: Transfer,
        progress: Callable[[Progress], None],
        stop: Event,
        *,
        job: Job,
    ) -> Result:
        result = driver.run(request, folder, client, progress, stop, job=job)
        published.set()
        assert release.wait(5)
        return result

    async def run() -> None:
        s = driver.session
        try:
            item = await driver.add(1, tmp_path)
            attempt = item.transfer.attempt
            driver.steps["1"].put(None)
            assert await asyncio.to_thread(published.wait, 5)
            if event == "save":
                s.deliver(item.transfer, Update(Stage.VERIFY))
                assert not item.pause_key
                s.toggle(item)
                task = asyncio.create_task(s.save_exit())
                await asyncio.sleep(0)
                assert not item.transfer.stop.is_set() and not task.done()
                release.set()
                assert await task
            else:
                if event == "pause":
                    s.deliver(item.transfer, Update(Stage.VIDEO, 50, resumable=True))
                    s.toggle(item)
                    s.toggle(item)
                    assert item.view == View.PAUSING and item in s.active
                else:
                    s.cancel(item)
                release.set()
                await driver.until(lambda: item.finished)
            assert item.view == View.DONE and item.transfer.attempt == attempt and not s.active
            assert driver.calls == 1 and item.result
        finally:
            release.set()
            await s.shutdown()

    monkeypatch.setattr(engine, "run", finish)
    asyncio.run(run())


def test_admission_write_failure(
    driver: Driver, configured: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*args: object) -> None:
        raise OSError("private")

    async def run() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            session = driver.session = app.session
            assert session.archive
            await pilot.press("enter")
            panel = app.screen.query_one(DownloadPanel)
            panel.editor.value = "https://example.invalid/blocked"
            await pilot.press("enter")
            async with asyncio.timeout(4):
                while panel.view != View.VIDEO:
                    await pilot.pause(0.02)
                with monkeypatch.context() as patch:
                    patch.setattr(session.archive.db, "save", full)
                    await pilot.press("enter")
                    while not driver.started and str(panel.view) != View.FAILED:
                        await pilot.pause(0.02)
                    assert not driver.started
                    assert panel.failure and panel.failure.reason == Reason.STORAGE
                    assert not session.active and not session.waiting
                assert await session.archive.flush(session)
                assert panel.item
                session.retry(panel.item)
                while not driver.started:
                    await pilot.pause(0.02)
                driver.steps["blocked"].put(None)
                while not panel.item.finished:
                    await pilot.pause(0.02)
                assert panel.item.result

    asyncio.run(run())
