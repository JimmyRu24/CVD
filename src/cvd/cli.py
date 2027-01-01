"""Command-line entry point and final error boundary."""

import argparse
import io
import sys
from collections.abc import Sequence
from contextlib import suppress
from typing import TYPE_CHECKING, Never

from cvd import __version__

if TYPE_CHECKING:
    from cvd.settings import Language


class _Parser(argparse.ArgumentParser):
    language: "Language"

    def format_usage(self) -> str:
        return self._localized(super().format_usage())

    def format_help(self) -> str:
        return self._localized(super().format_help())

    def _localized(self, text: str) -> str:
        from cvd.i18n import tr

        return tr(self.language, "cli.usage") + ":" + text.partition(":")[2]

    def error(self, message: str) -> Never:
        # Do not echo unknown arguments such as URLs with private parameters.
        from cvd.i18n import tr

        self.exit(2, tr(self.language, "cli.arguments") + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if list(args) == ["--version"]:
        # Version metadata is independent of terminal, settings and storage.
        try:
            print(f"CVD {__version__}")
            return 0
        except OSError:
            return 1
        except KeyboardInterrupt:
            return 130

    from cvd.app import run
    from cvd.errors import CvdError, InterfaceError
    from cvd.i18n import catalog, fallback, startup_message, tr
    from cvd.paths import AppPaths
    from cvd.settings import Language, SettingsStore

    language = Language.RU
    try:
        # Windows consoles support Unicode, but pipes may default to a legacy code page.
        for stream in (sys.stdout, sys.stderr):
            if isinstance(stream, io.TextIOWrapper) and not stream.isatty():
                stream.reconfigure(encoding="utf-8")
        with suppress(CvdError):
            language = SettingsStore(AppPaths.discover().settings).load().language
        try:
            if "cli.startup" not in catalog(language):
                raise ValueError
        except Exception:
            print(fallback(language), file=sys.stderr)
            return 1
        parser = _Parser(
            prog="cvd",
            description="CVD — Console Video Downloader",
            epilog=tr(language, "cli.epilog"),
            allow_abbrev=False,
            add_help=False,
        )
        parser.language = language
        options = parser.add_argument_group(tr(language, "cli.options"))
        options.add_argument("-h", "--help", action="help", help=tr(language, "cli.help"))
        options.add_argument(
            "--version",
            action="version",
            version=f"CVD {__version__}",
            help=tr(language, "cli.version"),
        )
        options.add_argument("url", nargs="?", metavar="URL", help=tr(language, "cli.url"))
        options.add_argument("-a", "--audio", action="store_true", help=tr(language, "cli.audio"))
        options.add_argument(
            "-q", "--quality", action="append", metavar="Q", help=tr(language, "cli.quality")
        )
        options.add_argument(
            "--list", dest="list_only", action="store_true", help=tr(language, "cli.list")
        )
        options.add_argument("--original", action="store_true", help=tr(language, "cli.original"))
        options.add_argument("--auto-once", action="store_true", help=tr(language, "cli.auto_once"))
        options.add_argument("--save-auto", action="store_true", help=tr(language, "cli.save_auto"))
        options.add_argument("--details", action="store_true", help=tr(language, "cli.details"))
        parsed = parser.parse_args(args)
        if args:
            if parsed.url is None or len(parsed.quality or []) > 1:
                parser.error("")
            from cvd.download_cli import execute
            from cvd.media.models import Request

            request = Request(
                parsed.url,
                parsed.audio,
                parsed.quality[0] if parsed.quality else None,
                parsed.original,
                parsed.list_only,
            )
            if parsed.auto_once and parsed.save_auto:
                parser.error("")
            if parsed.auto_once or parsed.save_auto or parsed.details:
                return execute(
                    request,
                    language,
                    auto_once=parsed.auto_once,
                    save_auto=parsed.save_auto,
                    details=parsed.details,
                )
            return execute(request, language)
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            print(tr(language, "cli.terminal"), file=sys.stderr)
            return 2
        return run()
    except KeyboardInterrupt:
        return 130
    except CvdError as error:
        message = startup_message(language, error.message_key)
        if isinstance(error, InterfaceError):
            message += f" [{error.diagnostic}]"
        print(message, file=sys.stderr)
    except Exception:
        print(startup_message(language, CvdError.message_key), file=sys.stderr)
    return 1
