"""Job identity and lifecycle vocabulary shared by future services."""

from dataclasses import dataclass, field
from enum import StrEnum
from uuid import UUID, uuid4


class JobKind(StrEnum):
    VIDEO_DOWNLOAD = "video_download"
    AUDIO_DOWNLOAD = "audio_download"
    CONVERSION = "conversion"


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        """Whether the current attempt has ended."""
        return self in (JobState.COMPLETED, JobState.FAILED, JobState.CANCELLED)


@dataclass(frozen=True, slots=True)
class Job:
    kind: JobKind
    id: UUID = field(default_factory=uuid4)
    state: JobState = JobState.QUEUED
