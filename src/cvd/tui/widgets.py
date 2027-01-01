"""Shared shell elements, keyboard menu and read-only content."""

from functools import lru_cache
from time import perf_counter
from typing import TYPE_CHECKING, ClassVar, cast

from rich.segment import Segment
from rich.style import Style as RichStyle
from textual import events
from textual.binding import BindingType
from textual.content import Content
from textual.geometry import Region, Size
from textual.message import Message
from textual.reactive import reactive
from textual.strip import Strip
from textual.widget import Widget

from cvd import __version__
from cvd.logo.animation import Animation, Pose
from cvd.logo.gyro import Frame, fit
from cvd.settings import Motion
from cvd.tui.sections import FORMS, MENUS, Section
from cvd.tui.styles import PLAIN, Palette, cell_aspect, heart_style, logo_style, support_glyph

if TYPE_CHECKING:
    from cvd.tui import CvdApp
    from cvd.tui.converter import ConversionPanel
    from cvd.tui.download import DownloadPanel
    from cvd.tui.history import HistoryPanel
    from cvd.tui.queue import QueuePanel


def cancel_key(event: events.Key) -> bool:
    """ConPTY may tag the first X following Escape as Alt+X. Only open a prompt."""
    return event.key.lower() == "x" or (
        event.key.lower() == "alt+x" and event.character in {"x", "X"}
    )


def centered(rows: list[Content], width: int) -> Content:
    """Centre a block while preserving left edges and reserved marker cells."""
    size = max((line.cell_length for line in rows), default=0)
    indent = " " * max(0, (width - size) // 2)
    return Content("\n").join(Content.assemble(indent, line) for line in rows)


def shorten(value: str, width: int) -> str:
    """Keep both ends of a literal path within the visible cell budget."""
    if width < 1:
        return ""
    if Content(value).cell_length <= width:
        return value
    left = ""
    right = ""
    for ch in value:
        if Content(left + ch).cell_length > (width - 1) // 2:
            break
        left += ch
    for ch in reversed(value):
        if Content(left + "…" + ch + right).cell_length > width:
            break
        right = ch + right
    return left + "…" + right


class PageElement(Widget):
    def __init__(self, section: Section, palette: Palette, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.section = section
        self.palette = palette

    @property
    def cvd(self) -> "CvdApp":
        return cast("CvdApp", self.app)

    def title_for(self, section: Section) -> str:
        return self.cvd.t(f"title.{section.value}")


class TitleLine(PageElement):
    def render(self) -> Content:
        colors = self.palette
        title = self.title_for(self.section)
        if self.section in MENUS[Section.SETTINGS] and self.section not in FORMS:
            title = self.title_for(Section.SETTINGS)
        if self.section is Section.HOME and not self.screen.has_class("narrow"):
            title = "Console Video Downloader"
        download: DownloadPanel | None = getattr(self.screen, "download", None)
        if download:
            title = download.title() or title
        if self.section == Section.EXIT and self.cvd.queue_prompt in ("problem", "restore"):
            title = self.cvd.t("resume.title")
        if self.cvd.history_error and self.section != Section.HISTORY:
            title = shorten(self.cvd.t("history.write"), max(1, self.size.width - 9))
        version = Content.styled(f"v{__version__}", colors.secondary)
        name = Content.styled("CVD", colors.active)
        label = Content.styled(title, colors.text)
        space = self.size.width - version.cell_length
        for separator in ("  /  ", " / "):
            left = Content.assemble(name, (separator, colors.secondary), label)
            if left.cell_length + 1 <= space:
                break
        else:
            if label.cell_length + 1 > space:
                return Content.styled(shorten(title, self.size.width), colors.active)
            left = label
        return Content.assemble(left, " " * max(0, space - left.cell_length), version)


class Divider(PageElement):
    def render(self) -> Content:
        return Content.styled("─" * self.size.width, self.palette.divider)


@lru_cache(maxsize=256)
def _ink(base: RichStyle, tone: int) -> RichStyle:
    # Each frame reuses the same greys. Compose the background once per
    # actual colour, without retaining screens or allocating a second Strip.
    return base + logo_style(tone).rich_style


class LogoArea(PageElement):
    """Only the currently visible instance receives frame invalidations."""

    def __init__(self, section: Section, palette: Palette, animation: Animation) -> None:
        super().__init__(section, palette)
        self.animation = animation
        self._painted: Pose | None = None
        self._extent = Size()
        self._lines: list[Strip] = []
        self.paint_seconds = 0.0

    def release(self) -> None:
        self._lines.clear()
        self._painted = None

    def invalidate_colors(self) -> None:
        self._painted = None
        self.refresh()

    def request_frame(self) -> None:
        pose = self.animation.pose
        if pose == self._painted or not self.size:
            return
        grid = fit(*self.size, cell_aspect())
        x = (self.size.width - grid.width) // 2
        y = (self.size.height - grid.height) // 2
        self.refresh(Region(x, y, grid.width, grid.height))

    def render_line(self, y: int) -> Strip:
        if not self.animation.moving and not self._lines:
            return Strip.blank(self.size.width, self.visual_style.rich_style)
        if not self.animation.focused and self._lines and self._extent == self.size:
            return self._lines[y]
        if self._painted != self.animation.pose or self._extent != self.size:
            start = perf_counter()
            self._painted = self.animation.pose
            self._extent = self.size
            frame = self.animation.frame(fit(*self.size, cell_aspect()))
            base = self.visual_style.rich_style
            lines = [self._line(frame, row, base) for row in range(frame.grid.height)]
            self._lines = list(Strip.align(lines, base, *self.size, "center", "middle"))
            self.paint_seconds = perf_counter() - start
        return self._lines[y]

    def _line(self, frame: Frame, row: int, base: RichStyle) -> Strip:
        width = frame.grid.width
        start = row * width
        limit = start + width
        if self.palette is PLAIN:
            line = Content(frame.text[start:limit])
            return Strip(line.render_segments(self.palette.active), width)
        segments = []
        error = base + self.palette.error.rich_style if row in frame.red_rows else None
        while start < limit:
            tone = frame.brightness[start]
            end = start + 1
            while end < limit and frame.brightness[end] == tone:
                end += 1
            style = error if tone and error is not None else _ink(base, tone)
            segments.append(Segment(frame.text[start:end], style))
            start = end
        return Strip(segments, width)


class Shortcuts(PageElement):
    def render(self) -> Content:
        download: DownloadPanel | None = getattr(self.screen, "download", None)
        if download:
            return download.shortcuts(self.size.width)
        converter: ConversionPanel | None = getattr(self.screen, "converter", None)
        if converter:
            return converter.shortcuts(self.size.width)
        history: HistoryPanel | None = getattr(self.screen, "history", None)
        if history:
            return history.shortcuts(self.size.width)
        queue: QueuePanel | None = getattr(self.screen, "queue", None)
        if queue:
            return queue.shortcuts(self.size.width)

        def hint(key: str, action: str) -> Content:
            return Content.assemble(
                (key, self.palette.active), (" " + action, self.palette.secondary)
            )

        t = self.cvd.t
        back = hint(
            "Esc",
            t("ui.exit")
            if self.section in (Section.HOME, Section.FIRST_LANGUAGE, Section.RECOVERY)
            else t("ui.back"),
        )
        if self.section in FORMS:
            from cvd.tui.forms import SettingsPanel

            panels = self.screen.query(SettingsPanel)
            if panels:
                panel = panels.first()
                if panel.manual:
                    manual = Content.assemble(
                        ("Enter ", self.palette.active),
                        (t("ui.save") + "  ", self.palette.secondary),
                        back,
                    )
                    return (
                        manual
                        if manual.cell_length <= self.size.width
                        else Content.assemble("Enter  ", back)
                    )
                if panel.overflow:
                    keys = Content.styled("↑↓  PgUp PgDn  Enter Esc", self.palette.active)
                    pages = t(
                        "form.pages",
                        first=panel.first_line + 1,
                        last=panel.first_line + panel.page_size,
                        total=panel.overflow + panel.page_size,
                    )
                    full_hint = Content.assemble(keys, ("   " + pages, self.palette.secondary))
                    return full_hint if full_hint.cell_length <= self.size.width else keys
                apply = self.section in {Section.LANGUAGE, Section.APPEARANCE}
                forms = Content("   ").join(
                    [
                        hint("↑↓", t("ui.navigate")),
                        hint("Enter", t("ui.apply" if apply else "ui.select")),
                        back,
                    ]
                )
                if forms.cell_length <= self.size.width:
                    return forms
                return Content.assemble(("↑↓  Enter  ", self.palette.active), back)
        if self.section not in MENUS:
            return back
        full = Content("    ").join(
            [hint("↑↓", t("ui.navigate")), hint("Enter", t("ui.select")), back]
        )
        if full.cell_length <= self.size.width:
            return full
        short = Content("  ").join([hint("↑↓", t("ui.choice")), hint("Enter", t("ui.open")), back])
        if short.cell_length <= self.size.width:
            return short
        return Content.assemble(("↑↓  Enter  ", self.palette.active), back)


class Menu(PageElement, can_focus=True, inherit_bindings=False):
    """Keep the selection on the screen that owns this menu."""

    BINDINGS: ClassVar[list[BindingType]] = [
        ("up", "move(-1)", ""),
        ("down", "move(1)", ""),
        ("home", "first", ""),
        ("end", "last", ""),
        ("enter", "select", ""),
    ]
    selected = reactive(0)
    heart = reactive(0.0)

    def watch_selected(self, old: int, index: int) -> None:
        if self.section is not Section.HOME or not self.is_mounted:
            return
        target = float(self.items[index] is Section.SUPPORT)
        if self.cvd.settings.motion is Motion.FULL and self.palette is not PLAIN:
            if target or self.items[old] is Section.SUPPORT:
                self.animate("heart", target, duration=0.24, easing="in_out_quad")
        else:
            self.heart = target

    class Selected(Message):
        def __init__(self, target: Section) -> None:
            super().__init__()
            self.target = target

    @property
    def items(self) -> tuple[Section, ...]:
        return MENUS[self.section]

    def action_move(self, step: int) -> None:
        self.selected = (self.selected + step) % len(self.items)

    def action_first(self) -> None:
        self.selected = 0

    def action_last(self) -> None:
        self.selected = len(self.items) - 1

    def action_select(self) -> None:
        self.post_message(self.Selected(self.items[self.selected]))

    def render(self) -> Content:
        width, height = self.size
        count = len(self.items)
        rows = max(1, min(height, count))
        first = max(0, min(self.selected - rows // 2, count - rows))
        column = (
            max(
                Content(self.title_for(item)).cell_length + (2 if item == Section.SUPPORT else 0)
                for item in self.items
            )
            + 2
        )
        if rows < count:
            column += len(f" {count}/{count}")
        values = self.section is Section.SETTINGS and width >= column + 15
        value_width = min(26, width - column - 3) if values else 0
        indent = max(0, (width - column - (value_width + 3 if values else 0)) // 2)
        lines: list[Content] = []
        for index in range(first, first + rows):
            active = index == self.selected
            prefix = "> " if active else "  "
            style = self.palette.active if active else self.palette.text
            item = self.items[index]
            text = prefix + self.title_for(item)
            position = f" {index + 1}/{count}" if active and rows < count else ""
            available = width - len(position)
            if item is Section.QUEUE and self.cvd.session.pending:
                suffix = f" ({self.cvd.session.pending})"
                text = shorten(text, available - len(suffix)) + suffix
            text = shorten(text, available) + position
            text = " " * min(indent, width - Content(text).cell_length) + text
            line = Content.styled(text, style)
            if item is Section.SUPPORT:
                shade = style if self.palette is PLAIN else heart_style(round(20 * self.heart))
                pad = " " * indent + prefix
                name = shorten(self.title_for(item), max(0, available - len(pad) - 2))
                line = Content.assemble(
                    (pad, style), (support_glyph(), shade), (" " + name + position, style)
                )
                if height >= count + 1:
                    line = Content("\n") + line
            if values:
                prefs = self.cvd.settings
                value = ""
                if item is Section.LANGUAGE:
                    value = self.cvd.t(f"option.{prefs.language.value}")
                elif item is Section.APPEARANCE:
                    value = self.cvd.t(f"option.{prefs.theme.value}")
                elif item is Section.ENCODER:
                    value = self.cvd.t("option.enc_" + prefs.encoder.value)
                elif item is Section.FOLDER and prefs.download_directory:
                    value = str(prefs.download_directory)
                if value:
                    gap = indent + column + 3 - line.cell_length
                    suffix = shorten(value, value_width)
                    line = Content.assemble(line, (" " * gap + suffix, self.palette.secondary))
            lines.append(line)
        separator = (
            "\n\n\n"
            if height >= 3 * count + 4
            else "\n\n"
            if height >= 2 * count - 1 + (self.section == Section.HOME)
            else "\n"
        )
        return Content(separator).join(lines)


class Information(PageElement):
    """Empty and unavailable states never accept input or invoke a service."""

    def render(self) -> Content:
        section = self.section
        colors = self.palette
        width, height = self.size
        if section in (Section.HISTORY, Section.QUEUE):
            return Content.styled(self.cvd.t(f"ui.{section.value}"), colors.text)

        lines: list[Content] = []
        if section in (Section.VIDEO, Section.AUDIO):
            lines.append(Content.styled(self.cvd.t(f"ui.{section.value}"), colors.text))
            if height >= 6:
                lines.append(Content())
            lines.append(Content.styled("─" * min(width, 32), colors.divider))
        else:
            lines.append(Content.styled(self.title_for(section), colors.active))
        if height >= 5:
            lines.append(Content())
        lines.append(Content.styled(self.cvd.t("ui.unavailable"), colors.secondary))
        return Content("\n").join(lines)
