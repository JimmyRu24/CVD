"""Composition root for the interactive application."""

from cvd import __version__
from cvd.errors import InterfaceError
from cvd.logging_setup import session_log
from cvd.paths import AppPaths


def run() -> int:
    paths = AppPaths.discover()
    paths.ensure_directories()
    with session_log(paths.logs) as log:
        log.info("CVD %s starting", __version__)
        try:
            from cvd.tui import run_tui

            code = run_tui()
        except KeyboardInterrupt:
            code = 130
        except InterfaceError as error:
            log.error("Interface %s", error.diagnostic)
            raise
        except Exception as error:
            failure = InterfaceError("UI-INIT", error)
            log.error("Interface %s", failure.diagnostic)
            raise failure from error

        if code not in (0, 130):
            failure = InterfaceError("UI-EXIT", code=code)
            log.error("Interface %s", failure.diagnostic)
            raise failure
        log.info("CVD stopped (code %d)", code)
        return code
