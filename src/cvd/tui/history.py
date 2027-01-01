"""One keyboard list and one editor, independent of the number of results."""

import asyncio
from dataclasses import dataclass
from enum import StrEnum, auto
from typing import TYPE_CHECKING, cast

from textual import events, on
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.content import Content
from textual.widget import Widget
from textual.widgets import Input

from cvd import windows
from cvd.history import (
    PAGE,
    Detail,
    Entry,
    History,
    HistoryError,
    Page,
    Snapshot,
    details,
    open_entry,
)
from cvd.paths import AppPaths
from cvd.storage import backup_database
from cvd.tui.widgets import Shortcuts

if TYPE_CHECKING:
    from cvd.tui import CvdApp


class Mode(StrEnum):
    LIST = auto()
    DETAIL = auto()
    DELETE = auto()
    CLEAR = auto()


@dataclass(slots=True)
class Position:
    query: str = ""
    uid: str = ""
    cursor: int = 0
    above: int = 0


class HistoryBody(Widget, can_focus=True, inherit_bindings=False):
    def render(self) -> Content:
        from cvd.tui.history_view import draw

        return draw(cast(HistoryPanel, self.parent), *self.size)


class HistoryPanel(Vertical):
    def __init__(self) -> None:
        super().__init__()
        self.db = History(AppPaths.discover().history)
        self.body = HistoryBody()
        self.editor = Input(select_on_focus=False)
        self.mode = Mode.LIST
        self.page = Page()
        self.cursor = 0
        self.top = 0
        self.choice = 0
        self.line_offset = 0
        self.capacity = 1
        self.editing = False
        self.reading = False
        self.error = ""
        self.note = ""
        self.detail: Detail | None = None
        self.snapshot = Snapshot(0, 0)
        self.return_mode = Mode.LIST
        self.generation = 0
        self.pending: asyncio.Task[None] | None = None
        self.dirty = False

    @property
    def cvd(self) -> "CvdApp":
        return cast("CvdApp", self.app)

    @property
    def current(self) -> Entry | None:
        index = self.cursor - self.page.start
        return self.page.rows[index] if 0 <= index < len(self.page.rows) else None

    def compose(self) -> ComposeResult:
        yield self.editor
        yield self.body

    def on_mount(self) -> None:
        state = self.cvd.history_position
        self.editor.placeholder = self.cvd.t("history.prompt")
        with self.prevent(Input.Changed):
            self.editor.value = state.query
        self.cursor = state.cursor
        self.top = max(0, self.cursor - state.above)
        self.switch(Mode.LIST)
        self.reload(focus=state.uid)

    def remember(self) -> None:
        if self.current and not self.error:
            self.cvd.history_position = Position(
                self.editor.value, self.current.uid, self.cursor, max(0, self.cursor - self.top)
            )

    def on_unmount(self) -> None:
        self.generation += 1
        if self.pending:
            self.pending.cancel()

    def focus_control(self) -> None:
        (self.editor if self.editing else self.body).focus(scroll_visible=False)

    def redraw(self) -> None:
        if self.is_attached:
            self.body.refresh()
            for bar in self.screen.query(Shortcuts):
                bar.refresh()

    def switch(self, mode: Mode, *, edit: bool = False) -> None:
        self.mode = mode
        self.choice = self.line_offset = 0
        self.note = ""
        self.editing = edit
        self.set_class(mode == Mode.LIST and (edit or bool(self.editor.value)), "searching")
        self.focus_control()
        self.redraw()

    def changed_elsewhere(self) -> None:
        if self.mode == Mode.LIST and not self.reading:
            self.reload()
        else:
            self.dirty = True

    def reload(self, *, focus: str | None = None, debounce: bool = False) -> None:
        self.generation += 1
        ticket = self.generation
        if self.pending:
            self.pending.cancel()
        query = self.editor.value
        uid = self.current.uid if self.current and focus is None else focus or ""
        pos = self.cursor
        old_above = max(0, self.cursor - self.top)
        self.reading = True
        self.dirty = False
        self.error = ""
        self.redraw()

        async def fetch() -> None:
            try:
                if debounce:
                    await asyncio.sleep(0.075)
                page = await asyncio.to_thread(self.db.page, query, pos, uid, PAGE // 2)
                if self.generation != ticket:
                    return
                self.page = page
                self.cursor = page.cursor
                self.top = max(page.start, self.cursor - old_above)
            except HistoryError as exc:
                if self.generation == ticket:
                    self.error = str(exc)
            finally:
                if self.generation == ticket:
                    self.reading = False
                    self.redraw()
                    if self.dirty and self.mode == Mode.LIST:
                        self.pending = None
                        self.reload()

        self.pending = asyncio.create_task(fetch())

    @on(Input.Changed)
    def search(self, event: Input.Changed) -> None:
        event.stop()
        if self.editing:
            self.cursor = self.top = 0
            self.reload(focus="", debounce=True)

    @on(Input.Submitted)
    def accept_search(self, event: Input.Submitted) -> None:
        event.stop()
        self.switch(Mode.LIST)
        self.reload(focus="")

    def back(self) -> None:
        if self.mode == Mode.DELETE and self.return_mode == Mode.DETAIL:
            self.switch(Mode.DETAIL)
        elif self.mode != Mode.LIST:
            self.switch(Mode.LIST)
            if self.dirty:
                self.reload()
        elif self.editing or self.editor.value:
            with self.prevent(Input.Changed):
                self.editor.value = ""
            self.switch(Mode.LIST)
            self.reload()
        else:
            self.remember()
            self.app.pop_screen()

    def actions(self) -> list[str]:
        if self.mode == Mode.DELETE:
            return ["ui.cancel", "history.delete"]
        if self.mode == Mode.CLEAR:
            return ["ui.cancel", "history.clear"]
        if self.mode != Mode.DETAIL or not self.detail:
            return []
        options = []
        if self.detail.available:
            options += ["flow.open", "flow.folder"]
        elif self.detail.folder:
            options.append("history.parent")
        if self.detail.url:
            options += ["history.copy", "history.repeat"]
        return [*options, "history.delete", "history.back"]

    def confirm_delete(self) -> None:
        self.return_mode = self.mode
        self.switch(Mode.DELETE)

    async def perform(self, action: str, item: Entry) -> None:
        self.line_offset = 0
        if action in ("ui.cancel", "history.back"):
            self.back()
        elif self.mode in (Mode.DELETE, Mode.CLEAR):
            selection = self.snapshot if self.mode == Mode.CLEAR else item.uid
            await asyncio.to_thread(self.db.remove, selection)
            self.switch(Mode.LIST)
            self.reload(focus="")
        elif action == "history.delete":
            self.confirm_delete()
        elif action == "history.repeat" and self.detail and self.detail.url:
            self.remember()
            self.cvd.repeat_download(self.detail.url, item.kind == "audio")
        elif action == "history.copy" and self.detail and self.detail.url:
            try:
                await asyncio.to_thread(windows.clipboard, self.detail.url)
                self.note = "history.copied"
            except (OSError, ValueError):
                self.note = "history.clipboard"
        elif action in ("flow.open", "flow.folder", "history.parent"):
            try:
                opened = await asyncio.to_thread(open_entry, item, action != "flow.open")
                if not opened:
                    self.detail = await asyncio.to_thread(details, item)
                    self.choice = 0
                    self.note = "history.missing" if self.detail.folder else "history.folder"
            except (OSError, ValueError):
                self.note = "history.open_error"

    async def key_action(self, key: str) -> None:
        item = self.current
        actions = self.actions()
        if self.mode != Mode.LIST:
            if key in ("up", "down", "home", "end") and actions:
                self.choice = {
                    "home": 0,
                    "end": -1,
                    "up": self.choice - 1,
                    "down": self.choice + 1,
                }[key] % len(actions)
            elif key in ("pageup", "pagedown"):
                self.line_offset = max(0, self.line_offset + (1 if key == "pagedown" else -1))
            elif key == "delete" and self.mode == Mode.DETAIL:
                self.confirm_delete()
            elif key == "enter" and item and actions:
                await self.perform(actions[self.choice], item)
            return
        if key == "b" and self.error in ("damaged", "newer"):
            ok = await asyncio.to_thread(backup_database, self.db.path)
            self.note = "backup.done" if ok else "backup.failed"
            self.redraw()
            return
        if key == "r":
            self.note = ""
            self.cvd.history_error = ""
            self.cvd.refresh_history()
        elif key == "slash" and not self.error:
            self.switch(Mode.LIST, edit=True)
            self.editor.cursor_position = len(self.editor.value)
        elif self.reading or self.error or not item:
            return
        elif key == "delete":
            self.confirm_delete()
        elif key == "c":
            self.snapshot = await asyncio.to_thread(self.db.snapshot)
            if self.snapshot.count:
                self.switch(Mode.CLEAR)
        elif key == "enter":
            self.detail = await asyncio.to_thread(details, item)
            self.switch(Mode.DETAIL)
        else:
            target = {
                "up": self.cursor - 1,
                "down": self.cursor + 1,
                "home": 0,
                "end": self.page.total - 1,
                "pagedown": self.cursor + self.capacity,
                "pageup": self.cursor - self.capacity,
            }.get(key)
            if target is not None:
                self.cursor = max(0, min(self.page.total - 1, target))
                if not self.current:
                    self.top = max(
                        0,
                        self.cursor
                        - (self.capacity - 1 if key in ("down", "end", "pagedown") else 0),
                    )
                    self.reload(focus="")

    async def on_key(self, event: events.Key) -> None:
        if self.editing or event.key == "escape" or self.screen.has_class("tiny"):
            return
        event.stop()
        try:
            await self.key_action(event.key.lower())
        except HistoryError as exc:
            self.error = str(exc)
            self.switch(Mode.LIST)
        self.redraw()

    def shortcuts(self, width: int) -> Content:
        from cvd.tui.history_view import hints

        return hints(self, width)
