"""Interactive, consent-based preflight for the Minimal build."""

import asyncio
from pathlib import Path
from threading import Event
from typing import ClassVar

from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.content import Content
from textual.widgets import Input, Static

from cvd.i18n import tr
from cvd.media import toolkit
from cvd.media.binaries import DENO, FFMPEG
from cvd.media.models import DownloadError, Reason
from cvd.media.tool_download import Status
from cvd.paths import AppPaths
from cvd.settings import Language, SettingsStore
from cvd.tui.styles import DEFAULT


class Installer(App[bool], inherit_bindings=False):
    CSS = """
    Screen { background: black; align: center middle; }
    VerticalScroll { width: 72; max-width: 100%; height: auto; max-height: 100%; padding: 0 2; }
    Input { margin-top: 1; background: black; color: white; border: solid gray; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "back", priority=True),
        Binding("ctrl+c", "back", priority=True),
    ]

    def __init__(self, repair: bool) -> None:
        super().__init__()
        store = SettingsStore(AppPaths.discover().settings)
        settings = store.load()
        self.network_settings = settings.network
        self.blocked = bool(store.problem)
        self.language = settings.language
        self.repair = repair
        self.index = 0
        self.mode = "menu"
        self.note = ""
        self.stop_event = Event()
        self.status = Status("prepare")
        self.setup_task: asyncio.Task[None] | None = None

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(markup=False)
            yield Input(placeholder=r"C:\Downloads")

    def on_mount(self) -> None:
        self.draw()

    def t(self, key: str, **fields: object) -> str:
        return tr(self.language, "installer." + key, **fields)

    def draw(self) -> None:
        t = self.t
        body = Content.styled("CVD  /  Minimal     " + t("title") + "\n\n", DEFAULT.active)
        details = f"GyanD      FFmpeg + FFprobe  {FFMPEG.version}"
        details += f"\ndenoland   Deno              {DENO.version}"
        hint = ""
        if self.mode == "menu":
            body += Content.styled(t("repair" if self.repair else "need") + "\n\n", DEFAULT.text)
            for i, key in enumerate(("auto", "local", "quit")):
                current = i == self.index
                body += Content.styled(
                    ("\u203a " if current else "  ") + t(key) + "\n",
                    DEFAULT.active if current else DEFAULT.secondary,
                )
            if self.note:
                body += Content.styled("\n" + t(self.note) + "\n", DEFAULT.text)
            hint = t("select")
        elif self.mode in ("confirm", "folder"):
            if self.mode == "folder":
                details = "\n".join(p.url.rsplit("/", 1)[1] for p in (FFMPEG, DENO))
            body += Content.styled(
                t("folder" if self.mode == "folder" else "sources") + "\n\n" + details, DEFAULT.text
            )
            body += Content.styled("\n\n" + t("info") + "\n", DEFAULT.text)
            hint = t("yes")
        else:
            s = self.status
            label = t("stopping") if self.stop_event.is_set() else t(s.action)
            body += Content.styled(label + "\n\n" + s.name + "\n", DEFAULT.text)
            if s.size:
                n = min(32, 32 * s.done // s.size)
                body += Content.styled("\n" + "━" * n, DEFAULT.active)
                body += Content.styled("─" * (32 - n), DEFAULT.divider)
                body += Content.styled(f"   {100 * s.done // s.size}%\n", DEFAULT.active)
            if s.done:
                size = f" / {s.size / 2**20:.1f}" if s.size else ""
                body += Content.styled(f"{s.done / 2**20:.1f}{size} MiB\n", DEFAULT.text)
            if s.action == "download":
                body += Content.styled(t("attempt", n=s.attempt) + "\n", DEFAULT.secondary)
            if not self.stop_event.is_set() and s.action != "commit":
                hint = t("cancel")
        self.query_one(Static).update(body + Content.styled("\n" + hint, DEFAULT.secondary))
        field = self.query_one(Input)
        field.display = self.mode == "folder"
        if field.display:
            field.focus()

    async def action_back(self) -> None:
        if self.mode == "busy":
            if self.status.action != "commit":
                self.stop_event.set()
        elif self.mode == "menu":
            self.exit(False)
            return
        else:
            self.mode = "menu"
        self.draw()

    def on_key(self, event: events.Key) -> None:
        if self.mode in ("busy", "folder"):
            return
        key = event.key
        if key == "f2":
            self.language = Language.EN if self.language == Language.RU else Language.RU
        elif key == "enter":
            if self.mode == "confirm":
                self.start_setup(None)
                return
            if self.index == 2:
                self.exit(False)
                return
            if not self.index and self.blocked:
                self.note = "config"
            else:
                self.mode = "folder" if self.index else "confirm"
        elif key in ("up", "down") and self.mode == "menu":
            self.index = (self.index + (1 if key == "down" else -1)) % 3
            self.note = ""
        else:
            return
        event.stop()
        self.draw()

    @on(Input.Submitted)
    def submit(self, event: Input.Submitted) -> None:
        folder = event.value.strip().strip('"')
        if self.mode == "folder" and folder:
            self.start_setup(Path(folder))

    def start_setup(self, folder: Path | None) -> None:
        self.stop_event.clear()
        self.mode = "busy"
        self.status = Status("prepare")
        self.draw()
        self.setup_task = asyncio.create_task(self.setup(folder))

    def update_status(self, event: Status) -> None:
        self.status = event
        self.draw()

    async def setup(self, folder: Path | None) -> None:
        loop = asyncio.get_running_loop()

        def report(event: Status) -> None:
            loop.call_soon_threadsafe(self.update_status, event)

        try:
            await asyncio.to_thread(
                toolkit.install, folder, self.network_settings, self.stop_event, report
            )
        except Exception as error:
            self.note = "failed"
            if self.stop_event.is_set():
                self.note = "stop"
            elif isinstance(error, DownloadError) and error.reason in (
                Reason.TIMEOUT,
                Reason.NETWORK,
            ):
                self.note = "offline"
            self.mode = "menu"
            self.draw()
        else:
            self.exit(True)
