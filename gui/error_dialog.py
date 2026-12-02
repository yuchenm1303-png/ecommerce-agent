"""One user-facing error dialog for raw failure text.

Shows the classified explanation (what happened, what to do) and keeps the
original text plus the session log path in the expandable details pane. Every
shown error is also written to the session log with its category.
"""

from __future__ import annotations

import logging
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
    box.exec()
    return classified


def classified_line(error: BaseException | str) -> str:
    """Short text for status labels and job cards: title plus next step."""

    classified = classify_error(error)
    return f"{classified.title} · {classified.action}"


__all__ = ["classified_line", "show_error"]
