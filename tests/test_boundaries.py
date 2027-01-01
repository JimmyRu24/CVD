import sys
from pathlib import Path
from typing import Never

import pytest

from cvd import cli, tui


@pytest.mark.parametrize(
    ("phase", "expected"),
    [
        ("init", "UI-INIT"),
        ("run", "UI-RUN"),
        ("exit", "UI-EXIT"),
        ("missing", "UI-EXIT"),
        ("log", "UI-RUN"),
    ],
)
def test_interface_boundary(
    phase: str,
    expected: str,
    data_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for stream in (sys.stdin, sys.stdout):
        monkeypatch.setattr(stream, "isatty", lambda: True)

    def fail(*args: object, **kwargs: object) -> Never:
        raise PermissionError(13, "private-token")

    if phase == "init":
        monkeypatch.setattr(tui.CvdApp, "__init__", fail)
    elif phase == "exit":
        monkeypatch.setattr(tui, "run_tui", lambda: 37)
    elif phase == "missing":
        monkeypatch.setattr(tui.CvdApp, "run", lambda *a, **k: None)
    else:
        monkeypatch.setattr(tui.CvdApp, "run", fail)
    if phase == "log":
        (data_root / "logs" / "cvd.log").mkdir(parents=True)
    assert cli.main([]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    for text in [out.err] + (
        [] if phase == "log" else [(data_root / "logs" / "cvd.log").read_text("utf8")]
    ):
        assert expected in text
        if phase == "exit":
            assert "37" in text
        elif phase != "missing":
            assert "13" in text
        assert "private-token" not in text and "Traceback" not in text


def test_missing_catalog(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*args: object) -> Never:
        raise ValueError("private-token")

    monkeypatch.setattr("cvd.i18n.catalog", broken)
    assert cli.main([]) == 1
    err = capsys.readouterr().err
    assert "CVD" in err and "private-token" not in err and "Traceback" not in err


def test_publication_keeps_cause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cvd.media.files import publish
    from cvd.media.models import DownloadError, Reason

    def denied(*args: object) -> Never:
        raise PermissionError(13, "private-token")

    monkeypatch.setattr(Path, "rename", denied)
    with pytest.raises(DownloadError) as caught:
        publish(tmp_path / "ready", tmp_path / "dest", False)
    issue = caught.value
    assert issue.reason == Reason.PERMISSION and issue.recovery == tmp_path / "ready"
    assert issue.detail and issue.detail.code == 13 and issue.detail.stage == "publish"
