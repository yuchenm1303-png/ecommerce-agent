from __future__ import annotations

from app.ai_decisions import (
    CONFLICT,
    MISSING,
    READY as AI_READY,
    REVIEW,
    AIDecisionPacket,
    DecisionCitation,
    FieldDecision,
    field_id,
)
from app.evidence_contract import ProductIdentity
from app.fill_plan import (
    BLOCKED,
    GATE_AI_CONFLICT,
    GATE_AI_MISSING,
    GATE_AI_REVIEW,
    GATE_BUSINESS_LOCKED,
    GATE_HARD_FIELD_CONSTRAINT,
    READY,
    build_live_fill_plan,
)
from app.source_bundle import ProductSourceBundle


def field(
    key: str,
    label: str,
    *,
    required: bool = True,
    section: str = "Product Description",
    options: tuple[str, ...] = (),
    multi_value: bool = False,
    qualifier_options: tuple[str, ...] = (),
    context_text: str = "",
    controls=(),
):
    return {
        "attribute_key": key,
        "label": label,
        "section_heading": section,
        "required": required,
        "multi_value": multi_value,
        "options": [{"text": item, "value": item} for item in options],
        "qualifier_options": list(qualifier_options),
        "context_text": context_text,
        "controls": list(controls) or _default_controls(key, options, qualifier_options),
    }


def _default_controls(key, options, qualifier_options):
    """Model the live writable control a real schema scan would capture.

    Fill Plan fails closed for fields without a supported live execution
    contract, so fixtures must describe a real control family.
    """
    if options:
        value = {
            "id": key,
            "field_kind": "select",
            "options": [{"text": item, "value": item} for item in options],
        }
    else:
        value = {"id": key, "field_kind": "input", "type": "text"}
    controls = [value]
    if qualifier_options:
        controls.append(
            {
                "id": f"{key}_qualifier",
                "name": f"{key}_qualifier",
                "field_kind": "select",
                "options": [{"text": item, "value": item} for item in qualifier_options],
            }
        )
    return controls


def packet(fields, decisions):
    del fields
    return AIDecisionPacket(
        identity=ProductIdentity(sku="SKU-1"),
        schema_sha256="",
        source_manifest_sha256="",
        decisions=decisions,
        extractor="fake-ai",
    )


def decision(target, status, values=(), *, evidence="visible proof", confidence=0.9, qualifier=""):
    citations = []
    if evidence:
        citations = [
            DecisionCitation(
                source_reference="image:001",
                evidence_text=evidence,
            )
        ]
    return FieldDecision(
        field_id=field_id(target),
        status=status,
        values=list(values),
        qualifier=qualifier,
        confidence=confidence,
        citations=citations,
        reason="AI semantic decision",
    )


def add_structured(bundle: ProductSourceBundle, key: str, value: str):
    bundle.add_evidence(
        key=key,
        value=value,
        source_type="structured",
        source_reference=f"products.xlsx:{key}",
        priority=10,
        confidence=1.0,
        evidence_text=f"{key}: {value}",
    )


def test_ai_ready_is_authoritative_and_flows_directly_to_fill_plan():
    colour = field("colour", "Colour", options=("Black", "White"))
    plan = build_live_fill_plan(
        packet([colour], [decision(colour, AI_READY, ("Black",))]),
        [colour],
        ProductSourceBundle(),
    )

    item = plan.items[0]
    assert item.action == READY
    assert item.resolution.answer_values == ["Black"]
    assert item.resolution.source_type == "ai_decision"
    assert item.resolution.eligible_for_autofill is True


def test_ai_ready_outside_live_option_domain_is_blocked_without_rewriting_answer():
    colour = field(
        "colour",
        "Colour",
        options=("Black", "White"),
        controls=(
            {
                "name": "colour_0_value",
                "field_kind": "select",
                "options": [
                    {"text": "Black", "value": "Black"},
                    {"text": "White", "value": "White"},
                ],
            },
        ),
    )
    plan = build_live_fill_plan(
        packet([colour], [decision(colour, AI_READY, ("Dark",))]),
        [colour],
        ProductSourceBundle(),
    )

    # Python never re-judges the AI semantics, but a value the live control
    # cannot accept is a mechanical hard guard: fail closed, answer untouched.
    assert plan.items[0].action == BLOCKED
    assert plan.items[0].resolution.answer_values == ["Dark"]
    assert plan.items[0].resolution.gate_reason == GATE_HARD_FIELD_CONSTRAINT


def test_multiple_values_on_single_value_control_fail_closed_without_rewrite():
    feature = field("feature", "Feature", multi_value=False)
    plan = build_live_fill_plan(
        packet([feature], [decision(feature, AI_READY, ("A", "B"))]),
        [feature],
        ProductSourceBundle(),
    )

    assert plan.items[0].action == BLOCKED
    assert plan.items[0].resolution.answer_values == ["A", "B"]
    assert plan.items[0].resolution.gate_reason == GATE_HARD_FIELD_CONSTRAINT


def test_qualifier_conflicting_with_fixed_unit_fails_closed_without_conversion():
    weight = field(
        "weight",
        "Weight",
        context_text="Weight *KG",
        controls=({"type": "number", "inputmode": "decimal", "context_text": "Weight *KG"},),
    )
    plan = build_live_fill_plan(
        packet([weight], [decision(weight, AI_READY, ("285",), qualifier="g")]),
        [weight],
        ProductSourceBundle(),
    )

    item = plan.items[0]
    # No silent g -> KG conversion and no write into the wrong unit.
    assert item.action == BLOCKED
    assert item.resolution.answer_values == ["285"]
    assert item.resolution.qualifier == "g"
    assert item.resolution.gate_reason == GATE_HARD_FIELD_CONSTRAINT


def test_ai_ready_survives_schema_only_to_full_dom_rebind_unchanged():
    numeric_control = {
        "id": "bluetooth_range",
        "type": "number",
        "inputmode": "decimal",
        "field_kind": "input",
    }
    planned = field("bluetooth_range", "Bluetooth Range", controls=(numeric_control,))
    resolved = decision(planned, AI_READY, ("33",), qualifier="Feet")
    first = build_live_fill_plan(packet([planned], [resolved]), [planned], ProductSourceBundle())

    current = {
        **planned,
        "controls": [
            {
                "id": "bluetooth_range",
                "name": "bluetooth_range_0_value",
                "type": "number",
                "inputmode": "decimal",
                "field_kind": "input",
                "min": "0",
                "max": "1000",
            }
        ],
    }
    second = build_live_fill_plan(packet([current], [resolved]), [current], ProductSourceBundle())

    # The rebind is deterministic: the same AI answer yields the same plan
    # action. A unit-bearing answer on a live control with neither a qualifier
    # control nor a fixed unit cannot be written safely, so both fail closed.
    assert first.items[0].action == second.items[0].action == BLOCKED
    assert second.items[0].resolution.answer_values == ["33"]
    assert second.items[0].resolution.qualifier == "Feet"
    assert second.items[0].resolution.gate_reason == GATE_HARD_FIELD_CONSTRAINT


def test_ai_review_is_previewable_but_not_promoted_by_python():
    camera = field("camera_type", "Camera Type")
    plan = build_live_fill_plan(
        packet([camera], [decision(camera, REVIEW, ("Dashboard",), confidence=0.72)]),
        [camera],
        ProductSourceBundle(),
    )

    item = plan.items[0]
    assert item.action == BLOCKED
    assert item.resolution.preview_eligible is True
    assert item.resolution.gate_reason == GATE_AI_REVIEW


def test_ai_conflict_and_missing_remain_ai_owned_blocked_states():
    resolution = field("recording_resolution", "Recording Resolution")
    sensor = field("image_sensor", "Image Sensor")
    plan = build_live_fill_plan(
        packet(
            [resolution, sensor],
            [
                decision(resolution, CONFLICT, (), evidence=""),
                decision(sensor, MISSING, (), evidence=""),
            ],
        ),
        [resolution, sensor],
        ProductSourceBundle(),
    )

    assert [item.action for item in plan.items] == [BLOCKED, BLOCKED]
    assert plan.items[0].resolution.gate_reason == GATE_AI_CONFLICT
    assert plan.items[1].resolution.gate_reason == GATE_AI_MISSING


def test_business_field_still_requires_explicit_seller_data():
    selling = field(
        "flipkart_selling_price",
        "Your selling price",
        section="Price, Stock and Shipping Information",
    )
    guessed = decision(selling, AI_READY, ("899",))

    no_business_data = build_live_fill_plan(
        packet([selling], [guessed]),
        [selling],
        ProductSourceBundle(),
    )
    assert no_business_data.items[0].action == BLOCKED
    assert no_business_data.items[0].resolution.gate_reason == GATE_BUSINESS_LOCKED

    bundle = ProductSourceBundle()
    add_structured(bundle, "Selling Price", "899")
    explicit = build_live_fill_plan(
        packet([selling], [guessed]),
        [selling],
        bundle,
    )
    assert explicit.items[0].action == READY
    assert explicit.items[0].resolution.source_type == "structured"


def test_selling_price_above_mrp_blocks_only_explicit_business_fields():
    mrp = field("mrp", "Base Price", section="Price, Stock and Shipping Information")
    selling = field(
        "flipkart_selling_price",
        "Your selling price",
        section="Price, Stock and Shipping Information",
    )
    bundle = ProductSourceBundle()
    add_structured(bundle, "Base Price", "800")
    add_structured(bundle, "Selling Price", "899")

    plan = build_live_fill_plan(
        packet(
            [mrp, selling],
            [
                decision(mrp, MISSING, (), evidence=""),
                decision(selling, MISSING, (), evidence=""),
            ],
        ),
        [mrp, selling],
        bundle,
    )

    assert [item.action for item in plan.items] == [BLOCKED, BLOCKED]
    assert all("价格关系无效" in item.reason for item in plan.items)
