"""One user-facing error dialog for raw failure text.

Shows the classified explanation (what happened, what to do) and keeps the
original text plus the session log path in the expandable details pane. Every
shown error is also written to the session log with its category.
"""

from __future__ import annotations

import logging
from pathlib import Path
from PySide6.QtWidgets import QMessageBox, QWidget

from app.error_catalog import ClassifiedError, classify_error

_log = logging.getLogger("user-error")


def _details(classified: ClassifiedError) -> str:
    lines = [classified.raw.strip() or "(无原始信息)"]
    try:
        from app.runtime_logging import current_log_path

        path = current_log_path()
        if path is not None:
            lines.append(f"\n会话日志：{path}")
    except Exception:
        pass
    lines.append(f"错误类别：{classified.category}")
    return "\n".join(lines)


def show_error(
    parent: QWidget | None,
    context_title: str,
    error: BaseException | str,
    *,
    critical: bool = False,
) -> ClassifiedError:
    """Classify ``error`` and show it; returns the classification."""

    classified = classify_error(error)
    _log.warning(
        "context=%s category=%s raw=%s",
        context_title,
        classified.category,
        classified.raw[:4000],
    )
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Critical if critical else QMessageBox.Icon.Warning)
    box.setWindowTitle(context_title)
    box.setText(classified.title)
    box.setInformativeText(f"可能原因：{classified.cause}\n\n建议操作：{classified.action}")
    box.setDetailedText(_details(classified))
    box.setStandardButtons(QMessageBox.StandardButton.Ok)
    export = box.addButton("导出诊断包", QMessageBox.ButtonRole.ActionRole)
    box.exec()
    if box.clickedButton() is export:
        export_diagnostic_bundle(parent, note=f"{context_title}\n{classified.raw}")
    return classified


def export_diagnostic_bundle(parent: QWidget | None, *, note: str = "") -> Path | None:
    """Build the redacted bundle, then tell the user where it is."""

    try:
        from app.runtime_paths import runtime_root

        from .diagnostic_bundle import build_diagnostic_bundle

        path = build_diagnostic_bundle(runtime_root(), note=note)
    except Exception as exc:
        _log.exception("diagnostic bundle export failed")
        QMessageBox.warning(parent, "诊断包导出失败", f"{type(exc).__name__}: {exc}")
        return None
    _log.info("diagnostic bundle written: %s", path)
    QMessageBox.information(
        parent,
        "诊断包已导出",
        f"已保存到：\n{path}\n\n其中只包含日志和运行记录（已去除密钥），不含截图、图片或浏览器登录数据。"
        "可以把这个文件发给开发者。",
    )
    try:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
    except Exception:
        pass
    return path


def classified_line(error: BaseException | str) -> str:
    """Short text for status labels and job cards: title plus next step."""

    classified = classify_error(error)
    return f"{classified.title} · {classified.action}"


__all__ = ["classified_line", "export_diagnostic_bundle", "show_error"]
