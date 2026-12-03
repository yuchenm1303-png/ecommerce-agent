"""Start the real GUI entrypoint on a brand-new data directory.

This is the "new computer" scenario: no persisted accounts, batches or caches.
Most GUI tests only read source text; this one runs ``run_local_gui.py`` for
real (Qt offscreen) and fails if startup crashes, e.g. the batch account-lane
recursion that killed startup on an empty profile.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STARTUP_TIMEOUT_S = 90


def test_gui_starts_on_fresh_data_directory(tmp_path: Path) -> None:
    pytest.importorskip("PySide6")
    data_dir = tmp_path / "fresh-profile"
    env = {
        **os.environ,
        "ECOMMERCE_AGENT_DATA_DIR": str(data_dir),
        "ECOMMERCE_AGENT_DISABLE_UPDATE_CHECK": "1",
        "PYTHONFAULTHANDLER": "1",
    }
    if sys.platform == "win32":
        # The native window shell embeds Win32 HWNDs (SetParent); the offscreen
        # platform has none, so Windows must use its real platform plugin.
        env.pop("QT_QPA_PLATFORM", None)
    else:
        env["QT_QPA_PLATFORM"] = "offscreen"
    output = tmp_path / "gui-output.txt"
    report = data_dir / "logs" / "diagnostics" / "last-startup.json"

    with output.open("w", encoding="utf-8") as sink:
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "run_local_gui.py")],
            cwd=str(ROOT),
            env=env,
            stdout=sink,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + STARTUP_TIMEOUT_S
            while time.monotonic() < deadline and process.poll() is None and not report.exists():
                time.sleep(0.25)
            exit_code = process.poll()
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=30)

    console = output.read_text(encoding="utf-8", errors="replace")
    assert exit_code is None, f"GUI exited during startup with {exit_code}:\n{console[-4000:]}"
    assert report.exists(), f"startup did not finish within {STARTUP_TIMEOUT_S}s:\n{console[-4000:]}"

    payload = json.loads(report.read_text(encoding="utf-8"))
    stages = [item["stage"] for item in payload["stages"]]
    assert "running" in stages
    assert "RecursionError" not in console
    assert "Error in sys.excepthook" not in console

    session_logs = list((data_dir / "logs" / "app").glob("gui-*.log"))
    assert len(session_logs) == 1
    log_text = session_logs[0].read_text(encoding="utf-8", errors="replace")
    assert "session log opened" in log_text
    assert "startup finished" in log_text
    assert "CRITICAL crash" not in log_text
