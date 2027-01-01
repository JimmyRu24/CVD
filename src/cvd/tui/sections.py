"""Stable navigation targets shared by all locales."""

from enum import StrEnum, auto
from typing import Final

from cvd.i18n import tr
from cvd.settings import Language


class Section(StrEnum):
    HOME = auto()
    VIDEO = auto()
    AUDIO = auto()
    CONVERTER = auto()
    QUEUE = auto()
    HISTORY = auto()
    SETTINGS = auto()
    EXIT = auto()
    SUPPORT = auto()
    ENCODER = auto()
    VIDEO_FORMAT = auto()
    AUDIO_FORMAT = auto()
    EXTRACT = auto()
    COMPRESS = auto()
    RESOLUTION = auto()
    FPS = auto()
    LANGUAGE = auto()
    APPEARANCE = auto()
    FOLDER = auto()
    NETWORK = auto()
    PRIVACY = auto()
    RESET = auto()
    FIRST_LANGUAGE = auto()
    FIRST_FOLDER = auto()
    RECOVERY = auto()


MENUS: Final = {
    Section.HOME: (
        Section.VIDEO,
        Section.AUDIO,
        Section.CONVERTER,
        Section.QUEUE,
        Section.HISTORY,
        Section.SETTINGS,
        Section.EXIT,
        Section.SUPPORT,
    ),
    Section.CONVERTER: (
        Section.VIDEO_FORMAT,
        Section.AUDIO_FORMAT,
        Section.EXTRACT,
        Section.COMPRESS,
        Section.RESOLUTION,
        Section.FPS,
    ),
    Section.SETTINGS: (
        Section.LANGUAGE,
        Section.APPEARANCE,
        Section.FOLDER,
        Section.NETWORK,
        Section.PRIVACY,
        Section.ENCODER,
        Section.RESET,
    ),
}


FORMS: Final = frozenset(
    {
        Section.NETWORK,
        Section.PRIVACY,
        Section.ENCODER,
        Section.FIRST_LANGUAGE,
        Section.FIRST_FOLDER,
        Section.LANGUAGE,
        Section.APPEARANCE,
        Section.FOLDER,
        Section.RESET,
        Section.RECOVERY,
    }
)

# Default titles for callers without an interactive session.
LABELS: Final = {section: tr(Language.RU, f"title.{section.value}") for section in Section}
