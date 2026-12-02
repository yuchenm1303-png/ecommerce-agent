from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from app.app_branding import apply_qt_application_icon
from app.crash_diagnostics import mark_clean_exit, mark_startup_stage, start_crash_diagnostics
from app.runtime_paths import runtime_root
from app.runtime_paths import is_frozen, is_installed_distribution

os.environ.setdefault("QSG_RENDER_LOOP", "threaded")
_UPDATE_E2E_MARKER_ENV = "ECOMMERCE_AGENT_UPDATE_E2E_MARKER"


def _complete_update_e2e_probe() -> bool:
    """Let release CI prove the newly installed real GUI executable boots.

    This mode is reachable only through an explicit environment variable used by
    the Windows release gate. It runs after Qt has initialized, records the
    actual installed EcommerceAgent.exe/version, then exits before account UI.
    """

    marker_text = str(os.getenv(_UPDATE_E2E_MARKER_ENV, "") or "").strip()
    if not marker_text:
        return False
    if not is_frozen():
        raise RuntimeError("update E2E probe requires a frozen application")

    executable = Path(sys.executable).resolve()
    version_file = executable.parent / "_internal" / "packaging" / "VERSION"
    version = version_file.read_text(encoding="utf-8").strip().lstrip("v")
    marker = Path(marker_text).expanduser().resolve()
    marker.parent.mkdir(parents=True, exist_ok=True)
    temp = marker.with_name(f".{marker.name}.{os.getpid()}.tmp")
    try:
        temp.write_text(
            json.dumps(
                {
                    "started": True,
                    "frozen": True,
                    "executable": str(executable),
                    "version": version,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        os.replace(temp, marker)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
    return True


def _open_session_log(name: str) -> None:
    try:
        from app.runtime_logging import install_process_log

        install_process_log(name)
    except Exception:
        pass


def main() -> int:
    if "--internal-velopack-check" in sys.argv[1:]:
        _open_session_log("update-check")
        from app.velopack_runtime import run_update_check_worker

        return run_update_check_worker()

    # First thing: the packaged GUI has no console, so give stdout/stderr and
    # logging a durable home before anything else can fail.
    _open_session_log("gui")

    try:
        pending_crash = start_crash_diagnostics()
    except Exception:
        pending_crash = None
    mark_startup_stage("qt_import")

    try:
        from PySide6.QtCore import QTimer, Qt
        from PySide6.QtQuick import QQuickWindow
        from PySide6.QtWidgets import (
            QApplication,
            QAbstractScrollArea,
            QLabel,
            QSizePolicy,
            QVBoxLayout,
            QWidget,
        )
    except ImportError:
        mark_clean_exit("missing_qt_dependency")
        print(
            "缺少开发 GUI 依赖 PySide6。\n"
            "请在 ecommerce-agent 当前 Python/venv 中执行：\n"
            "  python -m pip install -r requirements-gui.txt\n",
            file=sys.stderr,
        )
        return 2

    try:
        from app.runtime_logging import install_qt_message_handler

        install_qt_message_handler()
    except Exception:
        pass

    # Qt must exist before any product-facing GUI module graph is imported. This
    # gives Windows a real, paintable process surface immediately after launch
    # instead of making the user wait behind Python imports and network access.
    mark_startup_stage("qt_application")
    app = QApplication(sys.argv)
    app.setApplicationName("ecommerce-agent Listing Studio")
    app.setOrganizationName("ecommerce-agent")
    apply_qt_application_icon(app)
    app.aboutToQuit.connect(lambda: mark_clean_exit("qt_about_to_quit"))

    if _complete_update_e2e_probe():
        mark_clean_exit("update_e2e_probe")
        return 0

    mark_startup_stage("startup_surface")
    startup = QWidget()
    startup.setObjectName("startupWindow")
    startup.setWindowTitle("Listing Studio")
    startup.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
    startup.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    startup.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
    startup.setFixedSize(430, 172)

    startup_outer = QVBoxLayout(startup)
    startup_outer.setContentsMargins(1, 1, 1, 1)
    startup_outer.setSpacing(0)

    startup_surface = QWidget(startup)
    startup_surface.setObjectName("startupSurface")
    startup_outer.addWidget(startup_surface)

    startup_layout = QVBoxLayout(startup_surface)
    startup_layout.setContentsMargins(30, 26, 30, 26)
    startup_layout.setSpacing(7)
    startup_layout.addStretch(1)

    startup_title = QLabel("Listing Studio")
    startup_title.setObjectName("startupTitle")
    startup_subtitle = QLabel("ECOMMERCE LISTING AUTOMATION")
    startup_subtitle.setObjectName("startupSubtitle")
    startup_status = QLabel("正在初始化应用…")
    startup_status.setObjectName("startupStatus")
    startup_status.setWordWrap(True)
    startup_layout.addWidget(startup_title)
    startup_layout.addWidget(startup_subtitle)
    startup_layout.addSpacing(10)
    startup_layout.addWidget(startup_status)
    startup_layout.addStretch(1)

    startup.setStyleSheet(
        """
        QWidget#startupWindow {
            background: transparent;
        }
        QWidget#startupSurface {
            background-color: #202936;
            border: 1px solid rgba(255, 255, 255, 24);
            border-radius: 18px;
            color: #f5f8fb;
        }
        QLabel#startupTitle {
            color: #ffffff;
            font-size: 25px;
            font-weight: 760;
        }
        QLabel#startupSubtitle {
            color: rgba(219, 231, 241, 145);
            font-size: 9px;
            font-weight: 700;
            letter-spacing: 1px;
        }
        QLabel#startupStatus {
            color: rgba(227, 238, 246, 190);
            font-size: 11px;
        }
        """
    )
    screen = app.primaryScreen()
    if screen is not None:
        available = screen.availableGeometry()
        startup.move(available.center() - startup.rect().center())
    startup.show()
    startup.raise_()
    app.processEvents()

    # Account access is the only product gate that must complete before the real
    # workspace exists. Import it separately so a stale session/network wait does
    # not sit behind the rest of the GUI module graph.
    mark_startup_stage("access_import")
    from gui.app_access import ensure_application_access, install_application_access

    startup_status.setText("正在验证账号与设备授权…")
    app.processEvents()
    mark_startup_stage("access_check")
    access_session = ensure_application_access(app)
    if access_session is None:
        startup.close()
        mark_clean_exit("access_cancelled")
        return 0

    startup_status.setText("正在加载工作区组件…")
    app.processEvents()
    mark_startup_stage("gui_module_imports")
    from gui.activity_presence import install_activity_presence
    from gui.resilient_app_updater import install_application_updater
    from gui.batch_card_responsive import install_batch_card_responsive
    from gui.batch_individual_controls import install_batch_individual_controls
    from gui.batch_parallel_runtime import install_batch_parallel_runtime
    from gui.batch_product_files import install_batch_product_files
    from gui.cooperative_pause import install_cooperative_pause
    from gui.batch_sku_spec_ui import install_batch_sku_spec_ui
    from gui.batch_url_editor import install_batch_url_editor
    from gui.batch_workspace_density import install_batch_workspace_density
    from gui.channel_account_browser import install_managed_makro_browser
    from gui.card_details_fast import install_card_details
    from gui.click_fireworks import install_click_fireworks
    from gui.console_summary_mode import install_console_summary_mode
    from gui.crash_diagnostics_ui import offer_pending_crash_report
    from gui.field_table_transfer import install_field_table_transfer
    from gui.frozen_process_router import install_frozen_process_router
    from gui.listing_offer_hardening import install_listing_offer_hardening
    from gui.listing_offer_support import install_listing_offer_support
    from gui.listing_photo_ownership import install_listing_photo_ownership
    from gui.log_presenter import install_buffered_logs
    from gui.mode_toggle import install_workspace_mode_switch
    from gui.native_visual_style import install_native_visual_style
    from gui.native_window_shell import install_native_window_shell
    from gui.nekro_card_fx import install_nekro_card_fx
    from gui.nekro_effects import install_nekro_effects
    from gui.page_scroll_layout import install_page_scroll_layout
    from gui.preparation_progress import install_detailed_preparation_progress
    from gui.presentation_clock import install_presentation_clock
    from gui.product_copy import install_product_copy
    from gui.product_input_window import ProductInputWorkflowMainWindow
    from gui.premium_copy import install_premium_copy
    from gui.quick_modal_input_guard import install_quick_modal_input_guard
    from gui.quick_modal_layer import install_quick_modal_layer
    from gui.required_input_support import install_required_input_support
    from gui.runtime_assistant import install_runtime_assistant
    from gui.sakana_toy import install_sakana_toy
    from gui.single_ai_guidance import install_single_ai_guidance
    from gui.single_top_compact import install_single_top_compact
    from gui.smooth_scroll import SmoothWheelFilter
    from gui.startup_entrance import install_startup_entrance
    from gui.startup_entrance_stability import install_startup_entrance_stability
    from gui.static_qml_view import install_static_qml_view
    from gui.system_health_telemetry import install_system_health_telemetry
    from gui.ui_data_optimizations import install_ui_data_optimizations
    from gui.ui_maturity import install_mature_ui
    from gui.ui_polish import install_ui_polish
    from gui.update_runtime import install_update_runtime
    from gui.usage_telemetry import install_usage_telemetry
    from gui.wallpaper_cache import install_preblur_cache
    from gui.workspace_layout_commit import install_workspace_layout_commit
    from gui.workspace_transition import install_workspace_transition
    from gui.workspace_transition_tuning import apply_workspace_transition_tuning

    MainWindow = ProductInputWorkflowMainWindow

    startup_status.setText("正在准备图形界面…")
    app.processEvents()
    mark_startup_stage("renderer_setup")
    QQuickWindow.setDefaultAlphaBuffer(True)
    install_preblur_cache()

    startup_status.setText("正在构建工作区…")
    app.processEvents()
    mark_startup_stage("main_window_create")
    window = MainWindow(runtime_root())
    access_controller = install_application_access(window, access_session)
    visual = install_native_visual_style(window)

    mark_startup_stage("main_ui_install")
    install_ui_polish(window)

    side_tabs = getattr(window, "side_detail_tabs", None)
    if side_tabs is not None:
        side_tabs.setFixedHeight(300)
        side_tabs.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        side_host = side_tabs.parentWidget()
        side_layout = side_host.layout() if side_host is not None else None
        if side_layout is not None:
            side_layout.setStretchFactor(side_tabs, 0)
            side_layout.setAlignment(side_tabs, Qt.AlignmentFlag.AlignTop)
            side_layout.addStretch(1)

        ancestor = side_host
        while ancestor is not None:
            if isinstance(ancestor, QAbstractScrollArea):
                ancestor.verticalScrollBar().setValue(0)
                ancestor.horizontalScrollBar().setValue(0)
                ancestor.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
                ancestor.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
                break
            ancestor = ancestor.parentWidget()

    details = install_card_details(window)
    mature = install_mature_ui(window)
    details.attach_mature(mature)
    install_page_scroll_layout(window, visual)
    install_console_summary_mode(window)
    install_field_table_transfer(window)

    window.install_mode_workspace()
    install_usage_telemetry(window, access_controller)
    install_system_health_telemetry(window, access_controller)
    install_batch_url_editor(window.batch_workspace)
    install_batch_workspace_density(window.batch_workspace)
    install_batch_card_responsive(window.batch_workspace)
    install_workspace_mode_switch(window)
    install_frozen_process_router(window)
    install_managed_makro_browser(window)
    install_batch_parallel_runtime(window)
    install_required_input_support(window)
    install_listing_offer_support(window)
    install_single_ai_guidance(window)
    install_batch_sku_spec_ui(window)
    install_batch_product_files(window)
    install_listing_offer_hardening(window)
    install_listing_photo_ownership(window)
    install_batch_individual_controls(window.batch_workspace)
    install_single_top_compact(window)
    install_cooperative_pause(window)
    install_activity_presence(window)
    install_detailed_preparation_progress(window)
    install_workspace_layout_commit(window)
    visual.refresh_glass_frames()

    # Low-frequency table/log work is optimized separately from rendering. It no
    # longer monkey-patches the Quick background or owns presentation timers.
    install_ui_data_optimizations(window)

    smooth_wheel = SmoothWheelFilter(window)
    smooth_wheel.install(window)
    window._smooth_wheel_filter = smooth_wheel  # type: ignore[attr-defined]
    window.destroyed.connect(smooth_wheel.cleanup)

    startup_status.setText("正在完成启动…")
    app.processEvents()
    mark_startup_stage("native_shell_create")
    quick_window = visual.background.quick_window
    if quick_window is None:
        raise RuntimeError("Native Quick renderer was not created")
    shell = install_native_window_shell(window, quick_window)

    # One shared 8 ms clock samples QCursor exactly once. Background parallax,
    # card interaction and the lightweight sakura/cursor surface consume that
    # same sample and apply their own cadence budgets.
    card_fx = install_nekro_card_fx(window, visual)
    install_buffered_logs(window)
    effects = install_nekro_effects(window, sakura_count=3)
    install_click_fireworks(window)
    install_presentation_clock(
        window,
        background=visual.background,
        card_fx=card_fx,
        effects=effects,
    )

    apply_workspace_transition_tuning()
    install_workspace_transition(window, visual)

    product_copy = install_product_copy(window)
    legacy_headings = {
        "BATCH LISTING · MULTI PRODUCT QUEUE": "BATCH QUEUE",
        "JOB CONTROL · OWNED TAB ISOLATION · LIVE TELEMETRY": "LISTING TASK",
    }
    for label in window.findChildren(QLabel):
        replacement = legacy_headings.get(label.text())
        if replacement is not None:
            label.setText(replacement)
    premium_copy = install_premium_copy(window)
    toy = install_sakana_toy(window)

    entrance = install_startup_entrance(window, visual)
    entrance_stability = install_startup_entrance_stability(window, entrance)
    static_view = install_static_qml_view(window, visual, entrance_stability)
    quick_modal = install_quick_modal_layer(window, static_view, details)
    install_quick_modal_input_guard(window, static_view, quick_modal)

    # The normal presentation has one owner: the existing QQuickWindow. QWidget
    # remains alive only as the business/state host and fallback. Detail cards are
    # mirrored by quick_modal_layer into the same Scene Graph, so opening a modal
    # never switches renderer or starts QWidget opacity/snapshot animation lanes.
    mark_startup_stage("window_show")
    shell.show()
    effects.raise_()
    assistant = install_runtime_assistant(window)
    product_copy.attach_runtime_assistant(assistant)
    premium_copy.attach_runtime_assistant(assistant)
    assistant.raise_()
    toy.raise_overlay()
    entrance.raise_overlay()
    entrance_stability.start()
    # Let the native maximized window get its first event-loop turn before the
    # lightweight launch surface is removed. This prevents a blank desktop gap
    # without altering the existing entrance animation or its stability gate.
    QTimer.singleShot(80, startup.close)
    QTimer.singleShot(160, startup.deleteLater)
    mark_startup_stage("running")

    def _finish_startup_report() -> None:
        # Runs after deferred extensions (QTimer.singleShot(0)) had their turn.
        try:
            from app.startup_report import degraded_summary_line, finish

            finish()
            line = degraded_summary_line()
            append = getattr(window, "_append_log", None)
            if line and callable(append):
                append(line)
        except Exception:
            pass

    QTimer.singleShot(3000, _finish_startup_report)

    if pending_crash is not None and access_session.enforced:
        QTimer.singleShot(
            1400,
            lambda: offer_pending_crash_report(
                window,
                access=access_controller,
                report=pending_crash,
            ),
        )

    # Source builds retain the updater controls for development. Frozen portable
    # archives deliberately do not self-update because Inno installs to a
    # separate managed tree; only the Inno-owned distribution may auto-update.
    if not is_frozen() or is_installed_distribution():
        # Header/version controls are cheap and belong in the first frame. The
        # updater binary hash/copy warmup is pure maintenance work and must not
        # sit on the launch critical path before the Qt event loop can paint.
        install_application_updater(window, access_controller=access_controller)

        def _warm_update_runtime_after_launch() -> None:
            try:
                install_update_runtime(app, window)
            except RuntimeError:
                return

        QTimer.singleShot(2500, _warm_update_runtime_after_launch)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
