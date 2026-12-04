"""User price override contract.

Base Price / Selling Price are READY from the account default (6000 / 5000,
``source_type=config``). AGENTS.md lets the user replace that price for one
product with ``source_type=user``; the value must still pass hard validation and
the price relation, and an invalid request must fail closed instead of quietly
writing the account default. Prices never receive the generic required fallback.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.ai_decisions import (
    BUSINESS_LOCKED,
    AIDecisionPacket,
    FieldDecision,
    field_id,
    schema_digest,
)
from app.business_fields import generated_business_bundle
from app.evidence_contract import ProductIdentity
from app.fill_plan import BLOCKED, READY, build_live_fill_plan
from app.fill_plan_report import write_fill_plan_json
from app.live_schema import write_live_schema
from app.required_overrides import (
    apply_required_overrides,
    load_required_blocked_fields,
    required_fallback_override,
    required_override_binding,
    write_required_fallback_overrides,
)


URL = "https://detail.1688.com/offer/850845635717.html"
SECTION = "Price, Stock and Shipping Information"


def _price_field(key: str, label: str) -> dict:
    return {
        "attribute_key": key,
        "label": label,
        "section_heading": SECTION,
        "required": True,
        "multi_value": False,
        "options": [],
        "qualifier_options": [],
        "help_text": "",
        "context_text": "",
        "controls": [
            {"id": key, "name": f"{key}_0_value", "type": "text", "field_kind": "input"}
        ],
    }


def _fields() -> list[dict]:
    return [
        _price_field("mrp", "Base Price"),
        _price_field("flipkart_selling_price", "Selling Price"),
    ]


def _plan(fields: list[dict]):
    packet = AIDecisionPacket(
        identity=ProductIdentity(),
        schema_sha256=schema_digest(fields),
        source_manifest_sha256="0" * 64,
        decisions=[
            FieldDecision(field_id=field_id(field), status=BUSINESS_LOCKED)
            for field in fields
        ],
    )
    return build_live_fill_plan(packet, fields, generated_business_bundle(URL, sku="812345678901"))


def _user(field: dict, value: str) -> dict:
    return {**required_override_binding(field), "values": [value], "source_type": "user"}


def _by_key(plan) -> dict:
    return {item.attribute_key: item for item in plan.items}


def test_account_default_prices_are_ready_from_config() -> None:
    items = _by_key(_plan(_fields()))
    assert items["mrp"].action == READY
    assert items["mrp"].resolution.answer_values == ["6000"]
    assert items["mrp"].resolution.source_type == "config"
    assert items["flipkart_selling_price"].resolution.answer_values == ["5000"]


def test_explicit_user_price_replaces_the_account_default() -> None:
    fields = _fields()
    plan = _plan(fields)

    result = apply_required_overrides(plan, fields, [_user(fields[0], "8,000")])

    items = _by_key(plan)
    assert result["applied"] == 1
    assert result["skipped_current_ready"] == 0
    assert items["mrp"].action == READY
    assert items["mrp"].resolution.answer_values == ["8000"]
    assert items["mrp"].resolution.source_type == "user"
    # The other price keeps its account default.
    assert items["flipkart_selling_price"].resolution.answer_values == ["5000"]
    assert items["flipkart_selling_price"].resolution.source_type == "config"


def test_invalid_user_price_fails_closed_instead_of_using_the_default() -> None:
    fields = _fields()
    plan = _plan(fields)

    result = apply_required_overrides(plan, fields, [_user(fields[0], "cheap")])

    item = _by_key(plan)["mrp"]
    assert result["isolated_failed"] == 1
    assert item.action == BLOCKED
    assert "拒绝回退到账号默认价格" in item.reason


def test_user_selling_price_above_mrp_blocks_both_prices() -> None:
    fields = _fields()
    plan = _plan(fields)

    apply_required_overrides(plan, fields, [_user(fields[1], "7000")])

    items = _by_key(plan)
    assert items["mrp"].action == BLOCKED
    assert items["flipkart_selling_price"].action == BLOCKED
    assert "价格关系无效" in items["mrp"].reason


def test_relation_check_understands_thousands_separators() -> None:
    fields = _fields()
    plan = _plan(fields)
    items = _by_key(plan)
    # Simulate values that already carry separators (e.g. a text control).
    items["mrp"].resolution.answer_values = ["6,000"]
    items["flipkart_selling_price"].resolution.answer_values = ["7,000"]

    apply_required_overrides(plan, fields, [])

    assert items["mrp"].action == BLOCKED
    assert items["flipkart_selling_price"].action == BLOCKED


def test_price_fields_never_receive_the_generic_numeric_fallback() -> None:
    fields = _fields()
    plan = _plan(fields)
    item = _by_key(plan)["mrp"]
    item.action = BLOCKED
    item.resolution.source_type = None

    result = apply_required_overrides(plan, fields, [required_fallback_override(fields[0])])

    assert result["applied"] == 0
    assert result["isolated_failed"] == 1
    assert item.action == BLOCKED
    assert item.resolution.answer_values != ["1"]


def test_fallback_source_cannot_replace_a_config_price() -> None:
    fields = _fields()
    plan = _plan(fields)

    result = apply_required_overrides(plan, fields, [required_fallback_override(fields[0])])

    assert result["applied"] == 0
    assert result["skipped_current_ready"] == 1
    assert _by_key(plan)["mrp"].resolution.answer_values == ["6000"]


def _write_inputs(tmp_path: Path, *, mrp_blocked: bool = False) -> tuple[Path, Path]:
    fields = _fields()
    plan = _plan(fields)
    if mrp_blocked:
        item = _by_key(plan)["mrp"]
        item.action = BLOCKED
        item.resolution.source_type = None
    plan_path = write_fill_plan_json(plan, tmp_path / "fill-plan.json")
    schema_path = tmp_path / "live-schema.json"
    write_live_schema(fields, schema_path)
    return plan_path, schema_path


def test_gui_loader_lists_default_prices_only_when_asked(tmp_path: Path) -> None:
    plan_path, schema_path = _write_inputs(tmp_path)

    assert load_required_blocked_fields(plan_path, schema_path) == []

    listed = load_required_blocked_fields(plan_path, schema_path, include_price_overrides=True)
    assert [item["field"]["attribute_key"] for item in listed] == ["mrp", "flipkart_selling_price"]
    assert all(item["price_override"] for item in listed)
    assert listed[0]["current_values"] == ["6000"]


def test_batch_fallback_writer_skips_blocked_prices(tmp_path: Path) -> None:
    plan_path, schema_path = _write_inputs(tmp_path, mrp_blocked=True)

    summary = write_required_fallback_overrides(plan_path, schema_path)

    assert summary["count"] == 0
    assert not (tmp_path / "required-overrides.json").exists()
    payload = json.loads(plan_path.read_text(encoding="utf-8"))
    assert any(item["action"] == "blocked" for item in payload["items"])


def test_gui_merge_never_sends_price_fallback_and_keeps_typed_price() -> None:
    from types import SimpleNamespace

    from gui.required_input_support import RequiredInputSupport

    fields = _fields()
    note = {**_price_field("required_note", "Required Note"), "section_heading": "Product Description"}
    fake = SimpleNamespace(
        fields={field_id(fields[0]): fields[0], field_id(fields[1]): fields[1], field_id(note): note},
        explicit_overrides={},
        values={field_id(fields[0]): "", field_id(fields[1]): "4500", field_id(note): ""},
    )
    fake._is_price_field = lambda identifier: RequiredInputSupport._is_price_field(fake, identifier)

    merged = RequiredInputSupport._merged_overrides(fake)
    by_id = {item["field_id"]: item for item in merged}

    assert field_id(fields[0]) not in by_id  # empty price keeps the account default
    assert by_id[field_id(fields[1])]["values"] == ["4500"]
    assert by_id[field_id(fields[1])]["source_type"] == "user"
    assert by_id[field_id(note)]["source_type"] == "fallback"
    assert RequiredInputSupport._automatic_count(fake) == 1

    section_only = RequiredInputSupport._merged_overrides(fake, include_fallback=False)
    assert [item["field_id"] for item in section_only] == [field_id(fields[1])]
