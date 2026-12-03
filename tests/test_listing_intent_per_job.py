"""Per-row listing offer intent must survive a GUI restart.

Field scenario: the same supplier URL is listed twice with different sold
variants (row 1 "Black", row 2 "White"). The URL-keyed layer stored "White" on
both jobs; the per-row value lived only in an in-memory map, so after a restart
the "Black" job would have run with "White".
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from gui.batch_model import BatchJob, BatchRun  # noqa: E402
from gui.listing_offer_support import ListingOfferSupport, record_job_intent  # noqa: E402

URL = "https://detail.1688.com/offer/850845635717.html"


def _job(tmp_path: Path, job_id: str) -> BatchJob:
    run_dir = tmp_path / "jobs" / job_id / "workflow"
    run_dir.mkdir(parents=True)
    return BatchJob(job_id=job_id, product_url=URL, run_dir=str(run_dir))


def test_record_job_intent_persists_on_job_sidecar_and_map(tmp_path: Path) -> None:
    controller = SimpleNamespace()
    job = _job(tmp_path, "JOB-001")

    value = record_job_intent(controller, job, "  Black   purifier + 2 oils ")

    assert value == "Black purifier + 2 oils"
    assert job.listing_intent == value
    assert controller._listing_offer_intent_by_job_id == {"JOB-001": value}
    sidecar = json.loads((Path(job.run_dir).parent / "listing-intent.json").read_text(encoding="utf-8"))
    assert sidecar["listing_intent"] == value


def test_duplicate_url_rows_keep_their_own_intent_after_restart(tmp_path: Path) -> None:
    controller = SimpleNamespace()
    black, white = _job(tmp_path, "JOB-001"), _job(tmp_path, "JOB-002")
    # The URL-keyed layer ran first and gave both jobs the last row's value.
    black.listing_intent = white.listing_intent = "White"

    record_job_intent(controller, black, "Black")
    record_job_intent(controller, white, "White")

    # Persist and reload the batch: the in-memory per-job map is gone.
    batch = BatchRun(batch_id="B1", root_dir=str(tmp_path), jobs=[black, white])
    restored = BatchRun.from_dict(json.loads(json.dumps(batch.as_dict())))

    resolved = [ListingOfferSupport._job_intent(job) for job in restored.jobs]
    assert resolved == ["Black", "White"]


def _resolver_run(tmp_path: Path, observations: dict[str, str]) -> tuple[Path, list[Path]]:
    run_dir = tmp_path / "workflow"
    resolver = run_dir / "03-hot-resolver" / "resolve-ai-1"
    resolver.mkdir(parents=True)
    images = []
    for name in observations:
        image = resolver / name
        image.write_bytes(b"jpeg")
        images.append(image)
    obs_path = resolver / "image-observations.json"
    obs_path.write_text(
        json.dumps(
            [{"origin": str(resolver / name), "visible_text": text, "facts": []} for name, text in observations.items()]
        ),
        encoding="utf-8",
    )
    (resolver / "run-manifest.json").write_text(
        json.dumps({"outputs": {"image_observations": str(obs_path)}}), encoding="utf-8"
    )
    return run_dir, images


def test_offer_intent_reorders_automatic_photos_without_changing_the_set(tmp_path: Path) -> None:
    from gui.listing_photo_ownership import _rank_by_offer_intent

    run_dir, images = _resolver_run(
        tmp_path,
        {"white.jpg": "white purifier front", "black.jpg": "black purifier with 2 oils", "box.jpg": "package box"},
    )

    ranked = _rank_by_offer_intent(tuple(images), run_dir, "Black purifier")

    assert ranked[0].name == "black.jpg"
    assert sorted(path.name for path in ranked) == sorted(path.name for path in images)
    # No intent or no distinguishing observation: original order is kept.
    assert _rank_by_offer_intent(tuple(images), run_dir, "") == tuple(images)
    assert _rank_by_offer_intent(tuple(images), run_dir, "Green") == tuple(images)


def test_duplicate_url_rows_keep_their_own_product_files_after_restart(tmp_path: Path) -> None:
    from gui.batch_product_files import BatchProductFilesUi

    spec_a = tmp_path / "black-spec.pdf"
    spec_b = tmp_path / "white-spec.pdf"
    spec_a.write_bytes(b"a")
    spec_b.write_bytes(b"b")
    black, white = _job(tmp_path, "JOB-001"), _job(tmp_path, "JOB-002")
    BatchProductFilesUi._write_job_sidecar(black, (spec_a,))
    BatchProductFilesUi._write_job_sidecar(white, (spec_b,))

    # After a restart only the persisted sidecars remain; a stale URL-keyed map
    # (same URL for both rows) must not win over job ownership.
    restarted = SimpleNamespace(
        controller=SimpleNamespace(
            _supplemental_product_files_by_job_id={},
            _supplemental_product_files_by_url={URL.casefold(): [str(spec_b)]},
        )
    )
    assert BatchProductFilesUi._job_files(restarted, black) == (spec_a.resolve(),)
    assert BatchProductFilesUi._job_files(restarted, white) == (spec_b.resolve(),)
