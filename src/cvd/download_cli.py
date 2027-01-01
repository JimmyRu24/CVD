"""Text-only presentation and decisions for one download."""

import shutil
import sys
import time
from dataclasses import replace
from pathlib import Path

from cvd.i18n import tr
from cvd.logging_setup import session_log
from cvd.media import engine
from cvd.media.diagnostics import explanation, report
from cvd.media.models import (
    DownloadError,
    Media,
    Plan,
    Progress,
    Quality,
    Reason,
    Request,
    Result,
    Size,
    Stage,
    Update,
)
from cvd.media.selection import RATES, audio_stream, qualities, validate
from cvd.network import DNS, Proxy
from cvd.paths import AppPaths
from cvd.settings import Language, SaveError, SettingsStore
from cvd.units import elapsed, volume


def setup() -> int:
    # Only the existing wizard is used. Do not enter the main menu on success.
    from cvd.tui import CvdApp, run_tui

    class Setup(CvdApp):
        use_queue = False

        def show_home(self) -> None:
            self.exit()

    return run_tui(Setup, wizard=True)


class Console:
    def __init__(self, language: Language, interactive: bool) -> None:
        self.language = language
        self.interactive = interactive
        self.current: Stage | None = None
        self.line = 0
        self.last = 0.0

    def t(self, key: str) -> str:
        return tr(self.language, key)

    def finish_line(self) -> None:
        if self.line:
            print(file=sys.stderr, flush=True)
            self.line = 0

    def size(self, size: Size | None) -> str:
        if not size:
            return self.t("download.unknown")
        return ("~" if size.approximate else "") + volume(size.bytes)

    def describe(self, q: Quality) -> str:
        s = q.primary
        resolution = s.resolution
        name = f"{resolution}p" if resolution else self.t("download.unknown_resolution")
        tag = {4320: "8K", 2160: "4K", 1440: "QHD", 1080: "Full HD", 720: "HD"}.get(resolution or 0)
        parts = [name]
        if tag:
            parts.append(tag)
        if s.fps:
            parts.append(f"{s.fps:g} FPS")
        parts.append(s.codec_label)
        if s.delivery:
            parts.append(s.delivery)
        if s.bitrate > 0:
            parts.append(f"{s.bitrate:.0f} {self.t('download.rate')}")
        if q.sound and not q.sound.size and s.size:
            parts.append(self.size(s.size) + " +?")
        else:
            parts.append(self.size(q.size))
        return "  ".join(parts)

    def video_options(
        self, media: Media, choices: tuple[Quality, ...], *, listing: bool = False
    ) -> None:
        if not choices:
            raise DownloadError(Reason.NO_VIDEO)
        print(media.title)
        print(self.t("download.video_list" if listing else "download.video"))
        print(self.t("download.input_note"))
        if any(q.sound and not q.sound.size and q.primary.size for q in choices):
            print(self.t("download.unknown_track"))
        print("1.", self.t("download.best"), " · ", self.describe(choices[0]))
        for i, item in enumerate(choices, 2):
            print(f"{i}.", self.describe(item))
        if not any(q.audio_codec for q in choices):
            print(self.t("download.no_sound"))

    def audio_options(self, media: Media, *, listing: bool = False) -> None:
        sound = audio_stream(media)
        if sound is None:
            raise DownloadError(Reason.NO_AUDIO)
        print(media.title)
        print(self.t("download.audio_list" if listing else "download.audio"))
        for i, rate in enumerate(RATES, 1):
            print(f"{i}. MP3 — {rate}", self.t("download.rate"))
        print("5.", self.t("download.original"), f"({sound.audio})")
        print(self.t("download.input_size"), self.size(sound.size))
        print(self.t("download.bitrate"))

    def number(self, count: int) -> int:
        print("0.", self.t("download.cancel"))
        while True:
            try:
                reply = input(self.t("download.choice") + " > ").strip()
            except EOFError as exc:
                raise DownloadError(Reason.CANCELLED) from exc
            if reply in {"0", ""}:
                raise DownloadError(Reason.CANCELLED)
            if (
                reply.isascii()
                and reply.isdecimal()
                and len(reply) < 6
                and 1 <= int(reply) <= count
            ):
                return int(reply)
            print(self.t("download.pick"))

    def video(self, media: Media, choices: tuple[Quality, ...], unavailable: bool) -> Quality:
        if not self.interactive:
            raise DownloadError(Reason.QUALITY if unavailable else Reason.CHOICE)
        if unavailable:
            print(self.t("reason.quality"))
        self.video_options(media, choices)
        return choices[max(0, self.number(len(choices) + 1) - 2)]

    def audio(self, media: Media) -> int | None:
        if not self.interactive:
            raise DownloadError(Reason.CHOICE)
        self.audio_options(media)
        return (*RATES, None)[self.number(len(RATES) + 1) - 1]

    def transcode(self) -> bool:
        if not self.interactive:
            raise DownloadError(Reason.TRANSCODE)
        print(self.t("download.convert"))
        print("1.", self.t("download.convert_mp4"))
        print("2.", self.t("download.keep"))
        return self.number(2) == 1

    def copy(self, target: Path) -> bool:
        self.finish_line()
        if not self.interactive:
            raise DownloadError(Reason.DUPLICATE)
        print(self.t("download.exists"), target.name)
        print("1.", self.t("download.copy"))
        return self.number(1) == 1

    def selected(self, media: Media, plan: Plan) -> None:
        print(media.title, "·", plan.extension.upper())
        print(self.t("resume.cli_limit"), file=sys.stderr)
        if plan.mp3_rate:
            print(f"MP3 {plan.mp3_rate}", self.t("download.rate"), "·", self.t("download.bitrate"))
        if not plan.audio_only and not plan.quality.audio_codec:
            print(self.t("download.no_sound"))
        info = self.size(plan.quality.size) if plan.audio_only else self.describe(plan.quality)
        print(self.t("download.input_size"), "·", info, flush=True)

    def status(self, update: Update) -> str:
        if data := update.processing:
            items = [self.t("processing." + data.operation)]
            if data.encoder:
                items.append(
                    self.t("processing.fallback")
                    if data.encoder == "fallback"
                    else data.encoder.upper()
                )
            if (frac := data.fraction) is not None:
                n = int(16 * frac)
                items.append(f"[{'#' * n}{'-' * (16 - n)}] {frac:.1%}")
            if data.seconds is not None:
                items.append(volume(data.seconds) if data.byte_units else elapsed(data.seconds))
            if data.speed:
                items.append(
                    volume(data.speed) + "/" + self.t("download.second")
                    if data.byte_units
                    else f"{data.speed:.2f}x"
                )
            if data.elapsed:
                items.append(self.t("processing.spent") + " " + elapsed(data.elapsed))
            if data.eta is not None:
                items.append(self.t("processing.left") + " " + elapsed(data.eta))
            return "  ".join(items)
        items = [self.t(f"stage.{update.stage}")]
        done, total = update.amounts
        if update.track:
            items.append(f"{update.track}/2")
            if total:
                items.append(self.t("flow.overall"))
        if update.local_bytes is not None:
            items = [
                self.t("flow.copying" if update.copying else "flow.hashing"),
                volume(update.local_bytes),
            ]
        if done is not None:
            amount = volume(done)
            if total and total.bytes > 0:
                ratio = min(1, done / total.bytes)
                if ratio < 1:
                    ratio = min(0.999, ratio)
                n = int(16 * ratio)
                mark = "~" if total.approximate else ""
                items.append(f"[{'#' * n}{'-' * (16 - n)}] {mark}{ratio:.1%}")
                amount += " / " + self.size(total)
            items.append(amount)
            if update.speed:
                items.append(volume(update.speed) + "/" + self.t("download.second"))
            if update.eta is not None:
                items.append(elapsed(update.eta))
        return "  ".join(items)

    def progress(self, event: Progress) -> None:
        update = event.update
        stage = update.stage
        now = time.monotonic()
        terminal = sys.stderr.isatty()
        if self.current != stage:
            self.finish_line()
            self.current = stage
        elif (
            not terminal
            or (update.downloaded is None and not update.processing)
            or (
                now - self.last < 0.2
                and (
                    not update.total
                    or update.downloaded is None
                    or update.downloaded < update.total.bytes
                )
            )
        ):
            return
        self.last = now
        if stage in {Stage.ANALYSIS, Stage.CHOICE, Stage.DONE, Stage.CANCELLED, Stage.FAILED}:
            return
        message = self.status(update)
        if terminal:
            message = message[: max(1, shutil.get_terminal_size().columns - 1)]
            print("\r" + message.ljust(self.line), end="", file=sys.stderr, flush=True)
            self.line = len(message)
        else:
            print(message, file=sys.stderr)

    def error(self, request: Request, error: DownloadError) -> int:
        self.finish_line()
        reason = error.reason
        if error.video:
            print(self.t("download.video_saved"), error.video, file=sys.stderr)
        if reason == Reason.CANCELLED:
            print(self.t("reason.cancelled"), file=sys.stderr)
            if error.recovery:
                print(self.t("download.recover"), error.recovery, file=sys.stderr)
            return 130
        key = "list_error" if request.list_only else "audio_error" if request.audio else "error"
        heading = self.t("download." + key)
        if sys.stderr.isatty():
            from cvd.errors import error_heading

            heading = error_heading(heading)
        print(
            heading,
            explanation(error, self.t, self.t("reason." + reason.value)),
            sep="\n",
            file=sys.stderr,
        )
        if (
            reason in (Reason.RESET, Reason.TIMEOUT, Reason.INCOMPLETE, Reason.NETWORK)
            and not request.list_only
            and error.detail
            and error.detail.stage in (Stage.VIDEO, Stage.AUDIO)
        ):
            print(self.t("resume.cli_limit"), file=sys.stderr)
        if error.recovery:
            print(self.t("download.recover"), error.recovery, file=sys.stderr)
        return (
            2
            if reason
            in (
                Reason.URL,
                Reason.CONFLICT,
                Reason.SETUP,
                Reason.CHOICE,
                Reason.QUALITY,
                Reason.TRANSCODE,
                Reason.DUPLICATE,
            )
            else 1
        )


def execute(
    request: Request,
    language: Language,
    *,
    auto_once: bool = False,
    save_auto: bool = False,
    details: bool = False,
) -> int:
    console = Console(language, sys.stdin.isatty() and sys.stdout.isatty())
    try:
        validate(request)
        paths = AppPaths.discover()
        store = SettingsStore(paths.settings)
        settings = store.load()
        if store.problem:
            raise DownloadError(Reason.SETUP)

        def set_route() -> Request:
            route = settings.network
            if auto_once or save_auto:
                if route.mode != Proxy.DIRECT:
                    print(console.t("net.dns_proxy"), file=sys.stderr)
                    raise DownloadError(Reason.CONFLICT)
                print(console.t("net.dns_help_auto"), file=sys.stderr)
                route = replace(route, dns=DNS.AUTO)
                if save_auto:
                    store.save(replace(settings, network=route))
            return replace(request, network=route, encoder=settings.encoder)

        if request.list_only:
            request = set_route()
            info = engine.run(request, None, console, console.progress)
            assert isinstance(info, Media)
            if request.audio:
                console.audio_options(info, listing=True)
            else:
                console.video_options(info, qualities(info), listing=True)
            return 0
        if not settings.setup_complete:
            if not console.interactive:
                raise DownloadError(Reason.SETUP)
            print(console.t("download.intro"))
            try:
                if input("> ").strip():
                    raise DownloadError(Reason.CANCELLED)
            except EOFError as exc:
                raise DownloadError(Reason.CANCELLED) from exc
            paths.ensure_directories()
            code = setup()
            store = SettingsStore(paths.settings)
            settings = store.load()
            if code not in (0, 130):
                from cvd.errors import InterfaceError

                raise InterfaceError("UI-EXIT", code=code)
            if code or not settings.setup_complete:
                raise DownloadError(Reason.CANCELLED)
            console.language = settings.language
        if (
            not console.interactive
            and not request.quality
            and not (request.audio and request.original)
        ):
            raise DownloadError(Reason.CHOICE)
        request = set_route()
        paths.ensure_directories()
        with session_log(paths.logs) as log:
            log.info("Media operation started")
            try:
                result = engine.run(request, settings.download_directory, console, console.progress)
            except DownloadError as exc:
                log.info("Media operation stopped (%s)", exc.reason.value)
                raise
            log.info("Media operation completed")
        assert isinstance(result, Result)
        print(console.t("stage.done"), result.path)
        print(console.t("download.output_size"), volume(result.size))
        if result.history_error:
            print(console.t("history.write"), file=sys.stderr)
        return 0
    except SaveError:
        print(console.t("error.save"), file=sys.stderr)
        return 1
    except DownloadError as exc:
        code = console.error(request, exc)
        if details:
            print(report(exc, request.audio), file=sys.stderr)
        if (
            exc.reason == Reason.DNS
            and request.network.mode == Proxy.DIRECT
            and request.network.dns == DNS.SYSTEM
            and not (auto_once or save_auto)
        ):
            print(console.t("net.dns_help_auto"), file=sys.stderr)
            print(console.t("diagnostic.cli_auto"), file=sys.stderr)
            if console.interactive and exc.detail and exc.detail.stage == Stage.METADATA:
                print("1.", console.t("net.dns_once"))
                print("2.", console.t("net.dns_save_auto"))
                try:
                    choice = console.number(2)
                except (DownloadError, KeyboardInterrupt):
                    return code
                return execute(
                    request,
                    console.language,
                    auto_once=choice == 1,
                    save_auto=choice == 2,
                    details=details,
                )
        return code
    except KeyboardInterrupt:
        return console.error(request, DownloadError(Reason.CANCELLED))
