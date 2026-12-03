"""Batch preparation extensions replace nested start_prepare MethodType wrappers.

The runner must reproduce the old nesting exactly: "before" parts ran outermost
wrapper first (reverse install order), the core ran, then "after" parts ran
innermost first (install order).
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app.listing_content_policy import LISTING_INTENT_ENV  # noqa: E402
from gui.batch_runner import BatchController  # noqa: E402


def _controller(tmp_path, log):
    controller = BatchController(tmp_path)
    batch = SimpleNamespace(batch_id="B1", jobs=[SimpleNamespace(job_id="JOB-001")])

    def core(urls, config, *, prepare_concurrency):
        log.append(("core", tuple(urls), prepare_concurrency))
        return batch

    controller._start_prepare_core = core
    return controller, batch


def _register(controller, name, log):
    controller.register_prepare_extension(
        name,
        before=lambda _c, urls, n=name: log.append(("before", n)) or f"ctx-{n}",
        after=lambda _c, batch, ctx, n=name: log.append(("after", n, ctx)),
    )


def test_order_matches_the_former_nested_wrappers(tmp_path) -> None:
    log: list[tuple] = []
    controller, batch = _controller(tmp_path, log)
    for name in ("A", "B", "C"):  # install order
        _register(controller, name, log)

    result = controller.start_prepare(["u1", "u2"], object(), prepare_concurrency=3)

    # Reference: what three nested MethodType wrappers (A innermost) did.
    expected: list[tuple] = []

    def core_ref(urls):
        expected.append(("core", tuple(urls), 3))
        return batch

    def wrap(inner, name):
        def outer(urls):
            expected.append(("before", name))
            out = inner(urls)
            expected.append(("after", name, f"ctx-{name}"))
            return out

        return outer

    chain = core_ref
    for name in ("A", "B", "C"):
        chain = wrap(chain, name)
    chain(["u1", "u2"])

    assert result is batch
    assert log == expected
    assert controller.prepare_extension_names() == ["A", "B", "C"]


def test_skip_extensions_and_duplicate_names(tmp_path) -> None:
    log: list[tuple] = []
    controller, _batch = _controller(tmp_path, log)
    _register(controller, "A", log)
    _register(controller, "B", log)

    controller.start_prepare(["u"], object(), prepare_concurrency=1, skip_extensions={"B"})
    assert [entry for entry in log if entry[0] != "core"] == [("before", "A"), ("after", "A", "ctx-A")]

    with pytest.raises(ValueError):
        _register(controller, "A", log)


def test_core_failure_skips_after_hooks(tmp_path) -> None:
    log: list[tuple] = []
    controller = BatchController(tmp_path)

    def failing_core(urls, config, *, prepare_concurrency):
        raise RuntimeError("Batch 已在运行。")

    controller._start_prepare_core = failing_core
    _register(controller, "A", log)
    with pytest.raises(RuntimeError):
        controller.start_prepare(["u"], object())
    assert log == [("before", "A")]


_PROBE = r"""
import json, os, sys
from PySide6.QtWidgets import QApplication
import run_local_gui

def fake_exec(app):
    for widget in QApplication.topLevelWidgets():
        workspace = getattr(widget, "batch_workspace", None)
        if workspace is not None:
            controller = workspace.controller
            print("PROBE" + json.dumps({
                "extensions": controller.prepare_extension_names(),
                "spawn_extensions": controller.spawn_extension_names(),
                "spawn_rebound": "_spawn" in vars(controller),
                "editor": workspace._batch_url_editor.extension_names(),
                "editor_rebound": sorted(
                    name for name in ("add_row", "set_locked")
                    if name in vars(workspace._batch_url_editor)
                ),
                "start_prepare_rebound": "start_prepare" in vars(controller),
                "core_wrapped": "_start_prepare_core" in vars(controller),
                "execution_extensions": controller.execution_extension_names(),
                "start_execution_rebound": "start_execution" in vars(controller),
                "execution_core_wrapped": "_start_execution_core" in vars(controller),
            }), flush=True)
            os._exit(0)
    os._exit(3)

QApplication.exec = fake_exec
sys.exit(run_local_gui.main())
"""


def test_real_gui_registers_extensions_in_install_order(tmp_path) -> None:
    """Boot the real GUI (subprocess) and inspect the wired controller."""

    import json
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    env = {
        **os.environ,
        "ECOMMERCE_AGENT_DATA_DIR": str(tmp_path / "data"),
        "ECOMMERCE_AGENT_DISABLE_UPDATE_CHECK": "1",
        "PYTHONPATH": str(root),
    }
    if sys.platform != "win32":
        env["QT_QPA_PLATFORM"] = "offscreen"
    result = subprocess.run(
        [sys.executable, "-c", _PROBE],
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    line = next((l for l in result.stdout.splitlines() if l.startswith("PROBE")), "")
    assert line, f"exit={result.returncode}\n{result.stdout[-2000:]}\n{result.stderr[-3000:]}"
    probe = json.loads(line[len("PROBE"):])

    assert probe["extensions"] == [
        "ai_runtime_settings",
        "listing_offer_url_intent",
        "batch_product_files",
        "listing_offer_row_intent",
        "listing_photo_ownership",
        "batch_individual_row_binding",
    ]
    assert probe["spawn_extensions"] == [
        "account_transport_routing",
        "listing_offer_intent",
        "batch_product_files",
        "listing_photo_ownership",
    ]
    assert probe["spawn_rebound"] is False
    assert probe["editor"] == {
        "row_decorators": [
            "listing_offer_intent",
            "batch_sku_spec",
            "batch_product_files",
            "listing_photo_ownership",
            "batch_individual_controls",
        ],
        "lock_listeners": [
            "listing_offer_intent",
            "batch_product_files",
            "batch_individual_controls",
        ],
    }
    assert probe["editor_rebound"] == []
    # start_prepare itself is no longer rebound; the around-wrappers sit on the core.
    assert probe["start_prepare_rebound"] is False
    assert probe["core_wrapped"] is True
    assert probe["execution_extensions"] == ["listing_photo_ownership"]
    assert probe["start_execution_rebound"] is False
    assert probe["execution_core_wrapped"] is True


def test_spawn_extensions_run_outermost_first_and_env_is_child_only(tmp_path, monkeypatch) -> None:
    controller = BatchController(tmp_path)
    started: list[tuple] = []
    controller._spawn_core = lambda job_id, stage, argv, env=None: started.append(
        (job_id, stage, list(argv), dict(env or {}))
    )
    order: list[str] = []

    def transport(_c, request):
        order.append("transport")
        request.argv.append("--cdp-port=17001")

    def intent(_c, request):
        order.append("intent")
        request.env[LISTING_INTENT_ENV] = "Black"

    def photos(_c, request):
        order.append("photos")
        request.argv.append("--upload-image=a.jpg")

    for name, hook in (("transport", transport), ("intent", intent), ("photos", photos)):
        controller.register_spawn_extension(name, hook)

    monkeypatch.delenv(LISTING_INTENT_ENV, raising=False)
    controller._spawn("JOB-001", "execute", ["makro_execute_listing.py"])

    assert order == ["photos", "intent", "transport"]  # last installed wrapper ran first
    assert started == [
        (
            "JOB-001",
            "execute",
            ["makro_execute_listing.py", "--upload-image=a.jpg", "--cdp-port=17001"],
            {LISTING_INTENT_ENV: "Black"},
        )
    ]
    assert LISTING_INTENT_ENV not in os.environ


def test_url_editor_runs_row_decorators_and_lock_listeners_in_order(qtbot=None) -> None:
    from PySide6.QtWidgets import QApplication

    from gui.batch_url_editor import BatchUrlEditor

    QApplication.instance() or QApplication([])
    editor = BatchUrlEditor()
    calls: list[tuple] = []
    existing = list(editor.rows)

    editor.register_row_decorator("a", lambda row: calls.append(("a", row)))
    editor.register_row_decorator("b", lambda row: calls.append(("b", row)), apply_existing=False)
    editor.register_lock_listener("a", lambda ed, locked: calls.append(("lock-a", locked)))
    editor.register_lock_listener("b", lambda ed, locked: calls.append(("lock-b", locked)))
    assert calls == [("a", row) for row in existing]

    calls.clear()
    row = editor.add_row("https://supplier.example/item/1")
    editor.set_locked(True)
    assert calls == [("a", row), ("b", row), ("lock-a", True), ("lock-b", True)]
    with pytest.raises(ValueError):
        editor.register_row_decorator("a", lambda row: None)


def test_execution_extensions_run_before_core_in_reverse_order(tmp_path) -> None:
    controller = BatchController(tmp_path)
    calls: list[object] = []
    controller._start_execution_core = lambda **kwargs: calls.append(("core", kwargs))
    controller.register_execution_extension("A", lambda _c: calls.append("A"))
    controller.register_execution_extension("B", lambda _c: calls.append("B"))

    controller.start_execution(allow_save=True, upload_images=False, execute_concurrency=2)

    assert calls == [
        "B",
        "A",
        ("core", {"allow_save": True, "upload_images": False, "execute_concurrency": 2}),
    ]
    with pytest.raises(ValueError):
        controller.register_execution_extension("A", lambda _c: None)
