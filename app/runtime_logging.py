"""Persist process output so field failures are diagnosable.

The packaged Windows GUI is built with ``console=False``. In that mode Python
starts with ``sys.stdout`` and ``sys.stderr`` set to ``None``: every
``print(..., file=sys.stderr)`` diagnostic (extension install failures, Quick
scene fallbacks, recovered errors) silently disappears on the user's machine.

``install_process_log`` gives the process one session log file under
``runtime_root()/logs/app`` and routes three sources into it:

* missing (``None``) standard streams; real console streams are kept as-is;
* the stdlib ``logging`` root logger;
* Qt's own warning/critical messages (QML load errors live there), via
  ``install_qt_message_handler`` once PySide6 is importable.

This module depends only on the standard library and never raises: logging
setup must not become a new startup failure mode.
"""

from __future__ import annotations

import io
import logging
import os
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

_KEEP_SESSIONS = 20
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

_lock = threading.Lock()
_log_path: Path | None = None
_log_stream: TextIO | None = None
_qt_handler_installed = False


def _log_dir() -> Path:
    from app.runtime_paths import runtime_root

    return runtime_root() / "logs" / "app"


def _prune(directory: Path, prefix: str, keep: int) -> None:
    try:
        sessions = sorted(
            directory.glob(f"{prefix}-*.log"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    for stale in sessions[keep:]:
        try:
            stale.unlink()
        except OSError:
            continue


class _TimestampedStream(io.TextIOBase):
    """Line-oriented text sink that prefixes each completed line with a timestamp.

    ``print`` writes a message and its newline as separate calls, so partial
    lines are buffered until a newline arrives.
    """

    def __init__(self, target: TextIO, label: str) -> None:
        super().__init__()
        self._target = target
        self._label = label
        self._pending = ""
        self._guard = threading.Lock()

    def writable(self) -> bool:  # noqa: D401 - io protocol
        return True

    def write(self, text: str) -> int:
        if not isinstance(text, str):
            text = str(text)
        with self._guard:
            self._pending += text
            while "\n" in self._pending:
                line, self._pending = self._pending.split("\n", 1)
                self._emit(line)
        return len(text)

    def flush(self) -> None:
        with self._guard:
            if self._pending:
                self._emit(self._pending)
                self._pending = ""
            try:
                self._target.flush()
            except (OSError, ValueError):
                pass

    def _emit(self, line: str) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            self._target.write(f"{stamp} {self._label} {line}\n")
            self._target.flush()
        except (OSError, ValueError):
            pass

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return "utf-8"


def install_process_log(name: str = "gui", *, directory: Path | None = None) -> Path | None:
    """Open this process's session log and attach missing streams to it.

    Returns the log path, or ``None`` if the log could not be opened. Calling it
    again returns the already-open path.
    """

    global _log_path, _log_stream
    with _lock:
        if _log_path is not None:
            return _log_path
        try:
            target_dir = directory if directory is not None else _log_dir()
            target_dir.mkdir(parents=True, exist_ok=True)
            _prune(target_dir, name, _KEEP_SESSIONS - 1)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            path = target_dir / f"{name}-{stamp}-{os.getpid()}.log"
            stream = path.open("a", encoding="utf-8", errors="replace", buffering=1)
        except OSError:
            return None

        _log_path = path
        _log_stream = stream

        if sys.stdout is None:
            sys.stdout = _TimestampedStream(stream, "[stdout]")
        if sys.stderr is None:
            sys.stderr = _TimestampedStream(stream, "[stderr]")

        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        root = logging.getLogger()
        root.addHandler(handler)
        if root.level == logging.NOTSET or root.level > logging.INFO:
            root.setLevel(logging.INFO)
        # HTTP client libraries log every request URL at INFO; keep only problems.
        for noisy in ("httpx", "httpcore", "openai", "urllib3", "asyncio"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

        logging.getLogger("runtime").info(
            "session log opened pid=%s frozen=%s executable=%s cwd=%s",
            os.getpid(),
            bool(getattr(sys, "frozen", False)),
            sys.executable,
            os.getcwd(),
        )
        return path


def current_log_path() -> Path | None:
    return _log_path


def install_qt_message_handler() -> bool:
    """Route Qt warnings (including QML component errors) into ``logging``."""

    global _qt_handler_installed
    if _qt_handler_installed:
        return True
    try:
        from PySide6.QtCore import QtMsgType, qInstallMessageHandler
    except Exception:
        return False

    qt_logger = logging.getLogger("qt")
    levels = {
        QtMsgType.QtDebugMsg: logging.DEBUG,
        QtMsgType.QtInfoMsg: logging.INFO,
        QtMsgType.QtWarningMsg: logging.WARNING,
        QtMsgType.QtCriticalMsg: logging.ERROR,
        QtMsgType.QtFatalMsg: logging.CRITICAL,
    }

    def handler(mode: Any, context: Any, message: str) -> None:
        try:
            where = ""
            file_name = getattr(context, "file", None)
            if file_name:
                where = f" ({file_name}:{getattr(context, 'line', 0)})"
            qt_logger.log(levels.get(mode, logging.WARNING), "%s%s", message, where)
        except Exception:
            pass

    try:
        qInstallMessageHandler(handler)
    except Exception:
        return False
    _qt_handler_installed = True
    return True


def _reset_for_tests() -> None:
    """Close the session log and restore module state (tests only)."""

    global _log_path, _log_stream, _qt_handler_installed
    with _lock:
        root = logging.getLogger()
        for handler in list(root.handlers):
            if isinstance(handler, logging.StreamHandler) and handler.stream is _log_stream:
                root.removeHandler(handler)
        if _log_stream is not None:
            try:
                _log_stream.close()
            except OSError:
                pass
        _log_path = None
        _log_stream = None
        _qt_handler_installed = False


__all__ = ["current_log_path", "install_process_log", "install_qt_message_handler"]
