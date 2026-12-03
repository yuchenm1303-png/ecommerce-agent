from __future__ import annotations

import json
import os
import re
from pathlib import Path
from types import MethodType
from typing import Any

from PySide6.QtCore import QObject, Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QVBoxLayout,
)

from app.listing_content_policy import LISTING_INTENT_ENV
from app.source_bundle import normalize_key
from app.supplier_url_identity import supplier_request_identity
from .result_loader import latest_resolver_manifest
from app.atomic_io import write_json_atomic


_INTENT_SIDECAR = "listing-intent.json"
_INTENT_LIMIT = 600


def _clean_intent(value: object) -> str:
    return " ".join(str(value or "").split()).strip()[:_INTENT_LIMIT]


def _write_intent_sidecar(root: Path, intent: str) -> None:
    target = root.resolve() / _INTENT_SIDECAR
    payload = {
        "listing_intent": _clean_intent(intent),
        "kind": "listing_offer_scope",
        "source": "user",
        "note": "Per-listing sold variant/bundle scope; not the Makro seller SKU identifier.",
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(target, payload)


def record_job_intent(controller: Any, job: Any, intent: object) -> str:
    """Single place that assigns one listing offer intent to one batch job.

    The intent is stored on the persisted ``job.listing_intent`` (survives a GUI
    restart), in the job's sidecar file (read by the worker) and in the
    controller's per-job map. Previously the per-row value lived only in the
    in-memory map while ``job.listing_intent`` held a URL-keyed value, so after a
    restart a duplicated supplier URL (e.g. Black vs White rows) could run with
    the other row's intent.
    """

    value = _clean_intent(intent)
    job.listing_intent = value
    owned = getattr(controller, "_listing_offer_intent_by_job_id", None)
    if not isinstance(owned, dict):
        owned = {}
        controller._listing_offer_intent_by_job_id = owned
    owned[str(job.job_id)] = value
    _write_intent_sidecar(Path(job.run_dir).parent, value)
    return value


def _with_process_intent(intent: str, callback: Any) -> Any:
    """Run a synchronous process-spawn callback with one process-local intent.

    QProcessEnvironment.systemEnvironment() snapshots the environment inside the
    existing runner/controller spawn path, so restoring immediately afterwards is
    safe and prevents one Batch job's selected offer leaking into another job.
    """

    cleaned = _clean_intent(intent)
    sentinel = object()
    previous: object = os.environ.get(LISTING_INTENT_ENV, sentinel)  # type: ignore[assignment]
    try:
        if cleaned:
            os.environ[LISTING_INTENT_ENV] = cleaned
        else:
            os.environ.pop(LISTING_INTENT_ENV, None)
        return callback()
    finally:
        if previous is sentinel:
            os.environ.pop(LISTING_INTENT_ENV, None)
        else:
            os.environ[LISTING_INTENT_ENV] = str(previous)


def _intent_tokens(intent: str) -> list[str]:
    output: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(r"[A-Za-z0-9]+|[\u4e00-\u9fff]+", _clean_intent(intent)):
        token = match.group(0)
        candidates = [token]
        if re.fullmatch(r"[\u4e00-\u9fff]+", token) and len(token) > 2:
            candidates.extend(token[index : index + 2] for index in range(len(token) - 1))
        for candidate in candidates:
            normalized = normalize_key(candidate)
            if len(normalized) < 2 or normalized in seen:
                continue
            seen.add(normalized)
            output.append(normalized)
    return output


def _observation_index(run_dir: Path) -> dict[str, str]:
    manifest_path = latest_resolver_manifest(run_dir, "03-hot-resolver")
    if manifest_path is None or not manifest_path.is_file():
        return {}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        outputs = manifest.get("outputs") or {}
        observation_path = Path(str(outputs.get("image_observations") or ""))
        raw = json.loads(observation_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, list):
        return {}

    output: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        origin = str(item.get("origin") or "").strip()
        if not origin:
            continue
        parts = [str(item.get("visible_text") or ""), str(item.get("notes") or "")]
        for fact in item.get("facts") or []:
            if not isinstance(fact, dict):
                continue
            parts.extend(
                str(fact.get(key) or "")
                for key in ("name", "scope", "value", "qualifier", "evidence_text")
            )
        output[os.path.normcase(os.path.abspath(origin))] = " ".join(parts)
    return output


def rank_listing_images(paths: list[Path] | tuple[Path, ...], run_dir: Path, intent: str) -> list[Path]:
    """Prefer product images whose existing visual observations match the sold offer.

    No new vision call or product semantic classifier exists here. This is only a
    stable lexical ranking over image facts that the Resolver already extracted.
    If the observations do not distinguish the selected offer, original supplier
    order is preserved exactly.
    """

    ordered = [Path(path) for path in paths]
    tokens = _intent_tokens(intent)
    if not ordered or not tokens:
        return ordered
    index = _observation_index(run_dir)
    if not index:
        return ordered

    scored: list[tuple[int, int, Path]] = []
    any_score = False
    for position, path in enumerate(ordered):
        text = normalize_key(index.get(os.path.normcase(os.path.abspath(str(path))), ""))
        score = sum(1 for token in tokens if token and token in text)
        any_score = any_score or score > 0
        scored.append((score, position, path))
    if not any_score:
        return ordered
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored]


class ListingOfferSupport(QObject):
    """One optional seller offer intent shared by Single, Batch, copy and photos."""

    def __init__(self, window: Any) -> None:
        super().__init__(window)
        self.window = window
        self.batch = window.batch_workspace
        self.controller = self.batch.controller
        self._install_single_intent_input()
        self._install_batch_intent_inputs()
        self._install_process_handoff()
        self._install_photo_ranking()

    # ------------------------------------------------------------------ Single
    def _install_single_intent_input(self) -> None:
        if hasattr(self.window, "listing_intent_input"):
            return
        card = self.window.url_input.parentWidget()
        layout = card.layout() if card is not None else None
        if not isinstance(layout, QVBoxLayout):
            return

        row = QHBoxLayout()
        row.setSpacing(9)
        label = QLabel("销售规格 / 套装")
        label.setObjectName("sectionEyebrow")
        label.setMinimumWidth(96)
        editor = QLineEdit()
        editor.setObjectName("listingIntentInput")
        editor.setPlaceholderText("sku规格")
        editor.setToolTip(
            "只描述本次实际上架的颜色 / 规格 / 数量 / 套装。"
            "它用于消除供应商多 SKU 歧义，不是 Makro 的 12 位 Seller SKU。"
        )
        row.addWidget(label, 0, Qt.AlignVCenter)
        row.addWidget(editor, 1)
        # Base input layout: heading=0, URL=1, stage buttons were inserted at 2.
        layout.insertLayout(2, row)
        self.window.listing_intent_input = editor

    # ------------------------------------------------------------------- Batch
    def _decorate_batch_row(self, row: Any) -> None:
        if hasattr(row, "offer_input"):
            return
        layout = row.layout()
        remove = getattr(row, "remove_button", None)
        if not isinstance(layout, QHBoxLayout) or remove is None:
            return
        editor = QLineEdit()
        editor.setObjectName("batchUrlLineEdit")
        editor.setFixedHeight(28)
        editor.setMinimumWidth(220)
        editor.setMaximumWidth(360)
        editor.setPlaceholderText("销售规格 / 套装（可选）")
        editor.setToolTip("例如：黑色净化器 + 2瓶香薰精油；每个链接独立。")
        editor.setEnabled(bool(row.is_enabled()) and not bool(row.editor.locked))
        index = layout.indexOf(remove)
        layout.insertWidget(index if index >= 0 else layout.count(), editor, 0, Qt.AlignVCenter)
        row.offer_input = editor
        row.toggle.toggled.connect(
            lambda checked, current=row: current.offer_input.setEnabled(
                bool(checked) and not bool(current.editor.locked)
            )
        )

    def _install_batch_intent_inputs(self) -> None:
        editor = getattr(self.batch, "_batch_url_editor", None)
        if editor is None:
            return
        for row in list(editor.rows):
            self._decorate_batch_row(row)

        original_add_row = editor.add_row

        def add_row(_editor: Any, *args: Any, **kwargs: Any):
            row = original_add_row(*args, **kwargs)
            self._decorate_batch_row(row)
            return row

        editor.add_row = MethodType(add_row, editor)
        original_set_locked = editor.set_locked

        def set_locked(_editor: Any, locked: bool) -> None:
            original_set_locked(bool(locked))
            for row in list(_editor.rows):
                offer = getattr(row, "offer_input", None)
                if isinstance(offer, QLineEdit):
                    offer.setReadOnly(bool(locked))
                    offer.setEnabled(bool(row.is_enabled()))

        editor.set_locked = MethodType(set_locked, editor)

    def _batch_intent_by_url(self) -> dict[str, str]:
        editor = getattr(self.batch, "_batch_url_editor", None)
        if editor is None:
            return {}
        output: dict[str, str] = {}
        for row in editor.rows:
            url = row.url()
            if not row.is_enabled() or not url:
                continue
            offer = getattr(row, "offer_input", None)
            intent = _clean_intent(offer.text() if isinstance(offer, QLineEdit) else "")
            output[supplier_request_identity(url)] = intent
        return output

    @staticmethod
    def _job_intent(job: Any) -> str:
        return _clean_intent(getattr(job, "listing_intent", ""))

    # --------------------------------------------------------------- Process env
    def _install_process_handoff(self) -> None:
        original_single_start = self.window._start_mode

        def start_mode(_window: Any, mode: str) -> None:
            intent = _clean_intent(_window.listing_intent_input.text())
            _with_process_intent(intent, lambda: original_single_start(mode))
            run_dir = getattr(_window.runner, "run_dir", None)
            if isinstance(run_dir, Path) and run_dir.exists():
                _write_intent_sidecar(run_dir, intent)

        self.window._start_mode = MethodType(start_mode, self.window)

        def apply_url_intents(_controller: Any, batch: Any, mapping: dict[str, str]) -> None:
            for job in batch.jobs:
                intent = _clean_intent(mapping.get(supplier_request_identity(job.product_url), ""))
                job.listing_intent = intent
                _write_intent_sidecar(Path(job.run_dir).parent, intent)
            _controller._persist_emit(immediate=True)

        self.controller.register_prepare_extension(
            "listing_offer_url_intent",
            before=lambda _controller, _urls: self._batch_intent_by_url(),
            after=apply_url_intents,
        )

        def pass_listing_intent(_controller: Any, request: Any) -> None:
            try:
                job = _controller._job(request.job_id)
                intent = _clean_intent(self._job_intent(job))
            except Exception:
                intent = ""
            # Child-only environment: never mutates os.environ, so concurrent
            # spawns cannot observe another job's intent.
            request.env[LISTING_INTENT_ENV] = intent or None
            if request.stage == "prepare" and intent:
                _controller.log.emit(f"[{request.job_id}] listing_intent={intent[:180]}")

        self.controller.register_spawn_extension("listing_offer_intent", pass_listing_intent)

        self.controller.jobs_changed.connect(self._annotate_batch_cards)


    def _annotate_batch_cards(self, jobs: list[Any]) -> None:
        for job in jobs:
            card = getattr(self.batch, "_job_cards", {}).get(str(job.job_id))
            if card is None:
                continue
            intent = self._job_intent(job)
            label = getattr(card, "url_label", None)
            if isinstance(label, QLabel):
                label.setText(
                    str(job.product_url)
                    + (f"\n销售规格 · {intent}" if intent else "\n销售规格 · 自动 / 未指定")
                )



    # --------------------------------------------------------------- Photo rank
    def _install_photo_ranking(self) -> None:
        original = self.window._current_resolver_product_images

        def current_images(_window: Any):
            paths = list(original())
            result = getattr(_window, "current_result", None)
            intent = _clean_intent(_window.listing_intent_input.text())
            if result is None or not intent:
                return tuple(paths)
            return tuple(rank_listing_images(paths, Path(result.run_dir), intent))

        self.window._current_resolver_product_images = MethodType(current_images, self.window)


def install_listing_offer_support(window: Any) -> ListingOfferSupport:
    existing = getattr(window, "_listing_offer_support", None)
    if isinstance(existing, ListingOfferSupport):
        return existing
    support = ListingOfferSupport(window)
    window._listing_offer_support = support
    return support


__all__ = ["ListingOfferSupport", "install_listing_offer_support", "rank_listing_images"]
