"""Atomic file writes that survive Windows file locking.

Write to a unique temporary file in the same directory, then ``os.replace`` it
over the target, so readers never see a half-written file.

Windows refuses ``os.replace`` with ``PermissionError`` ([WinError 5]/[WinError
32]) while another process briefly holds the target open: antivirus real-time
scanning, cloud-sync clients, or the GUI reading a file a worker is updating.
Previously that surfaced as a "拒绝访问" error. Here the replace is retried
with a short backoff for a bounded time before failing.

Temporary names are unique per call, so concurrent writers of the same file
never clobber each other's temporary file. Standard library only.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

DEFAULT_RETRY_SECONDS = 2.0
_BACKOFF_START = 0.05
_BACKOFF_MAX = 0.4


def replace_with_retry(source: Path, target: Path, *, retry_seconds: float = DEFAULT_RETRY_SECONDS) -> None:
    """``os.replace`` that tolerates transient sharing violations."""

    deadline = time.monotonic() + max(0.0, float(retry_seconds))
    delay = _BACKOFF_START
    while True:
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, _BACKOFF_MAX)


def write_bytes_atomic(
    path: str | Path,
    data: bytes,
    *,
    durable: bool = False,
    retry_seconds: float = DEFAULT_RETRY_SECONDS,
) -> Path:
    """Atomically replace ``path`` with ``data``.

    ``durable`` also fsyncs the temporary file before the replace (use for
    queues/outboxes that must survive power loss).
    """

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:12]}.tmp")
    try:
        with temp.open("wb") as handle:
            handle.write(data)
            if durable:
                handle.flush()
                os.fsync(handle.fileno())
        replace_with_retry(temp, target, retry_seconds=retry_seconds)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
    return target


def write_text_atomic(
    path: str | Path,
    text: str,
    *,
    encoding: str = "utf-8",
    durable: bool = False,
    retry_seconds: float = DEFAULT_RETRY_SECONDS,
) -> Path:
    return write_bytes_atomic(
        path,
        str(text).encode(encoding),
        durable=durable,
        retry_seconds=retry_seconds,
    )


def write_json_atomic(
    path: str | Path,
    payload: Any,
    *,
    indent: int | None = 2,
    sort_keys: bool = False,
    compact: bool = False,
    durable: bool = False,
    retry_seconds: float = DEFAULT_RETRY_SECONDS,
) -> Path:
    """Serialize ``payload`` as UTF-8 JSON (non-ASCII kept) and write atomically.

    ``compact`` produces ``separators=(",", ":")`` without indentation.
    """

    if compact:
        text = json.dumps(payload, ensure_ascii=False, sort_keys=sort_keys, separators=(",", ":"))
    else:
        text = json.dumps(payload, ensure_ascii=False, sort_keys=sort_keys, indent=indent)
    return write_text_atomic(path, text, durable=durable, retry_seconds=retry_seconds)


__all__ = [
    "DEFAULT_RETRY_SECONDS",
    "replace_with_retry",
    "write_bytes_atomic",
    "write_json_atomic",
    "write_text_atomic",
]
