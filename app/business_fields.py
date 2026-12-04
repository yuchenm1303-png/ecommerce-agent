from __future__ import annotations

import json
import secrets
from pathlib import Path
from urllib.parse import urlsplit

from .atomic_io import write_json_atomic
from .source_bundle import ProductSourceBundle, normalize_key


WARRANTY_SUMMARY_POLICY = "Manufacturing Quality Support"
WARRANTY_SERVICE_TYPE_POLICY = (
    "12-month limited quality support covers only inherent factory manufacturing defects. "
    "Any damage caused by daily wear, accidental impact, improper assembly or wrong usage will not be supported."
)

# Keep the original production defaults intact so temporary account policy can
# be reverted by changing one profile selector instead of restoring code.
ORIGINAL_ACCOUNT_FIXED_DEFAULTS: tuple[tuple[str, str, str], ...] = (
    ("minimum_order_quantity", "1", "account-default:min-order-quantity"),
    ("max_order_quantity_allowed", "99", "account-default:max-order-quantity"),
    ("service_profile", "FBS", "account-default:fulfilment-by"),
    ("shipping_days", "14", "account-default:pick-pack-sla"),
    ("forbid_shipping", "National", "account-default:selling-region"),
    ("country_of_origin", "China", "account-default:country-of-origin"),
    ("manufacturer_details", "LILI", "account-default:manufacturer-details"),
    ("packer_details", "LILI", "account-default:packer-details"),
    ("importer_details", "LILI", "account-default:importer-details"),
)

# Keep the previous temporary order-quantity profile intact. It remains
# available as a one-line rollback target and preserves the former behavior,
# including the normal resolver path for both price fields.
FIXED_ORDER_QUANTITY_ACCOUNT_DEFAULTS: tuple[tuple[str, str, str], ...] = (
    ("minimum_order_quantity", "1", "account-default:min-order-quantity"),
    ("max_order_quantity_allowed", "6000", "account-default:max-order-quantity"),
    ("service_profile", "FBS", "account-default:fulfilment-by"),
    ("shipping_days", "14", "account-default:pick-pack-sla"),
    ("forbid_shipping", "National", "account-default:selling-region"),
    ("country_of_origin", "China", "account-default:country-of-origin"),
    ("manufacturer_details", "LILI", "account-default:manufacturer-details"),
    ("packer_details", "LILI", "account-default:packer-details"),
    ("importer_details", "LILI", "account-default:importer-details"),
)

# Current seller policy. Keep the established automatic price placeholders
# exactly as before; the runtime HUD may explain/reference them, but it must not
# turn them into a blocking human-input gate.
FIXED_COMMERCIAL_ACCOUNT_DEFAULTS: tuple[tuple[str, str, str], ...] = (
    ("mrp", "6000", "account-default:base-price"),
    ("flipkart_selling_price", "5000", "account-default:selling-price"),
    ("minimum_order_quantity", "1", "account-default:min-order-quantity"),
    ("max_order_quantity_allowed", "99", "account-default:max-order-quantity"),
    ("service_profile", "FBS", "account-default:fulfilment-by"),
    ("shipping_days", "11", "account-default:pick-pack-sla"),
    ("forbid_shipping", "National", "account-default:selling-region"),
    ("country_of_origin", "China", "account-default:country-of-origin"),
    ("manufacturer_details", "LILI", "account-default:manufacturer-details"),
    ("packer_details", "LILI", "account-default:packer-details"),
    ("importer_details", "LILI", "account-default:importer-details"),
)

ACCOUNT_DEFAULT_PROFILE = "fixed_commercial"
_ACCOUNT_DEFAULT_PROFILES: dict[str, tuple[tuple[str, str, str], ...]] = {
    "original": ORIGINAL_ACCOUNT_FIXED_DEFAULTS,
    "fixed_order_quantity": FIXED_ORDER_QUANTITY_ACCOUNT_DEFAULTS,
    "fixed_commercial": FIXED_COMMERCIAL_ACCOUNT_DEFAULTS,
}
MAKRO_ACCOUNT_FIXED_DEFAULTS = _ACCOUNT_DEFAULT_PROFILES[ACCOUNT_DEFAULT_PROFILE]

BUSINESS_ATTRIBUTE_ALIASES: dict[str, tuple[str, ...]] = {
    "sku_id": ("sku", "sku id", "sku_id", "商品sku", "商品编码"),
    # A bare "status" label is not specific enough: a product attribute that is
    # literally called "Status" must not be silently locked as a seller field.
    "listing_status": ("listing status", "listing_status", "上架状态"),
    "mrp": ("mrp", "base price", "base_price", "原价", "基础价格"),
    "flipkart_selling_price": (
        "selling price",
        "your selling price",
        "flipkart_selling_price",
        "售价",
        "销售价",
    ),
    "minimum_order_quantity": (
        "minimum order quantity",
        "minimum order quantity (minoq)",
        "minoq",
        "minmoq",
        "min moq",
        "minimum_order_quantity",
        "最小起订量",
    ),
    "max_order_quantity_allowed": (
        "maximum order quantity",
        "maximum order quantity (maxoq)",
        "maxoq",
        "max moq",
        "max_order_quantity_allowed",
        "最大订购量",
    ),
    "shipping_days": ("shipping days", "pick pack sla", "shipping_days", "发货天数"),
    "service_profile": (
        "service profile",
        "service_profile",
        "fulfillment by",
        "fulfilment by",
        "fulfillment",
        "fbs",
    ),
    "forbid_shipping": (
        "selling region preference",
        "selling region",
        "shipping region",
        "forbid_shipping",
    ),
    "country_of_origin": (
        "country of origin",
        "country_of_origin",
        "origin country",
        "country of manufacture",
    ),
    "manufacturer_details": (
        "manufacturer details",
        "manufacturer detail",
        "manufacturer_details",
    ),
    "packer_details": (
        "packer details",
        "packer detail",
        "packer_details",
    ),
    "importer_details": (
        "importer details",
        "importer detail",
        "importer_details",
    ),
    "warranty_summary": (
        "warranty summary",
        "warranty_summary",
    ),
    "warranty_service_type": (
        "warranty service type",
        "warranty_service_type",
    ),
}

BUSINESS_ALLOWED_SOURCE_TYPES = {"structured", "business", "config", "rule"}

_BUSINESS_QUESTION_NAMES = {
    normalize_key(name)
    for attribute_key, aliases in BUSINESS_ATTRIBUTE_ALIASES.items()
    for name in (attribute_key, *aliases)
}
_BUSINESS_QUESTION_NAMES.update(
    normalize_key(name)
    for name in (
        "stock",
        "stock quantity",
        "available stock",
        "inventory",
        "inventory quantity",
        "quantity in stock",
    )
)


def is_business_question(question: str) -> bool:
    """Return whether a field is seller-operated rather than a product fact."""

    return normalize_key(question) in _BUSINESS_QUESTION_NAMES


def _stable_product_url(value: str) -> str:
    """Normalize only URL transport noise; never interpret product semantics."""

    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    path = parsed.path.rstrip("/") or "/"
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{path}"


def _validated_listing_sku(value: str) -> str:
    sku = str(value or "").strip()
    if len(sku) != 12 or not sku.isdigit():
        raise ValueError("自动生成 Makro SKU 必须是 12 位纯数字。")
    return sku


def generate_listing_sku(product_url: str) -> str:
    """Create a fresh 12-digit numeric seller SKU for one listing attempt.

    SKU is a seller-controlled identifier, not a product fact. Reusing a stable
    SKU for the same supplier URL is unsafe because Makro rejects an identifier
    that was already consumed by an earlier listing or test draft. Generate from
    a large cryptographic random space instead; callers that need the same value
    throughout one run must generate it once and pass it to
    ``generated_business_bundle``.
    """

    if not _stable_product_url(product_url):
        raise ValueError("自动生成 Makro SKU 需要有效 product URL。")

    # 100000000000..999999999999: 900 billion possible 12-digit values.
    return str(100_000_000_000 + secrets.randbelow(900_000_000_000))


LISTING_SKU_SIDECAR = "listing-sku.json"


def run_listing_sku(run_dir: str | Path, product_url: str) -> str:
    """Return the one Seller SKU owned by a Resolver run, creating it once.

    Resolver, read-only Fill Plan and the real executor are separate processes
    that all receive the same Resolver output directory (the folder holding
    ``ai-decisions.json``).  Persisting the generated SKU there guarantees the
    value reviewed in the read-only Fill Plan is exactly the value written to
    Makro, and a retry inside the same run does not drift.  A new Resolver run
    gets a new directory and therefore a fresh SKU.

    A sidecar that is unreadable or that belongs to a different product URL is
    a fail-closed error: silently minting a new value would reintroduce drift.
    """

    stable_url = _stable_product_url(product_url)
    if not stable_url:
        raise ValueError("自动生成 Makro SKU 需要有效 product URL。")
    path = Path(run_dir) / LISTING_SKU_SIDECAR
    if path.is_file():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"本次运行的 Seller SKU 记录无法读取：{path}（{exc}）") from exc
        if not isinstance(payload, dict):
            raise ValueError(f"本次运行的 Seller SKU 记录格式无效：{path}")
        recorded_url = _stable_product_url(str(payload.get("product_url") or ""))
        if recorded_url != stable_url:
            raise ValueError(
                "本次运行的 Seller SKU 属于另一个商品链接，拒绝复用："
                f"recorded={recorded_url or '<empty>'} current={stable_url}"
            )
        return _validated_listing_sku(str(payload.get("sku") or ""))

    sku = generate_listing_sku(product_url)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(
        path,
        {
            "sku": sku,
            "product_url": stable_url,
            "kind": "generated_seller_sku",
            "note": "Generated once per Resolver run; reused by Fill Plan and executor.",
        },
    )
    return sku


def _add_account_fixed_defaults(bundle: ProductSourceBundle) -> None:
    for attribute_key, value, source_reference in MAKRO_ACCOUNT_FIXED_DEFAULTS:
        bundle.add_evidence(
            key=attribute_key,
            value=value,
            source_type="config",
            source_reference=source_reference,
            priority=5,
            confidence=1.0,
            evidence_text=f"Makro account fixed default {attribute_key}={value}.",
            note="account-level seller default; fixed across listings; not inferred from product evidence",
        )


def generated_business_bundle(
    product_url: str,
    *,
    sku: str | None = None,
) -> ProductSourceBundle:
    """Return only mechanical seller/business policy that needs no product reasoning."""

    bundle = ProductSourceBundle(product_url=product_url or None)
    if not product_url.strip():
        return bundle
    resolved_sku = _validated_listing_sku(sku) if sku is not None else generate_listing_sku(product_url)
    bundle.add_evidence(
        key="SKU ID",
        value=resolved_sku,
        source_type="rule",
        source_reference="generated:fresh-listing-sku",
        priority=5,
        confidence=1.0,
        evidence_text=f"Automatically generated fresh seller SKU={resolved_sku} for this listing attempt.",
        note="mechanical seller identifier; not a product attribute",
    )
    _add_account_fixed_defaults(bundle)
    bundle.add_evidence(
        key="Warranty Summary",
        value=WARRANTY_SUMMARY_POLICY,
        source_type="rule",
        source_reference="policy:listing-content:warranty-summary",
        priority=10,
        confidence=1.0,
        evidence_text=f"Seller warranty policy Warranty Summary={WARRANTY_SUMMARY_POLICY}.",
        note="seller policy supplied for all products; not inferred from product evidence",
    )
    bundle.add_evidence(
        key="Warranty Service Type",
        value=WARRANTY_SERVICE_TYPE_POLICY,
        source_type="rule",
        source_reference="policy:listing-content:warranty-service-type",
        priority=10,
        confidence=1.0,
        evidence_text=f"Seller warranty policy Warranty Service Type={WARRANTY_SERVICE_TYPE_POLICY}",
        note="seller policy supplied for all products; not inferred from product evidence",
    )
    return bundle
