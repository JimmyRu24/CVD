"""Perspective rendering of three toroidal gimbals in a terminal cell grid."""

from dataclasses import dataclass
from functools import lru_cache
from math import ceil, cos, exp, sin, sqrt, tau

from cvd.logo.animation import Mode, Pose, ease


@dataclass(frozen=True, slots=True)
class Grid:
    width: int
    height: int
    aspect: float


@dataclass(frozen=True, slots=True)
class Frame:
    grid: Grid
    text: str
    brightness: bytes
    red_rows: frozenset[int]


def fit(width: int, height: int, aspect: float = 0.5) -> Grid:
    if not 0.25 <= aspect <= 1:
        raise ValueError("Invalid cell aspect")
    rows = max(0, min(height, int(width * aspect), 52))
    return Grid(min(width, round(rows / aspect)), rows, aspect)


@lru_cache(maxsize=24)
def _circle(samples: int) -> tuple[tuple[float, float], ...]:
    return tuple((cos(i * tau / samples), sin(i * tau / samples)) for i in range(samples))


# A tube is the union of balls swept along a spatial circle. Cache each projected
# cross section, including the front depth and the reflection of a broad softbox.
@lru_cache(maxsize=4096)
def _section(
    radius8: int, aspect: float, sub_x: int, sub_y: int
) -> tuple[tuple[int, int, float, float, float], ...]:
    radius = radius8 / 8
    extent = radius + 0.48
    nx, ny = ceil(extent / aspect), ceil(extent)
    cells = []
    for row in range(-ny, ny + 1):
        y = row - sub_y / 8
        for col in range(-nx, nx + 1):
            x = (col - sub_x / 8) * aspect
            d2 = x * x + y * y
            if d2 >= extent * extent:
                continue
            z = sqrt(max(0.0, radius * radius - d2))
            coverage = ease(0.5 + (radius - sqrt(d2)) / 0.86)
            if coverage < 0.15:
                continue
            normal = (-0.38 * x - 0.52 * y + 0.765 * z) / max(radius, sqrt(d2))
            reflection = (
                0.74
                + 0.17 * max(0.0, normal)
                + 0.28 * max(0.0, normal) ** 9
                + 0.1 * (1 - z / radius)
            )
            cells.append((col, row, z + coverage * 1.35, coverage, reflection))
    return tuple(cells)


def _luminosity(mode: Mode, age: float, progress: float | None, y: float) -> tuple[float, float]:
    if mode in (Mode.DOWNLOAD, Mode.PAUSE):
        if progress is None:
            return 0.8, 0.0
        fill = ease((y - 1.08 + 2.16 * progress) / 0.16 + 0.5)
        return 0.43 + 0.68 * fill, 32 * fill
    if mode is Mode.ANALYSIS:
        wave = exp(-(((y + 0.98 * cos(3.35 * age)) / 0.32) ** 2))
        return 0.8 + 0.56 * wave, 40 * wave
    if mode is Mode.PROCESS:
        return 1.08, 8.0
    if mode is Mode.SUCCESS:
        pulse = exp(-(((age - 0.74) / 0.27) ** 2))
        return 1.0 + 0.21 * pulse, 105 * pulse
    if mode is Mode.ERROR:
        return 1.0 - 0.6 * ease((age - 0.27) / 0.36), 0.0
    return 1.0, 0.0


class Gyroscope:
    """One cached frame per app. Rotation is independent of terminal refresh rate."""

    def __init__(self) -> None:
        self._last: tuple[Grid, Pose] | None = None
        self._cached: Frame | None = None

    def render(self, grid: Grid, pose: Pose) -> Frame:
        if self._cached and self._last == (grid, pose):
            return self._cached
        w, h, aspect = grid.width, grid.height, grid.aspect
        chars = bytearray(b" " * (w * h))
        tones = bytearray(w * h)
        depths = [-1000.0] * (w * h)
        surfaces: list[tuple[float, float] | None] = [None] * (w * h)
        red = set()
        scale = h * 0.48
        cx, cy = (w - 1) * 0.5, (h - 1) * 0.5
        shifts = [0] * h
        lights = []
        for row in range(h):
            y = (row - cy) / scale
            light, bias = _luminosity(pose.mode, pose.age, pose.progress, y)
            if pose.mix < 1:
                old, base = _luminosity(pose.previous, pose.previous_age, pose.previous_progress, y)
                light = old + (light - old) * pose.mix
                bias = base + (bias - base) * pose.mix
            lights.append((light, bias))
            if pose.mode is Mode.ERROR and pose.age < 0.4:
                t = int(pose.age * 18)
                if (row * 17 + t * 7) % 23 < 10:
                    shifts[row] = (1 if (row + t) % 3 else -1) * max(
                        1, round(w * 0.065 * (1 - pose.age / 0.4))
                    )
                    red.add(row)
        # Camera at z=5.2, looking towards the origin. Foreground z wins,
        # with a small coverage bias to smooth the silhouette at intersections.
        for index, r in enumerate((0.91, 0.64, 0.355)):
            tilt, roll = pose.axis(index)
            ct, st, cr, sr = cos(tilt), sin(tilt), cos(roll), sin(roll)
            tube = max(0.51, scale * (0.072 - index * 0.004))
            samples = max(40, ceil(tau * scale * r * (2.65 if h < 25 else 2.15)))
            for u, v in _circle(samples):
                z = r * v * st
                perspective = 5.2 / (5.2 - z)
                factor = r * scale * perspective
                x = u * cr - v * ct * sr
                y = u * sr + v * ct * cr
                px, fx = divmod(round((cx + factor * x / aspect) * 8), 8)
                py, fy = divmod(round((cy + factor * y) * 8), 8)
                shade = 168 + 62 * z - 27 * x - 19 * y + 12 * (1 - ct * ct)
                base_depth = z * scale
                for dx, dy, dz, coverage, reflection in _section(
                    round(tube * perspective * 8), aspect, fx, fy
                ):
                    row = py + dy
                    col = px + dx
                    i = row * w + col
                    depth = base_depth + dz
                    if 0 <= row < h and 0 <= col < w and depth > depths[i]:
                        depths[i] = depth
                        surfaces[i] = (shade * reflection, coverage)
        for pos, surface in enumerate(surfaces):
            if surface is None:
                continue
            row, col = divmod(pos, w)
            displacement = shifts[row]
            if not 0 <= col + displacement < w:
                continue
            i = pos + displacement
            level, coverage = surface
            light, bias = lights[row]
            tone = (level * light + bias) * (0.65 + 0.35 * coverage)
            tones[i] = min(255, round(tone / 8) * 8)
            chars[i] = _RAMP[min(9, int((0.53 + 0.47 * coverage) * (2.1 + level * 0.029)))]
        self._last = grid, pose
        self._cached = Frame(grid, chars.decode("ascii"), bytes(tones), frozenset(red))
        return self._cached


_RAMP = b" .:;=+**#%"
