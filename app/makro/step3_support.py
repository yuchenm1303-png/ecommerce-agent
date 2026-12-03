"""Step 3 execution helpers shared by the production and legacy executors.

These used to live in the legacy ``makro_preview_listing.py`` CLI, which made the
core library (``app.makro.execution`` / ``fast_execution``) import a top-level
script. Moved here verbatim; the CLI re-exports them for compatibility.
"""

from __future__ import annotations

import re
from typing import Any

from app.fill_plan import BLOCKED, LiveFillPlan, LiveFillPlanItem
from app.makro import base_section_title, is_listing_url
from app.makro.direct_visual_hold import is_listing_attribute_field
from app.makro.domain import MakroDomainAdapter
from app.makro.listing_preflight import CORE_FORM_SECTIONS
from app.review_preview import execution_answer_for_item, preview_mode_for_item
from app.source_bundle import normalize_key

PRODUCT_PHOTOS = "Product Photos"
DIAGNOSTIC_SCREENSHOT_TIMEOUT_MS = 5_000


def _assert_single_listing_tab(context: Any) -> None:
    listing_pages = [page for page in context.pages if is_listing_url(page.url)]
    if len(listing_pages) != 1:
        raise RuntimeError(
            f"Add Listing tab 必须恰好 1 个，当前 {len(listing_pages)} 个；已停止。"
        )


def _assert_clean_step3_start(adapter: MakroDomainAdapter) -> None:
    expanded = [
        title
        for title in (*CORE_FORM_SECTIONS, PRODUCT_PHOTOS)
        if (section := adapter.find_section(title)) is not None
        and not section.get("has_edit")
    ]
    if expanded:
        raise RuntimeError(
            "检测到仍处于编辑状态的 section："
            + " | ".join(expanded)
            + "。请先人工 Save/Cancel 当前未保存内容，再运行完整验收。"
        )


def _identity(attribute_key: str, label: str, section_heading: str) -> tuple[str, str, str]:
    return (
        normalize_key(attribute_key),
        normalize_key(label),
        normalize_key(base_section_title(section_heading)),
    )


def _field_identity(field: dict[str, Any]) -> tuple[str, str, str]:
    return _identity(
        str(field.get("attribute_key") or ""),
        str(field.get("label") or ""),
        str(field.get("section_heading") or ""),
    )


def _item_identity(item: LiveFillPlanItem) -> tuple[str, str, str]:
    return _identity(item.attribute_key, item.label, item.section_heading)


def _has_existing_value(field: dict[str, Any]) -> bool:
    placeholders = {"selectone", "select", "choose", "请选择"}
    for control in field.get("controls") or []:
        if control.get("value_recorded") and str(control.get("value") or "").strip():
            return True
        for option in control.get("options") or []:
            if not option.get("selected"):
                continue
            visible = str(option.get("text") or option.get("value") or "").strip()
            if visible and normalize_key(visible) not in placeholders:
                return True
    return False


def _safe_name(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip()).strip("-")
    return text or "section"


def _section_candidates(
    plan: LiveFillPlan,
    section_title: str,
    *,
    include_review_candidates: bool,
) -> list[LiveFillPlanItem]:
    wanted = base_section_title(section_title)
    return [
        item
        for item in plan.items
        if base_section_title(item.section_heading) == wanted
        and preview_mode_for_item(
            item,
            include_review_candidates=include_review_candidates,
        )
        is not None
    ]


def _live_fields(
    adapter: MakroDomainAdapter,
    section_path: str,
    *,
    wait_ms: int,
    max_scroll_steps: int,
) -> list[dict[str, Any]]:
    controls = adapter.scan_section_fields(
        section_path,
        include_values=True,
        wait_ms=wait_ms,
        max_scroll_steps=max_scroll_steps,
    )
    return [
        field
        for field in adapter.build_semantic_fields(controls)
        if is_listing_attribute_field(field)
    ]


def _fields_by_identity(
    fields: list[dict[str, Any]],
) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    output: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for field in fields:
        output.setdefault(_field_identity(field), []).append(field)
    return output


def _base_result_payload(item: LiveFillPlanItem, mode: str | None) -> dict[str, Any]:
    record = item.resolution
    return {
        "attribute_key": item.attribute_key,
        "label": item.label,
        "question_number": item.question_number,
        "question": item.question,
        "match_basis": item.match_basis,
        "preview_mode": mode,
        "original_status": record.status,
        "eligible_for_autofill": record.eligible_for_autofill,
        "preview_eligible": record.preview_eligible,
        "gate_reason": record.gate_reason,
        "answer": record.answer,
        "answer_values": record.answer_values,
        "qualifier": record.qualifier,
        "confidence": record.confidence,
        "source_type": record.source_type,
        "source_reference": record.source_reference,
        "evidence": record.evidence,
    }


def _open_and_index_section(
    adapter: MakroDomainAdapter,
    section_title: str,
    *,
    wait_ms: int,
    max_scroll_steps: int,
) -> tuple[str, dict[tuple[str, str, str], list[dict[str, Any]]]]:
    section = adapter.find_section(section_title)
    if section is None:
        raise RuntimeError(f"当前页面找不到 section：{section_title}")
    adapter.open_section_for_edit(section)
    section = adapter.find_section(section_title) or section
    section_path = str(section.get("path") or "")
    if not section_path:
        raise RuntimeError(f"section {section_title!r} 缺少稳定 DOM path。")
    fields = _live_fields(
        adapter,
        section_path,
        wait_ms=wait_ms,
        max_scroll_steps=max_scroll_steps,
    )
    return section_path, _fields_by_identity(fields)


def _verify_saved_values(
    adapter: MakroDomainAdapter,
    candidates: list[LiveFillPlanItem],
    validated_identities: set[tuple[str, str, str]],
    section_title: str,
    *,
    include_review_candidates: bool,
    wait_ms: int,
    max_scroll_steps: int,
) -> tuple[list[dict[str, Any]], list[str]]:
    section_path, live = _open_and_index_section(
        adapter,
        section_title,
        wait_ms=wait_ms,
        max_scroll_steps=max_scroll_steps,
    )
    verifications: list[dict[str, Any]] = []
    errors: list[str] = []
    for item in candidates:
        identity = _item_identity(item)
        if identity not in validated_identities:
            continue
        mode = preview_mode_for_item(
            item,
            include_review_candidates=include_review_candidates,
        )
        matches = live.get(identity, [])
        if len(matches) != 1:
            errors.append(
                f"{item.label}: Save 后 live field 匹配数={len(matches)}，期望 1。"
            )
            continue
        answer = execution_answer_for_item(
            item,
            include_review_candidates=include_review_candidates,
        )
        verification = adapter.verify_resolved_field(
            matches[0],
            answer,
            section_path=section_path,
        )
        payload = verification.as_dict()
        payload["preview_mode"] = mode
        payload["question_number"] = item.question_number
        payload["question"] = item.question
        verifications.append(payload)
        if verification.status != "persisted_verified":
            errors.append(f"{item.label}: {verification.detail}")

    errors.extend(adapter.visible_section_errors(section_path))
    return verifications, errors


def _totals(section_reports: list[dict[str, Any]]) -> dict[str, int]:
    keys = (
        "candidate_count",
        "writes_attempted",
        "review_candidates_attempted",
        "validated",
        "validation_failed",
        "fill_error",
        "skipped_existing",
        "skipped_live_match",
        "optional_prewrite_skipped",
        "persisted_verified",
        "review_candidates_persisted",
        "persisted_validation_failed",
    )
    return {
        key: sum(int(report.get(key) or 0) for report in section_reports)
        for key in keys
    }


def _blocked_reason_summary(plan: LiveFillPlan) -> dict[str, int]:
    output: dict[str, int] = {}
    for item in plan.items:
        if item.action != BLOCKED:
            continue
        reason = item.resolution.gate_reason or f"resolver_{item.resolution.status}"
        output[reason] = output.get(reason, 0) + 1
    return dict(sorted(output.items()))


def _completion_summary(
    section_reports: list[dict[str, Any]],
    photo_report: dict[str, Any] | None,
    plan_summary: dict[str, Any],
) -> dict[str, Any]:
    by_section = {str(item.get("section") or ""): item for item in section_reports}
    required_cards = (
        "Price, Stock and Shipping Information",
        "Product Description",
    )
    required_persisted = all(
        by_section.get(title, {}).get("status") == "persisted_verified"
        for title in required_cards
    )
    additional = by_section.get("Additional Description", {})
    additional_ok = additional.get("status") in {"persisted_verified", "no_candidates"}

    photos_requested = bool(
        photo_report and int(photo_report.get("requested") or 0) > 0
    )
    photos_persisted = bool(
        photo_report
        and photo_report.get("status") == "persisted_verified"
        and int((photo_report.get("persistence") or {}).get("final_count") or 0) >= 1
    )
    photo_requirement_satisfied = bool(
        photo_report and (not photos_requested or photos_persisted)
    )
    draft_persisted_complete = (
        required_persisted and additional_ok and photo_requirement_satisfied
    )
    review_persisted = sum(
        int(report.get("review_candidates_persisted") or 0)
        for report in section_reports
    )
    required_blocked = int(plan_summary.get("required_blocked") or 0)
    return {
        "required_field_cards_persisted": required_persisted,
        "additional_description_ok": additional_ok,
        "photos_requested": photos_requested,
        "photos_persisted": photos_persisted,
        "photo_requirement_satisfied": photo_requirement_satisfied,
        "review_candidates_persisted": review_persisted,
        "required_blocked": required_blocked,
        "draft_persisted_complete": draft_persisted_complete,
        "autofill_safe_complete": (
            draft_persisted_complete
            and review_persisted == 0
            and required_blocked == 0
        ),
        "send_to_qc_allowed_by_this_runner": False,
    }


__all__ = [
    "_assert_single_listing_tab",
    "_assert_clean_step3_start",
    "_identity",
    "_field_identity",
    "_item_identity",
    "_has_existing_value",
    "_safe_name",
    "_section_candidates",
    "_live_fields",
    "_fields_by_identity",
    "_base_result_payload",
    "_open_and_index_section",
    "_verify_saved_values",
    "_totals",
    "_blocked_reason_summary",
    "_completion_summary",
    "execution_answer_for_item",
    "preview_mode_for_item",
]
