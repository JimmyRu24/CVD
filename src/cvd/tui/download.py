"""Link editor and detachable view of one session job."""

import asyncio
import re
from typing import TYPE_CHECKING, ClassVar, cast

from textual import events, on
from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.widget import Widget
from textual.widgets import Input, Static

from cvd import windows
from cvd.media.diagnostics import explanation, report
from cvd.media.models import DownloadError, Reason, Request, Result, Stage, Update
from cvd.media.selection import validate
from cvd.network import DNS, Proxy
from cvd.tui.download_view import draw, hints
from cvd.tui.sections import Section
from cvd.tui.session import Item
from cvd.tui.transfer import ACTIVE, Question, Transfer, View
from cvd.tui.widgets import Shortcuts, TitleLine, cancel_key

if TYPE_CHECKING:
    from cvd.tui import CvdApp


class Link(Input):
    BINDINGS: ClassVar[list[BindingType]] = [
        ("ctrl+a", "select_all", ""),
        ("ctrl+shift+v,shift+insert", "paste", ""),
    ]

    def paste_text(self, value: str) -> None:
        text = value.strip()
        panel = self.screen.query_one(DownloadPanel)
        if "\n" in text or "\r" in text or re.search(r"(?i)[\s,;|]https?://", text):
            panel.notify_user("multiple")
            return
        if text:
            self.replace(text, *self.selection)

    def on_paste(self, event: events.Paste) -> None:
        event.stop()
        event.prevent_default()
        self.paste_text(event.text)

    def action_paste(self) -> None:
        try:
            self.paste_text(windows.clipboard())
        except (OSError, ValueError):
            self.screen.query_one(DownloadPanel).notify_user("clipboard")


class DownloadBody(Widget, can_focus=True, inherit_bindings=False):
    def render(self) -> Content:
        return draw(cast(DownloadPanel, self.parent), *self.size)


class DownloadPanel(Vertical):
    def __init__(self, section: Section, item: Item | None = None) -> None:
        super().__init__(classes="editing")
        self.audio = section == Section.AUDIO
        self.editor = Link(select_on_focus=False)
        self.body = DownloadBody()
        self.view = View.ENTRY
        self.selected = 0
        self.first_row = 0
        self.pages = 0
        self.message = ""
        self.transfer: Transfer | None = None
        self.question: Question | None = None
        self.update = Update(Stage.ANALYSIS)
        self.result: Result | None = None
        self.failure: DownloadError | None = None
        self.item = item

    @property
    def cvd(self) -> "CvdApp":
        return cast("CvdApp", self.app)

    def compose(self) -> ComposeResult:
        with Vertical(id="edit-area"):
            yield Static(
                self.cvd.t("ui.audio" if self.audio else "ui.video"), markup=False, id="instruction"
            )
            with Horizontal(id="link-row"):
                yield Static("> ", id="marker")
                yield self.editor
            yield Static("", id="entry-note", markup=False)
        yield self.body

    def on_mount(self) -> None:
        if self.item:
            self.editor.value = self.item.transfer.request.url
            self.sync()
        self.focus_control()

    def focus_control(self) -> None:
        (self.editor if self.view == View.ENTRY else self.body).focus(scroll_visible=False)

    def title(self) -> str | None:
        if self.view in (View.DONE, View.FAILED, View.CANCELLED):
            return self.cvd.t("flow." + self.view.value)
        if self.view in (View.CONFIRM, View.STOPPING, View.QUEUED) or (
            self.view == View.WORK and self.update.stage in ACTIVE
        ):
            return self.cvd.t("flow.download")
        return None

    def shortcuts(self, width: int) -> Content:
        return hints(self, width)

    def redraw(self) -> None:
        if self.is_mounted:
            self.cvd.wake_logo()
            self.body.refresh()
            self.screen.query_one(Shortcuts).refresh()
            self.screen.query_one(TitleLine).refresh()

    def switch(self, view: View) -> None:
        self.view = view
        if view == View.ENTRY:
            self.item = None
            self.transfer = None
            self.result = self.failure = None
        self.message = ""
        self.selected = self.first_row = self.pages = 0
        self.set_class(view == View.ENTRY, "editing")
        self.query_one("#entry-note", Static).update("")
        self.focus_control()
        self.redraw()

    def notify_user(self, key: str) -> None:
        self.first_row = 0
        self.message = key
        if self.view == View.ENTRY:
            self.query_one("#entry-note", Static).update(
                Content.styled(self.cvd.t("flow." + key), self.cvd.palette.error)
            )
        self.redraw()

    @on(Input.Changed)
    def changed(self) -> None:
        if self.message and self.view == View.ENTRY:
            self.message = ""
            self.query_one("#entry-note", Static).update("")

    @on(Input.Submitted)
    def submit(self, event: Input.Submitted) -> None:
        event.stop()
        if self.view == View.ENTRY and not self.screen.has_class("tiny"):
            self.start()

    def try_auto(self) -> None:
        if self.cvd.settings.network.mode != Proxy.DIRECT:
            return
        if self.item and self.registered:
            self.cvd.session.retry(self.item, auto_once=True)
        else:
            self.start(auto_once=True)

    def start(self, *, auto_once: bool = False) -> None:
        if self.cvd.session.draft or self.cvd.session.closing:
            return
        url = self.editor.value.strip()
        request = Request(url, audio=self.audio)
        try:
            validate(request)
        except DownloadError as exc:
            if exc.reason == Reason.URL:
                self.notify_user(
                    "multiple" if re.search(r"(?i)[\s,;|]https?://", url) else "invalid"
                )
            else:
                self.failure = exc
                self.switch(View.FAILED)
            return
        self.editor.value = url
        self.item = self.cvd.session.analyse(
            request, self.cvd.settings.download_directory, auto_once=auto_once
        )
        self.sync()

    @property
    def registered(self) -> bool:
        return self.item is not None and self.item.id in self.cvd.session.items

    def sync(self) -> None:
        item = self.item
        if not item:
            return
        previous = self.update
        changed = self.transfer is not item.transfer
        self.transfer = item.transfer
        self.question = item.question
        self.result = item.result
        self.failure = item.failure
        self.update = item.update
        if self.view == View.DELETE and item.finished:
            return
        if (
            self.view == View.CONFIRM
            and item.cancellable
            and item.view in (View.WORK, View.QUEUED, View.PAUSED, View.HELD, View.RESTART)
        ):
            return
        if self.view != item.view or changed:
            self.switch(item.view)
        elif previous.stage != item.update.stage or previous.resumable != self.update.resumable:
            self.message = ""
            self.redraw()
        elif (previous != item.update and self.view == View.WORK) or self.view == View.QUEUED:
            self.body.refresh()

    def cancel(self, edit: bool = False) -> None:
        if self.item:
            self.cvd.session.cancel(self.item, edit=edit)

    def back(self) -> None:
        if self.view in (View.CONFIRM, View.DELETE) and self.item:
            self.switch(self.item.view)
        elif self.view == View.ENTRY:
            self.app.pop_screen()
        elif self.item and self.cvd.session.draft is self.item:
            self.cancel(edit=True)
        elif (
            self.item
            and self.registered
            and (not self.item.finished or len(self.app.screen_stack) > 2)
        ):
            self.cvd.show_queue(self.item.id)
        elif self.view != View.STOPPING:
            self.cvd.show_home()

    def explanation(self) -> str:
        assert self.failure
        reason = self.failure.reason
        if reason == Reason.FOLDER and self.registered:
            return self.cvd.t("resume.disk")
        group = (
            "flow"
            if reason in (Reason.NO_VIDEO, Reason.QUALITY, Reason.DUPLICATE, Reason.EXPIRED)
            else "reason"
        )
        message = explanation(self.failure, self.cvd.t, self.cvd.t(f"{group}.{reason.value}"))
        net = self.cvd.settings.network
        if reason == Reason.DNS and net.mode == Proxy.DIRECT and net.dns == DNS.SYSTEM:
            message += " " + self.cvd.t("diagnostic.try_auto")
        return message

    def options(self) -> tuple[str, ...]:
        data = self.transfer
        match self.view:
            case View.VIDEO if data:
                return ("best",) + ("quality",) * len(data.choices)
            case View.AUDIO:
                return ("mp3",) * 4 + ("original",)
            case View.TRANSCODE:
                return ("mp4", "keep", "cancel")
            case View.SILENT:
                return ("continue", "cancel")
            case View.RESTART:
                actions = ["keep_paused"]
                if self.item and self.item.saved_video:
                    actions.append("restart_sound")
                actions.append("restart")
                if self.failure:
                    actions.append("details")
                return tuple(actions)
            case View.DELETE:
                return ("keep_row", "delete")
            case View.REVIEW:
                return ("review", "cancel")
            case View.COPY:
                return ("cancel", "copy")
            case View.CONFIRM:
                return ("resume", "stop")
            case View.DONE:
                return ("open", "folder", "again", "menu")
            case View.CANCELLED:
                return ("edit", "menu")
            case View.FAILED if self.failure:
                actions = ["retry", "edit", "details", "menu"]
                if self.failure.reason in {Reason.FOLDER, Reason.PERMISSION, Reason.SPACE} and not (
                    self.registered and self.failure.reason == Reason.FOLDER
                ):
                    actions.insert(0, "settings")
                if self.failure.reason in {
                    Reason.URL,
                    Reason.PLAYLIST,
                    Reason.LIVE,
                    Reason.NO_AUDIO,
                    Reason.NO_VIDEO,
                }:
                    actions.remove("retry")
                if self.failure.reason in {
                    Reason.PROXY,
                    Reason.PROXY_AUTH,
                    Reason.SYSTEM_PROXY,
                    Reason.PROXY_DNS,
                    Reason.ROUTE,
                    Reason.NETWORK,
                    Reason.TIMEOUT,
                    Reason.RESET,
                }:
                    actions.insert(-1, "network")
                if self.cvd.settings.network.mode == Proxy.DIRECT and (
                    self.failure.reason == Reason.DNS or self.failure.reason.value.startswith("doh")
                ):
                    actions.insert(0, "dns")
                return tuple(actions)
        return ()

    async def on_key(self, event: events.Key) -> None:
        if self.view == View.ENTRY or self.screen.has_class("tiny"):
            return
        key = event.key
        if self.item and self.registered and self.view == self.item.view:
            if key.lower() == "p" and (self.item.pause_key or self.view == View.WORK):
                event.stop()
                if self.item.pause_key:
                    self.cvd.session.toggle(self.item)
                else:
                    self.message = (
                        "unsupported"
                        if self.update.stage in (Stage.VIDEO, Stage.AUDIO)
                        else "processing"
                    )
                    self.redraw()
                return
            if key.lower() == "r" and self.view == View.FAILED:
                event.stop()
                self.cvd.session.retry(self.item)
                return
            if key == "delete" and self.item.finished:
                event.stop()
                self.switch(View.DELETE)
                return
        if (
            self.registered
            and self.view in (View.WORK, View.QUEUED, View.PAUSED, View.HELD, View.RESTART)
            and self.cvd.session.draft is not self.item
            and cancel_key(event)
        ):
            event.stop()
            self.switch(View.CONFIRM)
            return
        actions = self.options()
        if not actions:
            return
        if key in {"home", "end", "up", "down"}:
            self.selected = {
                "home": 0,
                "end": len(actions) - 1,
                "up": (self.selected - 1) % len(actions),
                "down": (self.selected + 1) % len(actions),
            }[key]
        elif key in ("pageup", "pagedown"):
            self.first_row = min(
                self.pages, max(0, self.first_row + (1 if key == "pagedown" else -1))
            )
        elif key == "enter":
            await self.choose(actions[self.selected])
        else:
            return
        event.stop()
        self.redraw()

    async def choose(self, action: str) -> None:
        if action == "restart" and self.item:
            await self.cvd.session.restart(self.item)
        elif action == "restart_sound" and self.item:
            self.cvd.session.restart_sound(self.item)
        elif action == "keep_paused":
            self.back()
        elif action == "keep_row" and self.item:
            self.switch(self.item.view)
        elif action == "delete" and self.item:
            self.cvd.session.discard(self.item)
            self.cvd.show_queue(self.item.id)
        elif action == "review" and self.item:
            old = self.item.transfer
            self.cvd.session.analyse(old.request, old.folder, self.item)
            self.sync()
        elif action == "cancel":
            self.cancel(edit=not self.registered or self.cvd.session.draft is self.item)
        elif self.question and self.item:
            self.cvd.session.answer(self.item, self.question, self.selected)
        elif action == "resume" and self.item:
            self.switch(self.item.view)
        elif action == "stop":
            self.cancel()
        elif action in {"edit", "again"}:
            if action == "again":
                self.editor.value = ""
            self.switch(View.ENTRY)
            self.editor.cursor_position = len(self.editor.value)
        elif action == "menu":
            self.cvd.show_home()
        elif action == "retry":
            if self.item and self.registered:
                self.cvd.session.retry(self.item)
            else:
                self.start()
        elif action == "dns":
            from cvd.tui.screen import Page

            if not self.registered:
                self.switch(View.ENTRY)
                self.editor.cursor_position = len(self.editor.value)
            self.app.push_screen(
                Page(Section.NETWORK, self.cvd.palette, self.cvd.animation, dns_only=True)
            )
        elif action in ("settings", "network"):
            from cvd.tui.screen import Page

            section = Section.NETWORK if action == "network" else Section.FOLDER
            self.app.push_screen(Page(section, self.cvd.palette, self.cvd.animation))
        elif action == "details" and self.failure:
            try:
                windows.clipboard(report(self.failure, self.audio))
                self.notify_user("copied")
            except Exception:
                self.notify_user("clipboard")
        elif action in ("open", "folder") and self.result and self.transfer:
            try:
                if not await asyncio.to_thread(
                    windows.open_result, self.result, self.transfer.identity, action == "folder"
                ):
                    self.notify_user("missing")
            except (OSError, ValueError):
                self.notify_user("open_error")
