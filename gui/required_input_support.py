from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QLineEdit, QMessageBox

from app.business_decisions import (
    PRICE_DECISION_KEYS,
    is_user_decision_business_field,
    price_decision_advisory,
)
from app.listing_content_policy import allow_required_fallback
from app.required_overrides import (
    load_required_blocked_fields,
    required_fallback_override,
    required_override_binding,
)
from .real_execution import FULL_STEP3
from .result_loader import RunResult, latest_fill_plan, latest_live_schema
from .error_dialog import show_error


class RequiredInputSupport(QObject):
    """Cover required Makro gaps after the authoritative AI pass.

    AI READY fields are never changed here.  Required fields that remain
    BLOCKED after Resolver are exposed for optional manual input, plus the two
    price fields while they still carry the account default (MRP 6000 / Selling
    Price 5000) so the user can override the price for this product; if the user
    leaves one empty, Full Step 3 generates the shared deterministic live-schema
    fallback (first executable option, numeric ``1`` with live qualifier, or
    free-text ``N/A``).

    This is a final execution fallback, not a second product-decision layer and
    not a second AI call.  The canonical executor still rebinds the current DOM
    and validates fallback/user values mechanically before any browser write.

    Qt editors are presentation-only.  Authoritative manual values and bindings
    live in plain Python state so table rebuilds cannot alter business state.
    """

    def __init__(self, window: Any) -> None:
        super().__init__(window)
        self.window = window
        self.inputs: dict[str, QLineEdit] = {}
        self.values: dict[str, str] = {}
        self.labels: dict[str, str] = {}
        self.fields: dict[str, dict[str, Any]] = {}
        self.explicit_overrides: dict[str, dict[str, Any]] = {}
        self.price_override_ids: set[str] = set()
        self._original_start = window._start_real_execution

        window.runner.result_updated.connect(self._on_result)
        window.runner.completed.connect(lambda _result: self._sync_button())
        window.execution_runner.running_changed.connect(lambda _running: self._sync_button())
        window.real_scope_combo.currentIndexChanged.connect(lambda _index: self._sync_button())

        try:
            window.real_start_button.clicked.disconnect()
        except Exception:
            pass
        window.real_start_button.clicked.connect(self.request_start)
        window._request_real_execution = self.request_start

    def _required_blocked(self, result: RunResult) -> list[dict[str, Any]]:
        plan_path = latest_fill_plan(result.run_dir)
        schema_path = latest_live_schema(result.run_dir)
        if plan_path is None or schema_path is None or not plan_path.is_file() or not schema_path.is_file():
            return []
        return load_required_blocked_fields(
            plan_path,
            schema_path,
            include_price_overrides=True,
        )

    def _table_row_for_field_id(self, identifier: str) -> int | None:
        table = self.window.field_table
        if table.columnCount() < 7:
            return None
        for row in range(table.rowCount()):
            cell = table.item(row, 6)
            if cell is not None and cell.text().strip() == identifier:
                return row
        return None

    def _fallback_preview(self, field: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        try:
            fallback = required_fallback_override(field)
        except Exception:
            return None, "无法生成自动兜底"

        values = [
            str(value).strip()
            for value in fallback.get("values") or []
            if str(value).strip()
        ]
        display = " + ".join(values) or "N/A"
        qualifier = str(fallback.get("qualifier") or "").strip()
        if qualifier:
            display = f"{display} {qualifier}".strip()
        return fallback, display

    def _on_result(self, result: RunResult) -> None:
        previous_values = dict(self.values)
        self.inputs = {}
        self.values = {}
        self.labels = {}
        self.fields = {}
        self.explicit_overrides = {}
        self.price_override_ids = set()

        required = self._required_blocked(result)
        for missing in required:
            identifier = missing["field_id"]
            field = missing["field"]
            self.values[identifier] = previous_values.get(identifier, "")
            self.labels[identifier] = missing["label"]
            self.fields[identifier] = field
            if missing.get("price_override"):
                self.price_override_ids.add(identifier)

            row = self._table_row_for_field_id(identifier)
            if row is None:
                continue

            fallback, fallback_text = self._fallback_preview(field)
            advisory = price_decision_advisory(field)
            editor = QLineEdit()
            if identifier in self.price_override_ids:
                current = " + ".join(missing.get("current_values") or []) or "账号默认值"
                editor.setPlaceholderText(f"可选覆盖 · 留空使用 {current}")
                editor.setProperty("sellerDecisionKind", advisory.get("kind", "user_decision") if advisory else "price_reference")
            elif advisory:
                editor.setPlaceholderText("必填 · 请填写价格（价格不使用自动兜底）")
                editor.setProperty("sellerDecisionKind", advisory.get("kind", "user_decision"))
            elif fallback is None:
                editor.setPlaceholderText("必填 · 当前 live 字段无法自动兜底")
            else:
                editor.setPlaceholderText(f"必填 · 留空将自动填 {fallback_text}")
            if self.values[identifier]:
                editor.setText(self.values[identifier])

            options = missing.get("options") or []
            tooltip = missing.get("reason") or "AI 未将该必填字段判断为 READY。"
            if advisory:
                rows = "\n".join(
                    f"{row.get('label', '')}: {row.get('value', '')}"
                    for row in advisory.get("rows") or []
                )
                tooltip += (
                    "\n\n价格使用账号固定值：Base Price/MRP=6000，Selling Price=5000。"
                    "\n如需本商品使用其他价格，可在这里手动覆盖；留空则自动使用固定值。"
                    f"\n{rows}"
                    f"\n\n{advisory.get('thought', '')}"
                )
            elif fallback is None:
                tooltip += "\n\n当前 live 字段无法生成合法自动兜底；可手动提供值后继续。"
            else:
                tooltip += (
                    "\n\n无需再次运行 AI。"
                    f"Full Step 3 开始前若仍留空，将自动填写：{fallback_text}。"
                )
            if options:
                tooltip += "\n\nMakro 当前可见选项：\n" + " | ".join(options)
            editor.setToolTip(tooltip)
            editor.textChanged.connect(
                lambda text, fid=identifier: self._input_changed(fid, text)
            )
            self.window.field_table.setCellWidget(row, 2, editor)
            self.inputs[identifier] = editor

        if required:
            decisions = sum(
                1 for item in required if is_user_decision_business_field(item["field"])
            )
            fallback_count = sum(
                1
                for item in required
                if str(item["field"].get("attribute_key") or "") not in PRICE_DECISION_KEYS
            )
            self.window.fields_hint.setText(
                f"READY={result.ready}"
                + (f" · {decisions} 个价格字段可手动覆盖" if decisions else "")
                + (f" · {fallback_count} 个必填可自动兜底" if fallback_count else "")
            )
            self.window.real_policy_hint.setText(
                "价格默认使用账号固定值（MRP 6000 / Selling Price 5000），可在这里手动覆盖。"
                + (
                    f"其余 {fallback_count} 个未解决的 required 字段（包括 Model Name 等关键字段）"
                    "留空时会按 live 控件自动兜底（文本 N/A、数值 1、选项取第一个可用值）。"
                    if fallback_count
                    else ""
                )
            )
        self._sync_button()

    def _input_changed(self, field_id: str, text: str) -> None:
        if field_id not in self.fields:
            return
        self.values[field_id] = str(text or "")
        self.explicit_overrides.pop(field_id, None)
        self._sync_button()

    def set_explicit_override(
        self,
        field_id: str,
        values: list[str] | tuple[str, ...],
        *,
        qualifier: str = "",
        reason: str = "Explicit Product Pack conflict alternative confirmed by the user.",
    ) -> bool:
        """Install one exact user-confirmed alternative for an unresolved field."""

        identifier = str(field_id or "").strip()
        field = self.fields.get(identifier)
        if field is None:
            return False
        cleaned = [str(value).strip() for value in values if str(value).strip()]
        if not cleaned:
            return False

        display = " + ".join(cleaned)
        if qualifier.strip():
            display = f"{display} {qualifier.strip()}".strip()
        editor = self.inputs.get(identifier)
        if editor is not None:
            editor.setText(display)
        self.values[identifier] = display
        self.explicit_overrides[identifier] = {
            **required_override_binding(field),
            "values": cleaned,
            "qualifier": str(qualifier or "").strip(),
            "source_type": "user",
            "reason": str(reason or "").strip(),
        }
        self._sync_button()
        return True

    def _manual_count(self) -> int:
        return sum(
            bool(self.explicit_overrides.get(identifier))
            or bool(self.values.get(identifier, "").strip())
            for identifier in self.fields
        )

    def _sync_button(self) -> None:
        result = getattr(self.window, "current_result", None)
        if result is None or not result.plan_summary:
            self.window.real_start_button.setEnabled(False)
            self.window.real_start_button.setToolTip("请先完成 Step 3 Resolver + Fill Plan。")
            return
        if self.window.runner.is_running or self.window.execution_runner.is_running:
            self.window.real_start_button.setEnabled(False)
            self.window.real_start_button.setToolTip("当前已有准备流程或真实执行正在运行。")
            return

        scope = self.window.real_scope_combo.currentData()
        if scope == FULL_STEP3 and self.fields:
            self.window.real_start_button.setEnabled(result.ready > 0 or bool(self.fields))
            manual = self._manual_count()
            automatic = self._automatic_count()
            self.window.real_start_button.setToolTip(
                f"可直接开始；{manual} 个使用用户值 · {automatic} 个 unresolved required 使用机械兜底。"
            )
            return

        self.window.real_start_button.setEnabled(result.ready > 0)
        if result.ready <= 0:
            self.window.real_start_button.setToolTip("当前 Fill Plan 没有 READY 字段。")

    def _is_price_field(self, identifier: str) -> bool:
        field = self.fields.get(identifier) or {}
        return str(field.get("attribute_key") or "") in PRICE_DECISION_KEYS

    def _automatic_count(self) -> int:
        return sum(
            1
            for identifier in self.fields
            if not self._is_price_field(identifier)
            and not self.explicit_overrides.get(identifier)
            and not self.values.get(identifier, "").strip()
        )

    def _merged_overrides(self, *, include_fallback: bool = True) -> list[dict[str, Any]]:
        """User value wins; otherwise generate fallback for every blocked required field.

        Price fields never receive the generic fallback (a numeric ``1`` would be
        a real selling price): an empty price box keeps the account default when
        it is READY, and stays BLOCKED otherwise.
        """

        overrides: list[dict[str, Any]] = []
        for identifier, field in self.fields.items():
            explicit = self.explicit_overrides.get(identifier)
            if explicit is not None:
                overrides.append(dict(explicit))
                continue

            value = self.values.get(identifier, "").strip()
            if value:
                overrides.append(
                    {
                        **required_override_binding(field),
                        "values": [value],
                        "source_type": "user",
                    }
                )
            elif include_fallback and not self._is_price_field(identifier):
                overrides.append(required_fallback_override(field))
        return overrides

    def _write_overrides(self, *, include_fallback: bool = True) -> Path | None:
        result = getattr(self.window, "current_result", None)
        if result is None:
            return None
        schema_path = latest_live_schema(result.run_dir)
        if schema_path is None:
            raise RuntimeError("找不到当前 run 的 live schema，无法保存必填补充值。")
        path = schema_path.with_name("required-overrides.json")
        overrides = self._merged_overrides(include_fallback=include_fallback)
        if not overrides:
            if path.exists():
                path.unlink()
            return None
        path.write_text(
            json.dumps({"overrides": overrides}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return path

    def request_start(self, _checked: bool = False) -> None:
        """Run canonical preflight and automatically cover unresolved required gaps."""

        result = getattr(self.window, "current_result", None)
        if self.window.runner.is_running or self.window.execution_runner.is_running:
            QMessageBox.warning(self.window, "无法开始真实填写", "当前已有准备流程或真实执行正在运行。")
            return
        if result is None or not result.plan_summary:
            QMessageBox.warning(self.window, "无法开始真实填写", "请先完成 Step 3 Resolver + Fill Plan。")
            return
        if result.ready <= 0 and not self.fields:
            QMessageBox.warning(self.window, "没有可填写字段", "当前 Fill Plan 没有 READY 或待兜底的必填字段，真实填写保持锁定。")
            return

        scope = self.window.real_scope_combo.currentData()
        try:
            if scope == FULL_STEP3:
                path = self._write_overrides()
                if self.fields:
                    manual = self._manual_count()
                    automatic = self._automatic_count()
                    self.window.fields_hint.setText(
                        f"必填预检完成 · 用户值 {manual} · 自动兜底 {automatic}"
                    )
                    self.window.real_policy_hint.setText(
                        "AI READY 字段按原流程自动填写；其余 unresolved required 使用现有机械兜底。"
                        "浏览器参考卡只显示信息，不改变填写流程。"
                    )
                    append = getattr(self.window, "_append_log", None)
                    if callable(append):
                        append(
                            f"[required-preflight] overrides={path or 'none'} "
                            f"user={manual} fallback_candidates={automatic} ai_calls=0"
                        )
            else:
                # Section scope never generates mechanical fallbacks, but values
                # the user typed (e.g. a price override) must still be honoured
                # instead of being silently discarded.
                path = (
                    self._write_overrides(include_fallback=False)
                    if self._manual_count()
                    else None
                )
                if path is None:
                    schema_path = latest_live_schema(result.run_dir)
                    if schema_path is not None:
                        stale = schema_path.with_name("required-overrides.json")
                        if stale.exists():
                            stale.unlink()
        except Exception as exc:
            show_error(self.window, "必填字段兜底失败", exc, critical=True)
            return

        self._original_start()

    def _on_start_clicked(self, _checked: bool = False) -> None:
        self.request_start(_checked)


def install_required_input_support(window: Any) -> RequiredInputSupport:
    support = RequiredInputSupport(window)
    window._required_input_support = support
    return support
