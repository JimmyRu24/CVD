"""Cell-bounded, literal rendering for conversion choices and progress."""

from textwrap import wrap

from textual.content import Content

from cvd.media.conversion_plan import Operation, Recipe
from cvd.media.models import Stage
from cvd.tui import processing
from cvd.tui.converter import ConversionPanel, Step
from cvd.tui.forms import path_rows
from cvd.tui.widgets import centered, shorten
from cvd.units import elapsed, volume


def hints(p: ConversionPanel, width: int) -> Content:
    t, c = p.cvd.t, p.cvd.palette
    keys = []
    if p.step == Step.STOPPING:
        return Content()
    if p.actions():
        keys = [("↑↓", "ui.navigate"), ("Enter", "ui.select")]
    elif p.step == Step.PROCESSING:
        keys = [("X", "ui.cancel")]
    elif p.step == Step.MANUAL:
        keys = [("Enter", "ui.select")]
    if p.step in (Step.REVIEW, Step.FAILED):
        keys.insert(0, ("PgUp/Dn", ""))
    if p.step != Step.PROCESSING:
        keys.append(("Esc", "ui.back"))
    for full in (True, False):
        line = Content("   " if full else " ").join(
            Content.assemble((k, c.active), (" " + t(v), c.secondary))
            if full and v
            else Content.styled(k, c.active)
            for k, v in keys
        )
        if line.cell_length <= width:
            return line
    return Content()


def option(p: ConversionPanel, r: Recipe) -> str:
    t = p.cvd.t
    if r.original:
        return t("download.original") + " · " + r.ext.upper()
    if r.dimensions:
        w, h = r.dimensions
        return f"{min(w, h)}p   {w} x {h}"
    if r.operation == Operation.COMPRESS:
        return t("convert.crf" + str(r.crf)) + f" · {r.tag}"
    if r.fps:
        return f"{r.fps} FPS"
    return {"m4a": "M4A · AAC", "wav": "WAV · PCM", "webm": "WebM", "opus": "Opus"}.get(
        r.ext, r.ext.upper()
    )


def label(p: ConversionPanel, action: str, index: int) -> str:
    if action == "option":
        return option(p, p.options[index])
    if action == "track" and p.source:
        a = p.source.clip.audio[index]
        details = f"{a.channels} {p.cvd.t('convert.channels')}"
        return f"{index + 1} · {a.codec.upper()} · {details} {a.language}"
    if action == "rate":
        return f"{p.rates[index].bitrate} {p.cvd.t('download.rate')}"
    return p.cvd.t(action)


def difference(p: ConversionPanel) -> str:
    assert p.source
    original = p.source.clip.size
    delta = p.size_out - original
    key = "convert.increase" if delta >= 0 else "convert.saved"
    return f"{p.cvd.t(key)} {volume(abs(delta))} ({abs(delta) * 100 / original:.1f}%)"


def heading(p: ConversionPanel, width: int) -> list[Content]:
    c, t = p.cvd.palette, p.cvd.t
    rows = []

    def line(value: str, *, active: bool = False, error: bool = False) -> None:
        rows.append(
            Content.styled(
                shorten(value, width), c.error if error else c.active if active else c.text
            )
        )

    def note(key: str) -> None:
        for part in wrap(t(key), max(width, 1)):
            line(part)

    s = p.step
    clip = p.source.clip if p.source else None
    if s in (Step.PICKER, Step.MANUAL, Step.PROBE, Step.STOPPING, Step.CANCELLED, Step.CANCEL):
        line(t("convert." + s.value), active=True)
    elif s == Step.FAILED:
        line(t("convert.failed"), error=True)
        if p.detail and p.detail.stage:
            line(t("stage." + p.detail.stage.value))
        note(p.error)
        if p.detail and p.detail.code is not None:
            line(f"{t('convert.code')} {p.detail.code}")
        if p.recovery:
            note("flow.recover")
            for part in path_rows(str(p.recovery), width):
                line(part)
    elif s == Step.DUPLICATE:
        line(t("convert.exists"), active=True)
        line(p.target)
    elif s == Step.LARGER and clip:
        line(t("convert.larger"), active=True)
        line(volume(clip.size) + " → " + volume(p.size_out))
        line(difference(p))
    elif s == Step.DONE and p.result:
        line(t("convert.done"), active=True)
        if p.result.history_error:
            note("history.write")
        line(p.result.path.name)
        line(p.result.path.suffix[1:].upper() + " · " + volume(p.size_out))
        if p.operation == Operation.COMPRESS and clip:
            line(volume(clip.size) + " → " + volume(p.size_out))
            line(difference(p), active=True)
        if p.note:
            note(p.note)
    elif s == Step.PROCESSING and clip and p.plan:
        line(clip.path.name, active=True)
        line(t("title." + p.operation.value) + " · " + p.plan.ext.upper())
        tick = p.tick
        if tick.processing:
            rows.extend(processing.render(tick.processing, width, c, t))
        elif tick.stage == Stage.VERIFY:
            line(t("stage.verify"), active=True)
        elif tick.stage == Stage.PREPARE:
            line(t("convert.processing"))
        else:
            amount = elapsed(tick.seconds)
            if clip.duration:
                amount += " / " + elapsed(clip.duration)
                fraction = min(0.999, tick.seconds / clip.duration)
                n = max(1, width - 9)
                filled = int(n * fraction)
                rows.append(
                    Content.assemble(
                        ("█" * filled, c.active),
                        ("░" * (n - filled), c.divider),
                        (f"  {100 * fraction:5.1f}%", c.active),
                    )
                )
            if tick.eta and tick.eta >= 1:
                amount += "   " + t("convert.left") + " " + elapsed(tick.eta)
            line(amount)
    elif s == Step.REVIEW and p.plan:
        r = p.plan
        for warning in r.warnings:
            note("convert." + warning)
        line(r.filename, active=True)
        line(t("convert.encode" if r.recode else "convert.copy"), active=True)
        if r.operation in (Operation.FPS, Operation.RESOLUTION, Operation.COMPRESS):
            line(option(p, r))
        if r.video:
            line(
                t("convert.video")
                + " · "
                + r.video.upper()
                + " · "
                + t("convert.kept" if r.encoder == "copy" else "convert.recode")
            )
        for i, a in enumerate(r.sounds, 1):
            line(
                f"{t('convert.audio')} {i} · {a.codec.upper()} · "
                + t("convert.kept" if a.encoder == "copy" else "convert.recode")
            )
    elif clip:
        line(clip.path.name, active=True)
        if clip.video:
            rate = (
                "VFR"
                if clip.variable
                else f"{float(clip.fps):.3f}".rstrip("0").rstrip(".") + " FPS"
                if clip.fps
                else ""
            )
            line(f"{clip.width} x {clip.height} · {rate} · {clip.video.upper()}")
        audio = clip.audio[p.track] if clip.audio else None
        info = [volume(clip.size)]
        if clip.duration:
            info.insert(0, elapsed(clip.duration))
        info.append(audio.codec.upper() if audio else t("convert.none"))
        if not clip.video and audio:
            info.append(f"{audio.rate} {t('convert.hz')}")
        line(" · ".join(info))
        if s == Step.TRACK:
            line(t("convert.track"), active=True)
        elif p.operation == Operation.COMPRESS:
            note("convert.note" + str(p.options[p.index].crf))
            note("convert.estimate")
        elif p.operation in (Operation.EXTRACT, Operation.AUDIO_FORMAT):
            note("convert.quality")
        elif p.operation == Operation.VIDEO_FORMAT:
            line(t("convert.encode" if p.options[p.index].recode else "convert.copy"))
        elif p.operation == Operation.FPS and "duplicate" in p.options[p.index].warnings:
            note("convert.duplicate")
    return rows


def draw(p: ConversionPanel, width: int, height: int) -> Content:
    if width < 1 or height < 1:
        return Content()
    c = p.cvd.palette
    actions = p.actions()
    header = heading(p, width)
    if not actions:
        return centered(header[-height:] if p.step == Step.PROCESSING else header[:height], width)
    reserve = min(len(actions), max(1, height // 2))
    room = max(0, height - reserve)
    p.page_offset = min(p.page_offset, max(0, len(header) - room))
    rows = header[p.page_offset : p.page_offset + room]
    if len(rows) + len(actions) < height:
        rows.append(Content())
    count = height - len(rows)
    start = max(0, min(p.index - count // 2, len(actions) - count))
    for n in range(start, min(len(actions), start + count)):
        chosen = n == p.index
        value = shorten(label(p, actions[n], n), width - 2)
        rows.append(
            Content.styled(("> " if chosen else "  ") + value, c.active if chosen else c.text)
        )
    return centered(rows, width)
