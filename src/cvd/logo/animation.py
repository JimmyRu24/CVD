"""Event-driven gyroscope. All angles are radians and all durations are seconds."""

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
from math import exp, pi, remainder
from time import monotonic
from typing import TYPE_CHECKING

from cvd.settings import Motion

if TYPE_CHECKING:
    from cvd.logo.gyro import Frame, Grid, Gyroscope


class Mode(Enum):
    MENU = auto()
    ANALYSIS = auto()
    DOWNLOAD = auto()
    PAUSE = auto()
    PROCESS = auto()
    SUCCESS = auto()
    ERROR = auto()


@dataclass(frozen=True, slots=True)
class Pose:
    mode: Mode = Mode.MENU
    age: float = 0.0
    angle: float = 0.0
    progress: float | None = None
    rotation: float = 0.0
    alignment: float = 0.0
    previous: Mode = Mode.MENU
    previous_age: float = 0.0
    previous_progress: float | None = None
    mix: float = 1.0

    def axis(self, index: int) -> tuple[float, float]:
        # A rotating axis in the image plane and a tilt about that axis.
        phase = self.angle
        tilt = (0.79, 1.10, 0.64)[index] + (0.39, -0.61, 0.84)[index] * phase
        roll = (1.03, -0.43, 2.25)[index] + (0.17, -0.28, 0.39)[index] * phase + self.rotation
        return tilt - self.alignment * remainder(tilt, pi), roll


def ease(value: float) -> float:
    x = min(1.0, max(0.0, value))
    return x * x * (3 - 2 * x)


class Animation:
    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self.clock = clock
        self.motion = Motion.FULL
        self.focused = True
        self.busy = False
        self.gyro: Gyroscope | None = None
        self.reset()

    def reset(self) -> None:
        self.pose = Pose()
        self._previous = self.pose
        self._last = self._started = self.clock()
        self._mode = Mode.MENU
        self._target: object = None
        self._changed = False
        self._progress: float | None = None
        self._velocity = 1.0
        self._spin = 0.0
        self._rotation = 0.0
        self._angle = 0.0

    @property
    def moving(self) -> bool:
        return self.motion is not Motion.OFF and self.focused

    @property
    def settled(self) -> bool:
        return (
            self._mode in (Mode.PAUSE, Mode.ERROR)
            and not self._changed
            and self.pose.mode == self._mode
            and self.pose.age >= 0.65
            and self.pose.progress == self._progress
        )

    def suspend(self) -> None:
        self.gyro = None
        self._last = self.clock()

    def set_busy(self, busy: bool) -> None:
        self.busy = busy

    def select(self, mode: Mode, target: object = None, progress: float | None = None) -> None:
        if self.motion is Motion.OFF:
            return
        if mode != self._mode or target != self._target:
            self._started = self.clock()
            if self.settled:
                # The frame clock stopped while the orientation was frozen.
                self._last = self._started
            self._changed = True
            self._previous = self.pose
            if target != self._target or mode not in (Mode.PAUSE, Mode.PROCESS):
                self._progress = None
            self._mode, self._target = mode, target
        if mode is Mode.DOWNLOAD or progress is not None:
            self._progress = progress

    def advance(self) -> Pose:
        if not self.moving or self.settled:
            return self.pose
        now = self.clock()
        dt = max(0.0, min(0.15, now - self._last))
        self._last = now
        self._changed = False
        age = max(0.0, now - self._started)
        mode = self._mode
        scale = 1.0 if self.motion is Motion.FULL else 0.4
        velocity = {Mode.MENU: 1.0, Mode.ANALYSIS: 2.1, Mode.DOWNLOAD: 2.85}.get(mode, 0.0)
        spin = 1.15 if mode is Mode.PROCESS else 0.0
        if mode is Mode.SUCCESS and age > 1.6:
            velocity = 1.0
        fade = exp(-9 * dt)
        self._velocity = velocity + (self._velocity - velocity) * fade
        self._spin = spin + (self._spin - spin) * fade
        if mode in (Mode.PAUSE, Mode.ERROR, Mode.PROCESS, Mode.SUCCESS) and age >= 0.65:
            if mode is not Mode.SUCCESS or age <= 1.6:
                self._velocity = 0.0
            self._spin = spin
        if mode is Mode.SUCCESS and age <= 1.6:
            self._velocity = 0.0
        self._angle += dt * self._velocity * scale
        self._rotation += dt * self._spin * scale
        prev = self._previous
        mix = ease(age / 0.32) if prev.mode != mode else 1.0
        align = prev.alignment * (1 - mix)
        if mode is Mode.SUCCESS:
            align = prev.alignment + (1 - prev.alignment) * ease(age / 0.58)
            align *= 1 - ease((age - 1.05) / 0.55)
        if mode in (Mode.PAUSE, Mode.ERROR):
            age = min(age, 0.65)
        if mode is Mode.ANALYSIS:
            age *= scale
        self.pose = Pose(
            mode,
            age,
            self._angle,
            self._progress,
            self._rotation,
            align,
            prev.mode,
            prev.age,
            prev.progress,
            mix,
        )
        return self.pose

    def frame(self, grid: "Grid") -> "Frame":
        from cvd.logo.gyro import Gyroscope

        if self.gyro is None:
            self.gyro = Gyroscope()
        return self.gyro.render(grid, self.pose)
