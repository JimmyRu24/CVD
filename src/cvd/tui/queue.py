"""Stable queue selection and confirmations scoped to a single job."""

import asyncio
from textwrap import wrap
from typing import TYPE_CHECKING, cast
from uuid import UUID

from textual import events
from textual.content import Content
from textual.widget import Widget

from cvd.media.models import Stage
from cvd.storage import backup_database
from cvd.tui.forms import path_rows
from cvd.tui.session import Item
from cvd.tui.transfer import View
from cvd.tui.widgets import Shortcuts, cancel_key, centered, shorten
from cvd.units import volume

if TYPE_CHECKING:
    from cvd.tui import CvdApp


class QueuePanel(Widget, can_focus=True, inherit_bindings=False):
    def __init__(self, selected: UUID | None = None, *, exiting: bool = False) -> None:
        super().__init__()
        self.selected = selected
        self.dialog = "exit" if exiting else ""
        self.restore_index = 0
        self.note = ""
        self.confirm = False
        self.backup = ""
        self.recovery_line = 0

    @property
    def cvd(self) -> "CvdApp":
        return cast("CvdApp", self.app)

    @property
    def current(self) -> Item | None:
        items = self.cvd.session.items
        return (
            items.get(self.selected) if self.selected in items else next(iter(items.values()), None)
        )

    def on_mount(self) -> None:
        if self.dialog:
            self.dialog = self.cvd.queue_prompt
        self.focus(scroll_visible=False)
        self.sync()

    def sync(self) -> None:
        item = self.current
        if item:
            self.selected = item.id
        if self.dialog != "exit":
            self.cvd.queue_selection = self.selected
        if self.dialog == "stop" and (not item or not item.cancellable):
            self.dialog = ""
            self.confirm = False
        self.cvd.wake_logo()
        self.refresh()
        for hints in self.screen.query(Shortcuts):
            hints.refresh()

    def back(self) -> None:
        if self.cvd.session.closing:
            return
        if self.dialog == "problem":
            self.app.exit()
            return
        if self.dialog == "save_error":
            self.cvd.session.dispatch()
        if self.dialog in ("stop", "delete"):
            self.dialog = ""
            self.confirm = False
            self.sync()
        else:
            self.app.pop_screen()

    async def on_key(self, event: events.Key) -> None:
        if self.screen.has_class("tiny") or self.cvd.session.closing:
            return
        if event.key == "escape":
            return
        event.stop()
        key = event.key.lower()
        session = self.cvd.session
        item = self.current
        ids = list(session.items)
        self.note = ""
        if self.dialog == "recovered":
            if key == "enter":
                self.back()
                return
            if key in ("up", "down", "pageup", "pagedown", "home", "end"):
                step = max(1, self.size.height - 2)
                self.recovery_line = max(
                    0,
                    {
                        "up": self.recovery_line - 1,
                        "down": self.recovery_line + 1,
                        "pageup": self.recovery_line - step,
                        "pagedown": self.recovery_line + step,
                        "home": 0,
                        "end": 10**8,
                    }[key],
                )
                self.refresh()
            return
        if (
            self.dialog == "problem"
            and key == "b"
            and self.cvd.queue_problem in ("newer", "damaged")
            and session.archive
        ):
            ok = await asyncio.to_thread(backup_database, session.archive.db.path)
            self.backup = "backup.done" if ok else "backup.failed"
            self.sync()
            return
        if self.dialog == "restore":
            if key in ("up", "down", "home", "end"):
                self.restore_index = {
                    "up": (self.restore_index - 1) % 3,
                    "down": (self.restore_index + 1) % 3,
                    "home": 0,
                    "end": 2,
                }[key]
            elif key == "enter":
                if self.restore_index == 2 or not item:
                    self.back()
                else:
                    if self.restore_index == 1:
                        session.continue_available()
                    self.cvd.show_queue(item.id)
                return
        elif self.dialog:
            if key in ("up", "down", "home", "end"):
                self.confirm = key == "end" or (key != "home" and not self.confirm)
            elif key == "enter":
                if self.dialog == "problem" and not self.confirm:
                    await self.cvd.load_queue(retry=True)
                    return
                if self.dialog == "problem":
                    self.app.exit()
                    return
                if not self.confirm:
                    self.back()
                    return
                if self.dialog in ("exit", "save_error"):
                    self.cvd.finish(0)
                    return
                if item and item.id == self.selected:
                    if self.dialog == "stop":
                        session.cancel(item)
                    elif self.dialog == "delete":
                        i = ids.index(item.id)
                        ids.pop(i)
                        self.selected = ids[min(i, len(ids) - 1)] if ids else None
                        session.discard(item)
                self.dialog = ""
                self.confirm = False
        elif item:
            i = ids.index(item.id)
            if key in ("up", "down", "home", "end"):
                self.selected = ids[
                    {"up": i - 1, "down": (i + 1) % len(ids), "home": 0, "end": -1}[key]
                ]
            elif key == "enter":
                self.cvd.open_item(item)
                return
            elif key == "p":
                if item.pause_key:
                    session.toggle(item)
                elif item.view == View.WORK:
                    self.note = (
                        "unsupported"
                        if item.update.stage in (Stage.VIDEO, Stage.AUDIO)
                        else "processing"
                    )
            elif cancel_key(event) and item.cancellable:
                self.dialog = "stop"
            elif key == "r" and item.view == View.FAILED:
                session.retry(item)
            elif key == "delete" and item.finished:
                self.dialog = "delete"
        self.sync()

    def shortcuts(self, width: int) -> Content:
        t, c = self.cvd.t, self.cvd.palette
        if self.cvd.session.closing:
            return Content()
        item = self.current
        keys = []
        if item or self.dialog:
            keys = [
                ("↑↓", "ui.navigate"),
                ("Enter", "ui.select" if self.dialog else "queue.details"),
            ]
        if item and not self.dialog:
            if item.pause_key:
                keys.append(("P", "resume." + item.pause_key))
            if item.cancellable:
                keys.append(("X", "queue.stop"))
            if item.view == View.FAILED:
                keys.append(("R", "resume.resume" if item.saved_range else "queue.retry"))
            if item.finished:
                keys.append(("Del", "queue.delete"))
        if self.dialog == "problem" and self.cvd.queue_problem in ("damaged", "newer"):
            keys.append(("B", "backup.copy"))
        keys.append(("Esc", "ui.exit" if self.dialog == "problem" else "ui.back"))
        for mode in range(4):
            line = Content("   " if not mode else " ").join(
                Content.assemble((k, c.active), (" " + t(label), c.secondary))
                if mode == 0 or (mode == 1 and k != "↑↓") or (mode == 2 and k in ("X", "Del", "R"))
                else Content.styled(k, c.active)
                for k, label in keys
            )
            if line.cell_length <= width:
                return line
        return Content()

    def confirmation(self, width: int, height: int) -> Content:
        t, c = self.cvd.t, self.cvd.palette
        if self.cvd.session.closing:
            return Content.styled(t("queue.closing"), c.text)
        if self.dialog == "recovered":
            lines = wrap(t("backup.recovered"), max(width, 1))
            for path in self.cvd.recovered:
                lines += ["", *path_rows(str(path), max(width, 1))]
            room = max(1, height - 1)
            self.recovery_line = min(self.recovery_line, max(0, len(lines) - room))
            visible = [
                Content.styled(line, c.text)
                for line in lines[self.recovery_line : self.recovery_line + room]
            ]
            visible.append(Content.styled("> " + t("backup.next"), c.active))
            return centered(visible, width)
        labels: tuple[str, ...]
        if self.dialog == "restore":
            labels = ("resume.open", "resume.available", "resume.later")
            heading = [t("resume.found", n=len(self.cvd.session.items))]
            if (archive := self.cvd.session.archive) and archive.db.isolated:
                if height <= 4:
                    heading.clear()
                heading.append(t("queue.isolated", n=len(archive.db.isolated)))
        elif self.dialog == "problem":
            labels = ("resume.retry", "ui.exit")
            heading = [t("resume." + self.cvd.queue_problem)]
            if self.backup:
                heading.extend(wrap(t(self.backup), width)[: max(0, height - 3)])
            elif height >= 6:
                heading.extend(wrap(t("backup." + self.cvd.queue_problem), width)[: height - 3])
        elif self.dialog == "save_error":
            labels = ("queue.stay", "resume.retry")
            heading = [t("resume.failed")]
        elif self.dialog == "exit":
            labels = (
                "queue.stay",
                "resume.save" if width >= len(t("resume.save")) + 2 else "resume.save_short",
            )
            active = self.cvd.session.active
            processing = any(
                i.update.stage in (Stage.MERGE, Stage.ENCODE, Stage.VERIFY) for i in active
            )
            warn = any(
                (
                    i.update.stage in (Stage.VIDEO, Stage.AUDIO)
                    and not i.update.resumable
                    and not (i.transfer.stop.work and i.transfer.stop.work.complete)
                )
                or (i.transfer.stop.work is not None and not i.transfer.stop.work.can_resume)
                for i in active
            )
            heading = wrap(t("resume.wait" if processing else "queue.exit"), width)
            if self.cvd.local_job:
                heading.extend(wrap(t("convert.exit"), width))
            if warn:
                heading.extend(wrap(t("resume.warn"), width))
            elif any(i.saved_video for i in active):
                heading.extend(wrap(t("resume.sound_available"), width))
            if len(heading) > height - 2:
                heading = [t("resume.processing" if processing else "queue.exit")]
                if warn:
                    heading.append(t("resume.brief"))
        else:
            stop = self.dialog == "stop"
            labels = ("flow.resume", "flow.stop") if stop else ("queue.keep", "queue.delete")
            heading = [t("flow.confirm" if stop else "queue.remove")]
            if self.current:
                if self.current.transfer.stop.work:
                    heading.append(t("resume.discard"))
                else:
                    heading.append(self.current.title)
        rows = [
            Content.styled(
                shorten(title, width),
                c.error if (i == 0 and self.dialog in ("problem", "save_error")) else c.text,
            )
            for i, title in enumerate(heading)
        ]
        if height > len(rows) + len(labels):
            rows.append(Content())
        for index, label in enumerate(labels):
            selected = (
                self.restore_index == index
                if self.dialog == "restore"
                else self.confirm == bool(index)
            )
            rows.append(
                Content.styled(
                    ("> " if selected else "  ") + t(label), c.active if selected else c.secondary
                )
            )
        return centered(rows, width)

    def status(self, item: Item, width: int) -> str:
        t = self.cvd.t
        u = item.update
        done, total = u.amounts
        if item.view == View.WORK:
            if u.stage in (Stage.VIDEO, Stage.AUDIO) and done is not None:
                if total:
                    pct = min(99, int(100 * done / total.bytes)) if done < total.bytes else 100
                    label = ("~" if total.approximate else "") + f"{pct}%"
                else:
                    label = volume(done)
                if width >= 36 and u.speed and u.speed >= 1:
                    label += f"  {volume(u.speed):>8}/" + t("download.second")
                return (f"{u.track}/2 " if u.track else "") + label
            if u.processing:
                fraction = u.processing.fraction
                suffix = (
                    f" {fraction:.0%}"
                    if fraction is not None and fraction < 0.995
                    else " 99%"
                    if fraction is not None
                    else ""
                )
                return t("processing." + u.processing.operation) + suffix
            return t("stage." + u.stage.value)
        if item.view in (View.HELD, View.PAUSED):
            label = t("resume." + item.view.value)
            if total and total.bytes and done and width >= 22:
                label = f"{int(done * 100 / total.bytes)}%  " + label
            return label
        if item.view in (View.RESTART, View.FAILED) and item.saved_video and not item.saved_range:
            return t("resume.video_kept")
        key = {
            View.RESTART: "resume.restart_note",
            View.PAUSING: "resume.pausing",
            View.QUEUED: "queue.waiting",
            View.STOPPING: "queue.stopping",
            View.DONE: "stage.done",
            View.CANCELLED: "stage.cancelled",
            View.FAILED: "stage.failed",
        }.get(item.view, "queue.decision")
        return t(key)

    def render(self) -> Content:
        width, height = self.size
        t, c, session = self.cvd.t, self.cvd.palette, self.cvd.session
        if self.dialog:
            return self.confirmation(width, height)
        current = self.current
        isolated = len(session.archive.db.isolated) if session.archive else 0
        if not current:
            if isolated:
                return Content.styled(t("queue.isolated", n=isolated), c.error)
            return Content.styled(t("ui.queue"), c.text)
        summary = t(
            "queue.summary" if width >= 32 else "queue.short",
            active=len(session.active),
            limit=session.limit,
            waiting=len(session.waiting),
        )
        paused = sum(i.view == View.PAUSED for i in session.items.values())
        rows = [Content.styled(shorten(summary, width), c.text)]
        if session.archive and session.archive.error:
            rows.append(Content.styled(t("resume.failed"), c.error))
        elif isolated and not self.note:
            rows.append(Content.styled(shorten(t("queue.isolated", n=isolated), width), c.error))
        elif self.note:
            rows.append(Content.styled(t("resume." + self.note), c.text))
        elif paused:
            count_label = t("resume.count", n=paused)
            if len(summary) + len(count_label) + 3 <= width:
                rows[0] = Content.styled(summary + " · " + count_label, c.text)
            else:
                rows.append(Content.styled(count_label, c.text))
        if height <= len(rows):
            rows = rows[-1:] if height > 1 else []
        if height >= 7:
            rows.append(Content())
        items = list(session.items.values())
        count = max(1, height - len(rows))
        start = max(0, min(items.index(current) - count // 2, len(items) - count))
        for item in items[start : start + count]:
            label = shorten(self.status(item, width), max(1, width - 9))
            room = width - 4 - Content(label).cell_length
            suffix = (
                (" · " + item.intent.extension.upper())
                if item.intent and item.transfer.request.audio and room >= 12
                else ""
            )
            title = shorten(item.title, room - len(suffix)) + suffix
            selected = item is current
            style = c.active if selected else c.secondary
            left = Content.styled(("> " if selected else "  ") + title, style)
            rows.append(
                Content.assemble(
                    left,
                    " " * max(1, width - left.cell_length - Content(label).cell_length),
                    (label, c.error if item.view == View.FAILED else style),
                )
            )
        return Content("\n").join(rows)
