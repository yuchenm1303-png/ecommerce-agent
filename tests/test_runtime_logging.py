from __future__ import annotations

import logging
import os
import sys
import time

import pytest

from app import runtime_logging


@pytest.fixture(autouse=True)
def _reset_logging_state(monkeypatch):
    runtime_logging._reset_for_tests()
    yield
    runtime_logging._reset_for_tests()


def test_windowed_build_streams_are_persisted_to_session_log(tmp_path, monkeypatch) -> None:
    # PyInstaller console=False starts Python with no standard streams.
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    path = runtime_logging.install_process_log("gui", directory=tmp_path)

    assert path is not None and path.parent == tmp_path
    print("[agent-workspace] install skipped: boom", file=sys.stderr)
    print("plain stdout line")
    logging.getLogger("startup").warning("degraded component=x")
    sys.stderr.flush()

    text = path.read_text(encoding="utf-8")
    assert "[stderr] [agent-workspace] install skipped: boom" in text
    assert "[stdout] plain stdout line" in text
    assert "WARNING startup: degraded component=x" in text
    assert "session log opened" in text


def test_real_console_streams_are_left_untouched(tmp_path, monkeypatch) -> None:
    sentinel_out, sentinel_err = sys.stdout, sys.stderr
    runtime_logging.install_process_log("gui", directory=tmp_path)
    assert sys.stdout is sentinel_out
    assert sys.stderr is sentinel_err


def test_partial_writes_are_joined_into_one_timestamped_line(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "stderr", None)
    path = runtime_logging.install_process_log("gui", directory=tmp_path)
    sys.stderr.write("first half ")
    sys.stderr.write("second half\n")
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if "[stderr]" in line]
    assert len(lines) == 1
    assert lines[0].endswith("[stderr] first half second half")


def test_install_is_idempotent(tmp_path) -> None:
    first = runtime_logging.install_process_log("gui", directory=tmp_path)
    second = runtime_logging.install_process_log("gui", directory=tmp_path)
    assert first == second == runtime_logging.current_log_path()


def test_old_sessions_are_pruned(tmp_path) -> None:
    for index in range(30):
        stale = tmp_path / f"gui-old-{index:02d}.log"
        stale.write_text("x", encoding="utf-8")
        past = time.time() - 1000 + index
        os.utime(stale, (past, past))
    (tmp_path / "worker-keep.log").write_text("other prefix", encoding="utf-8")

    runtime_logging.install_process_log("gui", directory=tmp_path)

    assert len(list(tmp_path.glob("gui-*.log"))) == 20
    assert (tmp_path / "worker-keep.log").exists()
    # The newest stale sessions survive; the oldest are removed.
    assert (tmp_path / "gui-old-29.log").exists()
    assert not (tmp_path / "gui-old-00.log").exists()


def test_http_client_request_logging_is_suppressed(tmp_path) -> None:
    path = runtime_logging.install_process_log("gui", directory=tmp_path)
    logging.getLogger("httpx").info('HTTP Request: POST https://example.invalid/?key=secret "200 OK"')
    assert "secret" not in path.read_text(encoding="utf-8")


def test_unwritable_directory_returns_none_instead_of_raising(tmp_path) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file in the way", encoding="utf-8")
    assert runtime_logging.install_process_log("gui", directory=blocker / "logs") is None


def test_qt_warnings_including_qml_errors_reach_the_log(tmp_path) -> None:
    pytest.importorskip("PySide6")
    from PySide6.QtCore import qInstallMessageHandler, qWarning

    path = runtime_logging.install_process_log("gui", directory=tmp_path)
    try:
        assert runtime_logging.install_qt_message_handler() is True
        qWarning("QQmlComponent: Component is not ready")
        text = path.read_text(encoding="utf-8")
        assert "WARNING qt: QQmlComponent: Component is not ready" in text
    finally:
        qInstallMessageHandler(None)
