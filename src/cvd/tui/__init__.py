"""Keyboard-first CVD interface."""

import asyncio
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from contextvars import copy_context
from pathlib import Path
from time import perf_counter
from typing import ClassVar
from uuid import UUID

from textual import events
from textual.app import App
from textual.binding import Binding, BindingType
from textual.timer import Timer

from cvd.domain import Job, JobState
from cvd.errors import InterfaceError
from cvd.i18n import tr
from cvd.logo.animation import Animation, Mode
from cvd.media.models import Result
from cvd.media.recovery import recover_files
from cvd.paths import AppPaths
from cvd.settings import Motion, Settings, SettingsStore, Theme
from cvd.tui.archive import Archive
from cvd.tui.converter import ConversionPanel
from cvd.tui.history import Position
from cvd.tui.screen import Page
from cvd.tui.sections import MENUS, Section
from cvd.tui.session import Item, Session
from cvd.tui.styles import DEFAULT, terminal_palette
from cvd.tui.widgets import Menu, TitleLine


class CvdApp(App[None], inherit_bindings=False):
    TITLE = "CVD"
    ENABLE_COMMAND_PALETTE = False
    CSS_PATH = Path(__file__).with_name("layout.tcss")
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+c", "interrupt", "", show=False, priority=True),
    ]

    use_queue: ClassVar[bool] = True
    preview_only: ClassVar[bool] = False

    def __init__(self, *, animation: Animation | None = None) -> None:
        super().__init__(ansi_color=True)
        self.store = None if self.preview_only else SettingsStore(AppPaths.discover().settings)
        self.settings = self.store.load() if self.store else Settings()
        self.session = Session(self.settings.concurrent_downloads, self.refresh_jobs)
        self.session.network = self.settings.network
        self.session.encoder = self.settings.encoder
        self.history_position = Position()
        self.history_error = ""
        self.session.on_result = self.history_changed
        self.session.on_failure = self.failed
        self.local_job: Job | None = None
        self.conversion: ConversionPanel | None = None
        self.queue_prompt = "exit"
        self.saved_items: set[UUID] = set()
        self.queue_problem = ""
        self.recovered: list[Path] = []
        if self.use_queue and not self.preview_only:
            self.session.archive = Archive(AppPaths.discover().queue)
        self._exit_task: asyncio.Task[None] | None = None
        self._pending_count = 0
        self._session_busy = False
        self.queue_selection: UUID | None = None
        self.language = self.settings.language
        self.system_palette = terminal_palette(self.console.color_system, self.no_color)
        self.palette = self.system_palette
        self.black = False
        self.set_appearance(self.settings.theme)
        self.animation = animation or Animation()
        self.animation.motion = self.settings.motion
        self._next_frame = 0.0
        self._logo_timer: Timer | None = None
        # Textual would otherwise print a traceback including local variables.
        self.error_console.quiet = True

    def get_default_screen(self) -> Page:
        return Page(Section.HOME, self.palette, self.animation)

    async def on_mount(self) -> None:
        self.session.context = copy_context()
        if not self.preview_only:
            self.set_interval(0.125, self.session.flush, name="media-display")
        if self.store and not self.settings.setup_complete:
            section = Section.RECOVERY if self.store.problem else Section.FIRST_LANGUAGE
            self.push_screen(Page(section, self.palette, self.animation))
        elif self.session.archive:
            await self.load_queue()
        self.refresh_logo()

    async def load_queue(self, *, after_setup: bool = False, retry: bool = False) -> None:
        archive = self.session.archive
        opening = archive is not None and not archive.loaded
        if archive and opening:
            self.queue_problem = await archive.open(self.session)
            if not self.queue_problem:
                self.saved_items = set(self.session.items)
                self.recovered, warning = await asyncio.to_thread(recover_files)
                archive.history_error = warning or archive.history_error
            if archive.history_error:
                self.history_error = archive.history_error
                self.screen.query_one(TitleLine).refresh()
        if after_setup:
            self.show_home()
        elif retry:
            self.pop_screen()
        self.refresh_jobs()
        if opening and (self.queue_problem or self.recovered):
            self.queue_prompt = "problem" if self.queue_problem else "recovered"
            self.push_screen(Page(Section.EXIT, self.palette, self.animation))

    def t(self, key: str, **values: object) -> str:
        return tr(self.language, key, **values)

    def set_appearance(self, theme: Theme) -> None:
        self.black = (
            theme is Theme.BLACK
            and not self.no_color
            and self.console.color_system in {"truecolor", "256"}
        )
        former = self.palette
        self.palette = DEFAULT if self.black else self.system_palette
        if self.is_running:
            for page in self.screen_stack:
                if isinstance(page, Page):
                    page.restyle()
            if former is not self.palette:
                self.refresh_logo()

    def accept(self, settings: Settings) -> None:
        if self.animation.motion is not settings.motion:
            self._stop_logo_timer()
            self.animation.motion = settings.motion
            with self.batch_update():
                for screen in self.screen_stack:
                    if isinstance(screen, Page):
                        screen.layout_logo(self.size)
                self.refresh_logo()
        self.settings = settings
        self.session.network = settings.network
        self.session.encoder = settings.encoder
        self.session.set_limit(settings.concurrent_downloads)
        self.language = settings.language
        self.set_appearance(settings.theme)

    def open_setup(self) -> None:
        while len(self.screen_stack) > 1:
            self.pop_screen()
        self.push_screen(Page(Section.FIRST_LANGUAGE, self.palette, self.animation))

    def show_home(self) -> None:
        while len(self.screen_stack) > 1:
            self.pop_screen()

    def refresh_jobs(self) -> None:
        if self.session.closing or not self.is_running or not self.screen_stack:
            return
        running = self.session.running()
        if self.local_job:
            running.append(self.local_job)
        if self._session_busy != bool(running):
            self._session_busy = bool(running)
            self.update_activity(running)
        page = self.screen
        if not isinstance(page, Page) or not page.is_mounted:
            return
        if page.download and page.download.is_mounted:
            page.download.sync()
        if page.queue and page.queue.is_mounted:
            page.queue.sync()
        if page.section == Section.HOME and self._pending_count != self.session.pending:
            self._pending_count = self.session.pending
            for menu in page.query(Menu):
                menu.refresh()

    def failed(self) -> None:
        self.refresh_logo()

    def history_changed(self, result: Result) -> None:
        if self.screen_stack and isinstance(self.screen, Page):
            page = self.screen
            if (
                (page.download and page.download.item and page.download.item.id == result.job.id)
                or (page.converter and page.converter.result is result)
                or (
                    page.queue
                    and not page.queue.dialog
                    and page.queue.current
                    and page.queue.current.id == result.job.id
                )
            ):
                page.published = result.job.id
        if result.history_error:
            self.history_error = result.history_error
        self.refresh_history()

    def refresh_history(self) -> None:
        for page in self.screen_stack:
            if isinstance(page, Page) and page.is_mounted:
                history = page.history
                if history and history.is_mounted:
                    if page is self.screen:
                        history.changed_elsewhere()
                    else:
                        history.dirty = True
                for title in page.query(TitleLine):
                    title.refresh()

    def repeat_download(self, url: str, audio: bool) -> None:
        section = Section.AUDIO if audio else Section.VIDEO
        self.push_screen(Page(section, self.palette, self.animation, initial_url=url))

    def open_item(self, item: Item) -> None:
        section = Section.AUDIO if item.transfer.request.audio else Section.VIDEO
        self.push_screen(Page(section, self.palette, self.animation, item=item))

    def show_queue(self, selected: UUID) -> None:
        self.saved_items.clear()
        parent = self.screen_stack[-2]
        if isinstance(parent, Page) and parent.queue:
            parent.queue.selected = selected
            self.pop_screen()
        else:
            if isinstance(parent, Page) and not parent.history:
                parent.query_one(Menu).selected = MENUS[Section.HOME].index(Section.QUEUE)
            self.switch_screen(Page(Section.QUEUE, self.palette, self.animation, selected=selected))

    def request_exit(self) -> None:
        self.queue_prompt = "exit"
        if (
            self.session.pending
            or self.local_job
            or self.session.draft
            or (self.session.archive and self.session.archive.error)
        ):
            self.push_screen(Page(Section.EXIT, self.palette, self.animation))
        else:
            self.exit()

    def finish(self, code: int) -> None:
        if self._exit_task:
            return
        self.session.closing = True

        async def shutdown() -> None:
            if self.conversion:
                await self.conversion.shutdown()
            saved = await self.session.save_exit()
            if code == 130:
                self.session.closing = True
            if code == 0 and not saved:
                self._exit_task = None
                if isinstance(self.screen, Page) and self.screen.queue:
                    dialog = self.screen.queue
                    dialog.dialog = "save_error"
                    dialog.confirm = False
                    dialog.sync()
                return
            self.exit(return_code=code)

        self._exit_task = asyncio.create_task(shutdown())

    async def on_unmount(self) -> None:
        self._stop_logo_timer()
        self.animation.suspend()
        if self.conversion:
            await self.conversion.shutdown()
        await self.session.shutdown()
        if self.session.archive:
            await self.session.archive.close()

    def update_activity(self, jobs: Iterable[Job]) -> None:
        """Receive a complete snapshot of jobs on the UI loop."""
        busy = any(job.state is JobState.RUNNING for job in jobs)
        if self.animation.busy != busy:
            self.animation.set_busy(busy)
            self.refresh_logo()

    async def on_event(self, event: events.Event) -> None:
        if isinstance(event, (events.AppBlur, events.AppFocus)):
            self.animation.focused = isinstance(event, events.AppFocus)
            if self.screen_stack and self.screen.is_mounted:
                self.refresh_logo()
        await super().on_event(event)

    def _stop_logo_timer(self) -> None:
        if self._logo_timer is not None:
            self._logo_timer.stop()
            self._logo_timer = None

    def wake_logo(self) -> None:
        if self.animation.settled and self.animation.moving:
            self.refresh_logo()

    def _frame_tick(self) -> None:
        if perf_counter() >= self._next_frame:
            self.refresh_logo()

    def refresh_logo(self) -> None:
        page = self.screen if self.screen_stack else None
        # A newly pushed page has not received its first layout yet.
        if isinstance(page, Page) and page.show_disk is None and self.animation.moving:
            return
        if not isinstance(page, Page) or not page.show_disk or not self.animation.moving:
            self._stop_logo_timer()
            self.animation.suspend()
            return
        if not self.preview_only:
            mode, target, progress = page.visual_state()
            if mode is not Mode.SUCCESS:
                page.published = None
            self.animation.select(mode, target, progress)
        self.animation.advance()
        page.logo.request_frame()
        if self.animation.settled:
            self._stop_logo_timer()
            return
        if self._logo_timer is None:
            fps = 24 if self.animation.motion is Motion.FULL else 10
            # Keep the originating widget out of this long-lived task's context.
            context = self.session.context.copy() if self.session.context else copy_context()
            self._logo_timer = context.run(
                self.set_interval, 1 / fps, self._frame_tick, name="logo-frames"
            )
        # Give slow terminals and foreground key handlers room between paints.
        self._next_frame = perf_counter() + min(0.12, page.logo.paint_seconds * 3)

    def action_interrupt(self) -> None:
        self.finish(130)


@contextmanager
def terminal_modes() -> Iterator[None]:
    if sys.platform != "win32":
        yield
        return
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get = kernel.GetConsoleMode
    get.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    set_mode = kernel.SetConsoleMode
    set_mode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    quick_edit, extended = 0x0040, 0x0080
    modes = []
    try:
        for index, stream in enumerate((sys.__stdin__, sys.__stdout__)):
            with suppress(OSError, ValueError):
                if stream is None or not stream.isatty():
                    continue
                handle = msvcrt.get_osfhandle(stream.fileno())
                mode = wintypes.DWORD()
                if get(handle, ctypes.byref(mode)):
                    modes.append((handle, mode.value))
                    if index == 0 and mode.value & quick_edit:
                        set_mode(handle, (mode.value | extended) & ~quick_edit)
        yield
    finally:
        # Textual restores the mode it saw at startup, including on partial startup
        # our outer scope must restore the original user settings.
        for handle, flags in modes:
            with suppress(OSError, ValueError):
                set_mode(handle, flags)


def run_tui(factory: type[CvdApp] = CvdApp, *, wizard: bool = False) -> int:
    try:
        app = factory()
    except Exception as exc:
        raise InterfaceError("UI-INIT", exc) from exc
    if wizard and app.settings.setup_complete:
        return 0
    try:
        with terminal_modes():
            app.run(mouse=True)
    except Exception as exc:
        raise InterfaceError("UI-RUN", exc) from exc
    code = app.return_code
    if app._exception is not None:
        raise InterfaceError("UI-EVENT", app._exception, code)
    if code not in (0, 130):
        raise InterfaceError("UI-EXIT", code=code)
    if code == 130 and app.session.archive and app.session.archive.error:
        print(app.t("resume.failed"), file=sys.stderr)
    return code
