from __future__ import annotations

from collections import deque
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal

from app.listing_images import listing_images_from_resolver_outputs
from app.required_overrides import write_required_fallback_overrides
from app.source_interaction import SOURCE_INTERACTION_EXIT_CODE, SOURCE_OUTCOME_FILENAME
from .async_run_journal import AsyncRunJournal
from .batch_account_lanes import (
    BatchAccountLaneRegistry,
    LaneProcessDataMap,
    LaneProcessMap,
)
from .batch_log_buffer import BATCH_LOG_FLUSH_LINES, BATCH_LOG_PENDING_LINES
from app.ai_runtime_binding import (
    apply_active_ai_runtime,
    ai_route_fingerprint,
    apply_child_ai_environment,
    freeze_ai_runtime_environment,
)
from app.ai_profile_store import active_source_path
from app.runtime_paths import is_frozen
from app.batch_source_outcome import source_media_review
from .batch_model import (
    BATCH_WORKER_DEFAULT,
    BatchJob,
    BatchRun,
    create_batch_run,
    normalize_batch_concurrency,
    save_batch_run,
)
from .readonly_runner import RunnerConfig
from .real_execution import resolver_evidence_images
from .result_loader import (
    latest_fill_plan,
    latest_live_schema,
    latest_resolver_manifest,
    load_run_result,
)
from .task_failure_diagnostics import execution_report_failure_summary


_PHASE_LINE = re.compile(
    r"^GUI_PHASE\s+(scan|cold|hot|plan)\s+(START|COMPLETE|FAILED|SKIPPED)"
    r"(?:\s+detail=(.*))?$"
)

_PHASE_UI = {
    "scan": ("UNDERSTANDING", 25, "识别商品"),
    "cold": ("SELECTING_VERTICAL", 42, "选择类目"),
    "hot": ("SELECTING_BRAND", 58, "选择品牌"),
    "plan": ("RESOLVING", 76, "解析字段"),
}

_BATCH_LOG_PREVIEW_MS = 140
_BATCH_STATE_PUBLISH_MS = 180
_SOURCE_WAITING = "WAITING_SOURCE_INTERACTION"


@dataclass(frozen=True)
class PrepareExtension:
    """One explicit extension of Batch preparation.

    ``before(controller, urls)`` reads its input (e.g. editor rows) before the
    batch exists and returns a context; ``after(controller, batch, context)``
    attaches that input to the created jobs. Extensions replace the earlier
    practice of re-binding ``start_prepare`` with nested MethodType wrappers.
    """

    name: str
    before: Callable[[Any, list[str]], Any] | None = None
    after: Callable[[Any, Any, Any], None] | None = None
    configure: Callable[[Any, Any], None] | None = None


@dataclass
class SpawnRequest:
    """One worker process about to start; spawn extensions may adjust it.

    ``env`` holds per-process environment overrides (``None`` removes a
    variable). They are applied to that child only, never to ``os.environ``.
    """

    job_id: str
    stage: str
    argv: list[str]
    env: dict[str, str | None]


@dataclass(frozen=True)
class SpawnExtension:
    name: str
    hook: Callable[[Any, SpawnRequest], None]


class BatchController(QObject):
    """Persistent batch scheduler around the canonical single-product engine.

    Source Edge navigation is intentionally serialized. A recoverable supplier
    login/human-verification page suspends that Source lane without holding a
    worker, CDP session, or transport lock. Already-captured jobs remain free to
    continue AI/Makro preparation while the shared Source page is preserved for
    the user.

    Child-process stdout is durably journaled per job/stage while the control-tower
    surface receives a bounded, rate-limited preview. Complete stdout/stderr stays
    lossless in the per-stage diagnostics journal, not in GUI memory.
    """

    jobs_changed = Signal(object)
    summary_changed = Signal(object)
    state_changed = Signal(str)
    running_changed = Signal(bool)
    log = Signal(str)
    failed = Signal(str)
    lane_state_changed = Signal(str, object)
    lane_running_changed = Signal(str, bool)

    def __init__(self, project_root: Path, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.project_root = project_root.resolve()
        self._lanes = BatchAccountLaneRegistry()
        self._prepare_extensions: list[PrepareExtension] = []
        self._execution_extensions: list[tuple[str, Callable[[Any], None]]] = []
        self._spawn_extensions: list[SpawnExtension] = []
        self._processes = LaneProcessMap(self._lanes.current_key)
        self._buffers = LaneProcessDataMap(self._processes, self._lanes.current_key)
        self._journals: dict[QProcess, AsyncRunJournal] = {}
        self._pending_log_preview: deque[tuple[str, str]] = deque(
            maxlen=BATCH_LOG_PENDING_LINES
        )
        self._dirty_lanes: set[str] = set()

        self._log_preview_timer = QTimer(self)
        self._log_preview_timer.setSingleShot(True)
        self._log_preview_timer.setInterval(_BATCH_LOG_PREVIEW_MS)
        self._log_preview_timer.timeout.connect(self._flush_log_preview)

        self._state_publish_timer = QTimer(self)
        self._state_publish_timer.setSingleShot(True)
        self._state_publish_timer.setInterval(_BATCH_STATE_PUBLISH_MS)
        self._state_publish_timer.timeout.connect(self._flush_persist_emit)

    @property
    def batch(self) -> BatchRun | None:
        return self._lanes.state().batch

    @batch.setter
    def batch(self, value: BatchRun | None) -> None:
        self._lanes.state().batch = value

    @property
    def config(self) -> RunnerConfig | None:
        return self._lanes.state().config

    @config.setter
    def config(self, value: RunnerConfig | None) -> None:
        self._lanes.state().config = value

    @property
    def _mode(self) -> str:
        return self._lanes.state().mode

    @_mode.setter
    def _mode(self, value: str) -> None:
        self._lanes.state().mode = str(value or "idle")

    @property
    def _source_queue(self) -> list[str]:
        return self._lanes.state().source_queue

    @_source_queue.setter
    def _source_queue(self, value: list[str]) -> None:
        self._lanes.state().source_queue = list(value)

    @property
    def _prepare_queue(self) -> list[str]:
        return self._lanes.state().prepare_queue

    @_prepare_queue.setter
    def _prepare_queue(self, value: list[str]) -> None:
        self._lanes.state().prepare_queue = list(value)

    @property
    def _execute_queue(self) -> list[str]:
        return self._lanes.state().execute_queue

    @_execute_queue.setter
    def _execute_queue(self, value: list[str]) -> None:
        self._lanes.state().execute_queue = list(value)

    @property
    def _source_resume_pending(self) -> set[str]:
        return self._lanes.state().source_resume_pending

    @_source_resume_pending.setter
    def _source_resume_pending(self, value: set[str]) -> None:
        self._lanes.state().source_resume_pending = set(value)

    @property
    def _stopping(self) -> bool:
        return bool(self._lanes.state().stopping)

    @_stopping.setter
    def _stopping(self, value: bool) -> None:
        self._lanes.state().stopping = bool(value)

    @property
    def _execution_images(self) -> bool:
        return bool(self._lanes.state().execution_images)

    @_execution_images.setter
    def _execution_images(self, value: bool) -> None:
        self._lanes.state().execution_images = bool(value)

    def _lane_extra(self, name: str, factory: Any) -> Any:
        extras = self._lanes.state().extras
        if name not in extras:
            extras[name] = factory()
        return extras[name]

    def _set_lane_extra(self, name: str, value: Any) -> None:
        self._lanes.state().extras[name] = value

    @property
    def _listing_offer_intent_by_job_id(self) -> dict[str, Any]:
        return self._lane_extra("listing_offer_intent_by_job_id", dict)

    @_listing_offer_intent_by_job_id.setter
    def _listing_offer_intent_by_job_id(self, value: dict[str, Any]) -> None:
        self._set_lane_extra("listing_offer_intent_by_job_id", value)

    @property
    def _listing_offer_intent_by_url(self) -> dict[str, Any]:
        return self._lane_extra("listing_offer_intent_by_url", dict)

    @_listing_offer_intent_by_url.setter
    def _listing_offer_intent_by_url(self, value: dict[str, Any]) -> None:
        self._set_lane_extra("listing_offer_intent_by_url", value)

    @property
    def _listing_offer_pending_intents(self) -> list[Any]:
        return self._lane_extra("listing_offer_pending_intents", list)

    @_listing_offer_pending_intents.setter
    def _listing_offer_pending_intents(self, value: list[Any]) -> None:
        self._set_lane_extra("listing_offer_pending_intents", value)

    @property
    def _supplemental_product_files_by_job_id(self) -> dict[str, Any]:
        return self._lane_extra("supplemental_product_files_by_job_id", dict)

    @_supplemental_product_files_by_job_id.setter
    def _supplemental_product_files_by_job_id(self, value: dict[str, Any]) -> None:
        self._set_lane_extra("supplemental_product_files_by_job_id", value)

    @property
    def _supplemental_product_files_by_url(self) -> dict[str, Any]:
        return self._lane_extra("supplemental_product_files_by_url", dict)

    @_supplemental_product_files_by_url.setter
    def _supplemental_product_files_by_url(self, value: dict[str, Any]) -> None:
        self._set_lane_extra("supplemental_product_files_by_url", value)

    def current_account_lane(self) -> str:
        return self._lanes.current_key()

    def selected_account_lane(self) -> str:
        return self._lanes.selected_key()

    def account_lane(self, account_id: str):
        return self._lanes.use(account_id)

    def install_account_lane(
        self,
        account_id: str,
        *,
        batch: BatchRun | None = None,
        config: RunnerConfig | None = None,
    ) -> None:
        with self._lanes.use(account_id):
            state = self._lanes.state()
            state.batch = batch
            state.config = config
            state.mode = "idle"
            state.source_queue.clear()
            state.prepare_queue.clear()
            state.execute_queue.clear()
            state.source_resume_pending.clear()
            state.stopping = False
            state.execution_images = False
            if batch is None:
                state.last_state = "Idle · 等待批量链接"
            else:
                state.last_state = f"已恢复 Batch {batch.batch_id} · {batch.status}"

    def activate_account_lane(self, account_id: str) -> None:
        key = str(account_id or "").strip()
        if not key:
            raise ValueError("Makro account lane requires account_id")
        self._lanes.select(key)
        with self._lanes.use(key):
            batch = self.batch
            jobs = list(batch.jobs) if batch is not None else []
            summary = (
                batch.summary()
                if batch is not None
                else {
                    "total": 0,
                    "processing": 0,
                    "ready": 0,
                    "done": 0,
                    "review": 0,
                    "failed": 0,
                }
            )
            self.jobs_changed.emit(jobs)
            self.summary_changed.emit(summary)
            self.running_changed.emit(self.is_running)
            self._emit_state_changed(self._lanes.state().last_state)
            self.lane_state_changed.emit(key, self.account_lane_snapshot(key))

    def account_lane_running(self, account_id: str) -> bool:
        with self._lanes.use(account_id):
            return self.is_running

    def any_account_lane_running(self) -> bool:
        for key in self._lanes.keys():
            with self._lanes.use(key):
                if self.is_running:
                    return True
        return False

    def account_lane_snapshot(self, account_id: str) -> dict[str, Any]:
        key = str(account_id or "").strip()
        if not key:
            raise ValueError("Makro account lane requires account_id")
        with self._lanes.use(key):
            batch = self.batch
            summary = (
                batch.summary()
                if batch is not None
                else {
                    "total": 0,
                    "processing": 0,
                    "ready": 0,
                    "done": 0,
                    "review": 0,
                    "failed": 0,
                }
            )
            return {
                "account_id": key,
                "has_batch": batch is not None,
                "batch_id": str(getattr(batch, "batch_id", "") or ""),
                "status": str(getattr(batch, "status", "") or "IDLE").upper(),
                "running": self.is_running,
                "summary": summary,
                "state": self._lanes.state().last_state,
            }

    def _emit_running_changed(self, running: bool) -> None:
        key = self.current_account_lane()
        self.lane_running_changed.emit(key, bool(running))
        self.lane_state_changed.emit(key, self.account_lane_snapshot(key))
        if key == self.selected_account_lane():
            self.running_changed.emit(bool(running))

    def _emit_state_changed(self, text: str) -> None:
        key = self.current_account_lane()
        self._lanes.state().last_state = str(text)
        self.lane_state_changed.emit(key, self.account_lane_snapshot(key))
        if key == self.selected_account_lane():
            self.state_changed.emit(str(text))

    @property
    def is_running(self) -> bool:
        return bool(
            self._processes
            or self._source_queue
            or self._prepare_queue
            or self._execute_queue
            or self._source_interaction_waiting()
        )

    def _source_interaction_waiting(self) -> bool:
        return any(str(job.status).upper() == _SOURCE_WAITING for job in self._jobs())

    def _source_process_active_any_lane(self) -> bool:
        return any(
            stage == "source"
            for _process, (_job_id, stage) in self._processes.all_items()
        )

    def _source_interaction_waiting_any_lane(self) -> bool:
        for key in self._lanes.keys():
            with self._lanes.use(key):
                if self._source_interaction_waiting():
                    return True
        return False

    def _pump_waiting_source_lanes(self) -> None:
        if self._source_process_active_any_lane() or self._source_interaction_waiting_any_lane():
            return
        selected = self.selected_account_lane()
        ordered = (selected,) + tuple(key for key in self._lanes.keys() if key != selected)
        for key in ordered:
            with self._lanes.use(key):
                if self._mode == "prepare" and self._source_queue:
                    self._pump_prepare()
                    if self._source_process_active_any_lane():
                        return

    def register_prepare_extension(
        self,
        name: str,
        *,
        before: Callable[[Any, list[str]], Any] | None = None,
        after: Callable[[Any, Any, Any], None] | None = None,
        configure: Callable[[Any, Any], None] | None = None,
    ) -> None:
        key = str(name or "").strip()
        if not key:
            raise ValueError("prepare extension needs a name")
        if any(extension.name == key for extension in self._prepare_extensions):
            raise ValueError(f"prepare extension already registered: {key}")
        self._prepare_extensions.append(PrepareExtension(key, before, after, configure))

    def prepare_extension_names(self) -> list[str]:
        return [extension.name for extension in self._prepare_extensions]

    def start_prepare(
        self,
        urls: list[str],
        config: RunnerConfig,
        *,
        prepare_concurrency: int = BATCH_WORKER_DEFAULT,
        skip_extensions: frozenset[str] | set[str] = frozenset(),
    ) -> BatchRun:
        """Create and start a batch, running registered extensions around it.

        Order matches the former nested wrappers exactly: ``configure`` and
        ``before`` hooks run in reverse registration order (outermost wrapper
        first; ``configure`` may adjust the run config), the core runs
        (including transport ownership and the first process pump), then
        ``after`` hooks run in registration order (innermost first).
        """

        active = [item for item in self._prepare_extensions if item.name not in skip_extensions]
        url_list = list(urls)
        contexts: dict[str, Any] = {}
        for extension in reversed(active):
            if extension.configure is not None:
                extension.configure(self, config)
            if extension.before is not None:
                contexts[extension.name] = extension.before(self, url_list)
        batch = self._start_prepare_core(
            url_list,
            config,
            prepare_concurrency=prepare_concurrency,
        )
        for extension in active:
            if extension.after is not None:
                extension.after(self, batch, contexts.get(extension.name))
        return batch

    def _start_prepare_core(
        self,
        urls: list[str],
        config: RunnerConfig,
        *,
        prepare_concurrency: int = BATCH_WORKER_DEFAULT,
    ) -> BatchRun:
        if self.is_running:
            raise RuntimeError("Batch 已在运行。")
        # Some per-row and recovered-batch entrypoints bypass the settings UI
        # wrapper. Resolve the saved profile here, before any worker is queued.
        if not getattr(config, "runtime_ai_env", None) and (active_source_path().is_file() or is_frozen()):
            apply_active_ai_runtime(config)
        freeze_ai_runtime_environment(config)
        self.config = config
        self.batch = create_batch_run(
            self.project_root,
            urls,
            prepare_concurrency=prepare_concurrency,
            execute_concurrency=prepare_concurrency,
        )
        self.batch.ai_route_fingerprint = ai_route_fingerprint(config)
        self.batch.status = "PREPARING"
        self._mode = "prepare"
        self._stopping = False
        self._source_queue = [job.job_id for job in self.batch.jobs]
        self._prepare_queue = []
        self._execute_queue = []
        self._source_resume_pending.clear()
        self._persist_emit(immediate=True)
        self._emit_running_changed(True)
        self._emit_state_changed("批量准备中")
        self._pump_prepare()
        return self.batch

    def register_execution_extension(self, name: str, before: Callable[[Any], None]) -> None:
        """Run ``before(controller)`` ahead of every batch execution start.

        Hooks run in reverse registration order, matching the former nested
        ``start_execution`` wrappers; around-logic wraps ``_start_execution_core``.
        """

        key = str(name or "").strip()
        if not key:
            raise ValueError("execution extension needs a name")
        if any(existing == key for existing, _hook in self._execution_extensions):
            raise ValueError(f"execution extension already registered: {key}")
        self._execution_extensions.append((key, before))

    def execution_extension_names(self) -> list[str]:
        return [name for name, _hook in self._execution_extensions]

    def start_execution(
        self,
        *,
        allow_save: bool,
        upload_images: bool,
        execute_concurrency: int = BATCH_WORKER_DEFAULT,
    ) -> None:
        for _name, before in reversed(self._execution_extensions):
            before(self)
        self._start_execution_core(
            allow_save=allow_save,
            upload_images=upload_images,
            execute_concurrency=execute_concurrency,
        )

    def _start_execution_core(
        self,
        *,
        allow_save: bool,
        upload_images: bool,
        execute_concurrency: int = BATCH_WORKER_DEFAULT,
    ) -> None:
        if self.batch is None:
            raise RuntimeError("没有已准备的 Batch。")
        if self.is_running:
            raise RuntimeError("Batch 当前仍在运行。")
        if not allow_save:
            raise ValueError("批量 Full Step 3 必须显式授权 Save + reopen。")
        ready = [job for job in self.batch.jobs if job.status == "READY"]
        if not ready:
            raise ValueError("当前 Batch 没有 READY 商品。")

        self.batch.execute_concurrency = normalize_batch_concurrency(execute_concurrency)
        self.batch.save_authorized = True
        self.batch.images_authorized = bool(upload_images)
        self.batch.send_to_qc = False
        self.batch.status = "EXECUTING"
        self._mode = "execute"
        self._stopping = False
        self._execution_images = bool(upload_images)
        self._execute_queue = [job.job_id for job in ready]
        self._emit_running_changed(True)
        self._emit_state_changed("批量真实填写中")
        self._persist_emit(immediate=True)
        self._pump_execute()

    def stop(self) -> None:
        self._stopping = True
        self._source_queue.clear()
        self._prepare_queue.clear()
        self._execute_queue.clear()
        self._source_resume_pending.clear()
        for process in list(self._processes):
            if process.state() != QProcess.NotRunning:
                process.terminate()
        for job in self._jobs():
            if job.status not in {"READY", "DONE", "REVIEW", "FAILED"}:
                job.failure_stage = job.stage_detail or "stopped"
                job.exit_code = None
                job.status = "STOPPED"
                job.stage_detail = "stopped by user"
                job.touch()
        if self.batch is not None:
            self.batch.status = "STOPPED"
        self._persist_emit(immediate=True)

    def _jobs(self) -> list[BatchJob]:
        return self.batch.jobs if self.batch is not None else []

    def _job(self, job_id: str) -> BatchJob:
        for job in self._jobs():
            if job.job_id == job_id:
                return job
        raise KeyError(job_id)

    def _job_root(self, job: BatchJob) -> Path:
        return Path(job.run_dir).parent

    def _source_outcome(self, job: BatchJob) -> dict[str, Any]:
        path = self._job_root(job) / "source-prefetch" / SOURCE_OUTCOME_FILENAME
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def resume_source_interaction(self, job_id: str) -> None:
        """Re-check one suspended Source job without restarting the whole product."""

        if self.batch is None or self.config is None:
            raise RuntimeError("Batch Source session is unavailable")
        job = self._job(job_id)
        if str(job.status).upper() != _SOURCE_WAITING:
            raise ValueError(f"{job_id} 当前不是等待 Source 人工操作状态。")
        source_active = self._source_process_active_any_lane()
        if source_active:
            raise RuntimeError("Source Edge 正在被另一条采集占用，请稍后再继续检测。")

        while job_id in self._source_queue:
            self._source_queue.remove(job_id)
        self._source_resume_pending.add(job_id)
        self._source_queue.insert(0, job_id)
        job.status = "QUEUED"
        job.stage_detail = "等待重新检测 Source Edge"
        job.error = ""
        job.failure_stage = ""
        job.exit_code = None
        job.progress = max(8, int(job.progress or 0))
        job.touch()
        self.batch.status = "PREPARING"
        self._mode = "prepare"
        self._stopping = False
        self._persist_emit(immediate=True)
        self._emit_state_changed(f"{job_id} · 正在重新检测 Source Edge")
        self._pump_prepare()

    def _pump_prepare(self) -> None:
        if self.batch is None or self.config is None or self._mode != "prepare":
            return
        source_active = self._source_process_active_any_lane()
        if (
            self._source_queue
            and not source_active
            and not self._source_interaction_waiting_any_lane()
        ):
            self._start_source(self._source_queue.pop(0))

        active_prepare = sum(stage == "prepare" for _, stage in self._processes.values())
        while self._prepare_queue and active_prepare < self.batch.prepare_concurrency:
            self._start_prepare_job(self._prepare_queue.pop(0))
            active_prepare += 1

        no_active_work = not self._source_queue and not self._prepare_queue and not self._processes
        if no_active_work and self._source_interaction_waiting():
            self.batch.status = "PREPARING"
            self._persist_emit(immediate=True)
            self._emit_state_changed("Source Edge 等待人工验证 · 已完成采集的商品继续运行")
            return
        if no_active_work:
            self.batch.status = "PREPARED"
            self._mode = "idle"
            self._persist_emit(immediate=True)
            self._emit_running_changed(False)
            self._emit_state_changed("批量准备完成")

    def _start_source(self, job_id: str) -> None:
        assert self.config is not None
        job = self._job(job_id)
        if self._source_process_active_any_lane() or self._source_interaction_waiting_any_lane():
            if job_id not in self._source_queue:
                self._source_queue.insert(0, job_id)
            return
        resume_interaction = job_id in self._source_resume_pending
        self._source_resume_pending.discard(job_id)
        job.operation_phase = "batch_prepare"
        root = self._job_root(job)
        cache = root / "_cache" / "source"
        output = root / "source-prefetch"
        cache.mkdir(parents=True, exist_ok=True)
        output.mkdir(parents=True, exist_ok=True)
        args = [
            "makro_batch_source.py",
            "--product-url", job.product_url,
            "--source-cdp-port", str(self.config.source_cdp_port),
            "--source-cache-dir", str(cache),
            "--output-dir", str(output),
            "--page-state-provider", self.config.provider,
            "--page-state-base-url", self.config.base_url,
            "--page-state-model", self.config.local_model,
            "--page-state-api-key-env", self.config.api_key_env,
            "--page-state-ai-source", self.config.ai_source or "manual",
        ]
        if resume_interaction:
            args.append("--resume-source-interaction")
        job.status = "CAPTURING"
        job.stage_detail = "重新检测 Source Edge" if resume_interaction else "采集商品"
        job.progress = 8
        job.error = ""
        job.failure_stage = ""
        job.exit_code = None
        if not resume_interaction:
            job.clear_interaction()
        job.touch()
        self._persist_emit()
        self._spawn(job_id, "source", args)

    def _start_prepare_job(self, job_id: str) -> None:
        assert self.config is not None
        job = self._job(job_id)
        job.operation_phase = "batch_prepare"
        root = self._job_root(job)
        source_cache = root / "_cache" / "source"
        semantic_cache = root / "_cache" / "semantic"
        semantic_cache.mkdir(parents=True, exist_ok=True)
        Path(job.run_dir).mkdir(parents=True, exist_ok=True)
        args = [
            "makro_batch_job.py",
            "--mode", "full",
            "--product-url", job.product_url,
            "--provider", self.config.provider,
            "--base-url", self.config.base_url,
            "--model", self.config.local_model,
            "--fact-model", self.config.fact_model,
            "--web-search-model", self.config.web_model,
            "--api-key-env", self.config.api_key_env,
            "--structured-mode", "json_object",
            "--disable-thinking",
            "--cdp-port", str(self.config.makro_cdp_port),
            "--source-cdp-port", str(self.config.source_cdp_port),
            "--source-cache-dir", str(source_cache),
            "--source-cache-ttl-seconds", "3600",
            "--semantic-cache-dir", str(semantic_cache),
            "--output-dir", job.run_dir,
        ]
        job.status = "UNDERSTANDING"
        job.stage_detail = "识别商品"
        job.progress = 22
        job.failure_stage = ""
        job.exit_code = None
        job.touch()
        self._persist_emit()
        self._spawn(job_id, "prepare", args)

    def _pump_execute(self) -> None:
        if self.batch is None or self._mode != "execute":
            return
        active = sum(stage == "execute" for _, stage in self._processes.values())
        while self._execute_queue and active < self.batch.execute_concurrency:
            self._start_execute_job(self._execute_queue.pop(0))
            active += 1
        if not self._execute_queue and not self._processes:
            self.batch.status = "COMPLETE"
            self._mode = "idle"
            self._persist_emit(immediate=True)
            self._emit_running_changed(False)
            self._emit_state_changed("Batch 执行完成")

    def _start_execute_job(self, job_id: str) -> None:
        assert self.config is not None
        job = self._job(job_id)
        job.operation_phase = "batch_execute"
        args = self._execution_args(job)
        job.status = "FILLING"
        job.stage_detail = "填写全部 READY"
        job.progress = 82
        job.error = ""
        job.failure_stage = ""
        job.exit_code = None
        job.touch()
        self._persist_emit()
        self._spawn(job_id, "execute", args)

    def _execution_args(self, job: BatchJob) -> list[str]:
        run_dir = Path(job.run_dir)
        live_schema = latest_live_schema(run_dir)
        fill_plan = latest_fill_plan(run_dir)
        resolver_manifest_path = latest_resolver_manifest(run_dir, "03-hot-resolver")
        if live_schema is None or fill_plan is None or resolver_manifest_path is None:
            raise RuntimeError(f"{job.job_id} 缺少 live schema / fill plan / resolver manifest")

        fallback_summary = write_required_fallback_overrides(fill_plan, live_schema)
        if int(fallback_summary.get("count") or 0) > 0:
            self._emit_log_now(
                f"[{job.job_id}] [required-fallback] "
                f"overrides={fallback_summary.get('path') or 'none'} "
                f"automatic={fallback_summary.get('count')} ai_calls=0"
            )

        manifest = json.loads(resolver_manifest_path.read_text(encoding="utf-8"))
        outputs = manifest.get("outputs") or {}
        decision_packet = Path(str(outputs.get("final_decisions") or ""))
        snapshot = Path(str(outputs.get("primary_source_snapshot") or ""))
        evidence = resolver_evidence_images(outputs)
        product_url = str(manifest.get("primary_product_url") or job.product_url).strip()
        if not decision_packet.is_file() or not snapshot.is_file() or not evidence:
            raise RuntimeError(f"{job.job_id} strict-rebind inputs are incomplete")
        if not job.makro_target_id:
            raise RuntimeError(f"{job.job_id} missing Makro target ownership token")

        output_root = self._job_root(job) / "real-execution"
        output_root.mkdir(parents=True, exist_ok=True)
        args = [
            "makro_execute_listing.py",
            "--decision-packet", str(decision_packet),
            "--live-schema", str(live_schema),
            "--product-url", product_url,
            "--supplier-snapshot", str(snapshot),
            "--expected-vertical", job.vertical,
            "--cdp-port", str(self.config.makro_cdp_port),
            "--makro-target-id", job.makro_target_id,
            "--all-step3",
            "--allow-section-save",
            "--output-dir", str(output_root),
        ]
        for image in evidence:
            args.extend(["--image", str(image)])
        if self._execution_images:
            listing_images = listing_images_from_resolver_outputs(outputs)
            for image in listing_images[:5]:
                args.extend(["--upload-image", str(image)])
        return args

    def register_spawn_extension(
        self,
        name: str,
        hook: Callable[[Any, SpawnRequest], None],
    ) -> None:
        key = str(name or "").strip()
        if not key:
            raise ValueError("spawn extension needs a name")
        if any(extension.name == key for extension in self._spawn_extensions):
            raise ValueError(f"spawn extension already registered: {key}")
        self._spawn_extensions.append(SpawnExtension(key, hook))

    def spawn_extension_names(self) -> list[str]:
        return [extension.name for extension in self._spawn_extensions]

    def _spawn(self, job_id: str, stage: str, args: list[str]) -> None:
        """Start one worker after every spawn extension adjusted the request.

        Extensions run in reverse registration order, matching the former
        nested ``_spawn`` wrappers (the last installed wrapper ran first).
        """

        request = SpawnRequest(job_id=job_id, stage=stage, argv=list(args), env={})
        for extension in reversed(self._spawn_extensions):
            extension.hook(self, request)
        self._spawn_core(request.job_id, request.stage, request.argv, env=request.env)

    def _spawn_core(
        self,
        job_id: str,
        stage: str,
        args: list[str],
        *,
        env: dict[str, str | None] | None = None,
    ) -> None:
        process = QProcess(self)
        process.setWorkingDirectory(str(self.project_root))
        process.setProcessChannelMode(QProcess.MergedChannels)
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert("PYTHONUTF8", "1")
        environment.insert("PYTHONIOENCODING", "utf-8")
        assert self.config is not None
        apply_child_ai_environment(environment, self.config)
        for key, value in (env or {}).items():
            if value is None:
                environment.remove(key)
            else:
                environment.insert(key, str(value))
        process.setProcessEnvironment(environment)
        self._processes[process] = (job_id, stage)
        self._buffers[process] = ""

        job = self._job(job_id)
        log_path = self._job_root(job) / "diagnostics" / f"{stage}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            log_path.write_text("", encoding="utf-8")
        except OSError:
            pass
        journal = AsyncRunJournal(log_path)
        self._journals[process] = journal

        process.readyReadStandardOutput.connect(
            lambda p=process: self._dispatch_read_output(p)
        )
        process.finished.connect(
            lambda exit_code, exit_status, p=process: self._dispatch_finished(
                p,
                int(exit_code),
            )
        )
        process.errorOccurred.connect(
            lambda error, p=process: self._dispatch_process_error(p, error)
        )
        command = subprocess.list2cmdline([sys.executable, *args])
        journal.append(f"stage={stage}")
        journal.append(f"cwd={self.project_root}")
        journal.append("$ " + command)
        self._emit_log_now(f"[{job_id} · {stage}] $ {command}")
        process.start(sys.executable, args)

    def _dispatch_read_output(self, process: QProcess) -> None:
        lane = self._processes.owner_for(process)
        if lane is None:
            return
        with self._lanes.use(lane):
            self._read_output(process)

    def _dispatch_finished(self, process: QProcess, exit_code: int) -> None:
        lane = self._processes.owner_for(process)
        if lane is None:
            return
        with self._lanes.use(lane):
            self._finished(process, exit_code)

    def _dispatch_process_error(
        self,
        process: QProcess,
        error: QProcess.ProcessError,
    ) -> None:
        lane = self._processes.owner_for(process)
        if lane is None:
            return
        with self._lanes.use(lane):
            self._process_error(process, error)

    def _read_output(self, process: QProcess) -> None:
        raw = bytes(process.readAllStandardOutput())
        if not raw:
            return
        text = self._buffers.get(process, "") + raw.decode("utf-8", errors="replace")
        self._buffers[process] = ""
        parts = text.splitlines(keepends=True)
        for part in parts:
            if part.endswith(("\n", "\r")):
                self._observe_line(process, part.rstrip("\r\n"))
            else:
                self._buffers[process] = part

    def _observe_line(self, process: QProcess, line: str) -> None:
        journal = self._journals.get(process)
        if journal is not None:
            journal.append(line)
        job_id, stage = self._processes.get(process, ("?", "?"))
        self._queue_log_preview(job_id, f"[{job_id}] {line}")
        if job_id == "?":
            return
        job = self._job(job_id)
        if stage == "prepare":
            match = _PHASE_LINE.match(line.strip())
            if match:
                phase, state, detail = match.groups()
                if state == "START":
                    status, progress, label = _PHASE_UI[phase]
                    job.status = status
                    job.progress = progress
                    job.stage_detail = label
                elif state == "FAILED":
                    job.error = (detail or "prepare failed").strip()
                job.touch()
                self._persist_emit()
        elif stage == "execute":
            if line.startswith("Price, Stock and Shipping Information:"):
                job.status = "SAVING"
                job.progress = 87
                job.stage_detail = "保存价格/库存"
            elif line.startswith("Product Description:"):
                job.status = "SAVING"
                job.progress = 91
                job.stage_detail = "保存商品描述"
            elif line.startswith("Additional Description:"):
                job.status = "VERIFYING"
                job.progress = 94
                job.stage_detail = "验证附加描述"
            elif line.startswith("photos:"):
                job.status = "UPLOADING_IMAGES"
                job.progress = 96
                job.stage_detail = "上传并验证图片"
            else:
                return
            job.touch()
            self._persist_emit()

    def _close_process_journal(self, process: QProcess) -> None:
        journal = self._journals.pop(process, None)
        if journal is not None:
            journal.close()

    def _apply_source_wait(self, job: BatchJob) -> None:
        outcome = self._source_outcome(job)
        kind = str(outcome.get("interaction_kind") or "HUMAN_CHALLENGE").strip().upper()
        reason = str(outcome.get("interaction_reason") or "Source Edge 需要人工操作").strip()
        labels = {
            "HUMAN_CHALLENGE": "等待 1688 人机验证",
            "LOGIN_REQUIRED": "等待供应商账号登录",
        }
        job.status = _SOURCE_WAITING
        job.stage_detail = labels.get(kind, "等待 Source Edge 人工操作")
        job.progress = 8
        job.error = ""
        job.failure_stage = ""
        job.exit_code = None
        job.interaction_kind = kind
        job.interaction_reason = reason
        job.interaction_url = str(outcome.get("observed_url") or "").strip()
        job.interaction_title = str(outcome.get("observed_title") or "").strip()
        job.touch()
        if self.batch is not None:
            self.batch.status = "PREPARING"
        self._emit_state_changed(f"{job.job_id} · {job.stage_detail} · 完成后点击继续检测")

    def _finished(self, process: QProcess, exit_code: int) -> None:
        self._read_output(process)
        tail = self._buffers.pop(process, "")
        if tail:
            self._observe_line(process, tail)
        self._close_process_journal(process)
        job_id, stage = self._processes.pop(process, ("", ""))
        if not job_id:
            return
        job = self._job(job_id)

        if self._stopping:
            job.failure_stage = job.stage_detail or stage
            job.exit_code = exit_code
            job.status = "STOPPED"
            job.stage_detail = "stopped by user"
            job.touch()
            self._persist_emit()
            self._finish_if_stopped()
            return

        if stage == "source":
            if exit_code == SOURCE_INTERACTION_EXIT_CODE:
                self._apply_source_wait(job)
            elif exit_code == 0:
                job.exit_code = 0
                job.failure_stage = ""
                job.status = "QUEUED"
                job.stage_detail = "source cached"
                job.progress = 18
                job.error = ""
                job.clear_interaction()
                if job_id not in self._prepare_queue:
                    self._prepare_queue.append(job_id)
            else:
                job.exit_code = exit_code
                media_review = source_media_review(self._source_outcome(job))
                if media_review is not None:
                    failure_stage, error, stage_detail = media_review
                    job.failure_stage = failure_stage
                    job.status = "REVIEW"
                    job.error = error
                    job.stage_detail = stage_detail
                else:
                    outcome = self._source_outcome(job)
                    kind = str(outcome.get("failure_kind") or "")
                    reason = str(outcome.get("failure_reason") or "").strip()
                    job.failure_stage = job.stage_detail or "采集商品"
                    job.status = "FAILED"
                    if kind == "AI_AUTHENTICATION_FAILED":
                        job.error = "AI 接口认证失败（401）：请检查当前所选 AI 来源的 API Key。"
                    elif kind == "AI_PAGE_STATE_FAILED":
                        job.error = reason or "AI 页面识别失败，请查看采集日志。"
                    else:
                        job.error = reason or f"Source Capture exit code={exit_code}"
                    job.stage_detail = "采集失败"
                job.clear_interaction()
            job.touch()
            self._persist_emit()
            self._pump_prepare()
            self._pump_waiting_source_lanes()
            return

        if stage == "prepare":
            job.exit_code = exit_code
            if exit_code == 0:
                try:
                    result = load_run_result(Path(job.run_dir))
                    manifest = json.loads((Path(job.run_dir) / "run-manifest.json").read_text(encoding="utf-8"))
                    job.vertical = result.vertical
                    job.brand = result.brand
                    job.ready = result.ready
                    job.blocked = result.blocked
                    summary = result.plan_summary or {}
                    job.required_blocked = int(summary.get("required_blocked") or 0)
                    job.makro_target_id = str(manifest.get("makro_target_id") or "")
                    bootstrap = manifest.get("bootstrap_source") or {}
                    job.image_count = len(bootstrap.get("product_images") or []) if isinstance(bootstrap, dict) else 0
                    hints = manifest.get("listing_hints") or {}
                    identity = hints.get("product_identity") or {} if isinstance(hints, dict) else {}
                    if isinstance(identity, dict):
                        job.product_name = str(identity.get("product_type_en") or identity.get("product_name") or "")
                    job.status = "READY" if job.ready > 0 else "REVIEW"
                    job.stage_detail = "准备完成" if job.ready > 0 else "没有 READY 字段"
                    job.failure_stage = "" if job.ready > 0 else "准备验收"
                    job.progress = 100
                    job.error = ""
                except Exception as exc:
                    job.failure_stage = "读取准备结果"
                    job.status = "FAILED"
                    job.error = f"读取准备结果失败：{exc}"
                    job.stage_detail = "结果读取失败"
            else:
                job.failure_stage = job.stage_detail or "prepare"
                job.status = "FAILED"
                job.error = self._workflow_error(job) or f"Prepare exit code={exit_code}"
                job.stage_detail = "准备失败"
            job.touch()
            self._persist_emit()
            self._pump_prepare()
            return

        if stage == "execute":
            job.exit_code = exit_code
            report_payload: dict[str, Any] = {}
            report_error = ""
            try:
                report = self._latest_execution_report(job)
                report_payload = json.loads(report.read_text(encoding="utf-8"))
                job.execution_report = str(report.resolve())
            except Exception as exc:
                report_error = str(exc)

            if exit_code == 0:
                if report_error:
                    job.failure_stage = "执行报告读取"
                    job.status = "FAILED"
                    job.error = f"读取真实执行报告失败：{report_error}"
                    job.stage_detail = "执行结果读取失败"
                else:
                    completion = report_payload.get("completion") or {}
                    complete = bool(
                        isinstance(completion, dict)
                        and completion.get("draft_persisted_complete")
                    )
                    job.status = "DONE" if complete else "REVIEW"
                    job.stage_detail = "保存并验证完成" if complete else "已执行，需复核"
                    job.progress = 100
                    if complete:
                        job.failure_stage = ""
                        job.error = ""
                    else:
                        failure = execution_report_failure_summary(report_payload)
                        job.failure_stage = str(failure.get("stage") or "执行验收")
                        job.error = str(
                            failure.get("error_message")
                            or self._execution_review_reason(report_payload)
                        )
            else:
                failure = execution_report_failure_summary(report_payload)
                job.failure_stage = str(
                    failure.get("stage")
                    or job.stage_detail
                    or "execute"
                )
                job.status = "FAILED"
                job.error = str(
                    failure.get("error_message")
                    or f"Real execution exit code={exit_code}"
                )
                job.stage_detail = "真实填写失败"
            job.touch()
            self._persist_emit()
            self._pump_execute()

    def _process_error(self, process: QProcess, error: QProcess.ProcessError) -> None:
        if error != QProcess.FailedToStart or process not in self._processes:
            return
        job_id, stage = self._processes.get(process)
        self._buffers.discard(process)
        self._processes.pop(process)
        self._source_resume_pending.discard(job_id)
        journal = self._journals.get(process)
        if journal is not None:
            journal.append("QProcess failed to start")
        self._close_process_journal(process)
        job = self._job(job_id)
        job.failure_stage = job.stage_detail or stage
        job.exit_code = None
        job.status = "FAILED"
        job.error = f"{stage} process failed to start"
        job.stage_detail = "子进程启动失败"
        job.touch()
        self._persist_emit()
        if stage in {"source", "prepare"}:
            self._pump_prepare()
            if stage == "source":
                self._pump_waiting_source_lanes()
        elif stage == "execute":
            self._pump_execute()

    def _workflow_error(self, job: BatchJob) -> str:
        path = Path(job.run_dir) / "run-manifest.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            return str(payload.get("error") or "").strip()
        except Exception:
            return ""

    def _latest_execution_report(self, job: BatchJob) -> Path:
        root = self._job_root(job) / "real-execution"
        reports = [path for path in root.glob("execute-*/report.json") if path.is_file()]
        if not reports:
            raise RuntimeError("report.json not found")
        return max(reports, key=lambda path: path.stat().st_mtime_ns)

    @staticmethod
    def _execution_review_reason(payload: dict[str, Any]) -> str:
        completion = payload.get("completion") or {}
        reasons: list[str] = []
        if isinstance(completion, dict):
            if not completion.get("required_field_cards_persisted"):
                reasons.append("required sections not fully persisted")
            if not completion.get("photos_persisted"):
                reasons.append("Product Photos not persisted")
            blocked = int(completion.get("required_blocked") or 0)
            if blocked:
                reasons.append(f"required_blocked={blocked}")
        return " · ".join(reasons) or "execution incomplete"

    def _finish_if_stopped(self) -> None:
        if self._processes:
            return
        self._flush_persist_emit()
        self._flush_log_preview()
        self._mode = "idle"
        self._emit_running_changed(False)
        self._emit_state_changed("Batch 已停止")
        self._pump_waiting_source_lanes()

    def _emit_log_now(self, text: str) -> None:
        self.log.emit(text)

    def _queue_log_preview(self, job_id: str, text: str) -> None:
        del job_id
        self._pending_log_preview.append((self.current_account_lane(), text))
        if not self._log_preview_timer.isActive():
            self._log_preview_timer.start()

    def _flush_log_preview(self) -> None:
        if not self._pending_log_preview:
            return
        self._log_preview_timer.stop()
        emitted = 0
        while self._pending_log_preview and emitted < BATCH_LOG_FLUSH_LINES:
            lane, text = self._pending_log_preview.popleft()
            with self._lanes.use(lane):
                self.log.emit(text)
            emitted += 1
        if self._pending_log_preview:
            self._log_preview_timer.start()

    def _persist_emit(self, *, immediate: bool = False) -> None:
        if self.batch is None:
            return
        self._dirty_lanes.add(self.current_account_lane())
        if immediate:
            self._flush_persist_emit()
        elif not self._state_publish_timer.isActive():
            self._state_publish_timer.start()

    def _flush_persist_emit(self) -> None:
        if not self._dirty_lanes:
            return
        self._state_publish_timer.stop()
        dirty = tuple(self._dirty_lanes)
        self._dirty_lanes.clear()
        selected = self.selected_account_lane()
        for lane in dirty:
            with self._lanes.use(lane):
                batch = self.batch
                if batch is None:
                    continue
                save_batch_run(batch)
                snapshot = self.account_lane_snapshot(lane)
                self.lane_state_changed.emit(lane, snapshot)
                if lane == selected:
                    self.jobs_changed.emit(list(batch.jobs))
                    self.summary_changed.emit(batch.summary())


__all__ = [
    "PrepareExtension",
    "SpawnExtension",
    "SpawnRequest",
    "BatchController",
]
