"""Structured record of one GUI startup.

Startup is a long sequence of optional extensions. Previously a non-fatal
extension failure was only printed to stderr (lost in the packaged build), so
the app quietly ran with features missing and later failed somewhere unrelated.

This module records:

* every startup stage with its elapsed time (fed by
  ``crash_diagnostics.mark_startup_stage``);
* every *degraded* component: an optional extension that failed to install or
  a renderer fallback, with the exception type and message.

``finish()`` writes ``logs/diagnostics/last-startup.json`` and logs a summary.
The GUI can then show one non-blocking note when something degraded.

Standard library only; it never raises.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_REPORT_NAME = "last-startup.json"
_log = logging.getLogger("startup")
_lock = threading.Lock()
_started = time.monotonic()
_started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
_stages: list[dict[str, Any]] = []
_degraded: list[dict[str, Any]] = []
_finished = False


def _elapsed_ms() -> int:
    return int((time.monotonic() - _started) * 1000)


def record_stage(stage: str) -> None:
    with _lock:
        _stages.append({"stage": str(stage or "unknown")[:160], "at_ms": _elapsed_ms()})


def record_degraded(component: str, error: BaseException | str, *, impact: str = "") -> None:
    """Register a non-fatal failure that leaves part of the app unavailable."""

    if isinstance(error, BaseException):
        kind = type(error).__name__
        message = str(error)
        trace = "".join(traceback.format_exception(type(error), error, error.__traceback__))[-4000:]
    else:
        kind = "Degraded"
        message = str(error)
        trace = ""
    entry = {
        "component": str(component)[:120],
        "error_type": kind[:120],
        "message": message[:1000],
        "impact": str(impact)[:240],
        "at_ms": _elapsed_ms(),
    }
    with _lock:
        _degraded.append(entry)
    _log.warning(
        "degraded component=%s type=%s message=%s%s",
        entry["component"],
        entry["error_type"],
        entry["message"],
        ("\n" + trace) if trace else "",
    )


def degraded_components() -> list[dict[str, Any]]:
    with _lock:
        return [dict(item) for item in _degraded]


def _report_path() -> Path:
    from app.runtime_paths import runtime_root

    return runtime_root() / "logs" / "diagnostics" / _REPORT_NAME


def finish(*, path: Path | None = None) -> dict[str, Any]:
    """Persist the startup report once and return it."""

    global _finished
    with _lock:
        payload = {
            "schema": 1,
            "started_at": _started_at,
            "total_ms": _elapsed_ms(),
            "pid": os.getpid(),
            "stages": list(_stages),
            "degraded": [dict(item) for item in _degraded],
        }
        already = _finished
        _finished = True
    if already:
        return payload
    try:
        target = path if path is not None else _report_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, target)
    except OSError as exc:
        _log.warning("could not write startup report: %s", exc)
    slow = sorted(
        (
            (later["at_ms"] - earlier["at_ms"], earlier["stage"])
            for earlier, later in zip(payload["stages"], payload["stages"][1:])
        ),
        reverse=True,
    )[:3]
    _log.info(
        "startup finished total_ms=%s degraded=%s slowest=%s",
        payload["total_ms"],
        [item["component"] for item in payload["degraded"]],
        [f"{stage}:{ms}ms" for ms, stage in slow],
    )
    return payload


def degraded_summary_line() -> str:
    """One short user-facing line, or "" when nothing degraded."""

    items = degraded_components()
    if not items:
        return ""
    names = "、".join(dict.fromkeys(item["component"] for item in items))
    return (
        f"[启动提示] 以下附加功能未能加载：{names}。核心上架功能不受影响；"
        "详情已写入 logs/diagnostics/last-startup.json。"
    )


def _reset_for_tests() -> None:
    global _started, _finished
    with _lock:
        _stages.clear()
        _degraded.clear()
        _started = time.monotonic()
        _finished = False


__all__ = [
    "degraded_components",
    "degraded_summary_line",
    "finish",
    "record_degraded",
    "record_stage",
]
