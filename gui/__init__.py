"""Windows GUI package bootstrap."""

from __future__ import annotations

import os
import sys


_PACKAGE_IMPORT_PROBE = "ECOMMERCE_AGENT_PACKAGE_IMPORT_PROBE"


def _report_degraded(component: str, exc: BaseException) -> None:
    """Make an optional-extension failure visible instead of stderr-only."""

    try:
        from app.startup_report import record_degraded

        record_degraded(component, exc, impact="该附加功能不可用，核心上架流程继续运行")
    except Exception:
        pass


def _install_application_access_extensions_hook() -> None:
    from . import app_access as _app_access

    if getattr(_app_access, "_application_access_extensions_hooked", False):
        return

    original_install = _app_access.install_application_access

    def install_with_extensions(window, session):
        controller = original_install(window, session)
        try:
            from .static_label_stability import install_static_label_stability

            install_static_label_stability()
        except Exception as exc:  # Presentation stability must never block the core workspace.
            _report_degraded("界面文字稳定层", exc)
            print(f"[static-label-stability] install skipped: {exc}", file=sys.stderr)
        try:
            from .account_controls import install_application_account_controls

            install_application_account_controls(window, controller)
        except Exception as exc:  # Account UI must never block the core workspace.
            _report_degraded("账户控制", exc)
            print(f"[account-controls] install skipped: {exc}", file=sys.stderr)
        try:
            from .batch_link_telemetry import install_batch_link_telemetry

            install_batch_link_telemetry(window, controller)
        except Exception as exc:  # Telemetry must never block the core workspace.
            _report_degraded("批量链接统计", exc)
            print(f"[batch-link-telemetry] install skipped: {exc}", file=sys.stderr)

        # Agent and Batch auto-execute are detached workspace extensions. Defer
        # installation until the first Qt event-loop turn so run_local_gui.py can
        # finish constructing the existing Single/Batch workspace and its
        # authoritative QQuickWindow first.
        try:
            from PySide6.QtCore import QTimer

            def install_agent_workspace_extension() -> None:
                try:
                    from .agent_workspace import install_agent_workspace

                    install_agent_workspace(window)
                except Exception as exc:  # Agent must never block Listing startup.
                    _report_degraded("Agent 工作台", exc)
                    print(f"[agent-workspace] install skipped: {exc}", file=sys.stderr)

            def install_batch_auto_execute_extension() -> None:
                try:
                    from .batch_auto_execute import install_batch_auto_execute

                    workspace = getattr(window, "batch_workspace", None)
                    if workspace is None:
                        raise RuntimeError("Batch workspace is unavailable")
                    install_batch_auto_execute(workspace)

                    # Static Quick may already have cached the QWidget topology.
                    # Tell it about the newly inserted checkbox immediately.
                    static_view = getattr(window, "_static_qml_view_controller", None)
                    bridge = getattr(static_view, "bridge", None)
                    refresh = getattr(bridge, "schedule_structure_refresh", None)
                    if callable(refresh):
                        refresh()
                except Exception as exc:  # Batch extension must never block Listing startup.
                    _report_degraded("批量自动执行", exc)
                    print(f"[batch-auto-execute] install skipped: {exc}", file=sys.stderr)

            QTimer.singleShot(0, install_agent_workspace_extension)
            QTimer.singleShot(0, install_batch_auto_execute_extension)
        except Exception as exc:  # Keep Listing fully independent from detached UI extensions.
            _report_degraded("延迟加载扩展", exc)
            print(f"[workspace-extensions] deferred install unavailable: {exc}", file=sys.stderr)
        return controller

    _app_access.install_application_access = install_with_extensions
    _app_access._application_access_extensions_hooked = True


_package_probe = os.environ.get(_PACKAGE_IMPORT_PROBE) == "1"
try:
    _install_application_access_extensions_hook()
except Exception:
    if _package_probe:
        os._exit(92)
    raise

# Packaging CI launches the real windowed executable with this flag. Reaching
# this point proves gui.app_access and its top-level runtime dependencies loaded
# successfully from the built onedir package; normal application runs are unchanged.
if _package_probe:
    os._exit(0)
