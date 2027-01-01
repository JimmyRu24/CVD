"""History formatting on a bounded viewport. No filesystem calls."""

from datetime import date, timedelta
from textwrap import wrap

from textual.content import Content

from cvd.history import Entry
from cvd.tui.forms import path_rows
from cvd.tui.history import HistoryPanel, Mode
from cvd.tui.widgets import shorten
from cvd.units import volume


def day_label(value: date, today: date) -> str:
    if value == today:
        return "today"
    if value == today - timedelta(days=1):
        return "yesterday"
    return value.strftime("%d.%m.%Y")


def quality(item: Entry, unit: str) -> str:
    f = item.facts
    parts = []
    if f.width and f.height:
        parts.append(f"{min(f.width, f.height)}p")
    if f.fps:
        parts.append(f"{round(f.fps, 3):g} FPS")
    if not f.video and f.kbps:
        parts.append(f"{f.kbps} {unit}")
    return " · ".join(parts)


def hints(p: HistoryPanel, width: int) -> Content:
    c, t = p.cvd.palette, p.cvd.t
    if p.error or (p.cvd.history_error and p.mode == Mode.LIST and not p.editing):
        keys = [("R", "history.retry")]
        if p.error in ("damaged", "newer"):
            keys.append(("B", "backup.copy"))
    elif p.editing:
        keys = [("Enter", "history.find")]
    elif p.mode == Mode.LIST:
        keys = [("/", "history.search")]
        if p.current:
            keys = [
                ("↑↓", "ui.navigate"),
                ("Enter", "history.details"),
                *keys,
                ("Del", "history.delete"),
                ("C", "history.clear"),
            ]
    else:
        keys = [("↑↓", "ui.navigate"), ("Enter", "ui.select")]
        if p.mode == Mode.DETAIL:
            keys.append(("PgUp/Dn", "ui.path"))
    keys.append(("Esc", "ui.back"))
    named = ("Enter", "/", "C", "R")
    for mode in range(4):
        line = Content("   " if not mode else " ").join(
            Content.assemble((k, c.active), (" " + t(v), c.secondary))
            if mode == 0 or (mode == 1 and k in named) or (mode == 2 and k == "C")
            else Content.styled(k, c.active)
            for k, v in keys
        )
        if line.cell_length <= width:
            return line
    return Content()


def listing(p: HistoryPanel, width: int, height: int) -> list[Content]:
    c, t = p.cvd.palette, p.cvd.t
    today = date.today()
    wide = width >= 32 and height >= 6

    def rows(start: int) -> tuple[list[Content], int]:
        output: list[Content] = []
        group = None
        count = 0
        for number, item in enumerate(p.page.rows[start - p.page.start :], start):
            local = item.local
            changed = group != local.date()
            if len(output) + int(changed) + 1 + int(wide) > height:
                break
            if changed:
                group = local.date()
                key = day_label(group, today)
                label = t("history." + key) if key in ("today", "yesterday") else key
                if not count:
                    counter = f"{p.cursor + 1} / {p.page.total}"
                    if len(label) + len(counter) < width:
                        label += counter.rjust(width - len(label))
                output.append(Content.styled(shorten(label, width), c.secondary))
            selected = number == p.cursor
            title = ("> " if selected else "  ") + shorten(item.name, width - 2)
            output.append(Content.styled(title, c.active if selected else c.text))
            if wide:
                source = (
                    t("title." + item.kind)
                    if item.source == "local"
                    else t("history." + item.source)
                )
                info = quality(item, t("download.rate"))
                extra = " · ".join(x for x in (info, item.ext, volume(item.size)) if x)
                prefix = local.strftime("%H:%M") + "  "
                room = width - len(prefix) - len(extra) - 5
                if len(source) > room and " · " in info:
                    info = info.partition(" · ")[0]
                    extra = " · ".join((info, item.ext, volume(item.size)))
                    room = width - len(prefix) - len(extra) - 5
                if room >= len(source):
                    prefix += source + " · "
                output.append(
                    Content.styled("  " + shorten(prefix + extra, width - 2), c.secondary)
                )
            count += 1
        return output, count

    p.top = max(p.page.start, min(p.top, p.cursor))
    while True:
        lines, p.capacity = rows(p.top)
        if p.top >= p.cursor or p.top + p.capacity > p.cursor:
            p.capacity = max(1, p.capacity)
            return lines
        p.top += 1


def dialog(p: HistoryPanel, item: Entry, width: int, height: int) -> list[Content]:
    c, t = p.cvd.palette, p.cvd.t
    header = []

    def add(text: str, *, strong: bool = False, error: bool = False) -> None:
        header.append(
            Content.styled(
                shorten(text, width), c.error if error else c.active if strong else c.text
            )
        )

    if p.mode == Mode.CLEAR:
        add(t("history.erase"), strong=True)
        add(t("history.total", n=p.snapshot.count))
        add(t("history.safe"))
        if height < 5:
            header.pop(0)
    elif p.mode == Mode.DELETE:
        add(t("history.remove"), strong=True)
        add(item.name)
        if height >= 5:
            add(t("history.safe"))
    elif p.detail:
        info = p.detail
        add(item.name, strong=True)
        add(item.local.strftime("%d.%m.%Y  %H:%M:%S %z"))
        add(t("title." + item.kind) + " · " + t("history." + item.source))
        add(f"{item.ext} · {volume(item.size)} · {item.size:,} " + t("history.bytes"))
        f = item.facts
        if f.video:
            size = f"{f.width} x {f.height}" if f.width and f.height else ""
            fps = f"{round(f.fps, 3):g} FPS" if f.fps else ""
            add(" · ".join(x for x in (f.video.upper(), size, fps) if x))
        if f.audio:
            add(f.audio.upper() + (f" · {f.kbps} " + t("download.rate") if f.kbps else ""))
        for part in path_rows(str(info.result.path), width):
            add(part)
        if not info.available:
            header.insert(
                1,
                Content.styled(
                    shorten(t("history.missing" if info.folder else "history.folder"), width),
                    c.error,
                ),
            )
        if p.note:
            header.insert(0, Content.styled(shorten(t(p.note), width), c.text))
    actions = p.actions()
    room = max(1, height - min(len(actions), max(1, height // 2)))
    p.line_offset = min(p.line_offset, max(0, len(header) - room))
    lines = header[p.line_offset : p.line_offset + room]
    if len(lines) + len(actions) < height:
        lines.append(Content())
    count = height - len(lines)
    first = max(0, min(p.choice - count // 2, len(actions) - count))
    for n, key in enumerate(actions[first : first + count], first):
        label = ("> " if n == p.choice else "  ") + shorten(t(key), width - 2)
        lines.append(Content.styled(label, c.active if n == p.choice else c.text))
    return lines


def draw(p: HistoryPanel, width: int, height: int) -> Content:
    if width < 1 or height < 1:
        return Content()
    c, t = p.cvd.palette, p.cvd.t
    if p.error:
        error_rows = [Content.styled(shorten(t("history." + p.error), width), c.error)]
        if p.error in ("storage", "busy", "damaged", "newer"):
            key = p.note if p.note.startswith("backup.") else "backup." + p.error
            error_rows.extend(Content.styled(part, c.text) for part in wrap(t(key), width))
        return Content("\n").join(error_rows[:height])
    if p.mode != Mode.LIST and p.current:
        return Content("\n").join(dialog(p, p.current, width, height))
    rows: list[Content] = []
    if p.cvd.history_error:
        rows.extend(
            Content.styled(s, c.error)
            for s in wrap(t("history.write"), width)[: max(1, height - 2)]
        )
    if not p.current:
        label = "loading" if p.reading else "none" if p.editor.value else "empty"
        rows.append(Content.styled(shorten(t("history." + label), width), c.text))
    else:
        rows.extend(listing(p, width, height - len(rows)))
    return Content("\n").join(rows)
