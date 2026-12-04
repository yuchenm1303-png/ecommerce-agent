import pytest

import app.business_fields as business_fields
from app.business_fields import (
    ACCOUNT_DEFAULT_PROFILE,
    BUSINESS_ATTRIBUTE_ALIASES,
    FIXED_COMMERCIAL_ACCOUNT_DEFAULTS,
    FIXED_ORDER_QUANTITY_ACCOUNT_DEFAULTS,
    MAKRO_ACCOUNT_FIXED_DEFAULTS,
    ORIGINAL_ACCOUNT_FIXED_DEFAULTS,
    generate_listing_sku,
    generated_business_bundle,
    is_business_question,
)


URL = "https://detail.1688.com/offer/850845635717.html?spm=tracking"


def test_generated_listing_sku_is_fresh_12_digit_numeric(monkeypatch):
    draws = iter((7, 8))
    limits: list[int] = []

    def fake_randbelow(limit: int) -> int:
        limits.append(limit)
        return next(draws)

    monkeypatch.setattr(business_fields.secrets, "randbelow", fake_randbelow)

    first = generate_listing_sku(URL)
    second = generate_listing_sku("https://detail.1688.com/offer/850845635717.html")

    assert first == "100000000007"
    assert second == "100000000008"
    assert first != second
    assert first.isdigit() and second.isdigit()
    assert len(first) == 12 and len(second) == 12
    assert limits == [900_000_000_000, 900_000_000_000]


def test_generated_sku_is_explicit_business_rule_not_product_evidence():
    sku = "812345678901"
    bundle = generated_business_bundle(URL, sku=sku)
    items = bundle.candidates(("SKU ID",))

    assert len(items) == 1
    assert items[0].source_type == "rule"
    assert items[0].source_reference == "generated:fresh-listing-sku"
    assert items[0].value == sku


def test_generated_business_bundle_rejects_invalid_explicit_sku():
    with pytest.raises(ValueError, match="12 位纯数字"):
        generated_business_bundle(URL, sku="not-a-sku")


def test_original_account_defaults_are_preserved_for_one_line_revert():
    original = {key: value for key, value, _source in ORIGINAL_ACCOUNT_FIXED_DEFAULTS}
    assert original == {
        "minimum_order_quantity": "1",
        "max_order_quantity_allowed": "99",
        "service_profile": "FBS",
        "shipping_days": "14",
        "forbid_shipping": "National",
        "country_of_origin": "China",
        "manufacturer_details": "LILI",
        "packer_details": "LILI",
        "importer_details": "LILI",
    }
    assert "mrp" not in original
    assert "flipkart_selling_price" not in original


def test_current_profile_uses_fixed_commercial_account_policy():
    assert ACCOUNT_DEFAULT_PROFILE == "fixed_commercial"
    assert MAKRO_ACCOUNT_FIXED_DEFAULTS is FIXED_COMMERCIAL_ACCOUNT_DEFAULTS
    assert MAKRO_ACCOUNT_FIXED_DEFAULTS is not FIXED_ORDER_QUANTITY_ACCOUNT_DEFAULTS
    expected = {
        "mrp": "6000",
        "flipkart_selling_price": "5000",
        "minimum_order_quantity": "1",
        "max_order_quantity_allowed": "99",
        "service_profile": "FBS",
        "shipping_days": "11",
        "forbid_shipping": "National",
        "country_of_origin": "China",
        "manufacturer_details": "LILI",
        "packer_details": "LILI",
        "importer_details": "LILI",
    }
    assert {key: value for key, value, _source in MAKRO_ACCOUNT_FIXED_DEFAULTS} == expected

    bundle = generated_business_bundle(URL, sku="812345678901")
    for attribute_key, expected_value in expected.items():
        items = bundle.candidates((attribute_key, *BUSINESS_ATTRIBUTE_ALIASES[attribute_key]))
        assert len(items) == 1
        assert items[0].value == expected_value
        assert items[0].source_type == "config"
        assert items[0].source_reference.startswith("account-default:")
        assert items[0].confidence == 1.0

    assert bundle.candidates(("mrp", *BUSINESS_ATTRIBUTE_ALIASES["mrp"]))[0].value == "6000"
    assert bundle.candidates(
        ("flipkart_selling_price", *BUSINESS_ATTRIBUTE_ALIASES["flipkart_selling_price"])
    )[0].value == "5000"


def test_account_fixed_labels_are_business_fields_and_skip_product_reasoning():
    labels = (
        "Base Price",
        "Your selling price",
        "Minimum Order Quantity (MinOQ)",
        "Maximum Order Quantity (MaxOQ)",
        "Fulfilment by",
        "Pick Pack SLA",
        "Selling region preference",
        "Country Of Origin",
        "Manufacturer Details",
        "Packer Details",
        "Importer Details",
    )
    assert all(is_business_question(label) for label in labels)


def test_listing_status_remains_unset():
    bundle = generated_business_bundle(URL, sku="812345678901")
    assert bundle.candidates(("listing_status", "Listing Status")) == []


def test_run_listing_sku_is_created_once_and_reused_by_later_stages(tmp_path):
    run_dir = tmp_path / "resolve-ai-1"
    first = business_fields.run_listing_sku(run_dir, URL)
    # Planner and executor run in separate processes with the same Resolver dir.
    second = business_fields.run_listing_sku(run_dir, URL)
    third = business_fields.run_listing_sku(run_dir, "https://detail.1688.com/offer/850845635717.html/")

    assert first == second == third
    assert len(first) == 12 and first.isdigit()
    assert (run_dir / business_fields.LISTING_SKU_SIDECAR).is_file()


def test_run_listing_sku_is_fresh_for_a_new_resolver_run(tmp_path, monkeypatch):
    draws = iter((1, 2))
    monkeypatch.setattr(business_fields.secrets, "randbelow", lambda _limit: next(draws))

    assert business_fields.run_listing_sku(tmp_path / "run-a", URL) == "100000000001"
    assert business_fields.run_listing_sku(tmp_path / "run-b", URL) == "100000000002"


def test_run_listing_sku_fails_closed_for_other_product_or_corrupt_record(tmp_path):
    run_dir = tmp_path / "resolve-ai-1"
    business_fields.run_listing_sku(run_dir, URL)
    with pytest.raises(ValueError, match="另一个商品链接"):
        business_fields.run_listing_sku(run_dir, "https://detail.1688.com/offer/1.html")

    (run_dir / business_fields.LISTING_SKU_SIDECAR).write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError, match="无法读取"):
        business_fields.run_listing_sku(run_dir, URL)


def test_bare_status_label_is_not_a_business_field():
    assert is_business_question("Listing Status") is True
    assert is_business_question("Status") is False
