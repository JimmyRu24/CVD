"""Cell geometry, surface coverage and photometry without terminal emulation."""

from dataclasses import replace
from itertools import pairwise

import pytest

from cvd.logo.animation import Mode, Pose
from cvd.logo.gyro import Gyroscope, fit


@pytest.mark.parametrize("size", [(40, 14), (50, 20), (60, 27), (80, 40), (100, 50), (160, 80)])
@pytest.mark.parametrize("aspect", [0.5, 11 / 24, 0.6])
def test_sweep(size: tuple[int, int], aspect: float) -> None:
    grid = fit(*size, aspect)
    w, h = grid.width, grid.height
    assert w <= size[0] and h <= size[1] and abs(w * aspect - h) < 1
    gyro = Gyroscope()
    for i in range(24):
        pose = Pose(angle=i * 0.43)
        frame = gyro.render(grid, pose)
        assert frame.text.isascii() and len(frame.text) == len(frame.brightness) == w * h
        assert 4 < len(set(frame.text)) <= 11 and not frame.red_rows
        assert all(
            (s == " ") == (tone == 0) for s, tone in zip(frame.text, frame.brightness, strict=True)
        )
        assert not frame.text.startswith("#") and not frame.text.endswith("#")
        assert frame is gyro.render(grid, pose)


def test_progress_is_photometric_and_does_not_rotate_geometry() -> None:
    g = Gyroscope()
    grid = fit(80, 40)
    pose = Pose(Mode.DOWNLOAD)
    frames = [g.render(grid, replace(pose, progress=x)) for x in (0.0, 0.5, 1.0)]
    assert len({f.text for f in frames}) == 1
    for a, b in pairwise(frames):
        assert all(x <= y for x, y in zip(a.brightness, b.brightness, strict=True))
        assert sum(a.brightness) < sum(b.brightness)
    half = grid.width * grid.height // 2
    assert frames[1].brightness[: half - 80] == frames[0].brightness[: half - 80]
    assert frames[1].brightness[half + 80 :] == frames[2].brightness[half + 80 :]
    assert frames[1] == g.render(grid, Pose(Mode.PAUSE, progress=0.5))
    assert frames[0] != g.render(grid, Pose(Mode.ANALYSIS, age=0.3))
    assert g.render(grid, Pose(Mode.ERROR, age=0.39)).red_rows
    assert not g.render(grid, Pose(Mode.ERROR, age=0.41)).red_rows


def test_bad_proportion_and_tiny_bounds() -> None:
    with pytest.raises(ValueError):
        fit(80, 40, 0)
    assert not Gyroscope().render(fit(0, 0), Pose()).text
