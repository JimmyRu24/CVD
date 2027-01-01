"""Literal, cell-bounded views for a single download."""

from textwrap import wrap
from typing import TYPE_CHECKING

from textual.content import Content

from cvd.media.models import Reason, Stage
from cvd.media.selection import RATES, audio_plan, video_plan
from cvd.tui import processing
from cvd.tui.forms import path_rows
from cvd.tui.styles import PLAIN
from cvd.tui.transfer import View
from cvd.tui.widgets import centered, shorten
from cvd.units import elapsed, volume

if TYPE_CHECKING:
    from cvd.tui.download import DownloadPanel


def hints(p: "DownloadPanel", width: int) -> Content:
    t, c = p.cvd.t, p.cvd.palette
    if p.view in (View.STOPPING, View.PAUSING):
        return Content.styled("Esc " + t("title.queue"), c.active) if p.registered else Content()
    if p.view in (View.WORK, View.QUEUED, View.PAUSED, View.HELD):
        keys = (
            [
                ("X", t("flow.stop" if width >= 46 else "queue.stop")),
                ("Esc", t("title.queue" if width >= 36 else "queue.back")),
            ]
            if p.registered and p.cvd.session.draft is not p.item
            else [("Esc", t("ui.cancel"))]
        )
    elif p.view == View.ENTRY:
        keys = [("Enter", t("flow.continue")), ("Esc", t("ui.back"))]
    else:
        submit = p.view in (View.VIDEO, View.AUDIO)
        back = "flow.menu" if p.view in (View.DONE, View.FAILED, View.CANCELLED) else "ui.back"
        if p.registered and (
            p.view in (View.REVIEW, View.COPY)
            or (back == "flow.menu" and len(p.app.screen_stack) > 2)
        ):
            back = "title.queue"
        keys = [
            ("↑↓", t("ui.navigate")),
            ("Enter", t("flow.submit" if submit else "ui.select")),
            ("Esc", t(back)),
        ]
        if p.body.size.width and len(heading(p, p.body.size.width)) > header_budget(
            p.body.size.height, len(p.options())
        ):
            keys.insert(0, ("PgUp/Dn", ""))
    if p.item and p.registered and p.view == p.item.view:
        if p.item.pause_key:
            keys.insert(0, ("P", t("resume." + p.item.pause_key)))
        if p.view == View.FAILED:
            keys.insert(
                -1, ("R", t("resume.resume" if p.item and p.item.saved_range else "queue.retry"))
            )
        if p.item.finished:
            keys.insert(-1, ("Del", t("queue.delete")))
    for mode in range(4):
        items = [
            Content.assemble((key, c.active), (" " + label, c.secondary))
            if label and (mode == 0 or (mode == 1 and key != "↑↓") or (mode == 2 and key == "Esc"))
            else Content.styled(key, c.active)
            for key, label in keys
        ]
        line = Content("    " if not mode else " ").join(items)
        if line.cell_length <= width:
            return line
    return Content()


def option(p: "DownloadPanel", index: int, action: str, width: int) -> str:
    data, t = p.transfer, p.cvd.t
    if action == "restart" and p.item and p.item.saved_video:
        return t("resume.restart_both")
    if action in ("restart", "keep_paused", "delete", "keep_row"):
        return t(
            {
                "restart": "resume.restart",
                "keep_paused": "resume.keep",
                "delete": "queue.delete",
                "keep_row": "queue.keep",
            }[action]
        )
    if action == "restart_sound":
        return t("resume.sound_only")
    if action == "retry" and p.item and p.item.saved_range:
        return t("resume.from_point")
    if action == "review":
        return t("queue.review")
    if action == "quality" and data:
        quality = data.choices[index - 1]
        stream, size = quality.primary, quality.size
        resolution = stream.resolution
        label = f"{resolution}p" if resolution else "—"
        fps = f"{stream.fps:g}" if stream.fps else ""
        plan = video_plan(quality, False)
        codec = stream.codec_label + ("→MP4" if plan.transcode else "")
        partial = bool(quality.sound and not quality.sound.size and stream.size)
        if partial:
            size = stream.size
        right = ("~" if size.approximate else "") + volume(size.bytes) if size else "—"
        if partial:
            right += " +?"
        label_fps = f"{label:<6} {fps:>6}"
        left = f"{label_fps} FPS  {codec}" if fps else f"{label:<6}  {codec}"
        if stream.delivery:
            if len(left) + len(stream.delivery) + len(right) + 2 >= width:
                left = f"{label} {fps} {codec}"
            left += "  " + stream.delivery
        if stream.bitrate > 0:
            bitrate = f"  {stream.bitrate:.0f} {t('download.rate')}"
            if len(left) + len(bitrate) + len(right) < width:
                left += bitrate
        if len(left) + len(right) >= width:
            left = f"{label} {fps} {stream.codec_label} {stream.delivery}".rstrip()
        if len(left) + len(right) >= width:
            right = right.replace(" ", "")
            left = f"{label} {fps} {stream.codec_label}"
        if len(left) + len(right) >= width:
            return shorten(left, width)
        return left + right.rjust(width - len(left))
    if action == "mp3":
        rate = RATES[index]
        left = f"MP3   {rate} {t('download.rate')}"
        if data and data.media and data.media.duration:
            estimate = "~" + volume(rate * 125 * data.media.duration)
            if len(left) + len(estimate) < width:
                return left + estimate.rjust(width - len(left))
        return left
    if action == "original" and data and data.media:
        label = t("download.original")
        ext = audio_plan(data.media, None).extension.upper()
        return label + "  " + ext if len(label) + len(ext) + 2 <= width else label + " " + ext
    if action == "keep" and data and data.choice:
        return t("flow.keep") + "  " + video_plan(data.choice, True).extension.upper()
    if action == "network":
        return t("title.network")
    if action in ("cancel", "copy") and p.item and p.item.ready:
        return t("backup.keep" if action == "cancel" else "backup.publish")
    if action in ("cancel", "best", "copy"):
        return t("download." + action)
    if action == "details" and len(t("flow.details")) > width:
        return t("flow.compact_details")
    return t("flow." + action)


def status(p: "DownloadPanel", width: int, height: int) -> list[Content]:
    u, data, t, c = p.update, p.transfer, p.cvd.t, p.cvd.palette
    if p.view == View.PAUSING:
        return [Content.styled(t("resume.pausing"), c.active)]
    if p.view in (View.PAUSED, View.HELD) and p.item:
        lines = [
            Content.styled(shorten(p.item.title, width), c.text),
            Content.styled(t("resume." + p.view.value), c.active),
        ]
        work = p.item.transfer.stop.work
        if work and work.points:
            point = work.points[-1]
            amount = volume(point.offset)
            if point.total:
                amount += f" / {volume(point.total)}"
            lines.append(Content.styled(shorten(amount, width), c.text))
        if p.item.intent:
            lines.append(
                Content.styled(shorten(p.item.intent.label(t("download.rate")), width), c.secondary)
            )
        return lines
    if p.view == View.QUEUED and p.item:
        waiting = p.cvd.session.waiting
        if p.item not in waiting:
            return []
        rows = [
            Content.styled(shorten(p.item.title, width), c.text),
            Content.styled(t("queue.position", n=waiting.index(p.item) + 1), c.active),
        ]
        if p.item.intent:
            rows.append(Content.styled(p.item.intent.label(t("download.rate")), c.secondary))
        return rows
    if p.view == View.STOPPING:
        return [Content.styled(t("flow.stopping"), c.active)]
    if u.stage == Stage.ANALYSIS:
        return [Content.styled(t("flow.check"), c.active)]
    if u.stage == Stage.METADATA:
        return [
            Content.styled(t("stage.metadata"), c.active),
            Content.styled(t("flow.analyse"), c.secondary),
        ]
    label = t("stage." + u.stage.value)
    if u.track:
        label = f"{t('convert.' + u.stage.value)} · {u.track}/2"
        if u.amounts[1] and len(label) + len(t("flow.overall")) + 3 <= width:
            label += " · " + t("flow.overall")
    if u.stage == Stage.VERIFY:
        label = t("flow.verify")
        if u.local_bytes is not None:
            label = t("flow.copying" if u.copying else "flow.hashing")
    if u.stage == Stage.MERGE and data and data.plan and data.plan.quality.sound:
        label = t("flow.merge")
        if len(label) > width:
            label = t("flow.compact_merge")
    if u.stage == Stage.ENCODE:
        label = t("flow.encode_audio" if p.audio else "flow.encode_video")
    rows = [Content.styled(shorten(label, width), c.active)]
    if u.processing:
        rows = processing.render(u.processing, width, c, t)
    elif u.local_bytes is not None:
        rows.append(Content.styled(volume(u.local_bytes), c.text))
    if p.message:
        rows.append(Content.styled(t("resume." + p.message), c.text))
    if u.stage in (Stage.VIDEO, Stage.AUDIO):
        done, total = u.amounts
        if done is not None:
            amount = volume(done)
            if total and total.bytes:
                approx = "~" if total.approximate else ""
                amount += f" / {approx}{volume(total.bytes)}"
                fraction = min(1.0, done / total.bytes)
                bar = width - 9
                filled = int(bar * fraction)
                on, off = ("#", "-") if c is PLAIN else ("█", "░")
                pct = min(fraction * 100, 99.9) if done < total.bytes else 100.0
                rows.append(
                    Content.assemble(
                        (on * filled, c.text),
                        (off * (bar - filled), c.divider),
                        (f"  {approx:1}{pct:5.1f}%", c.active),
                    )
                )
            rows.append(Content.styled(shorten(amount, width), c.text))
        elif total:
            rows.append(
                Content.styled(("~" if total.approximate else "") + volume(total.bytes), c.text)
            )
        speed = volume(u.speed) + "/" + t("download.second") if u.speed and u.speed >= 1 else ""
        eta = elapsed(u.eta) if u.eta and u.eta >= 1 else ""
        if (speed or eta) and len(rows) < height:
            rows.append(Content.styled(speed + eta.rjust(width - len(speed)), c.secondary))
    if data and data.media and len(rows) < height:
        head = [Content.styled(shorten(data.media.title, width), c.active)]
        if data.plan and len(rows) + 1 < height:
            plan = data.plan
            stream = plan.quality.primary
            info = [plan.extension.upper()]
            if plan.mp3_rate:
                info.insert(0, f"{plan.mp3_rate} {t('download.rate')}")
            elif not plan.audio_only and stream.resolution:
                info.insert(0, f"{stream.resolution}p")
            tail = " · ".join(info)
            source = shorten(data.media.source, width - len(tail) - 3)
            head.append(Content.styled((source + " · " if source else "") + tail, c.secondary))
        if len(head) + len(rows) < height:
            head.append(Content())
        rows = head + rows
    return rows


def heading(p: "DownloadPanel", width: int) -> list[Content]:
    t, c, data = p.cvd.t, p.cvd.palette, p.transfer
    rows = []

    def add(text: str, *, error: bool = False) -> None:
        rows.append(Content.styled(shorten(text, width), c.error if error else c.active))

    def explain(text: str) -> None:
        rows.extend(
            Content.styled(line, c.error if p.view is View.FAILED else c.text)
            for line in wrap(text, width)
        )

    match p.view:
        case View.VIDEO if data and data.media:
            add(data.media.title)
            if p.body.size.height >= 9:
                explain(t("download.input_note"))
                if any(q.sound and not q.sound.size and q.primary.size for q in data.choices):
                    explain(t("download.unknown_track"))
        case View.AUDIO:
            add(t("flow.audio" if len(t("flow.audio")) <= width else "flow.short_audio"))
        case View.RESTART:
            add(t("resume.restart_note"), error=True)
            explain(
                t(
                    "resume.sound_confirm"
                    if p.item and p.item.saved_video
                    else "resume.restart_warn"
                )
            )
        case View.DELETE:
            add(t("queue.remove"))
            if p.item and p.item.transfer.stop.work:
                explain(t("resume.discard"))
        case View.REVIEW:
            add(t("queue.decision"))
            explain(t("queue.changed"))
        case View.TRANSCODE:
            add(
                t(
                    "flow.processing"
                    if len(t("flow.processing")) <= width
                    else "flow.short_processing"
                )
            )
            explain(t("flow.explain"))
        case View.SILENT:
            add(t("flow.silent"))
        case View.COPY if p.question:
            if p.item and p.item.ready:
                explain(t("backup.ready"))
                rows.extend(
                    Content.styled(line, c.text)
                    for line in path_rows(str(p.item.ready.path), width)
                )
            else:
                add(t("download.exists"))
            rows.append(Content.styled(shorten(p.question.name, width), c.text))
        case View.CONFIRM:
            add(t("flow.confirm"))
            if p.item and p.item.transfer.stop.work:
                explain(t("resume.discard"))
        case View.DONE if p.result:
            add(t("flow.audio_done" if p.audio else "flow.video_done"))
            if p.result.history_error:
                explain(t("history.write"))
            rows.extend(
                [
                    Content.styled(shorten(p.result.path.name, width), c.text),
                    Content.styled(volume(p.result.size), c.secondary),
                ]
            )
        case View.FAILED if p.failure:
            title = t("download.audio_error" if p.audio else "download.error")
            if len(title) > width:
                title = t("flow.short_audio_error" if p.audio else "flow.short_video_error")
            add(title, error=True)
            explain(p.explanation())
            if p.item and p.item.saved_range:
                explain(t("resume.saved_range", size=volume(p.item.saved_range)))
            elif p.item and p.item.saved_video:
                explain(t("resume.sound_available"))
            elif p.failure.reason in (Reason.TIMEOUT, Reason.INCOMPLETE, Reason.RESET):
                work = p.item.transfer.stop.work if p.item else None
                explain(t("resume.complete" if work and work.complete else "resume.no_point"))
            if (
                p.item
                and p.item.transfer.stop.work
                and p.item.transfer.stop.work.ready
                and not p.failure.recovery
            ):
                explain(t("backup.uncertain"))
        case View.CANCELLED:
            add(t("flow.cancelled"))
    if p.failure and p.failure.recovery:
        explain(t("flow.recover"))
        rows.extend(
            Content.styled(line, c.text) for line in path_rows(str(p.failure.recovery), width)
        )
    if p.message:
        key = p.message
        if key in ("open_error", "missing") and len(t("flow." + key)) > width:
            key = "compact_missing" if key == "missing" else "compact_open"
        rows.insert(
            0,
            Content.styled(
                shorten(t("flow." + key), width), c.text if key == "copied" else c.error
            ),
        )

    return rows


def header_budget(height: int, count: int) -> int:
    return max(1, height - min(count, max(1, height // 2)))


def draw(p: "DownloadPanel", width: int, height: int) -> Content:
    if width < 10 or height < 1:
        return Content()
    if p.view in (View.STOPPING, View.WORK, View.QUEUED, View.PAUSED, View.HELD, View.PAUSING):
        return centered(status(p, width, height), width)
    actions = p.options()
    top = heading(p, width)
    budget = header_budget(height, len(actions))
    p.pages = max(0, len(top) - budget)
    p.first_row = min(p.first_row, p.pages)
    top = top[p.first_row : p.first_row + budget]
    if len(top) + len(actions) < height:
        top.append(Content())
    count = max(1, height - len(top))
    start = max(0, min(p.selected - count // 2, len(actions) - count))
    colors = p.cvd.palette
    for i in range(start, min(len(actions), start + count)):
        label = option(p, i, actions[i], width - 2)
        selected = i == p.selected
        top.append(
            Content.styled(
                ("> " if selected else "  ") + shorten(label, width - 2),
                colors.active if selected else colors.secondary,
            )
        )
    return centered(top, width)
