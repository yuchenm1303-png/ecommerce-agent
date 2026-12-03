"""Resilient Stable update presentation for Listing Studio.

The application owns update policy and presentation. The control plane exposes a
validated Stable version and redundant transport routes; Velopack still owns the
release feed semantics, package verification, installation, rollback and restart.
Network work is isolated from the Qt process so a bad route can never pin the UI.
"""
from __future__ import annotations

import os
import sys
import threading
from typing import Any, Callable

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QBoxLayout, QLabel, QMainWindow, QMessageBox, QPushButton, QWidget

from app.update_browser_gate import close_owned_browsers, owned_cdp_ports
from app.velopack_runtime import (
    check_update_route,
    create_update_manager,
    download_update_with_failover,
    installed_application_version,
    is_velopack_managed,
    resolve_stable_update_route,
    update_summary,
)
from gui.update_panel import UpdateMessageDialog, UpdateOfferDialog, UpdateProgressDialog
from gui.update_runtime import shutdown_owned_qprocesses

_CHECK_DELAY_MS = 1800
_AUTO_CHECK_INTERVAL_MS = 60 * 60 * 1000
_AUTO_RETRY_DELAYS_MS = (30_000, 120_000, 600_000, 1_800_000)
_BUSY_RETRY_MS = 120_000
_SLOW_CHECK_NOTICE_MS = 6000


def _format_size(size: int) -> str:
    value = max(0, int(size or 0))
    if value <= 0:
        return ""
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MB"
    if value >= 1024:
        return f"{value / 1024:.1f} KB"
    return f"{value} B"


def _friendly_update_error(error: str) -> str:
    raw = str(error or "").strip()
    lowered = raw.lower()
    if "timed out" in lowered or "timeout" in lowered or "all stable update routes failed" in lowered:
        return "当前网络没有完成更新连接，程序会自动切换线路并继续重试。当前版本可以正常使用。"
    if "429" in lowered or "rate limit" in lowered:
        return "更新服务当前请求较多，程序会稍后自动重试。当前版本可以正常使用。"
    if "http" in lowered or "network" in lowered or "connection" in lowered or "dns" in lowered:
        return "更新线路暂时不可用，程序会自动切换备用线路并继续重试。当前版本可以正常使用。"
    return raw or "更新服务暂时不可用，程序会自动重试。"


class ApplicationUpdater(QObject):
    """Qt presentation over a redundant, bounded Velopack update lifecycle."""

    _check_finished = Signal(object)
    _download_progress = Signal(int)
    _update_stage = Signal(str, bool)
    _update_finished = Signal(object)

    def __init__(self, window: QMainWindow, *, access_controller: Any | None = None) -> None:
        super().__init__(window)
        self.window = window
        self.access_controller = access_controller
        self.current_version = installed_application_version()
        self._manual_check = False
        self._checking = False
        self._updating = False
        self._check_token = 0
        self._retry_index = 0
        self._last_prompted_version: str | None = None
        self._active_source_url = ""
        self._progress: UpdateProgressDialog | None = None
        self._check_button: QPushButton | None = None
        self._version_label: QLabel | None = None
        self._threads: set[threading.Thread] = set()

        self._check_finished.connect(self._on_check_finished)
        self._download_progress.connect(self._on_download_progress)
        self._update_stage.connect(self._on_update_stage)
        self._update_finished.connect(self._on_update_finished)

        self._auto_timer = QTimer(self)
        self._auto_timer.setInterval(_AUTO_CHECK_INTERVAL_MS)
        self._auto_timer.timeout.connect(self.check_for_updates)
        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.timeout.connect(self.check_for_updates)
        self._install_header_controls()

    @staticmethod
    def enabled() -> bool:
        disabled = os.getenv("ECOMMERCE_AGENT_DISABLE_UPDATE_CHECK", "").strip().lower()
        return (
            bool(getattr(sys, "frozen", False))
            and is_velopack_managed()
            and disabled not in {"1", "true", "yes"}
        )

    def _run_thread(self, target: Callable[[], None], name: str) -> None:
        def _wrapped() -> None:
            try:
                target()
            finally:
                self._threads.discard(threading.current_thread())

        thread = threading.Thread(target=_wrapped, name=name, daemon=True)
        self._threads.add(thread)
        thread.start()

    def _bring_to_front(self, dialog: QWidget) -> None:
        try:
            if self.window.isMinimized():
                self.window.showNormal()
            self.window.raise_()
            self.window.activateWindow()
            dialog.raise_()
            dialog.activateWindow()
        except RuntimeError:
            pass

    def _show_message(
        self,
        _icon: QMessageBox.Icon,
        text: str,
        *,
        informative: str = "",
        details: str = "",
    ) -> int:
        dialog = UpdateMessageDialog(
            self.window,
            title=text,
            message=informative,
            details=details,
        )
        QTimer.singleShot(0, lambda: self._bring_to_front(dialog))
        return dialog.exec()

    def _install_header_controls(self) -> None:
        root = self.window.centralWidget()
        outer = root.layout() if isinstance(root, QWidget) else None
        header = outer.itemAt(0).layout() if outer is not None and outer.count() else None
        if not isinstance(header, QBoxLayout):
            return

        version_label = QLabel(f"v{self.current_version}  ·  STABLE", self.window)
        version_label.setObjectName("appVersionBadge")
        version_label.setFixedHeight(32)
        version_label.setToolTip(f"当前版本 v{self.current_version} · Stable channel")
        version_label.setStyleSheet(
            "QLabel#appVersionBadge { padding: 0 10px; color: rgba(255,255,255,194);"
            " background: rgba(20,24,34,70); border: 1px solid rgba(255,255,255,28);"
            " border-radius: 10px; font-size: 11px; font-weight: 650; }"
        )
        version_label.setMinimumWidth(
            version_label.fontMetrics().horizontalAdvance(version_label.text()) + 28
        )

        check_button = QPushButton("检查更新", self.window)
        check_button.setObjectName("checkUpdateButton")
        check_button.setFixedHeight(32)
        check_button.setToolTip("检查 Stable 更新通道")
        check_button.setStyleSheet(
            "QPushButton#checkUpdateButton { min-height: 30px; max-height: 30px; padding: 0 12px;"
            " color: rgba(255,255,255,220); background: rgba(20,24,34,62);"
            " border: 1px solid rgba(255,255,255,26); border-radius: 10px;"
            " font-size: 11px; font-weight: 650; }"
            "QPushButton#checkUpdateButton:hover { background: rgba(255,255,255,30);"
            " border-color: rgba(255,255,255,44); }"
        )
        check_button.setMinimumWidth(
            max(
                check_button.fontMetrics().horizontalAdvance(text)
                for text in ("检查更新", "检查中…", "网络较慢…")
            )
            + 34
        )
        check_button.clicked.connect(self.manual_check_for_updates)

        phase_badge = getattr(self.window, "phase_badge", None)
        index = header.indexOf(phase_badge) if isinstance(phase_badge, QWidget) else -1
        if index < 0:
            index = header.count()
        header.insertWidget(index, version_label, 0, Qt.AlignmentFlag.AlignBottom)
        header.insertWidget(index + 1, check_button, 0, Qt.AlignmentFlag.AlignBottom)
        self._version_label = version_label
        self._check_button = check_button
        self.window.app_version_label = version_label  # type: ignore[attr-defined]
        self.window.check_update_button = check_button  # type: ignore[attr-defined]

    def _set_manual_check_busy(self, busy: bool) -> None:
        if self._check_button is None:
            return
        try:
            self._check_button.setEnabled(not busy and not self._updating)
            self._check_button.setText("检查中…" if busy else "检查更新")
        except RuntimeError:
            pass

    def _mark_check_slow(self, token: int) -> None:
        if not self._checking or token != self._check_token or self._check_button is None:
            return
        try:
            self._check_button.setText("网络较慢…")
        except RuntimeError:
            pass

    def _reset_retry_backoff(self) -> None:
        self._retry_index = 0
        self._retry_timer.stop()

    def _schedule_check_retry(self, delay_ms: int | None = None) -> None:
        if not self.enabled() or self._updating:
            return
        if delay_ms is None:
            index = min(self._retry_index, len(_AUTO_RETRY_DELAYS_MS) - 1)
            delay_ms = _AUTO_RETRY_DELAYS_MS[index]
            self._retry_index = min(self._retry_index + 1, len(_AUTO_RETRY_DELAYS_MS) - 1)
        self._retry_timer.start(max(1_000, int(delay_ms)))

    def schedule_startup_check(self) -> None:
        if not self.enabled():
            return
        QTimer.singleShot(_CHECK_DELAY_MS, self.check_for_updates)
        if not self._auto_timer.isActive():
            self._auto_timer.start()

    def manual_check_for_updates(self) -> None:
        if not self.enabled():
            message = "当前不是 Velopack 管理的正式安装版。"
            if bool(getattr(sys, "frozen", False)):
                message += "\n\n旧安装版或便携版只需从官网下载并安装一次新的 Listing Studio；之后更新全部由 Velopack 接管。"
            else:
                message += "\n\n源码开发模式不连接正式更新通道。"
            self._show_message(
                QMessageBox.Icon.Information,
                f"当前版本 v{self.current_version}",
                informative=message,
            )
            return
        self.check_for_updates(manual=True)

    def check_for_updates(self, *, manual: bool = False) -> None:
        if not self.enabled() or self._updating:
            return
        if self._checking:
            if manual:
                self._manual_check = True
                self._set_manual_check_busy(True)
                token = self._check_token
                QTimer.singleShot(
                    _SLOW_CHECK_NOTICE_MS,
                    lambda token=token: self._mark_check_slow(token),
                )
            return

        self._checking = True
        self._manual_check = bool(manual)
        self._check_token += 1
        token = self._check_token
        if manual:
            self._set_manual_check_busy(True)
            QTimer.singleShot(_SLOW_CHECK_NOTICE_MS, lambda token=token: self._mark_check_slow(token))

        def _worker() -> None:
            try:
                route = resolve_stable_update_route()
                info, source_url = check_update_route(route, self.current_version)
                summary = update_summary(info) if info else None
                payload = {
                    "ok": True,
                    "summary": summary,
                    "info": info,
                    "source_url": source_url,
                    "sources": list(route.sources),
                    "prefer_system_proxy": route.prefer_system_proxy,
                    "control_plane_error": route.control_plane_error,
                }
            except Exception as exc:
                payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            self._check_finished.emit(payload)

        self._run_thread(_worker, "listing-studio-velopack-check")

    def _on_check_finished(self, payload_obj: object) -> None:
        self._checking = False
        manual = self._manual_check
        self._manual_check = False
        self._set_manual_check_busy(False)
        payload = dict(payload_obj) if isinstance(payload_obj, dict) else {}
        if not payload.get("ok"):
            self._schedule_check_retry()
            if manual:
                raw_error = str(payload.get("error") or "Velopack update check failed")
                friendly = _friendly_update_error(raw_error)
                self._show_message(
                    QMessageBox.Icon.Warning,
                    "暂时无法检查更新。",
                    informative=friendly,
                    details=raw_error if friendly != raw_error else "",
                )
            return

        self._reset_retry_backoff()
        summary = payload.get("summary")
        info = payload.get("info")
        source_url = str(payload.get("source_url") or "").strip()
        sources = tuple(
            str(value or "").strip()
            for value in payload.get("sources", [])
            if str(value or "").strip()
        )
        prefer_system_proxy = bool(payload.get("prefer_system_proxy", True))
        if not isinstance(summary, dict) or info is None:
            if manual:
                self._show_message(
                    QMessageBox.Icon.Information,
                    f"当前已是最新版本 v{self.current_version}。",
                    informative="Stable 通道没有比当前版本更新的发布。",
                )
            return

        latest = str(summary.get("version") or "").strip().lstrip("v")
        if not latest or not source_url:
            return
        if not manual and latest == self._last_prompted_version:
            return
        self._last_prompted_version = latest
        self._prompt_for_update(
            summary,
            info,
            source_url,
            sources or (source_url,),
            prefer_system_proxy=prefer_system_proxy,
            manual=manual,
        )

    def _browser_manager(self) -> Any | None:
        return getattr(self.window, "_managed_makro_browser", None)

    def _prompt_for_update(
        self,
        summary: dict[str, Any],
        info: Any,
        source_url: str,
        sources: tuple[str, ...],
        *,
        prefer_system_proxy: bool,
        manual: bool,
    ) -> None:
        manager = self._browser_manager()
        if manager is not None and hasattr(manager, "is_busy"):
            try:
                busy = bool(manager.is_busy())
            except Exception:
                busy = True
            if busy:
                self._last_prompted_version = None
                self._schedule_check_retry(_BUSY_RETRY_MS)
                if manual:
                    self._show_message(
                        QMessageBox.Icon.Information,
                        "当前有上架任务正在运行，暂不开始更新。",
                        informative="任务结束后程序会自动再次检查，不需要反复点击。",
                    )
                return

        latest = str(summary.get("version") or "").strip().lstrip("v")
        notes = str(summary.get("notes") or "").strip()
        size = _format_size(int(summary.get("size") or 0))
        dialog = UpdateOfferDialog(
            self.window,
            current_version=self.current_version,
            target_version=latest,
            package_size=size,
            notes=notes,
        )
        QTimer.singleShot(0, lambda: self._bring_to_front(dialog))
        if dialog.exec() == UpdateOfferDialog.DialogCode.Accepted:
            self._begin_update(
                latest,
                info,
                source_url,
                sources,
                prefer_system_proxy=prefer_system_proxy,
            )

    def _open_progress(self, target_version: str) -> None:
        progress = UpdateProgressDialog(self.window, target_version=target_version)
        progress.show()
        self._progress = progress
        self._bring_to_front(progress)

    def _set_progress_text(self, text: str) -> None:
        if self._progress is None:
            return
        try:
            self._progress.set_stage(text)
            self._bring_to_front(self._progress)
        except RuntimeError:
            pass

    def _set_progress_processing(self, text: str) -> None:
        if self._progress is None:
            return
        try:
            self._progress.set_processing(text)
            self._bring_to_front(self._progress)
        except RuntimeError:
            pass

    def _on_update_stage(self, text: str, processing: bool) -> None:
        if processing:
            self._set_progress_processing(text)
        else:
            self._set_progress_text(text)

    def _close_progress(self) -> None:
        progress = self._progress
        self._progress = None
        if progress is not None:
            try:
                progress.done(UpdateProgressDialog.DialogCode.Accepted)
                progress.deleteLater()
            except RuntimeError:
                pass

    def _resume_browser_manager(self) -> None:
        manager = self._browser_manager()
        if manager is not None and hasattr(manager, "resume_after_update_failure"):
            try:
                manager.resume_after_update_failure()
            except Exception:
                pass

    def _fail_update(self, error: str) -> None:
        self._updating = False
        self._active_source_url = ""
        self._resume_browser_manager()
        self._last_prompted_version = None
        self._close_progress()
        self._schedule_check_retry()
        friendly = _friendly_update_error(error)
        self._show_message(
            QMessageBox.Icon.Critical,
            "更新未完成，Listing Studio 已保持当前版本运行。",
            informative=friendly,
            details=error if friendly != error else "",
        )

    def _begin_update(
        self,
        target_version: str,
        info: Any,
        source_url: str,
        sources: tuple[str, ...],
        *,
        prefer_system_proxy: bool,
    ) -> None:
        if self._updating:
            return
        browser_manager = self._browser_manager()
        if browser_manager is not None and hasattr(browser_manager, "begin_update_quiesce"):
            try:
                ready, reason = browser_manager.begin_update_quiesce()
            except Exception as exc:
                ready, reason = False, str(exc)
            if not ready:
                self._last_prompted_version = None
                self._schedule_check_retry(_BUSY_RETRY_MS)
                self._show_message(
                    QMessageBox.Icon.Information,
                    "当前状态不适合进入更新。",
                    informative=str(reason or "请等待当前任务结束，程序会自动重试。"),
                )
                return

        browser_port = 0
        if browser_manager is not None:
            try:
                browser_port = int(getattr(browser_manager, "port", 0) or 0)
            except (TypeError, ValueError):
                browser_port = 0
            if not 1 <= browser_port <= 65535:
                self._resume_browser_manager()
                self._last_prompted_version = None
                self._schedule_check_retry()
                self._show_message(
                    QMessageBox.Icon.Warning,
                    "无法确认当前 Makro Browser 的实例端口。",
                    informative="为避免关闭另一个 Listing Studio 实例的浏览器，本次更新已取消。",
                )
                return

        summary = update_summary(info)
        actual = str(summary.get("version") or "").strip().lstrip("v")
        if actual != target_version:
            self._last_prompted_version = None
            self._schedule_check_retry()
            self._show_message(
                QMessageBox.Icon.Warning,
                "更新目标已经发生变化。",
                informative="程序会重新检查 Stable 通道，不会安装不一致的版本。",
            )
            return

        self._updating = True
        self._active_source_url = source_url
        self._retry_timer.stop()
        self._set_manual_check_busy(False)
        self._open_progress(target_version)

        def _worker() -> None:
            try:
                def _progress(value: int) -> None:
                    self._download_progress.emit(max(0, min(100, int(value))))

                def _status(text: str) -> None:
                    self._update_stage.emit(str(text), True)

                used_source = download_update_with_failover(
                    target_version,
                    sources,
                    preferred_source=source_url,
                    prefer_system_proxy=prefer_system_proxy,
                    progress=_progress,
                    status=_status,
                )
                self._active_source_url = used_source
                manager = create_update_manager(used_source)
                if manager.get_update_pending_restart() is None:
                    raise RuntimeError("Velopack 下载完成但没有生成可应用的更新包。")

                self._update_stage.emit("下载完成。正在确认后台任务已经安全停止…", True)
                if browser_manager is not None and hasattr(browser_manager, "wait_for_update_quiesce"):
                    ready, reason = browser_manager.wait_for_update_quiesce(20.0)
                    if not ready:
                        raise RuntimeError(str(reason or "Makro Browser 更新冻结没有完成。"))

                if browser_manager is not None:
                    self._update_stage.emit("正在关闭 Makro Browser，释放更新文件…", True)
                    # Close every Listing Studio Edge (all Makro accounts and the
                    # Source Edge), not only the selected account's browser: any
                    # of them can keep the install folder busy.
                    ports = owned_cdp_ports()
                    if browser_port and browser_port not in ports:
                        ports.append(browser_port)
                    closed = close_owned_browsers(
                        ports=ports,
                        progress=lambda text: self._update_stage.emit(str(text), True),
                    )
                    if not closed.ok:
                        raise RuntimeError(closed.detail or "无法安全关闭 Makro Browser。")

                self._update_stage.emit("后台任务已经停止。正在准备切换到新版本…", True)
                self._update_finished.emit({"ok": True, "version": target_version})
            except Exception as exc:
                self._update_finished.emit(
                    {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                )

        self._run_thread(_worker, "listing-studio-velopack-update")

    def _on_download_progress(self, value: int) -> None:
        if self._progress is None:
            return
        try:
            percent = max(0, min(100, int(value)))
            self._progress.set_progress(percent)
            if percent >= 100:
                self._progress.set_stage("下载完成。正在完成安全校验…")
            else:
                self._progress.set_stage(f"正在下载并校验更新包… {percent}%")
        except RuntimeError:
            pass

    def _apply_downloaded_update(self) -> None:
        if not self._updating:
            return
        try:
            manager = create_update_manager(self._active_source_url or None)
            pending = manager.get_update_pending_restart()
            if pending is None:
                raise RuntimeError("Velopack 未找到已经下载完成的待应用更新。")
            self._set_progress_processing("正在关闭后台组件并准备切换到新版本…")
            shutdown_owned_qprocesses(self.window)
            self._set_progress_processing("正在应用新版本，Listing Studio 即将重新启动…")
            manager.apply_updates_and_restart(pending)
            raise RuntimeError("Velopack 更新器返回了控制权，程序未按预期退出并重启。")
        except Exception as exc:
            self._fail_update(f"{type(exc).__name__}: {exc}")

    def _on_update_finished(self, payload_obj: object) -> None:
        payload = dict(payload_obj) if isinstance(payload_obj, dict) else {}
        if not payload.get("ok"):
            self._fail_update(str(payload.get("error") or "Velopack update failed"))
            return

        self._set_progress_processing("准备完成。正在关闭当前版本并自动启动新版本…")
        QTimer.singleShot(120, self._apply_downloaded_update)


def install_application_updater(
    window: QMainWindow,
    *,
    access_controller: Any | None = None,
) -> ApplicationUpdater:
    existing = getattr(window, "_application_updater", None)
    if isinstance(existing, ApplicationUpdater):
        return existing
    updater = ApplicationUpdater(window, access_controller=access_controller)
    window._application_updater = updater  # type: ignore[attr-defined]
    updater.schedule_startup_check()
    return updater


__all__ = ["ApplicationUpdater", "install_application_updater"]
