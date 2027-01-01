"""Processing rows shared by the converter and the download panel."""

from collections.abc import Callable

from textual.content import Content

from cvd.media.models import Processing
from cvd.tui.styles import PLAIN, Palette
from cvd.tui.widgets import shorten
from cvd.units import elapsed, volume


def render(data: Processing, width: int, c: Palette, t: Callable[[str], str]) -> list[Content]:
    title = t("processing." + data.operation)
    if data.encoder:
        name = t("processing.fallback") if data.encoder == "fallback" else data.encoder.upper()
        title += " · " + name
    rows = [Content.styled(shorten(title, width), c.active)]
    frac = data.fraction
    if frac is not None and width >= 10:
        amount = width - 9
        filled = int(amount * frac)
        on, off = ("#", "-") if c is PLAIN else ("█", "░")
        rows.append(
            Content.assemble(
                (on * filled, c.text),
                (off * (amount - filled), c.divider),
                (f"  {frac:6.1%}", c.active),
            )
        )
    if data.seconds is not None:
        fmt = volume if data.byte_units else elapsed
        text = fmt(data.seconds)
        if data.duration:
            text += " / " + fmt(data.duration)
        speed = ""
        if data.speed:
            speed = (
                volume(data.speed) + "/" + t("download.second")
                if data.byte_units
                else f"{data.speed:.2f}x"
            )
        if speed and len(speed) + len(text) + 2 <= width:
            text += speed.rjust(width - len(text))
        elif speed:
            rows.append(Content.styled(shorten(t("processing.speed") + " " + speed, width), c.text))
        rows.append(Content.styled(shorten(text, width), c.text))
    if data.seconds is not None or data.elapsed:
        left = t("processing.spent") + " " + elapsed(data.elapsed)
        right = t("processing.left") + " " + elapsed(data.eta) if data.eta is not None else ""
        if len(left) + len(right) + 1 <= width:
            rows.append(Content.styled(left + right.rjust(width - len(left)), c.secondary))
        else:
            rows.extend(Content.styled(shorten(s, width), c.secondary) for s in (left, right) if s)
    return rows
