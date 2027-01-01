"""Shared keyboard controls for setup, settings and recovery."""

import asyncio
import textwrap
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, cast

from textual import events, on, work
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.content import Content
from textual.widget import Widget
from textual.widgets import Input

from cvd import folders
from cvd.i18n import tr
from cvd.network import DNS, KIB, MIB, PRESETS, Proxy, parse_rate
from cvd.settings import (
    Encoder,
    Language,
    Motion,
    Problem,
    SaveError,
    Settings,
    Theme,
    parse_directory,
)
from cvd.tui.sections import Section
from cvd.tui.widgets import Shortcuts, centered, shorten

if TYPE_CHECKING:
    from cvd.tui import CvdApp


def path_rows(value: str, width: int) -> list[str]:
    """Break a literal path at terminal cell boundaries, keeping every character."""
    rows: list[str] = []
    start = used = 0
    for i, char in enumerate(value):
        size = Content(char).cell_length
        if size + used > width:
            rows.append(value[start:i])
            start, used = i, 0
        used += size
    # Keep a short filename intact when the parent path fills the line.
    leaf = max(value.rfind("\\"), value.rfind("/")) + 1
    if 0 < leaf < start and Content(value[leaf:]).cell_length <= width:
        rows[-1] = rows[-1][: leaf - start]
        start = leaf
    rows.append(value[start:])
    return rows


class Choices(Widget, can_focus=True, inherit_bindings=False):
    def render(self) -> Content:
        return cast(SettingsPanel, self.parent).content_for(*self.size)


class SettingsPanel(Vertical):
    """Keep edits local until a successful commit. Never probe a drive at startup."""

    def __init__(self, section: Section, *, dns_only: bool = False) -> None:
        super().__init__()
        self.section = section
        self.dns_only = dns_only
        self.listing = Choices()
        self.editor = (
            Input(select_on_focus=False)
            if section in (Section.FOLDER, Section.FIRST_FOLDER, Section.NETWORK)
            else None
        )
        self.options: tuple[str, ...] = ()
        self.selected = 0
        self.active = ""
        self.error = ""
        self.status = ""
        self.directory: Path | None = None
        self.unavailable = False
        self.manual = False
        self.first_line = 0
        self.overflow = 0
        self.page_size = 1
        self.submenu = ""

    @property
    def cvd(self) -> "CvdApp":
        return cast("CvdApp", self.app)

    def compose(self) -> ComposeResult:
        yield self.listing
        if self.editor is not None:
            yield self.editor

    def on_mount(self) -> None:
        app = self.cvd
        section = self.section
        if section in (Section.LANGUAGE, Section.FIRST_LANGUAGE):
            self.options = tuple(lang.value for lang in Language)
            if section is Section.LANGUAGE:
                self.active = app.settings.language.value
        elif section is Section.APPEARANCE:
            self.appearance_menu("")
        elif section is Section.NETWORK:
            self.options = ("parallel", "proxy", "speed", "dns")
            if self.dns_only:
                self.network_menu("dns")
                return
        elif section is Section.ENCODER:
            self.options = tuple("enc_" + enc.value for enc in Encoder)
            self.active = "enc_" + app.settings.encoder.value
        elif section is Section.PRIVACY:
            self.options = ("record", "private")
            self.active = "record" if app.settings.record_history else "private"
        elif section is Section.FIRST_FOLDER:
            self.options = ("use", "choose")
            try:
                self.directory = folders.default_directory()
            except (OSError, ValueError, RuntimeError):
                self.error = "default"
                self.options = ("choose", "manual")
        elif section is Section.FOLDER:
            self.options = ("choose", "restore")
            self.directory = app.settings.download_directory
            if self.directory is not None:
                self.check_saved(self.directory)
        elif section is Section.RECOVERY:
            self.recovery_options()
        else:
            self.options = ("cancel", "reset")
        if self.active:
            self.selected = self.options.index(self.active)
        self.focus_control()
        self.redraw()

    def appearance_menu(self, menu: str) -> None:
        self.error = ""
        self.first_line = 0
        if not menu:
            self.options = (*[theme.value for theme in Theme], "motion")
            self.active = self.cvd.settings.theme.value
            self.selected = self.options.index(self.submenu or self.active)
        else:
            self.options = tuple(mode.value for mode in Motion)
            self.active = self.cvd.settings.motion.value
            self.selected = self.options.index(self.active)
        self.submenu = menu
        self.redraw()

    def network_menu(self, menu: str) -> None:
        prefs = self.cvd.settings
        self.selected = self.first_line = 0
        self.error = self.active = ""
        if not menu:
            self.options = ("parallel", "proxy", "speed", "dns")
            self.selected = self.options.index(self.submenu)
        elif menu == "parallel":
            self.options = tuple(str(n) for n in range(1, 11))
            self.active = str(prefs.concurrent_downloads)
        elif menu == "dns":
            self.options = tuple(d.value for d in DNS)
            if (
                self.dns_only
                and prefs.network.mode == Proxy.DIRECT
                and prefs.network.dns == DNS.SYSTEM
            ):
                self.options = ("once", *self.options)
            self.active = prefs.network.dns.value
        elif menu == "proxy":
            self.options = tuple(p.value for p in Proxy)
            self.active = prefs.network.mode.value
        else:
            self.options = (*map(str, PRESETS), "custom")
            self.active = str(prefs.network.rate) if prefs.network.rate in PRESETS else "custom"
        self.submenu = menu
        if self.active:
            self.selected = 0 if self.options[0] == "once" else self.options.index(self.active)
        self.focus_control()
        self.redraw()

    def rate_label(self, rate: int) -> str:
        if not rate:
            return self.cvd.t("net.unlimited")
        unit = MIB if rate % MIB == 0 else KIB
        value = f"{rate / unit:.3f}".rstrip("0").rstrip(".")
        return value + " " + self.cvd.t("net.mib" if unit == MIB else "net.kib")

    def network_status(self) -> dict[str, str]:
        prefs = self.cvd.settings
        t = self.cvd.t
        return {
            "parallel": str(prefs.concurrent_downloads),
            "proxy": t("net." + prefs.network.mode),
            "dns": t("net.dns_" + prefs.network.dns),
            "speed": self.rate_label(prefs.network.rate),
        }

    def network_label(self, key: str, width: int) -> str:
        prefs = self.cvd.settings
        t = self.cvd.t
        if not self.submenu:
            status = self.network_status()
            name = t("net." + key)
            column = max(len(t("net." + name)) for name in status) + 3
            if column + len(status[key]) <= width:
                return name.ljust(column) + status[key]
            return name + "  " + status[key] if len(name) + len(status[key]) + 2 <= width else name
        if self.submenu == "dns":
            if key == "auto" and self.dns_only:
                return t("net.dns_save_auto")
            return t("net.dns_" + key)
        if self.submenu == "parallel":
            return key
        if key.isdigit():
            return self.rate_label(int(key))
        if key == "custom" and self.active == key:
            return t("net.custom") + " · " + self.rate_label(prefs.network.rate)
        return t("net." + key)

    def network_choice(self, option: str) -> None:
        if not self.submenu:
            self.network_menu(option)
        elif option == "once" and self.dns_only:
            from cvd.tui.download import DownloadPanel

            parent = self.cvd.screen_stack[-2]
            panel = parent.query_one(DownloadPanel)
            self.cvd.pop_screen()
            self.cvd.call_after_refresh(panel.try_auto)
        elif option in ("manual", "custom"):
            assert self.editor
            net = self.cvd.settings.network
            if option == "manual":
                self.editor.value = net.address
                self.editor.placeholder = "http://…  /  socks5://…"
            else:
                self.editor.value = self.rate_label(net.rate) if self.active == "custom" else ""
                self.editor.placeholder = "1.5 MiB/s"
            self.editor.cursor_position = len(self.editor.value)
            self.edit_path(True)
        else:
            self.start(option)

    def network_settings(self, option: str, value: str) -> Settings:
        prefs = self.cvd.settings
        if self.submenu == "parallel":
            return replace(prefs, concurrent_downloads=int(option))
        if self.submenu == "proxy":
            net = replace(prefs.network, mode=Proxy(option), address=value)
        elif self.submenu == "dns":
            net = replace(prefs.network, dns=DNS(option))
        else:
            net = replace(
                prefs.network, rate=parse_rate(value) if option == "manual" else int(option)
            )
        return replace(prefs, network=net)

    def recovery_options(self) -> None:
        store = self.cvd.store
        retry = store and store.problem is Problem.UNREADABLE
        self.options = ("exit", "retry" if retry else "recover")
        self.selected = 0

    @work(group="availability")
    async def check_saved(self, path: Path) -> None:
        try:
            await asyncio.to_thread(folders.check_directory, path)
        except (OSError, ValueError):
            self.unavailable = True
            self.redraw()

    def focus_control(self) -> None:
        control = self.editor if self.manual and self.editor is not None else self.listing
        control.focus(scroll_visible=False)

    def redraw(self) -> None:
        self.listing.refresh()
        if self.is_mounted:
            for hints in self.screen.query(Shortcuts):
                hints.refresh()

    def edit_path(self, show: bool) -> None:
        self.manual = show
        if not show and self.editor and self.section is Section.NETWORK:
            self.editor.disabled = False
            self.editor.value = ""
        self.set_class(show, "manual")
        self.first_line = 0
        self.focus_control()
        self.redraw()

    def cancel_edit(self) -> bool:
        if self.status in ("checking", "checking_encoder"):
            self.workers.cancel_group(self, "preferences")
            return True
        if self.status:
            return True
        if self.manual:
            self.error = ""
            self.edit_path(False)
            return True
        if self.dns_only:
            return False
        if self.submenu and self.section is Section.APPEARANCE:
            self.appearance_menu("")
            return True
        if self.submenu:
            self.network_menu("")
            return True
        if self.section is Section.APPEARANCE:
            self.cvd.set_appearance(self.cvd.settings.theme)
        return False

    def on_key(self, event: events.Key) -> None:
        if self.manual or self.status or not self.options or self.screen.has_class("tiny"):
            return
        key = event.key
        if key in {"up", "down", "home", "end"}:
            size = len(self.options)
            self.selected = {
                "up": (self.selected - 1) % size,
                "down": (self.selected + 1) % size,
                "home": 0,
                "end": size - 1,
            }[key]
            self.error = ""
            self.first_line = 0
            if self.section is Section.APPEARANCE:
                key = self.options[self.selected]
                self.cvd.set_appearance(
                    next((t for t in Theme if t.value == key), self.cvd.settings.theme)
                )
            self.redraw()
        elif key in ("pageup", "pagedown"):
            change = self.page_size if key == "pagedown" else -self.page_size
            self.first_line = max(0, min(self.overflow, self.first_line + change))
            self.redraw()
        elif key == "enter":
            self.select_option(self.options[self.selected])
        else:
            return
        event.stop()

    def select_option(self, option: str) -> None:
        app = self.cvd
        self.error = ""
        if self.section is Section.NETWORK:
            self.network_choice(option)
        elif self.section is Section.APPEARANCE and option == "motion":
            self.appearance_menu(option)
        elif option == "back":
            app.pop_screen()
        elif option == "exit":
            app.exit()
        elif option == "cancel":
            app.pop_screen()
        elif option == "manual":
            self.edit_path(True)
        elif self.section is Section.FIRST_LANGUAGE:
            from cvd.tui.screen import Page

            app.language = Language(option)
            app.push_screen(Page(Section.FIRST_FOLDER, app.palette, app.animation))
        else:
            self.start(option)

    @on(Input.Submitted)
    def submit(self, event: Input.Submitted) -> None:
        event.stop()
        if self.manual and not self.status and not self.screen.has_class("tiny"):
            self.start("manual", event.value)

    def start(self, option: str, value: str = "") -> None:
        self.error = ""
        if option == "choose":
            self.status = "choosing"
        elif self.section in {Section.FIRST_FOLDER, Section.FOLDER}:
            self.status = "checking"
        else:
            self.status = "saving"
        if self.editor and self.manual:
            self.editor.disabled = True
        self.redraw()
        self.perform(option, value)

    async def select_folder(self, option: str, value: str) -> Path | None:
        if option == "choose":
            try:
                path = await asyncio.to_thread(
                    folders.choose_directory,
                    self.cvd.t("title.folder"),
                    None if self.unavailable else self.directory,
                )
            except (OSError, RuntimeError, ImportError):
                self.error = "dialog"
                self.edit_path(True)
                return None
            if path is None:
                return None
        elif option == "manual":
            path = parse_directory(value)
        elif option == "use" and self.directory is not None:
            path = self.directory
        else:
            path = await asyncio.to_thread(folders.default_directory)
        self.status = "checking"
        self.redraw()
        await asyncio.to_thread(folders.check_directory, path, create=option in ("use", "restore"))
        return path

    @work(group="preferences", exclusive=True)
    async def perform(self, option: str, value: str) -> None:
        app = self.cvd
        store = app.store
        try:
            if option == "retry" and store:
                prefs = await asyncio.to_thread(store.load)
                if store.problem:
                    self.recovery_options()
                    return
            else:
                if self.section is Section.LANGUAGE:
                    prefs = replace(app.settings, language=Language(option))
                elif self.section is Section.ENCODER:
                    from cvd.media.encoding import available

                    backend = Encoder(option.removeprefix("enc_"))
                    if backend != Encoder.AUTO:
                        self.status = "checking_encoder"
                        self.redraw()
                        if not await asyncio.to_thread(available, backend):
                            self.error = "encoder"
                            return
                    prefs = replace(app.settings, encoder=backend)
                elif self.section is Section.PRIVACY:
                    prefs = replace(app.settings, record_history=option == "record")
                elif self.section is Section.NETWORK:
                    prefs = self.network_settings(option, value)
                elif self.section is Section.APPEARANCE:
                    if self.submenu == "motion":
                        prefs = replace(app.settings, motion=Motion(option))
                    else:
                        prefs = replace(app.settings, theme=Theme(option))
                elif self.section in (Section.RESET, Section.RECOVERY):
                    prefs = Settings()
                else:
                    path = await self.select_folder(option, value)
                    if path is None:
                        return
                    prefs = replace(app.settings, language=app.language, download_directory=path)
                self.status = "saving"
                self.redraw()
                if store:
                    await asyncio.to_thread(store.save, prefs, recover=option == "recover")
            app.accept(prefs)
            if self.dns_only:
                app.pop_screen()
            elif self.section is Section.NETWORK:
                self.edit_path(False)
                self.network_menu("")
            elif self.section is Section.APPEARANCE and self.submenu:
                self.appearance_menu("")
            elif not prefs.setup_complete:
                app.open_setup()
            elif self.section in {Section.FIRST_FOLDER, Section.RECOVERY}:
                await app.load_queue(after_setup=True)
            else:
                app.pop_screen()
        except SaveError:
            self.error = "save"
            if self.section is Section.APPEARANCE:
                app.set_appearance(app.settings.theme)
                self.selected = self.options.index(self.active)
        except ValueError:
            self.error = (
                ("bad_address" if self.submenu == "proxy" else "bad_rate")
                if self.submenu
                else "path"
            )
        except folders.LinkedDirectory:
            self.error = "linked_folder"
        except PermissionError:
            self.error = "denied"
        except (OSError, RuntimeError):
            self.error = "folder"
        finally:
            self.status = ""
            if self.is_attached and app.screen_stack and self.screen is app.screen:
                if self.editor is not None and self.manual:
                    self.editor.disabled = False
                    self.focus_control()
                self.redraw()

    def _description(self, width: int, limit: int) -> list[Content]:
        app = self.cvd
        t = app.t
        colors = app.palette
        short = limit <= 3
        lines: list[Content] = []

        def paragraph(text: str, *, error: bool = False) -> None:
            lines.extend(
                Content.styled(line, colors.error if error else colors.secondary)
                for line in textwrap.wrap(text, width)
            )

        if self.status:
            paragraph(t("form." + self.status))
        elif self.error in ("bad_address", "bad_rate"):
            paragraph(t("net." + self.error), error=True)
        elif self.error:
            key = "error." + self.error
            if self.error == "denied":
                key = "error.folder_short"
            elif (short and self.error == "folder") or len(textwrap.wrap(t(key), width)) > limit:
                key += "_short"
            paragraph(t(key), error=True)
        elif self.section is Section.ENCODER:
            paragraph(t("form.encoder"))
        elif self.section is Section.NETWORK:
            key = {
                "": "next",
                "dns": "dns_help_" + self.options[self.selected],
                "proxy": "address" if self.manual else "route",
                "speed": "units" if self.manual else "per_job",
                "parallel": "parallel",
            }[self.submenu]
            if not self.submenu:
                selected = self.options[self.selected]
                value = self.network_status()[selected]
                if value not in self.network_label(selected, width - 2):
                    lines.append(Content.styled(shorten(value, width), colors.active))
            if self.submenu and not self.manual:
                lines.append(Content.styled(t("net." + self.submenu), colors.text))
            if key != "parallel":
                paragraph(t("net." + key))
            if self.submenu == "dns" and app.settings.network.mode != Proxy.DIRECT:
                paragraph(t("net.dns_proxy"))
        elif self.section is Section.APPEARANCE and self.submenu:
            paragraph(t("option." + self.submenu))
        elif self.section is Section.PRIVACY:
            paragraph(t("form.privacy"))
        elif self.manual:
            paragraph(t("form.manual_short" if short else "form.manual"))
        elif self.section is Section.FIRST_LANGUAGE:
            for lang in Language:
                lines.append(Content.styled(tr(lang, "form.language"), colors.text))
        elif self.section in (Section.FIRST_FOLDER, Section.FOLDER):
            if self.unavailable:
                paragraph(t("form.missing_short" if short else "form.missing"), error=True)
            elif not short:
                caption = (
                    "form.setup_folder" if self.section is Section.FIRST_FOLDER else "form.folder"
                )
                lines.append(Content.styled(t(caption), colors.text))
                if limit >= 6:
                    lines.append(Content())
            if self.directory:
                lines.extend(
                    Content.styled(line, colors.secondary)
                    for line in path_rows(str(self.directory), width)
                )
        elif self.section is Section.RESET:
            lines.append(Content.styled(t("form.reset"), colors.text))
            info = t("form.reset_info")
            paragraph(info if len(textwrap.wrap(info, width)) < limit else t("form.reset_brief"))
        elif self.section is Section.RECOVERY and app.store and app.store.problem:
            issue = app.store.problem
            paragraph(t("form." + issue.value), error=True)
            if not short:
                paragraph(
                    t("form.retry_info" if issue is Problem.UNREADABLE else "form.recover_info")
                )
        return lines

    def content_for(self, width: int, height: int) -> Content:
        if width < 1 or height < 1:
            return Content()
        app = self.cvd
        colors = app.palette
        items: list[Content] = []
        if not self.manual:
            for index, key in enumerate(self.options):
                focused = index == self.selected
                prefix = "> " if focused else "  "
                style = colors.active if focused else colors.text
                if self.section is Section.NETWORK:
                    name = shorten(
                        self.network_label(key, width - 2),
                        max(1, width - 2 - (5 if self.active == key else 0)),
                    )
                else:
                    name = shorten(
                        app.t("option." + key), max(1, width - 2 - (5 if self.active == key else 0))
                    )
                if self.section is Section.APPEARANCE and key == "motion":
                    name = shorten(
                        f"{name} · {app.t('option.' + app.settings.motion.value)}", width - 2
                    )
                line = Content.styled(prefix + name, style)
                if self.active == key:
                    line = Content.assemble(line, ("  [*]", colors.secondary))
                items.append(line)
        if self.section in (Section.NETWORK, Section.APPEARANCE, Section.ENCODER):
            count = max(
                1,
                height
                - (min(5, height - 1) if self.submenu == "dns" else 2 if self.submenu else 1),
            )
            start = max(0, min(self.selected - count // 2, len(items) - count))
            items = items[start : start + count]
        limit = max(1, height - len(items))
        lines = self._description(width, limit)
        gap = 1 if lines and height >= len(items) + len(lines) + 1 else 0
        spaced = height >= len(lines) + len(items) + gap + 3 and len(items) > 1
        if spaced and self.section not in (Section.NETWORK, Section.ENCODER):
            items.insert(1, Content())
        self.page_size = max(1, height - len(items) - gap)
        overflow = max(0, len(lines) - self.page_size)
        if self.overflow != overflow:
            self.overflow = overflow
            self.call_later(self.redraw)
        self.first_line = min(self.first_line, overflow)
        lines = lines[self.first_line : self.first_line + self.page_size]
        if gap:
            lines.append(Content())
        lines.extend(items)
        return Content("\n").join(lines) if self.manual else centered(lines, width)
