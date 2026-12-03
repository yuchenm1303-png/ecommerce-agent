"""Single real execution runs makro_execute_listing.py directly.

The mandatory Product Photos gate must therefore be part of that module, not
only installed by the Batch host (makro_execute_owned).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PROBE = r"""
import runpy, sys
namespace = runpy.run_path("makro_execute_listing.py", run_name="not_main")
print("GUARDED", bool(namespace.get("_photo_acceptance_guards_installed")))
outcome = namespace["_execution_outcome"]
print("WRAPPED", outcome.__name__)
"""


def test_direct_executor_script_installs_photo_gate() -> None:
    result = subprocess.run(
        [sys.executable, "-c", PROBE],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert "GUARDED True" in result.stdout, result.stderr[-2000:]
    assert "WRAPPED guarded_outcome" in result.stdout


def test_direct_import_installs_photo_gate_without_owned_host() -> None:
    import importlib

    sys.modules.pop("makro_execute_listing", None)
    module = importlib.import_module("makro_execute_listing")
    assert module._photo_acceptance_guards_installed is True
    assert module._execution_outcome.__name__ == "guarded_outcome"
