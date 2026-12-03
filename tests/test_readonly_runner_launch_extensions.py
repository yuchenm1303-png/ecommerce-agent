"""Single launch hooks replace the former _start_mode / runner.start rebindings."""

from __future__ import annotations

import os

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gui.readonly_runner import ReadOnlyRunner  # noqa: E402


def test_hooks_order_and_child_only_env(tmp_path, monkeypatch) -> None:
    runner = ReadOnlyRunner(tmp_path)
    calls: list[tuple] = []

    def core(config, *, mode="full", env=None):
        calls.append(("core", config, mode, dict(env or {})))

    runner._start_core = core
    for name in ("A", "B"):
        runner.register_launch_extension(
            name,
            configure=lambda _r, cfg, _m, n=name: calls.append(("configure", n)) or f"{cfg}+{n}",
            env=lambda _r, _c, _m, env, n=name: env.__setitem__(f"K_{n}", n),
            after_start=lambda _r, _c, _m, n=name: calls.append(("after", n)),
        )
    monkeypatch.delenv("K_A", raising=False)

    runner.start("cfg", mode="step1")

    assert calls == [
        ("configure", "B"),
        ("configure", "A"),
        ("core", "cfg+B+A", "step1", {"K_A": "A", "K_B": "B"}),
        ("after", "A"),
        ("after", "B"),
    ]
    assert "K_A" not in os.environ
    assert runner.launch_extension_names() == ["A", "B"]
    with pytest.raises(ValueError):
        runner.register_launch_extension("A")
