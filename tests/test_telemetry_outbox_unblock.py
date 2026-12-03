from __future__ import annotations

import json

import pytest

pytest.importorskip("PySide6")

from gui.telemetry_delivery import _permanent_rejection
from gui.telemetry_outbox import DurableTelemetryOutbox
from gui.usage_telemetry import _AUDIT_BYTE_BUDGET, _audit_bytes, _bounded_audit


@pytest.mark.parametrize(
    ("status", "body", "attempts", "expected"),
    [
        (400, {"error": "invalid_task_audit_contract"}, 0, True),
        (413, {"error": "task_audit_too_large"}, 0, True),
        (403, {"error": "task_audit_owner_mismatch"}, 0, True),
        (409, {"error": "task_audit_not_ready"}, 0, False),
        (409, {"error": "task_audit_not_ready"}, 19, True),
        (403, {"error": "not_authorized"}, 50, False),
        (401, {"error": "invalid_telemetry_token"}, 50, False),
        (503, {"error": "task_audit_create_failed"}, 50, False),
    ],
)
def test_only_permanent_rejections_leave_the_queue(status, body, attempts, expected) -> None:
    assert _permanent_rejection(status, body, attempts) is expected


def test_quarantined_head_no_longer_blocks_the_fifo(tmp_path) -> None:
    outbox = DurableTelemetryOutbox(tmp_path)
    outbox.enqueue({"action": "task_audit", "audit": {"id": "poison"}})
    outbox.enqueue({"action": "event", "event_type": "listing_prepare"})
    head = outbox.peek()
    assert head is not None and head.request["audit"]["id"] == "poison"

    kept = outbox.quarantine(head, "http=413")

    assert kept is not None and kept.parent.name == "rejected"
    assert json.loads(kept.read_text(encoding="utf-8"))["last_error"] == "http=413"
    nxt = outbox.peek()
    assert nxt is not None and nxt.request["action"] == "event"


def test_oversized_audit_is_shrunk_below_server_limit() -> None:
    audit = {
        "id": "x",
        "task_kind": "single",
        "status": "failed",
        "result_data": {f"k{i}": "日志" * 20_000 for i in range(40)},
        "error_text": "e" * 12_000,
    }
    bounded = _bounded_audit(audit)
    assert _audit_bytes(bounded) <= _AUDIT_BYTE_BUDGET
    assert bounded["id"] == "x" and bounded["status"] == "failed"
