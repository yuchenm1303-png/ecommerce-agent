from pathlib import Path

from app.makro.execution import _photo_upload_budget, run_photos
from makro_preview_listing import _completion_summary


def test_photo_upload_budget_uses_only_remaining_counter_capacity() -> None:
    budget = _photo_upload_budget(
        requested=5,
        initial_count=3,
        capacity=5,
        visible_empty_slots=5,
    )

    assert budget["available_slots"] == 2
    assert budget["upload_count"] == 2
    assert budget["omitted_count"] == 3


def test_photo_upload_budget_falls_back_to_visible_slots_without_counter() -> None:
    budget = _photo_upload_budget(
        requested=5,
        initial_count=1,
        capacity=None,
        visible_empty_slots=2,
    )

    assert budget["available_slots"] == 2
    assert budget["upload_count"] == 2
    assert budget["omitted_count"] == 3


class _FullGalleryAdapter:
    """Minimal adapter whose live Product Photos gallery is already 5/5."""

    def __init__(self) -> None:
        self.uploads: list[list[str]] = []

    def find_section(self, _title):
        return {"path": "#photos", "has_edit": False, "title": "Product Photos (5/5)"}

    def inspect_product_photos(self):
        return {"completion_count": 5, "capacity": 5, "add_image_tile_count": 0}

    def upload_product_photos(self, paths, **_kwargs):  # pragma: no cover - must not run
        self.uploads.append(list(paths))
        raise AssertionError("a full gallery must not stage any upload")


def test_full_gallery_is_persisted_but_request_is_explicitly_capacity_limited(tmp_path) -> None:
    images = []
    for index in range(5):
        image = tmp_path / f"image-{index}.jpg"
        image.write_bytes(b"jpeg")
        images.append(str(image))
    adapter = _FullGalleryAdapter()

    report = run_photos(
        adapter,
        images,
        allow_save=True,
        upload_timeout_ms=1_000,
        run_dir=tmp_path,
    )

    assert adapter.uploads == []
    assert report["status"] == "persisted_verified"
    assert report["request_status"] == "skipped_no_capacity"
    assert report["request_complete"] is False
    assert report["capacity_limited"] is True
    assert report["omitted_count"] == 5
    assert len(report["omitted_due_capacity"]) == 5
    assert report["listing_photo_requirement_satisfied"] is True
    assert report["persistence"]["final_count"] == 5


def test_completion_does_not_fail_only_because_gallery_is_full() -> None:
    sections = [
        {
            "section": "Price, Stock and Shipping Information",
            "status": "persisted_verified",
            "review_candidates_persisted": 0,
        },
        {
            "section": "Product Description",
            "status": "persisted_verified",
            "review_candidates_persisted": 0,
        },
        {
            "section": "Additional Description",
            "status": "persisted_verified",
            "review_candidates_persisted": 0,
        },
    ]
    photo_report = {
        "status": "persisted_verified",
        "request_status": "skipped_no_capacity",
        "request_complete": False,
        "capacity_limited": True,
        "requested": 5,
        "omitted_count": 5,
        "persistence": {
            "status": "persisted_verified",
            "initial_count": 5,
            "final_count": 5,
            "expected_added": 0,
        },
    }

    completion = _completion_summary(
        sections,
        photo_report,
        {"required_blocked": 0},
    )

    assert completion["photos_persisted"] is True
    assert completion["draft_persisted_complete"] is True
    assert completion["autofill_safe_complete"] is True


def test_invalid_capacity_state_fails_closed() -> None:
    try:
        _photo_upload_budget(
            requested=1,
            initial_count=6,
            capacity=5,
            visible_empty_slots=0,
        )
    except ValueError as exc:
        assert "invalid photo capacity state" in str(exc)
    else:
        raise AssertionError("invalid counter state must fail closed")
