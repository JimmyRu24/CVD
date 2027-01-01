"""Synchronous application service. Run it in a worker thread for an async client."""

import hashlib
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Protocol

from cvd.domain import Job, JobKind, JobState
from cvd.history import published
from cvd.media import ffmpeg
from cvd.media.checkpoint import Control, LocalProgress, check_folder, receipt, validate_part
from cvd.media.diagnostics import route_facts
from cvd.media.files import (
    SpaceBudget,
    destination,
    file_failure,
    fragment_files,
    occupied,
    planned_space,
    publish,
    workspace,
)
from cvd.media.models import (
    DownloadError,
    Facts,
    Failure,
    Media,
    Plan,
    Platform,
    Point,
    Progress,
    Quality,
    Reason,
    Request,
    Result,
    Stage,
    Start,
    Update,
)
from cvd.media.process import receive, worker
from cvd.media.recovery import Publication
from cvd.media.selection import audio_plan, qualities, validate, video_plan


class Decisions(Protocol):
    def video(self, media: Media, choices: tuple[Quality, ...], unavailable: bool) -> Quality: ...
    def audio(self, media: Media) -> int | None: ...
    def transcode(self) -> bool: ...
    def copy(self, target: Path) -> bool: ...
    def selected(self, media: Media, plan: Plan) -> None: ...


def select(media: Media, request: Request, value: str | None, client: Decisions) -> Plan:
    if request.audio:
        if not any(s.audio for s in media.streams):
            raise DownloadError(Reason.NO_AUDIO)
        rate = None if request.original else int(value) if value else client.audio(media)
        return audio_plan(media, rate)
    choices = qualities(media, request.original)
    if not choices:
        raise DownloadError(Reason.NO_VIDEO)
    if value == "best":
        chosen = choices[0]
    else:
        matches = [q for q in choices if value and str(q.primary.resolution) == value]
        chosen = matches[0] if matches else client.video(media, choices, value is not None)
    if chosen not in choices:
        raise DownloadError(Reason.QUALITY)
    plan = video_plan(chosen, request.original)
    if plan.transcode and not client.transcode():
        return video_plan(chosen, True)
    return plan


def run(
    request: Request,
    folder: Path | None,
    client: Decisions,
    progress: Callable[[Progress], None],
    stop: Event | None = None,
    *,
    job: Job | None = None,
) -> Result | Media:
    """Perform exactly one analysis, then wait for a decision on the same connection."""
    token = stop or Event()
    control = token if isinstance(token, Control) else None
    kind = JobKind.AUDIO_DOWNLOAD if request.audio else JobKind.VIDEO_DOWNLOAD
    running = replace(job or Job(kind), state=JobState.RUNNING)

    latest = Update(Stage.ANALYSIS)
    inputs: dict[str, Point] = {}
    facts = Facts()
    selected_media: Media | None = None
    publication: Publication | None = None
    adjust_space: Callable[[int], None] | None = None
    active_plan: Plan | None = None
    separate = False
    video_bytes: int | None = None
    sound_bytes: int | None = None

    def send(update: Update) -> None:
        nonlocal facts, latest, video_bytes
        if update.point and not control:
            inputs[update.point.name] = update.point
        if separate and update.stage == Stage.VIDEO:
            if update.downloaded is not None:
                video_bytes = update.downloaded
            update = replace(update, track=1, other_bytes=sound_bytes, eta=None)
        elif separate and update.stage == Stage.AUDIO:
            update = replace(update, track=2, other_bytes=video_bytes)
        if (
            adjust_space
            and active_plan
            and selected_media
            and update.stage in (Stage.VIDEO, Stage.AUDIO)
            and update.downloaded is not None
        ):
            done, total = update.amounts
            if total and not total.approximate and done is not None:
                adjust_space(
                    planned_space(active_plan, selected_media.duration, done, known=total.bytes)
                )
        latest = update
        if update.facts:
            facts = update.facts
        if control:
            control.record(update)
        progress(Progress(running, update))

    def check() -> None:
        if token.is_set():
            raise DownloadError(Reason.CANCELLED)

    def execute() -> Result | Media:
        nonlocal \
            selected_media, \
            publication, \
            separate, \
            video_bytes, \
            sound_bytes, \
            active_plan, \
            adjust_space
        send(Update(Stage.ANALYSIS))
        value = validate(request)
        check()
        if not request.list_only and folder is None:
            raise DownloadError(Reason.SETUP)
        if folder and not request.list_only:
            check_folder(folder)
        if control and folder:
            control.request_hash = hashlib.sha256(request.url.encode()).hexdigest()
            # Generic direct IDs can be just a basename. Bind them to origin and path.
            resource = request.url.partition("#")[0].partition("?")[0]
            control.resource_hash = hashlib.sha256(resource.encode()).hexdigest()
            current = control.work
            if current and current.ready:
                if current.published(folder):
                    return Result(
                        folder / current.publishing,
                        current.ready.offset,
                        replace(running, state=JobState.COMPLETED),
                    )
                path = current.root(folder) / current.ready.name
                validate_part(path, current.ready, check)
                try:
                    agreed = client.copy(folder / current.target)
                except DownloadError as decision:
                    raise DownloadError(decision.reason, path) from decision
                if not agreed:
                    raise DownloadError(Reason.CANCELLED, path)
                check()
                destination_path = folder / current.target
                dest = publish(
                    path,
                    destination_path,
                    occupied(destination_path),
                    before=control.before_publish,
                )
                return Result(
                    dest, current.ready.offset, replace(running, state=JobState.COMPLETED)
                )
        try:
            network = request.network.resolve()
        except (ValueError, OSError) as exc:
            raise DownloadError(Reason.SYSTEM_PROXY) from exc
        if control:
            control.route = network.fingerprint
        with ExitStack() as storage, worker() as port:
            send(Update(Stage.METADATA))
            cached = None
            if control and control.work and folder:
                work = control.work
                if work.draft:
                    work.discard_draft(folder)
                if control.retry and not work.points and not any(work.root(folder).iterdir()):
                    # No data to discard. Allow a fresh plan in a fresh workspace.
                    control.save(None)
                    work.cleanup(folder)
                elif control.restart_sound:
                    work.check_video(folder)
                else:
                    work.check(folder, defer_prefix=True, cancel=check)
                if work.complete or (
                    work.media.direct
                    and not control.retry
                    and work.route == control.route
                    and (work.request_hash or (work.points[0].endpoint if work.points else ""))
                    == control.request_hash
                ):
                    cached = work.media
            if network.constrained:
                port.send(Start(request.url, cached, network))
            else:
                port.send((request.url, cached) if cached else request.url)
            media = receive(port, token, send)
            if not isinstance(media, Media):
                raise DownloadError(Reason.WORKER)
            if request.list_only:
                return media
            assert folder is not None
            send(Update(Stage.CHOICE))
            selected_media = media
            plan = replace(select(media, request, value, client), encoder=request.encoder)
            client.selected(media, plan)
            sound = plan.quality.sound
            if sound:
                separate = True
                if sound.size and not sound.size.approximate:
                    sound_bytes = sound.size.bytes
                if control and control.work:
                    sound_bytes = sound_bytes or control.work.sound_bytes
                    primary = control.work.point("primary.bin")
                    if primary and primary.complete:
                        video_bytes = primary.total
            check()
            send(Update(Stage.PREPARE))
            target = destination(folder, media.title, plan.extension)
            copy = occupied(target)
            if copy and not client.copy(target):
                raise DownloadError(Reason.CANCELLED)
            check()
            retained = 0
            if control and control.work:
                retained = sum(
                    p.offset
                    for p in control.work.points
                    if p.complete or (p.etag and not control.restart_sound)
                )
            active_plan = plan
            pool = control.space if control and control.space else SpaceBudget()
            adjust_space = storage.enter_context(
                pool.reserve(folder, planned_space(plan, media.duration, retained))
            )
            if control:
                output = control.prepare(folder, media, plan, target, copy)

                def discard_unverified(owner: Control, base: Path) -> None:
                    if owner.work:
                        owner.work.discard_draft(base)

                storage.callback(discard_unverified, control, folder)
            else:
                video = None
                if separate:
                    ext = plan.quality.primary.container
                    video = destination(
                        folder,
                        media.title + " (video)",
                        ext if ext in ffmpeg.CONTAINERS else "video",
                    )
                temp = storage.enter_context(workspace(folder, inputs, video))
                output = temp / f"ready.{plan.extension}"
            storage.enter_context(fragment_files(output.parent))
            if plan.encode_video and not control:
                device_dir = storage.enter_context(ffmpeg.scratch(output, plan.encoder))
                plan = replace(plan, device_dir=device_dir)
            port.send((plan, output, control.work) if control else (plan, output))
            if receive(port, token, send) != Stage.VERIFY:
                raise DownloadError(Reason.WORKER)
            check()
            try:
                size = output.stat().st_size
            except OSError as exc:
                raise file_failure(exc, Reason.PUBLISH, Stage.PUBLISH, output) from exc
            try:
                report = LocalProgress(send, total=size)

                def hashing(offset: int) -> None:
                    check()
                    report(offset)

                verified = receipt(output, hashing)
                check()
                if control and control.work:
                    draft = control.work.draft
                    if draft and (verified.device, verified.inode, verified.name) != (
                        draft.device,
                        draft.inode,
                        draft.name,
                    ):
                        raise DownloadError(Reason.RESUME)
                    control.save(replace(control.work, ready=verified, facts=facts, draft=None))
                    path = publish(output, target, copy, before=control.before_publish)
                else:
                    publication = Publication(output, verified, running, facts)
                    if copy:
                        publication.record(target)
                    path = publish(output, target, copy, before=publication.record)
            except OSError as exc:
                raise file_failure(exc, Reason.PUBLISH, Stage.PUBLISH, output) from exc
            except DownloadError as exc:
                if exc.reason == Reason.STORAGE:
                    raise DownloadError(exc.reason, output) from exc
                if exc.reason != Reason.DUPLICATE or copy:
                    raise
                try:
                    agreed = client.copy(target)
                except DownloadError as decision:
                    raise DownloadError(decision.reason, output) from decision
                if not agreed or token.is_set():
                    raise DownloadError(Reason.CANCELLED, output) from exc
                path = publish(
                    output,
                    target,
                    True,
                    before=control.before_publish
                    if control and control.work
                    else publication.record
                    if publication
                    else None,
                )
            return Result(path, size, replace(running, state=JobState.COMPLETED))

    try:
        try:
            result = execute()
        except KeyboardInterrupt as exc:
            raise DownloadError(Reason.CANCELLED) from exc
        except OSError as exc:
            raise file_failure(exc, Reason.FOLDER, latest.stage) from exc
    except DownloadError as exc:
        if exc.detail is None or exc.detail.stage is None:
            platform = next(
                (
                    p
                    for p in Platform
                    if selected_media and p.value == selected_media.source.casefold()
                ),
                None,
            )
            detail = exc.detail or Failure(exc.reason)
            exc.detail = replace(
                detail,
                stage=Stage.PUBLISH if exc.recovery else latest.stage,
                platform=detail.platform or platform,
                downloaded=latest.downloaded if detail.downloaded is None else detail.downloaded,
            )
        if exc.detail:
            if exc.detail.route is None:
                exc.detail = route_facts(exc.detail, request.network)
            elif request.network.mode != exc.detail.route:
                exc.detail = replace(exc.detail, route=request.network.mode)
        if (
            control
            and control.work
            and folder
            and exc.reason == Reason.CANCELLED
            and not control.pausing
            and not control.saving
        ):
            control.work.cleanup(folder)
        cancelled = exc.reason == Reason.CANCELLED
        state = JobState.CANCELLED if cancelled else JobState.FAILED
        progress(
            Progress(
                replace(running, state=state),
                Update(Stage.CANCELLED if cancelled else Stage.FAILED),
            )
        )
        raise
    if isinstance(result, Result):
        work = control.work if control else None
        result = published(
            result,
            (work.facts if work else None) or facts,
            media=work.media if work else selected_media,
            digest=work.ready.digest if work and work.ready else "",
        )
    if publication:
        publication.finish()
    if control and control.work and folder:
        control.work.cleanup(folder)
    progress(Progress(replace(running, state=JobState.COMPLETED), Update(Stage.DONE)))
    return result
