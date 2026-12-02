from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from gui.diagnostic_bundle import build_diagnostic_bundle  # noqa: E402


def _seed_runtime(root: Path) -> None:
    (root / "logs" / "app").mkdir(parents=True)
    (root / "logs" / "diagnostics").mkdir(parents=True)
    (root / "logs" / "app" / "gui-20261202-1.log").write_text(
        "INFO start\n"
        "ERROR call failed Authorization: Bearer sk-live-abcdefghijklmnop\n"
        "GET https://api.example.invalid/v1?api_key=SECRET123&q=fan\n",
        encoding="utf-8",
    )
    (root / "logs" / "diagnostics" / "last-startup.json").write_text(
        json.dumps({"degraded": [{"component": "Qt Quick 界面"}]}), encoding="utf-8"
    )
    (root / "logs" / "diagnostics" / "native-abc.log").write_text("Fatal Python error", encoding="utf-8")
    run = root / "logs" / "ai-resolver" / "run-1"
    run.mkdir(parents=True)
    (run / "run-manifest.json").write_text(json.dumps({"total_model_calls": 5}), encoding="utf-8")
    (run / "Product-Photos-final.png").write_bytes(b"\x89PNG not to be shipped")
    cache = root / "logs" / "semantic-cache" / "x"
    cache.mkdir(parents=True)
    (cache / "run-manifest.json").write_text("{}", encoding="utf-8")
    profile = root / "browser_profiles" / "makro-edge" / "Default"
    profile.mkdir(parents=True)
    (profile / "Cookies").write_bytes(b"session cookie")


def test_bundle_contains_redacted_text_artifacts_only(tmp_path: Path) -> None:
    runtime = tmp_path / "data"
    _seed_runtime(runtime)

    bundle = build_diagnostic_bundle(
        runtime,
        destination_dir=tmp_path / "out",
        note="只读测试未完成\nPermissionError: [WinError 5] 拒绝访问 token=abcdef123456",
    )

    with zipfile.ZipFile(bundle) as archive:
        names = set(archive.namelist())
        contents = {name: archive.read(name).decode("utf-8") for name in names}

    assert "system.json" in names and "MANIFEST.txt" in names
    assert "logs/app/gui-20261202-1.log" in names
    assert "logs/diagnostics/last-startup.json" in names
    assert "logs/diagnostics/native-abc.log" in names
    assert "logs/ai-resolver/run-1/run-manifest.json" in names

    # No images, browser profile data or cache contents.
    assert not any(name.endswith(".png") for name in names)
    assert not any("browser_profiles" in name or "Cookies" in name for name in names)
    assert not any("semantic-cache" in name for name in names)

    log = contents["logs/app/gui-20261202-1.log"]
    assert "sk-live-abcdefghijklmnop" not in log
    assert "SECRET123" not in log
    assert "call failed" in log

    system = json.loads(contents["system.json"])
    assert system["data_dir"] == str(runtime)
    assert "拒绝访问" in system["user_visible_error"]
    assert "abcdef123456" not in system["user_visible_error"]


def test_bundle_works_on_an_empty_data_directory(tmp_path: Path) -> None:
    bundle = build_diagnostic_bundle(tmp_path / "empty", destination_dir=tmp_path / "out")
    with zipfile.ZipFile(bundle) as archive:
        assert {"system.json", "MANIFEST.txt"} <= set(archive.namelist())


def test_large_logs_keep_only_their_tail(tmp_path: Path, monkeypatch) -> None:
    from gui import diagnostic_bundle

    monkeypatch.setattr(diagnostic_bundle, "_MAX_FILE_CHARS", 100)
    runtime = tmp_path / "data"
    (runtime / "logs" / "app").mkdir(parents=True)
    (runtime / "logs" / "app" / "gui-1.log").write_text("old\n" * 500 + "LAST LINE\n", encoding="utf-8")

    bundle = build_diagnostic_bundle(runtime, destination_dir=tmp_path / "out")
    with zipfile.ZipFile(bundle) as archive:
        text = archive.read("logs/app/gui-1.log").decode("utf-8")
    assert text.startswith("[…truncated")
    assert text.rstrip().endswith("LAST LINE")
