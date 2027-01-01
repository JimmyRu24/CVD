from dataclasses import replace
from uuid import UUID

import pytest

from cvd.domain import Job, JobKind, JobState


@pytest.mark.parametrize("kind", list(JobKind))
def test_new_jobs_have_independent_identities(kind: JobKind) -> None:
    job = Job(kind)
    assert isinstance(job.id, UUID)
    assert job.id != Job(kind).id
    assert job.kind is kind
    assert job.state is JobState.QUEUED

    running = replace(job, state=JobState.RUNNING)
    assert running.id == job.id
    assert running.state is JobState.RUNNING
    assert job.state is JobState.QUEUED


def test_only_finished_attempts_are_terminal() -> None:
    assert {state for state in JobState if state.is_terminal} == {
        JobState.COMPLETED,
        JobState.FAILED,
        JobState.CANCELLED,
    }
    assert not JobState.PAUSED.is_terminal
    with pytest.raises(ValueError):
        JobState("unknown")
