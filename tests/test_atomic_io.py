from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

from app import atomic_io


def test_json_write_is_complete_and_leaves_no_temp_files(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "batch.json"
    atomic_io.write_json_atomic(target, {"name": "风扇", "n": 1})
    assert json.loads(target.read_text(encoding="utf-8")) == {"name": "风扇", "n": 1}
    assert "风扇" in target.read_text(encoding="utf-8")  # ensure_ascii=False
    assert [p.name for p in target.parent.iterdir()] == ["batch.json"]


def test_formatting_options_match_previous_helpers(tmp_path: Path) -> None:
    compact = atomic_io.write_json_atomic(tmp_path / "c.json", {"b": 1, "a": 2}, compact=True)
    assert compact.read_text(encoding="utf-8") == '{"b":1,"a":2}'
    ordered = atomic_io.write_json_atomic(tmp_path / "s.json", {"b": 1, "a": 2}, sort_keys=True)
    assert ordered.read_text(encoding="utf-8") == '{\n  "a": 2,\n  "b": 1\n}'


def test_transient_windows_sharing_violation_is_retried(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "batch.json"
    real_replace = os.replace
    failures = {"left": 3}

    def flaky_replace(src, dst):
        if failures["left"] > 0:
            failures["left"] -= 1
            raise PermissionError(13, "[WinError 32] The process cannot access the file")
        return real_replace(src, dst)

    monkeypatch.setattr(atomic_io.os, "replace", flaky_replace)
    atomic_io.write_json_atomic(target, {"ok": True}, retry_seconds=2.0)
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}
    assert failures["left"] == 0
    assert [p.name for p in tmp_path.iterdir()] == ["batch.json"]


def test_persistent_lock_fails_after_bounded_retry_and_cleans_up(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "batch.json"
    target.write_text('{"previous": true}', encoding="utf-8")

    def locked(src, dst):
        raise PermissionError(13, "[WinError 5] 拒绝访问")

    monkeypatch.setattr(atomic_io.os, "replace", locked)
    with pytest.raises(PermissionError):
        atomic_io.write_json_atomic(target, {"new": True}, retry_seconds=0.2)
    # The previous complete file is intact and no temp file is left behind.
    assert json.loads(target.read_text(encoding="utf-8")) == {"previous": True}
    assert [p.name for p in tmp_path.iterdir()] == ["batch.json"]


def test_concurrent_writers_never_produce_a_partial_file(tmp_path: Path) -> None:
    target = tmp_path / "batch.json"
    errors: list[BaseException] = []

    def writer(index: int) -> None:
        try:
            for round_ in range(40):
                atomic_io.write_json_atomic(target, {"writer": index, "round": round_, "pad": "x" * 2000})
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert set(payload) == {"writer", "round", "pad"}
    assert [p.name for p in tmp_path.iterdir()] == ["batch.json"]


def test_bytes_and_durable_mode(tmp_path: Path) -> None:
    target = atomic_io.write_bytes_atomic(tmp_path / "w.jpg", b"\xff\xd8data", durable=True)
    assert target.read_bytes() == b"\xff\xd8data"
