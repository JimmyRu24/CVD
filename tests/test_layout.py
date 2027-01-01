"""Check geometry and rendered rows, including Textual's final color filters."""

import asyncio

import pytest
from textual import constants

from cvd import __version__
from cvd.logo.animation import Animation
from cvd.tui import CvdApp, styles
from cvd.tui.sections import LABELS, Section
from cvd.tui.widgets import Divider, LogoArea, Menu, Shortcuts, TitleLine

pytestmark = pytest.mark.usefixtures("configured")


def rows(app: CvdApp) -> list[str]:
    # The same compositor used by Textual's SVG exporter, before font substitution.
    return [strip.text for strip in app.screen._compositor.render_strips()]


@pytest.mark.parametrize(("color", "light"), [(0xFFFFFF, True), (0x0C0C0C, False)])
def test_console_palette_without_environment_hint(
    color: int, light: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COLORFGBG", raising=False)
    monkeypatch.setattr(styles, "_windows_background", lambda: color)
    assert styles.light_background() is light


@pytest.mark.parametrize(
    ("width", "height"),
    [
        (160, 50),
        (120, 40),
        (100, 30),
        (80, 24),
        (60, 20),
        (40, 15),
        (26, 7),
        (72, 18),
        (71, 17),
        (26, 15),
        (27, 18),
        (80, 7),
    ],
)
def test_regions_and_selected_column(width: int, height: int) -> None:
    async def check() -> None:
        app = CvdApp(animation=Animation(lambda: 0.0))
        async with app.run_test(size=(width, height)) as pilot:
            screen = app.screen
            logo = screen.query_one(LogoArea)
            menu = screen.query_one(Menu)
            title = screen.query_one(TitleLine)
            keys = screen.query_one(Shortcuts)
            assert app.focused is menu
            assert (
                title.region.width == width
                if width >= 72 and height >= 18
                else title.region.width <= width
            )
            assert abs(title.region.x - (width - title.region.right)) <= 1
            assert title.region.x == keys.region.x
            assert title.region.bottom <= menu.region.y and menu.region.bottom <= keys.region.y
            if width >= 72 and height >= 18:
                assert title.region.bottom <= logo.region.y and logo.region.bottom <= keys.region.y
                assert not logo.region.overlaps(menu.region)
                assert logo.region.right <= menu.region.x and logo.region.width == width // 2
            else:
                assert not logo.display and not logo.region.area and app._logo_timer is None
            expected = "Console Video Downloader" if width >= 72 else "Главное меню"
            assert expected in title.render().plain
            assert screen.max_scroll_x == screen.max_scroll_y == 0
            for widget in (menu, logo, title, keys) if logo.display else (menu, title, keys):
                assert screen.region.contains_region(widget.region) and widget.region.area > 0
                assert not widget.show_horizontal_scrollbar and not widget.show_vertical_scrollbar
            before = rows(app)
            assert len(before) == height and all(len(line) == width for line in before)
            assert before[title.region.y].rstrip().endswith(f"v{__version__}")
            assert "Esc Выход" in before[keys.region.y]
            if height >= 15:
                for rule in screen.query(Divider):
                    assert rule.region.x == title.region.x
                    assert before[rule.region.y].strip() == "─" * title.size.width
            assert sum(">" in line for line in before) == 1
            first = next(line for line in before if "> Скачать видео" in line)
            base = menu.region
            await pilot.press("down")
            after = rows(app)
            assert menu.region == base
            current = next(line for line in after if "> Скачать аудио" in line)
            previous = next(line for line in after if "Скачать видео" in line)
            assert current.index("Скачать") == first.index("Скачать") == previous.index("Скачать")
            assert sum(a != b for a, b in zip(before, after, strict=True)) == 2

    asyncio.run(check())


def test_scroll_resize_and_focus_across_stack() -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.press("end", "up", "up", "enter", "end")
            menu = app.screen.query_one(Menu)
            for dims in [(100, 30), (60, 20), (40, 15), (26, 7)]:
                await pilot.resize_terminal(*dims)
                await pilot.pause()
                assert app.focused is menu
                assert menu.selected == len(menu.items) - 1
                assert f"> {LABELS[Section.RESET]}" in "\n".join(rows(app))
            for _ in range(len(menu.items)):
                await pilot.press("down")
                label = LABELS[menu.items[menu.selected]]
                assert f"> {label}" in "\n".join(rows(app))
            await pilot.press("enter")
            assert len(app.screen_stack) == 3
            await pilot.resize_terminal(22, 6)
            await pilot.pause()
            assert "Увеличьте окно" in "\n".join(rows(app))
            await pilot.press("escape")
            assert len(app.screen_stack) == 2 and app.return_code is None
            await pilot.resize_terminal(80, 24)
            await pilot.pause()
            assert app.focused is menu and menu.selected == len(menu.items) - 1
            await pilot.press("escape")
            assert "> Настройки" in "\n".join(rows(app))
            await pilot.resize_terminal(26, 7)
            await pilot.press("home")
            assert "> Скачать видео" in "\n".join(rows(app))

    asyncio.run(check())


@pytest.mark.parametrize("exit_key", ["escape", "q"])
def test_tiny_window_remains_dismissible(exit_key: str) -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(16, 5)) as pilot:
            assert "Увеличьте окно" in "\n".join(rows(app))
            await pilot.press("enter")
            assert len(app.screen_stack) == 1
            await pilot.press(exit_key)
            assert app.return_code == 0

    asyncio.run(check())


@pytest.mark.parametrize("size", [(26, 7), (26, 8), (26, 15), (40, 15), (72, 18)])
def test_link_prompt_is_complete(size: tuple[int, int]) -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=size) as pilot:
            await pilot.press("enter")
            assert app.screen.query_one("#link-row").region.area > 0
            text = " ".join(" ".join(rows(app)).split())
            assert "Вставьте ссылку на видео" in text
            assert "Enter" in text
            assert "Esc Назад" in text

    asyncio.run(check())


@pytest.mark.parametrize(
    ("color_system", "background", "no_color", "use_rgb"),
    [
        ("truecolor", "15;0", False, True),
        ("truecolor", "0;15", False, False),
        ("truecolor", "15;0", True, False),
        ("standard", "15;0", False, False),
    ],
)
def test_terminal_colors(
    color_system: str,
    background: str,
    no_color: bool,
    use_rgb: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(constants, "COLOR_SYSTEM", color_system)
    monkeypatch.setenv("COLORFGBG", background)
    if no_color:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)

    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            await pilot.press("down")
            assert app.native_ansi_color
            strips = app.screen._compositor.render_strips()
            output = "\n".join(line.render(app.console) for line in strips)
            assert "> Скачать аудио" in output
            assert ("48;2;0;0;0" in output) == use_rgb
            if use_rgb:
                for value in (255, 212, 160, 128, 64):
                    assert f"38;2;{value};{value};{value}" in output
            else:
                assert "38;2;" not in output
                for line in strips:
                    for part in line:
                        if part.style and part.style.color:
                            assert part.style.color.is_default
            assert app.screen.has_class("dark") == use_rgb
            for line in strips:
                x = 0
                for segment in line:
                    if (
                        segment.style
                        and segment.style.bgcolor
                        and not segment.style.bgcolor.is_default
                    ):
                        assert use_rgb and x + segment.cell_length <= app.size.width
                        assert tuple(segment.style.bgcolor.get_truecolor()) == (0, 0, 0)
                    elif use_rgb:
                        pytest.fail("No separate background in the logo or frame")
                    x += segment.cell_length

    asyncio.run(check())
