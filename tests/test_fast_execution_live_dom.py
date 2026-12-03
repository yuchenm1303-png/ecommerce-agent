"""Production Step 3 executor against a captured Makro DOM in real Chromium.

``app.makro.fast_execution.fill_one_section`` is the function that actually
writes into Makro. Most executor tests target the legacy executor; this one
runs the production path end to end on the captured sports listing page:

live scan -> AI decisions -> build_live_fill_plan -> fill_one_section (preview)

and checks both the executor report and the values the DOM really holds.
Persistence (Save/reopen) needs the live portal and is not simulated here.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.ai_decisions import READY, AIDecisionPacket, DecisionCitation, FieldDecision, field_id
from app.evidence_contract import ProductIdentity
from app.fill_plan import BLOCKED, build_live_fill_plan
from app.source_bundle import ProductSourceBundle

FIXTURE = Path(__file__).parent / "fixtures" / "makro_listing_fixture_sports.html"
SECTION = "Product Description"


@pytest.fixture(scope="module")
def chromium_page():
    sync_api = pytest.importorskip("playwright.sync_api")
    try:
        playwright = sync_api.sync_playwright().start()
        browser = playwright.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"Chromium unavailable: {exc}")
    page = browser.new_page()
    yield page
    browser.close()
    playwright.stop()


def _decision(field: dict, values: list[str], qualifier: str = "") -> FieldDecision:
    return FieldDecision(
        field_id=field_id(field),
        status=READY,
        values=values,
        qualifier=qualifier,
        confidence=0.95,
        citations=[DecisionCitation(source_reference="text:001", evidence_text="supplier page")],
        reason="fixture decision",
    )


def _plan_for(fields: list[dict], answers: dict[str, tuple[list[str], str]]):
    by_key = {field["attribute_key"]: field for field in fields}
    decisions = [
        _decision(by_key[key], values, qualifier) for key, (values, qualifier) in answers.items()
    ]
    packet = AIDecisionPacket(
        identity=ProductIdentity(),
        schema_sha256="",
        source_manifest_sha256="",
        decisions=decisions,
        extractor="fixture",
    )
    return build_live_fill_plan(packet, fields, ProductSourceBundle())


def _value(page, selector: str) -> str:
    return page.locator(selector).first.input_value()


@pytest.mark.probe
def test_production_executor_writes_and_reads_back_every_control_family(chromium_page, tmp_path) -> None:
    from app.makro.domain import MakroDomainAdapter
    from app.makro.fast_execution import fill_one_section
    from makro_probe import scan_sections

    page = chromium_page
    page.set_content(FIXTURE.read_text(encoding="utf-8"), wait_until="load")
    sections, _controls, _stats = scan_sections(page, wait_ms=30, max_scroll_steps=30)
    fields = next(s for s in sections if SECTION in s["title"])["semantic_fields"]

    from app.live_field_contract import execution_contract

    depth = next(f for f in fields if f["attribute_key"] == "depth")
    depth_unit = next(
        option
        for option in execution_contract(depth)["qualifier_options"]
        if str(option).strip().casefold() == "cm"
    )
    answers = {
        # text fields (fast batch lane)
        "model_name": (["Acme Action Cam X1"], ""),
        "series": (["X Series"], ""),
        # closed-domain select
        "colour": (["Black"], ""),
        # numeric with a selectable unit (per-field lane)
        "depth": (["12.5"], depth_unit),
        # plain numeric
        "number_of_batteries": (["2"], ""),
        # repeatable multi-value text
        "sales_package": (["Action Camera", "USB Cable"], ""),
    }
    plan = _plan_for(fields, answers)
    ready = {item.attribute_key for item in plan.items if item.action != BLOCKED}
    assert set(answers) <= ready, f"plan blocked: {set(answers) - ready}"

    report = fill_one_section(
        MakroDomainAdapter(page),
        plan,
        SECTION,
        include_review_candidates=False,
        persist=False,
        scroll_wait_ms=30,
        max_scroll_steps=30,
        recheck_wait_ms=50,
        run_dir=tmp_path,
    )

    assert report["status"] == "preview_open", report
    assert report["fill_error"] == 0, report
    assert report["validation_failed"] == 0, report
    assert report["writes_attempted"] >= len(answers)
    assert report["fast_batch_verified"] >= 2  # model_name + series took the fast lane

    # What the DOM really holds after the executor's own readback.
    assert _value(page, '[name="model_name_0_value"]') == "Acme Action Cam X1"
    assert _value(page, '[name="series_0_value"]') == "X Series"
    assert _value(page, '[name="number_of_batteries_0_value"]') == "2"
    assert _value(page, '[name="depth_0_value"]') == "12.5"
    assert _value(page, '[name="depth_0_qualifier"]') == "cm"
    colour = page.locator('[name="colour_0_value"]').first.evaluate(
        "el => el.options[el.selectedIndex].text"
    )
    assert colour == "Black"
    package_values = [
        page.locator(f'[name="sales_package_{index}_value"]').first.input_value() for index in range(2)
    ]
    assert package_values == ["Action Camera", "USB Cable"]

    # Fields the plan did not cover stay untouched (no Python guessing).
    assert _value(page, '[name="battery_type_0_value"]') == ""


@pytest.mark.probe
def test_production_executor_never_writes_blocked_items(chromium_page, tmp_path) -> None:
    from app.makro.domain import MakroDomainAdapter
    from app.makro.fast_execution import fill_one_section
    from makro_probe import scan_sections

    page = chromium_page
    page.set_content(FIXTURE.read_text(encoding="utf-8"), wait_until="load")
    sections, _controls, _stats = scan_sections(page, wait_ms=30, max_scroll_steps=30)
    fields = next(s for s in sections if SECTION in s["title"])["semantic_fields"]

    # "Purple" is not a live Colour option: the hard guard blocks it.
    plan = _plan_for(fields, {"colour": (["Purple"], ""), "model_name": (["Acme X1"], "")})
    blocked = {item.attribute_key for item in plan.items if item.action == BLOCKED}
    assert "colour" in blocked

    report = fill_one_section(
        MakroDomainAdapter(page),
        plan,
        SECTION,
        include_review_candidates=False,
        persist=False,
        scroll_wait_ms=30,
        max_scroll_steps=30,
        recheck_wait_ms=50,
        run_dir=tmp_path,
    )
    assert report["fill_error"] == 0, report
    colour = page.locator('[name="colour_0_value"]').first.evaluate(
        "el => el.options[el.selectedIndex].text"
    )
    assert colour == "Select One"
    assert _value(page, '[name="model_name_0_value"]') == "Acme X1"
