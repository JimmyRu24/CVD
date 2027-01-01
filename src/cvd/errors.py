"""Only fixed, localizable messages cross the application boundary."""

import os

from cvd.i18n import startup_message
from cvd.settings import Language

ERROR_RGB = (255, 85, 85)


def error_heading(text: str) -> str:
    if "NO_COLOR" in os.environ or os.environ.get("TERM") == "dumb":
        return text
    rgb = ";".join(map(str, ERROR_RGB))
    return f"\x1b[38;2;{rgb}m{text}\x1b[0m"


class CvdError(Exception):
    message_key = "cli.startup"
    public_message = startup_message(Language.RU, message_key)


class StorageError(CvdError):
    message_key = "cli.storage"
    public_message = startup_message(Language.RU, message_key)


class InterfaceError(CvdError):
    message_key = "cli.interface"
    public_message = startup_message(Language.RU, message_key)

    def __init__(
        self, phase: str = "UI-RUN", error: BaseException | None = None, code: int | None = None
    ) -> None:
        super().__init__()
        self.diagnostic = phase
        if type(code) is int and -(2**31) <= code < 2**32:
            self.diagnostic += f" exit={code}"
        if isinstance(error, OSError):
            number = getattr(error, "winerror", None) or error.errno
            if type(number) is int and -(2**31) <= number < 2**32:
                self.diagnostic += f" system={number}"
