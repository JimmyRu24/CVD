"""Interactive developer preview using the production screen, clock and renderer."""

from typing import ClassVar

from textual.binding import BindingType
from textual.content import Content

from cvd.logo.animation import Mode
from cvd.tui import CvdApp
from cvd.tui.screen import Page
from cvd.tui.sections import Section
from cvd.tui.widgets import Shortcuts


class PreviewShortcuts(Shortcuts):
    def render(self) -> Content:
        normal = super().render()
        for key in ("form.preview", "form.preview_short"):
            hints = self.cvd.t(key) + "   "
            if len(hints) + normal.cell_length <= self.size.width:
                return Content.assemble((hints, self.palette.text), normal)
        back = self.cvd.t("ui.exit" if self.section is Section.HOME else "ui.back")
        short = self.cvd.t("form.preview_short") + f"  Esc {back}"
        if len(short) > self.size.width:
            short = "Space  S  R  Esc " + back
        return Content.styled(short, self.palette.text)


class PreviewPage(Page):
    shortcuts: ClassVar[type[Shortcuts]] = PreviewShortcuts


class Preview(CvdApp):
    preview_only = True
    BINDINGS: ClassVar[list[BindingType]] = [
        ("space", "spin", ""),
        ("s,S", "shimmer", ""),
        ("r,R", "reset_logo", ""),
    ]

    def get_default_screen(self) -> Page:
        return PreviewPage(Section.HOME, self.palette, self.animation)

    def action_spin(self) -> None:
        self.animation.select(
            Mode.MENU if self.animation.pose.mode is Mode.DOWNLOAD else Mode.DOWNLOAD
        )
        self.refresh_logo()

    def action_shimmer(self) -> None:
        self.animation.select(Mode.SUCCESS, object())
        self.refresh_logo()

    def action_reset_logo(self) -> None:
        self.animation.reset()
        self.refresh_logo()


if __name__ == "__main__":
    app = Preview()
    app.run(mouse=True)
    raise SystemExit(app.return_code if app.return_code is not None else 1)
