from __future__ import annotations

import json

import pytest

from app import startup_report


@pytest.fixture(autouse=True)
def _reset_report():
    startup_report._reset_for_tests()
    yield
    startup_report._reset_for_tests()


def test_finish_persists_stages_and_degraded_components(tmp_path) -> None:
    startup_report.record_stage("qt_import")
    startup_report.record_stage("running")
    try:
        raise RuntimeError("Batch workspace is unavailable")
    except RuntimeError as exc:
        startup_report.record_degraded("批量自动执行", exc, impact="不可用")

    target = tmp_path / "last-startup.json"
    payload = startup_report.finish(path=target)

    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved == payload
    assert [stage["stage"] for stage in saved["stages"]] == ["qt_import", "running"]
    assert saved["degraded"][0]["component"] == "批量自动执行"
    assert saved["degraded"][0]["error_type"] == "RuntimeError"
    assert "Batch workspace is unavailable" in saved["degraded"][0]["message"]


def test_summary_line_only_when_something_degraded() -> None:
    assert startup_report.degraded_summary_line() == ""
    startup_report.record_degraded("Qt Quick 界面", "QQmlComponent: Component is not ready")
    startup_report.record_degraded("Qt Quick 界面", "second failure same component")
    line = startup_report.degraded_summary_line()
    assert line.count("Qt Quick 界面") == 1
    assert "核心上架功能不受影响" in line


def test_finish_is_written_once(tmp_path) -> None:
    target = tmp_path / "last-startup.json"
    startup_report.finish(path=target)
    target.unlink()
    startup_report.finish(path=target)
    assert not target.exists()


def test_crash_diagnostics_stages_feed_the_startup_report(tmp_path, monkeypatch) -> None:
    from app import crash_diagnostics

    # No active crash session is needed for the timing record.
    crash_diagnostics.mark_startup_stage("renderer_setup")
    assert [stage["stage"] for stage in startup_report.finish(path=tmp_path / "r.json")["stages"]] == [
        "renderer_setup"
    ]


def test_optional_gui_extension_failure_is_reported_not_just_printed() -> None:
    pytest.importorskip("PySide6")
    import gui

    try:
        raise ImportError("missing optional module")
    except ImportError as exc:
        gui._report_degraded("Agent 工作台", exc)
    assert [item["component"] for item in startup_report.degraded_components()] == ["Agent 工作台"]


def test_crash_payload_survives_recursion_error() -> None:
    import sys

    from app.crash_diagnostics import _exception_payload

    def recurse(depth: int = 0) -> int:
        return recurse(depth + 1)

    try:
        recurse()
    except RecursionError:
        exc_type, exc, tb = sys.exc_info()
    payload = _exception_payload(exc_type, exc, tb)
    assert payload["type"] == "RecursionError"
    assert "recurse" in payload["traceback"]
