"""Check the real compositor, screen stack, keyboard and timer lifecycle."""

import asyncio
import gc
import runpy
import weakref
from dataclasses import replace
from pathlib import Path

import pytest
from textual import constants

from cvd.domain import Job, JobKind, JobState
from cvd.logo.animation import Animation, Mode, Pose
from cvd.logo.gyro import Gyroscope, fit
from cvd.settings import Language, Motion
from cvd.tui import CvdApp
from cvd.tui.widgets import LogoArea, Menu, Shortcuts

pytestmark = pytest.mark.usefixtures("configured")


@pytest.fixture(autouse=True)
def rgb(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(constants, "COLOR_SYSTEM", "truecolor")
    monkeypatch.setenv("COLORFGBG", "15;0")
    monkeypatch.delenv("NO_COLOR", raising=False)


def timers() -> list[str]:
    return sorted(
        task.get_name() for task in asyncio.all_tasks() if task.get_name().startswith("logo-")
    )


def rows(app: CvdApp) -> list[str]:
    return [strip.text for strip in app.screen._compositor.render_strips()]


def check_cells(app: CvdApp) -> None:
    area = app.screen.query_one(LogoArea)
    grid = fit(*area.size)
    x = area.region.x + (area.size.width - grid.width) // 2
    y = area.region.y + (area.size.height - grid.height) // 2
    text = "".join(line[x : x + grid.width] for line in rows(app)[y : y + grid.height])
    assert text == app.animation.frame(grid).text
    assert area.animation is app.animation
    assert not area.show_horizontal_scrollbar and not area.show_vertical_scrollbar
    if app.screen.query(Menu):
        menu = app.screen.query_one(Menu)
        assert not area.region.overlaps(menu.region)
        assert app.focused is menu
        assert "> " + menu.title_for(menu.items[menu.selected]) in "\n".join(rows(app))


def test_idle_has_one_timer_and_no_developer_keys() -> None:
    async def check() -> None:
        now = 0.0
        app = CvdApp(animation=Animation(lambda: now))
        async with app.run_test(size=(120, 40)) as pilot:
            timer = app._logo_timer
            assert timer and timers() == ["logo-frames"]
            original = rows(app)
            await pilot.press("space", "s", "S", "r", "R")
            assert rows(app) == original and app.animation.pose == Pose()
            now = 0.1
            app.refresh_logo()
            await pilot.pause()
            assert rows(app) != original and app.animation.pose.angle > 0
            await pilot.press("enter", "escape")
            assert timer is app._logo_timer
            check_cells(app)
        assert not timers() and app._logo_timer is None

    asyncio.run(check())


@pytest.mark.parametrize("kind", list(JobKind))
def test_background_activity_does_not_take_over_menu(kind: JobKind) -> None:
    async def check() -> None:
        now = 0.0
        app = CvdApp(animation=Animation(lambda: now))
        waiting = [Job(kind, state=s) for s in JobState if s is not JobState.RUNNING]
        running = Job(kind, state=JobState.RUNNING)
        async with app.run_test() as pilot:
            timer = app._logo_timer
            for batch, active in [
                (waiting, False),
                ([running], True),
                ([running, *waiting], True),
                ([], False),
            ]:
                now += 0.1
                app.update_activity(batch)
                app.refresh_logo()
                await pilot.pause()
                assert app.animation.busy == active
                assert app.animation.pose.mode == Mode.MENU
                assert app.animation.pose.angle > 0
                assert timer is app._logo_timer and timers() == ["logo-frames"]
            assert app.animation.pose.angle > 0

    asyncio.run(check())


@pytest.mark.parametrize("language", list(Language))
def test_centres_and_resize(language: Language) -> None:
    async def check() -> None:
        now = 0.0
        app = CvdApp(animation=Animation(lambda: now))
        async with app.run_test(size=(120, 40)) as pilot:
            app.accept(replace(app.settings, language=language))
            await pilot.press("end", "up", "up")
            menu = app.screen.query_one(Menu)
            for w, h in [
                (200, 60),
                (160, 50),
                (150, 45),
                (120, 37),
                (100, 30),
                (80, 24),
                (72, 24),
                (71, 24),
                (60, 20),
                (40, 15),
                (26, 7),
                (19, 5),
                (60, 30),
                (120, 40),
            ]:
                await pilot.resize_terminal(w, h)
                await pilot.pause()
                if w < 26:
                    assert not app._logo_timer
                    continue
                assert menu.selected == 5 and app.focused is menu
                for state in [Motion.FULL, Motion.OFF]:
                    app.accept(replace(app.settings, motion=state))
                    await pilot.pause(0.08)
                    area = app.screen.query_one(LogoArea)
                    show = state == Motion.FULL and w >= 72
                    assert area.display == show
                    if show:
                        check_cells(app)
                        assert timers() == ["logo-frames"]
                        assert abs(area.region.x + area.size.width / 2 - w * 0.25) <= 1
                    else:
                        assert not timers() and not area.region.area
                        assert app.animation.gyro is None and not area._lines
                        assert menu.size.width >= w - 4
                    lines = rows(app)
                    labels = [menu.title_for(s) for s in menu.items]
                    labels[-1] = ("♥ " if "♥" in menu.render().plain else "♡ ") + labels[-1]
                    if h >= 15:
                        ys = [
                            next(i for i, s in enumerate(lines) if label in s) for label in labels
                        ]
                        xs = [lines[y].index(label) for y, label in zip(ys, labels, strict=True)]
                        assert len(set(xs)) == 1
                        assert (
                            abs(
                                xs[0]
                                - 2
                                + (max(map(len, labels)) + 2) / 2
                                - w * (0.75 if show else 0.50)
                            )
                            <= 1
                        )
                        assert abs((min(ys) + max(ys) + 1) / 2 - h / 2) <= 1
                    assert menu.selected == 5 and app.focused is menu
                now += 0.08

    asyncio.run(check())


def test_motion_only_repaints_logo_and_releases_popped_widgets() -> None:
    async def check() -> None:
        now = 0.0
        app = CvdApp(animation=Animation(lambda: now))
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.press("down", "down")
            home = app.screen
            menu = home.query_one(Menu)
            area = home.query_one(LogoArea)
            before = [line.render(app.console) for line in app.screen._compositor.render_strips()]
            app.animation.set_busy(True)
            now = 1.1
            app.refresh_logo()
            await pilot.pause()
            after = [line.render(app.console) for line in app.screen._compositor.render_strips()]
            assert before != after
            for i, (old, new) in enumerate(zip(before, after, strict=True)):
                if old != new:
                    assert area.region.y <= i < area.region.bottom
            assert menu.render().plain.strip()
            seen = weakref.WeakSet[LogoArea]()
            timer = app._logo_timer
            for _ in range(4):
                for key in ("enter", "enter", "escape", "escape"):
                    now += 0.19
                    app.refresh_logo()
                    await pilot.press(key)
                    await pilot.pause()
                    check_cells(app)
                    assert app.animation.pose.angle > 0
                    assert app._logo_timer is timer and timers() == ["logo-frames"]
                    if app.screen is not home:
                        seen.add(app.screen.query_one(LogoArea))
                assert app.screen is home and home.query_one(LogoArea) is area
                assert menu.selected == 2 and app.focused is menu
            gc.collect()
            assert not seen
            await pilot.press("ctrl+c")
            assert app.return_code == 130
        assert not timers() and app._logo_timer is None

    asyncio.run(check())


@pytest.mark.parametrize("mode", ["no-color", "light"])
def test_plain_palette_keeps_glyphs_and_motion(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if mode == "no-color":
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.setenv("COLORFGBG", "0;15")

    async def check() -> None:
        now = 0.0
        app = CvdApp(animation=Animation(lambda: now))
        async with app.run_test() as pilot:
            assert timers() == ["logo-frames"]
            check_cells(app)
            original = rows(app)
            app.animation.set_busy(True)
            now = 1.1
            app.refresh_logo()
            await pilot.pause()
            assert rows(app) != original
            check_cells(app)
            for line in app.screen._compositor.render_strips():
                for segment in line:
                    if segment.style and segment.style.color:
                        assert segment.style.color.is_default
            await pilot.press("escape")
            assert app.return_code == 0
        assert not timers()

    asyncio.run(check())


def test_real_developer_preview_keeps_controls_on_child_screens() -> None:
    script = Path(__file__).resolve().parents[1] / "tools" / "preview_logo.py"
    preview: type[CvdApp] = runpy.run_path(str(script))["Preview"]

    async def check() -> None:
        now = 0.0
        app = preview(animation=Animation(lambda: now))
        async with app.run_test(size=(120, 40)) as pilot:
            assert "S Блик" in app.screen.query_one(Shortcuts).render().plain
            await pilot.press("S")
            assert app.animation.advance().mode is Mode.SUCCESS
            now = 0.7
            await pilot.press("enter")
            assert app.animation.pose.age == pytest.approx(0.7)
            assert "S Блик" in app.screen.query_one(Shortcuts).render().plain
            await pilot.press("space")
            now = 2.1
            await pilot.press("escape")
            assert app.animation.advance().mode is Mode.DOWNLOAD
            await pilot.press("space")
            assert app.animation.pose.mode is Mode.MENU
            await pilot.press("r")
            assert app.animation.pose == Pose()
            await pilot.press("s", "escape")
            assert app.return_code == 0
        assert not timers()

    asyncio.run(check())


def test_motion_events_keep_keyboard_focus() -> None:
    from textual import events

    async def check() -> None:
        now = 0.0
        app = CvdApp(animation=Animation(lambda: now))
        async with app.run_test(size=(120, 40)) as pilot:
            menu = app.screen.query_one(Menu)
            await pilot.hover(Menu)
            assert app.focused is menu and menu.selected == 0
            app.post_message(events.AppBlur())
            await pilot.pause()
            assert not timers() and app.animation.gyro is None
            previous = app.animation.pose
            now = 10.0
            app.refresh_logo()
            assert app.animation.pose == previous
            app.post_message(events.AppFocus())
            await pilot.pause()
            assert timers() == ["logo-frames"]
            await pilot.resize_terminal(85, 26)
            assert app.focused is menu and menu.selected == 0

    asyncio.run(check())


def test_twenty_switches_and_disabled_restart_preserve_settings() -> None:
    async def check() -> None:
        app = CvdApp()
        original = app.settings
        async with app.run_test(size=(120, 37)) as pilot:
            await pilot.press("end", "up", "up", "enter", "down", "enter", "end")
            focus = app.focused
            for i in range(20):
                enabled = bool(i % 2)
                await pilot.press("enter", "home" if enabled else "end", "enter")
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert app.settings.motion is (Motion.FULL if enabled else Motion.OFF)
                assert app.focused is focus
                assert timers() == (["logo-frames"] if enabled else [])
                assert (app.animation.gyro is not None) == enabled
                if not enabled:
                    frozen = app.animation.pose
                    app.refresh_logo()
                    assert (
                        app.animation.pose == frozen and not app.screen.query_one(LogoArea)._lines
                    )
            assert app.settings == original
            await pilot.press("enter", "end", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.settings.motion is Motion.OFF
        assert not timers()
        other = CvdApp()
        async with other.run_test(size=(120, 37)) as pilot:
            assert other.settings == replace(original, motion=Motion.OFF)
            assert not timers() and not other.screen.query_one(LogoArea).region.area
            await pilot.press("enter")
            editor = other.focused
            await pilot.press("q", "Q")
            for motion in [Motion.REDUCED, Motion.OFF, Motion.FULL]:
                other.accept(replace(original, motion=motion))
                await pilot.pause(0.06)
                assert other.focused is editor
                assert "qQ" in "\n".join(rows(other))
                assert len(timers()) == int(motion != Motion.OFF)

    asyncio.run(check())


def test_ascii_density_at_classic_console_size(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CVD_LOGO_DOTS", "1")
    frame = Gyroscope().render(fit(60, 20), Pose())
    assert set("#%*+=") <= set(frame.text)
    assert len(set(frame.brightness)) > 18
    assert frame.text.isascii()
