"""Error classification, checked against real error texts users have seen."""

from __future__ import annotations

import pytest

from app.error_catalog import classify_error

# Verbatim (or verbatim-prefix) texts from field screenshots.
SETUP_ACCESS_DENIED = "An error has occurred: IO error: 拒绝访问。 (os error 5)\n\nCaused by:\n    拒绝访问。 (os error 5)"
SETUP_REMOVE_DIR = (
    "An error has occurred: Failed to remove existing application directory, please close "
    "the application and try running the installer again."
)
VELOPACK_HOOK = (
    "Failed to execute script 'velopack_runtime_hook' due to unhandled exception: "
    "No module named 'velopack.velopack'"
)
VERTICAL_UNRESOLVED = (
    "Makro Step 1 could not resolve a verified Vertical through direct current-generation AI "
    "selection or bounded live taxonomy; search_terms=rechargeable usb desk fan | digital display "
    "desktop fan; observed live rows=Sports & Fitness / Accessories / Pellets Recharge"
)
BRAND_STEP_TRANSLATED = (
    'Makro Step 1 触发了已验证的“选择品牌”操作，但在安全中断对账后未出现已验证的 Step 2 状态；'
    '诊断信息={"url":"https://seller.makro.co.za/index.html#dashboard/addListings/single",'
    '"brand_step":false,"vertical_step":true,"body_prefix":"主页\\n列表\\n库存\\n命令\\n增长\\n报告'
    '\\n我的商品列表：添加新商品\\n添加单个列表项\\n1.选择垂直方向\\n2. 选择品牌"}'
)
BRAND_STEP_ENGLISH = (
    'Makro Step 1 触发了已验证的“选择品牌”操作，但在安全中断对账后未出现已验证的 Step 2 状态；'
    '诊断信息={"url":"https://seller.makro.co.za/index.html#dashboard/addListings/single",'
    '"brand_step":false,"vertical_step":true,"body_prefix":"Home\\nListings\\nInventory\\nSelect Vertical"}'
)
TAXONOMY_SCROLL = (
    "Makro taxonomy scroll owner could not advance before its real end; "
    "group='taxonomy-v3-6' scroll_top=345.9047546386719 max_scroll=347.0"
)
ACCOUNT_BROWSER_ATTR = "AttributeError: 'AccountBoundMakroBrowser' object has no attribute 'project_root'"


@pytest.mark.parametrize(
    ("raw", "category"),
    [
        (SETUP_ACCESS_DENIED, "file_access"),
        (SETUP_REMOVE_DIR, "install_locked"),
        (VELOPACK_HOOK, "install_locked"),
        (VERTICAL_UNRESOLVED, "vertical_not_found"),
        (BRAND_STEP_TRANSLATED, "page_translated"),
        (BRAND_STEP_ENGLISH, "makro_page_state"),
        (TAXONOMY_SCROLL, "makro_page_state"),
        ("长期 Makro Edge CDP http://127.0.0.1:9333 仍可达，但 Playwright attach 连续失败。", "browser_connection"),
        ("Edge 已尝试启动，但本地 CDP 端口 9222 未就绪。请确认该端口未被其他程序占用。", "browser_connection"),
        ("找不到 Microsoft Edge 可执行文件（msedge.exe）。", "edge_missing"),
        ("尚未配置 AI API Key。请打开“设置 → AI 服务”", "ai_config"),
        ("AI whole-request wall-clock deadline exceeded: 120s", "ai_service"),
        ("httpx.ConnectTimeout: timed out", "network"),
        ("PermissionError: [WinError 32] The process cannot access the file because it is being used by another process", "file_access"),
        ("OSError: [WinError 112] There is not enough space on the disk", "disk_full"),
        (ACCOUNT_BROWSER_ATTR, "unknown"),
    ],
)
def test_real_field_errors_are_classified(raw: str, category: str) -> None:
    assert classify_error(raw).category == category


def test_own_brand_wording_is_not_mistaken_for_page_translation() -> None:
    # Our own message contains “选择品牌”; only portal machine-translation markers count.
    assert classify_error(BRAND_STEP_ENGLISH).category != "page_translated"


def test_translation_markers_require_makro_context() -> None:
    assert classify_error("我的商品列表 打开失败").category != "page_translated"


def test_exception_objects_keep_type_and_raw_text() -> None:
    result = classify_error(PermissionError("[WinError 5] 拒绝访问。: 'batch.json'"))
    assert result.category == "file_access"
    assert result.raw.startswith("PermissionError: ")


def test_every_classification_has_actionable_text() -> None:
    samples = [SETUP_ACCESS_DENIED, VERTICAL_UNRESOLVED, BRAND_STEP_TRANSLATED, "something odd"]
    for raw in samples:
        result = classify_error(raw)
        assert result.title and result.cause and result.action
        assert result.raw == raw
        assert "建议操作" in result.summary()


def test_error_dialog_shows_classification_and_keeps_raw_details(monkeypatch, caplog) -> None:
    pytest.importorskip("PySide6")
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox

    from gui.error_dialog import show_error

    QApplication.instance() or QApplication([])
    shown: dict[str, str] = {}

    def fake_exec(box: QMessageBox) -> int:
        shown.update(
            title=box.windowTitle(),
            text=box.text(),
            info=box.informativeText(),
            details=box.detailedText(),
        )
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    with caplog.at_level("WARNING", logger="user-error"):
        result = show_error(None, "只读测试未完成", BRAND_STEP_TRANSLATED)

    assert result.category == "page_translated"
    assert shown["title"] == "只读测试未完成"
    assert shown["text"] == "Makro 页面被浏览器翻译了"
    assert "始终不翻译此网站" in shown["info"]
    assert BRAND_STEP_TRANSLATED in shown["details"]
    assert "category=page_translated" in caplog.text


def test_job_card_classifies_only_failed_jobs() -> None:
    from app.error_catalog import job_error_display

    assert job_error_display("FAILED", TAXONOMY_SCROLL).startswith("Makro 页面状态与预期不符 · ")
    # REVIEW reasons are instructions, never rewritten.
    review = "关键必填待确认：Model Name"
    assert job_error_display("REVIEW", review) == review
    # Unknown failures stay verbatim so no information is hidden.
    assert job_error_display("FAILED", ACCOUNT_BROWSER_ATTR) == ACCOUNT_BROWSER_ATTR
    assert job_error_display("FAILED", "") == ""


def test_error_dialog_offers_diagnostic_export(monkeypatch) -> None:
    pytest.importorskip("PySide6")
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox

    import gui.error_dialog as dialog

    QApplication.instance() or QApplication([])
    exported: list[str] = []
    monkeypatch.setattr(QMessageBox, "exec", lambda box: 0)
    monkeypatch.setattr(
        QMessageBox,
        "clickedButton",
        lambda box: next(b for b in box.buttons() if b.text() == "导出诊断包"),
    )
    monkeypatch.setattr(dialog, "export_diagnostic_bundle", lambda parent, note="": exported.append(note))

    dialog.show_error(None, "批量准备无法启动", SETUP_ACCESS_DENIED)

    assert len(exported) == 1
    assert "批量准备无法启动" in exported[0]
    assert "os error 5" in exported[0]


def test_dashscope_model_access_denied_points_to_workspace_base_url() -> None:
    from app.error_catalog import classify_error

    raw = (
        "page-state AI decision failed: OpenAICompatibleTransportError: Error code: 403 - "
        "{'error': {'message': 'Access to model denied. Please make sure you are eligible for using the model.', "
        "'type': 'AccessDenied.Unpurchased', 'code': 'AccessDenied.Unpurchased'}}"
    )
    result = classify_error(raw)
    assert result.category == "ai_model_access"
    assert "Base URL" in result.action


def test_unresolved_vertical_asks_for_manual_category() -> None:
    from app.error_catalog import classify_error

    raw = (
        "Makro Step 1 could not resolve a verified Vertical through direct current-generation AI "
        "selection or bounded live taxonomy; search_terms=refill | essential oils"
    )
    result = classify_error(raw)
    assert result.category == "vertical_not_found"
    assert "类目" in result.action
