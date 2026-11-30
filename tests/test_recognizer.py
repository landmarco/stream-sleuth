"""Unit tests for recognizer.py's engine switching and SongRec parsing.

These do not hit the network or run ffmpeg: capture, shazamio, and the songrec
subprocess are patched. The integration path (real audio, real servers) is
exercised by running the recognizer by hand.
"""

import asyncio
import json
from subprocess import CompletedProcess
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("shazamio")

import recognizer

SHAZAM_RESPONSE = {
    "track": {
        "title": "Hunter",
        "subtitle": "Björk",
        "sections": [
            {
                "metadata": [
                    {"title": "Album", "text": "Homogenic"},
                    {"title": "Label", "text": "One Little Indian"},
                ]
            }
        ],
    }
}


@pytest.fixture(autouse=True)
def fixed_songrec_cmd(monkeypatch):
    monkeypatch.setattr(
        recognizer, "SONGREC_CMD", "songrec-audio-file-to-recognized-song"
    )


@pytest.fixture
def songrec_found(monkeypatch):
    """Pretend the configured command resolves to itself.

    Resolution is tested separately; this keeps the run_songrec tests focused on
    argv building and JSON parsing.
    """
    monkeypatch.setattr(recognizer, "resolve_songrec_binary", lambda name: name)


def test_parse_extracts_artist_song_album_label():
    result = recognizer.parse(SHAZAM_RESPONSE)
    assert result == {
        "artist": "Björk",
        "song": "Hunter",
        "album": "Homogenic",
        "label": "One Little Indian",
    }


def test_parse_returns_none_without_track():
    assert recognizer.parse({}) is None
    assert recognizer.parse(None) is None
    assert recognizer.parse({"track": {}}) is None


def test_run_songrec_parses_stdout_json(songrec_found):
    completed = CompletedProcess(
        args=["songrec"],
        returncode=0,
        stdout=json.dumps(SHAZAM_RESPONSE),
        stderr="",
    )
    with patch.object(recognizer.subprocess, "run", return_value=completed) as run:
        result = recognizer.run_songrec("/tmp/clip.wav")
    assert result == SHAZAM_RESPONSE
    cmd = run.call_args.args[0]
    assert cmd[-1] == "/tmp/clip.wav"
    assert cmd[:-1] == recognizer.shlex.split(recognizer.SONGREC_CMD)


def test_run_songrec_supports_path_placeholder(monkeypatch, songrec_found):
    monkeypatch.setattr(recognizer, "SONGREC_CMD", "songrec @@ {path} @@")
    completed = CompletedProcess(
        args=["songrec"],
        returncode=0,
        stdout=json.dumps(SHAZAM_RESPONSE),
        stderr="",
    )
    with patch.object(recognizer.subprocess, "run", return_value=completed) as run:
        result = recognizer.run_songrec("/tmp/clip.wav")
    assert result == SHAZAM_RESPONSE
    assert run.call_args.args[0] == ["songrec", "@@", "/tmp/clip.wav", "@@"]


def test_run_songrec_no_match_returns_none(songrec_found):
    completed = CompletedProcess(
        args=["songrec"], returncode=1, stdout="", stderr="no match"
    )
    with patch.object(recognizer.subprocess, "run", return_value=completed):
        assert recognizer.run_songrec("/tmp/clip.wav") is None


def test_run_songrec_rejects_non_json(songrec_found):
    completed = CompletedProcess(
        args=["songrec"], returncode=0, stdout="not json", stderr=""
    )
    with patch.object(recognizer.subprocess, "run", return_value=completed):
        with pytest.raises(RuntimeError, match="not JSON"):
            recognizer.run_songrec("/tmp/clip.wav")


def test_run_songrec_raises_when_binary_missing(monkeypatch):
    monkeypatch.setattr(recognizer, "resolve_songrec_binary", lambda name: None)
    with pytest.raises(RuntimeError, match="songrec command not found"):
        recognizer.run_songrec("/tmp/clip.wav")


def test_resolve_songrec_binary_absolute_path(tmp_path):
    exe = tmp_path / "songrec"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    assert recognizer.resolve_songrec_binary(str(exe)) == str(exe)
    assert recognizer.resolve_songrec_binary(str(tmp_path / "nope")) is None


def test_resolve_songrec_binary_from_path(monkeypatch):
    monkeypatch.setattr(recognizer.shutil, "which", lambda _: "/opt/bin/songrec")
    assert recognizer.resolve_songrec_binary("songrec") == "/opt/bin/songrec"


def test_resolve_songrec_binary_from_interpreter_dir(monkeypatch, tmp_path):
    """Same-venv installs: the script sits next to python, not on PATH."""
    monkeypatch.setattr(recognizer.shutil, "which", lambda _: None)
    monkeypatch.setattr(recognizer.sys, "executable", str(tmp_path / "python"))
    exe = tmp_path / "songrec-audio-file-to-recognized-song"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    assert recognizer.resolve_songrec_binary(exe.name) == str(exe)


def test_resolve_songrec_binary_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(recognizer.shutil, "which", lambda _: None)
    monkeypatch.setattr(recognizer.sys, "executable", str(tmp_path / "python"))
    assert recognizer.resolve_songrec_binary("songrec") is None


def test_check_songrec_exits_when_missing(monkeypatch, capsys):
    monkeypatch.setattr(recognizer, "resolve_songrec_binary", lambda _: None)
    with pytest.raises(SystemExit):
        recognizer.check_songrec()
    assert "songrec command not found" in capsys.readouterr().err


def test_check_songrec_exits_when_empty(monkeypatch, capsys):
    monkeypatch.setattr(recognizer, "SONGREC_CMD", "   ")
    with pytest.raises(SystemExit):
        recognizer.check_songrec()
    assert "WXDU_SONGREC_CMD is empty" in capsys.readouterr().err


def test_check_songrec_passes_when_command_runs(monkeypatch):
    """Existence plus a successful launch is enough; the exit code is ignored."""
    monkeypatch.setattr(recognizer, "resolve_songrec_binary", lambda _: "/x/songrec")
    monkeypatch.setattr(
        recognizer.subprocess,
        "run",
        lambda *a, **k: CompletedProcess(args=[], returncode=0),
    )
    recognizer.check_songrec()  # must not raise SystemExit


def test_check_songrec_exits_when_execution_fails(monkeypatch, capsys):
    """A moved venv leaves a shebang pointing at a missing interpreter."""
    monkeypatch.setattr(recognizer, "resolve_songrec_binary", lambda _: "/x/songrec")

    def broken(*a, **k):
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(recognizer.subprocess, "run", broken)
    with pytest.raises(SystemExit):
        recognizer.check_songrec()
    assert "shebang interpreter" in capsys.readouterr().err


def test_check_songrec_exits_when_execution_times_out(monkeypatch, capsys):
    monkeypatch.setattr(recognizer, "resolve_songrec_binary", lambda _: "/x/songrec")

    def hung(*a, **k):
        raise recognizer.subprocess.TimeoutExpired(cmd="songrec", timeout=15)

    monkeypatch.setattr(recognizer.subprocess, "run", hung)
    with pytest.raises(SystemExit):
        recognizer.check_songrec()
    assert "did not respond" in capsys.readouterr().err


def test_run_songrec_reports_broken_shebang(songrec_found, monkeypatch):
    """Same moved-venv failure, seen from the run path rather than the check."""

    def broken(*a, **k):
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(recognizer.subprocess, "run", broken)
    with pytest.raises(RuntimeError, match="shebang interpreter"):
        recognizer.run_songrec("/tmp/clip.wav")


def test_recognize_closes_the_client():
    """The client owns an aiohttp session; it must be closed each cycle."""

    class FakeShazam:
        def __init__(self):
            self.closed = False

        async def recognize(self, path):
            return SHAZAM_RESPONSE

        async def close(self):
            self.closed = True

    fake = FakeShazam()
    with patch.object(recognizer, "Shazam", return_value=fake):
        result = asyncio.run(recognizer._recognize("clip.wav"))
    assert result == SHAZAM_RESPONSE
    assert fake.closed


def test_recognize_closes_the_client_on_error():
    class FakeShazam:
        def __init__(self):
            self.closed = False

        async def recognize(self, path):
            raise RuntimeError("boom")

        async def close(self):
            self.closed = True

    fake = FakeShazam()
    with patch.object(recognizer, "Shazam", return_value=fake):
        with pytest.raises(RuntimeError, match="boom"):
            asyncio.run(recognizer._recognize("clip.wav"))
    assert fake.closed


def test_identify_once_shazamio_only():
    with (
        patch.object(recognizer, "capture"),
        patch.object(
            recognizer, "_recognize", new=AsyncMock(return_value=SHAZAM_RESPONSE)
        ),
        patch.object(recognizer, "run_songrec") as songrec,
    ):
        results = recognizer.identify_once(6, engine="shazamio")
    assert results == {"shazamio": recognizer.parse(SHAZAM_RESPONSE)}
    songrec.assert_not_called()


def test_identify_once_songrec_only():
    with (
        patch.object(recognizer, "capture"),
        patch.object(recognizer, "_recognize") as shazam,
        patch.object(recognizer, "run_songrec", return_value=SHAZAM_RESPONSE),
    ):
        results = recognizer.identify_once(6, engine="songrec")
    assert results == {"songrec": recognizer.parse(SHAZAM_RESPONSE)}
    shazam.assert_not_called()


def test_identify_once_both_uses_delay_and_keeps_both_results():
    with (
        patch.object(recognizer, "capture"),
        patch.object(
            recognizer, "_recognize", new=AsyncMock(return_value=SHAZAM_RESPONSE)
        ),
        patch.object(recognizer, "run_songrec", return_value=SHAZAM_RESPONSE),
        patch.object(recognizer.time, "sleep") as sleep,
    ):
        results = recognizer.identify_once(6, engine="both")
    assert results == {
        "shazamio": recognizer.parse(SHAZAM_RESPONSE),
        "songrec": recognizer.parse(SHAZAM_RESPONSE),
    }
    sleep.assert_called_once_with(recognizer.BOTH_DELAY)


def test_identify_once_both_songrec_failure_keeps_shazamio():
    with (
        patch.object(recognizer, "capture"),
        patch.object(
            recognizer, "_recognize", new=AsyncMock(return_value=SHAZAM_RESPONSE)
        ),
        patch.object(recognizer, "run_songrec", side_effect=RuntimeError("boom")),
        patch.object(recognizer.time, "sleep"),
    ):
        results = recognizer.identify_once(6, engine="both")
    assert results["shazamio"] == recognizer.parse(SHAZAM_RESPONSE)
    assert results["songrec_error"] == "boom"
