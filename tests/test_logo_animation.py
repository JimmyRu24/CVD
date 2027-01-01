"""Event timing, physically independent axes, alignment, pause and under-load behavior."""

from math import sin

import pytest

from cvd.logo.animation import Animation, Mode
from cvd.logo.gyro import fit
from cvd.settings import Motion


def test_seven_distinct_poses_and_frame_reuse() -> None:
    now = 0.0
    model = Animation(lambda: now)
    grid = fit(70, 32)

    def advance(frames: int) -> None:
        nonlocal now
        for _ in range(frames):
            now += 1 / 24
            model.advance()

    advance(24)
    assert model.pose.angle == pytest.approx(1)
    model.select(Mode.ANALYSIS, 1)
    advance(24)
    assert 2.6 < model.pose.angle < 3.1
    model.select(Mode.DOWNLOAD, 1, 0.54)
    advance(24)
    assert model.pose.angle > 5 and model.pose.progress == 0.54
    model.select(Mode.PAUSE, 1)
    advance(17)
    assert model.settled
    last = model.pose
    still = model.frame(grid)
    advance(100)
    assert model.pose == last and model.pose.progress == 0.54 and still is model.frame(grid)
    model.select(Mode.DOWNLOAD, 1, 0.55)
    advance(1)
    assert 0 < model.pose.angle - last.angle < 0.06
    model.select(Mode.PROCESS, 1)
    advance(22)
    before = model.pose
    advance(10)
    assert model.pose.angle == before.angle
    assert model.pose.rotation > before.rotation
    model.select(Mode.SUCCESS, 1)
    advance(18)
    assert all(abs(sin(model.pose.axis(i)[0])) < 1e-5 for i in range(3))
    assert max(model.frame(grid).brightness) == 255
    advance(36)
    assert model.pose.alignment == 0 and model.pose.angle > before.angle
    model.select(Mode.ERROR, 1)
    advance(5)
    assert model.frame(grid).red_rows
    advance(6)
    assert not model.frame(grid).red_rows
    advance(8)
    dark = model.frame(grid)
    assert model.settled and max(dark.brightness) < 145
    model.select(Mode.ERROR, 2)
    advance(4)
    assert model.frame(grid).red_rows
    model.select(Mode.MENU)
    advance(20)
    assert not bool(model.settled) and model.pose.mode is Mode.MENU


def test_off_and_focus_loss_do_not_produce_frames() -> None:
    now = 0.0
    anim = Animation(lambda: now)
    initial = anim.pose
    anim.motion = Motion.OFF
    anim.select(Mode.ERROR)
    now = 30.0
    assert anim.advance() == initial and anim.gyro is None
    anim.motion = Motion.REDUCED
    anim.focused = False
    assert anim.advance() == initial
    anim.suspend()
    anim.focused = True
    now += 0.1
    assert anim.advance().angle == pytest.approx(0.04)
    anim.motion = Motion.OFF
    anim.suspend()
    assert anim.gyro is None
