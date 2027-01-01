"""Own the log handler for a single run without configuring the root logger."""

import logging
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path

from cvd.errors import StorageError


class _LogHandler(RotatingFileHandler):
    optional = False

    def handleError(self, record: logging.LogRecord) -> None:
        # The default handler writes the exception and the log record to stderr.
        if not self.optional:
            raise StorageError


@contextmanager
def application_log(directory: Path) -> Iterator[logging.Logger]:
    try:
        handler = _LogHandler(
            directory / "cvd.log", maxBytes=1024 * 1024, backupCount=3, encoding="utf-8"
        )
    except OSError as error:
        raise StorageError from error

    logger = logging.Logger("cvd", level=logging.INFO)
    try:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        yield logger
    finally:
        logger.removeHandler(handler)
        handler.close()


@contextmanager
def session_log(directory: Path) -> Iterator[logging.Logger]:
    """Diagnostics are optional. Never let a log failure replace a job outcome."""
    stack = ExitStack()
    try:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            logger = stack.enter_context(application_log(directory))
        except (StorageError, OSError):
            logger = logging.Logger("cvd")
            logger.addHandler(logging.NullHandler())
        for handler in logger.handlers:
            if isinstance(handler, _LogHandler):
                handler.optional = True
        yield logger
    finally:
        with suppress(StorageError, OSError):
            stack.close()
