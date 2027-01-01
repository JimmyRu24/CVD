"""One responsive page template for the complete navigation stack."""

import os
from time import monotonic
from typing import TYPE_CHECKING, ClassVar, cast
from urllib.parse import urlsplit
from uuid import UUID

from textual import events, on
from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import Container
from textual.geometry import Size
from textual.screen import Screen
from textual.widgets import Static

from cvd import build_config
from cvd.logo.animation import Animation, Mode
from cvd.media.models import Stage
from cvd.settings import Motion
from cvd.tui.converter import ConversionPanel, Step
from cvd.tui.download import DownloadPanel
from cvd.tui.forms import SettingsPanel
from cvd.tui.history import HistoryPanel
from cvd.tui.queue import QueuePanel
from cvd.tui.sections import FORMS, MENUS, Section
from cvd.tui.session import Item
from cvd.tui.styles import PLAIN, Palette
from cvd.tui.transfer import View
from cvd.tui.widgets import Divider, Information, LogoArea, Menu, PageElement, Shortcuts, TitleLine

if TYPE_CHECKING:
    from cvd.tui import CvdApp


class Page(Screen[None], inherit_bindings=False):
    AUTO_FOCUS = "Menu"
    BINDINGS: ClassVar[list[BindingType]] = [("escape", "back", "")]

    shortcuts: ClassVar[type[Shortcuts]] = Shortcuts

    def __init__(
        self,
        section: Section,
        palette: Palette,
        animation: Animation,
        *,
        item: Item | None = None,
        selected: UUID | None = None,
        initial_url: str = "",
        dns_only: bool = False,
    ) -> None:
        super().__init__()
        self.section = section
        self._support_ready = 0.0
        self.initial_url = initial_url
        self.dns_only = dns_only
        self.history: HistoryPanel | None = None
        self.palette = palette
        self.animation = animation
        self.converter: ConversionPanel | None = None
        self.download: DownloadPanel | None = None
        self.item = item
        self.selected = selected
        self.queue: QueuePanel | None = None
        self.logo = LogoArea(section, palette, animation)
        self.published: UUID | None = None
        self.show_disk: bool | None = None

    @property
    def cvd(self) -> "CvdApp":
        return cast("CvdApp", self.app)

    def layout_logo(self, size: Size) -> None:
        visible = self.animation.motion is not Motion.OFF and size.width >= 72 and size.height >= 18
        self.show_disk = visible
        self.set_class(not visible, "solo")
        if not visible:
            self.logo.release()

    def visual_state(self) -> tuple[Mode, object, float | None]:
        """Only the currently displayed job can affect this page."""
        if self.converter:
            panel = self.converter
            if panel.step is Step.PROBE:
                return Mode.ANALYSIS, None, None
            if panel.step in (Step.PROCESSING, Step.CANCEL):
                return Mode.PROCESS, panel.job, None
            if panel.step is Step.FAILED:
                return Mode.ERROR, panel.job, None
            if panel.step is Step.DONE and panel.result and self.published == panel.result.job.id:
                return Mode.SUCCESS, self.published, None
        item = (
            self.download.item
            if self.download
            else self.queue.current
            if self.queue and not self.queue.dialog
            else None
        )
        if self.download and self.download.view is View.FAILED and not item:
            return Mode.ERROR, None, None
        if item:
            update = item.update
            key = item.transfer.attempt
            ratio = update.fraction
            if item.view == View.PAUSING:
                return Mode.PROCESS, key, ratio
            if item.view == View.PAUSED:
                return Mode.PAUSE, key, ratio
            if item.view == View.HELD:
                return Mode.MENU, key, None
            if item.view is View.WORK:
                if update.stage in (Stage.ANALYSIS, Stage.METADATA):
                    return Mode.ANALYSIS, key, None
                if update.stage in (Stage.AUDIO, Stage.VIDEO):
                    return Mode.DOWNLOAD, key, ratio
                return Mode.PROCESS, key, None
            if item.view is View.FAILED:
                return Mode.ERROR, key, None
            if item.view is View.DONE and item.result and self.published == item.id:
                return Mode.SUCCESS, key, None
        return Mode.MENU, None, None

    def restyle(self) -> None:
        self.set_class(self.cvd.black, "black")
        self.set_class(self.cvd.palette is not PLAIN, "dark")
        self.palette = self.cvd.palette
        for widget in self.query(PageElement):
            widget.palette = self.palette
            widget.refresh()
        self.logo.invalidate_colors()
        for panel in self.query(SettingsPanel):
            panel.redraw()

    def compose(self) -> ComposeResult:
        section, colors = self.section, self.palette
        with Container(id="frame"):
            yield TitleLine(section, colors)
            yield Divider(section, colors, id="upper")
            with Container(id="body"):
                yield self.logo
                if section in (Section.VIDEO, Section.AUDIO) and not self.cvd.preview_only:
                    self.download = DownloadPanel(section, self.item)
                    self.download.editor.value = self.initial_url
                    yield self.download
                elif section == Section.HISTORY and not self.cvd.preview_only:
                    self.history = HistoryPanel()
                    yield self.history
                elif section in (Section.QUEUE, Section.EXIT) and not self.cvd.preview_only:
                    self.queue = QueuePanel(
                        self.selected or self.cvd.queue_selection, exiting=section == Section.EXIT
                    )
                    yield self.queue
                elif section in MENUS[Section.CONVERTER] and not self.cvd.preview_only:
                    self.converter = ConversionPanel(section)
                    yield self.converter
                elif section in MENUS:
                    yield Menu(section, colors)
                elif section in FORMS and not (
                    self.cvd.preview_only and section in {Section.FOLDER, Section.RESET}
                ):
                    yield SettingsPanel(section, dns_only=self.dns_only)
                else:
                    yield Information(section, colors)
            yield Divider(section, colors, id="lower")
            yield self.shortcuts(section, colors)
        yield Static(id="minimum", markup=False)

    def on_resize(self, event: events.Resize) -> None:
        self._adapt(event.size)

    def on_screen_suspend(self) -> None:
        self.published = None
        self.logo.release()

    def on_screen_resume(self) -> None:
        self.restyle()
        self._adapt(self.app.size)
        self.cvd.refresh_jobs()
        if self.history and self.history.is_mounted and self.history.dirty:
            self.history.changed_elsewhere()
        self.cvd.refresh_logo()

    def _adapt(self, size: Size) -> None:
        width, height = size
        tiny = width < 26 or height < 7
        with self.app.batch_update():
            self.set_class(width < 72, "narrow")
            self.set_class(width < 28, "slim")
            self.set_class(height < 18, "short")
            self.set_class(height < 15, "compact")
            self.set_class(tiny, "tiny")
            self.layout_logo(size)
            if self is self.app.screen:
                self.cvd.refresh_logo()
            if tiny:
                action = self.cvd.t(
                    "ui.exit"
                    if self.section in {Section.HOME, Section.FIRST_LANGUAGE, Section.RECOVERY}
                    else "ui.back"
                )
                tip = f"Esc {action}" if width >= 9 else "Esc"
                enlarge = self.cvd.t("ui.enlarge")
                notice = enlarge if width >= len(enlarge) else enlarge.replace(" ", "\n")
                if width >= 9 and height >= notice.count("\n") + 2:
                    tip = f"{notice}\n{tip}"
                self.query_one("#minimum", Static).update(tip)
            elif self.section in MENUS:
                self.query_one(Menu).focus(scroll_visible=False)
            elif self.history:
                self.history.focus_control()
            elif self.queue:
                self.queue.focus(scroll_visible=False)
            elif self.converter:
                self.converter.focus_control()
            elif self.download:
                self.download.focus_control()
            elif self.query(SettingsPanel):
                self.query_one(SettingsPanel).focus_control()

    def on_key(self, event: events.Key) -> None:
        # ConPTY can mark the letter after a standalone Esc as Alt-modified.
        # Only the main menu consumes the character, never a text field.
        if (
            self.section is Section.HOME
            and event.character in {"q", "Q"}
            and (isinstance(self.focused, Menu) or self.has_class("tiny"))
        ):
            event.stop()
            self.cvd.request_exit()

    def action_back(self) -> None:
        if self.history:
            self.history.back()
            return
        if self.queue:
            self.queue.back()
            return
        if self.converter:
            self.converter.back()
            return
        if self.download:
            self.download.back()
            return
        if self.query(SettingsPanel) and self.query_one(SettingsPanel).cancel_edit():
            return
        if self.section in {Section.HOME, Section.FIRST_LANGUAGE, Section.RECOVERY}:
            self.cvd.request_exit()
        else:
            self.app.pop_screen()

    @on(Menu.Selected)
    def open_section(self, event: Menu.Selected) -> None:
        event.stop()
        if self.app.screen is not self or self.has_class("tiny"):
            return
        if event.target is Section.SUPPORT:
            # Terminal input lacks key-up events. Extend the quiet period on each repeat.
            now = monotonic()
            repeated = now < self._support_ready
            self._support_ready = now + 1.3
            if repeated:
                return
            url = build_config.SUPPORT_URL
            if not url:
                self.cvd.notify(self.cvd.t("ui.support_off"), timeout=3)
                return
            try:
                parsed = urlsplit(url)
                if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
                    raise ValueError
                os.startfile(url)
            except (OSError, ValueError):
                self.cvd.notify(self.cvd.t("ui.support_error"))
        elif event.target is Section.EXIT:
            self.cvd.request_exit()
        elif (
            event.target is Section.QUEUE
            and self.cvd.saved_items
            and self.cvd.saved_items == self.cvd.session.items.keys()
        ):
            self.cvd.saved_items.clear()
            self.cvd.queue_prompt = "restore"
            self.app.push_screen(type(self)(Section.EXIT, self.palette, self.animation))
        else:
            self.app.push_screen(type(self)(event.target, self.palette, self.animation))
