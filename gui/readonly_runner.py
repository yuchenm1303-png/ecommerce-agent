from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal

from app.ai_runtime_binding import apply_child_ai_environment, freeze_ai_runtime_environment
from app.product_pack import SUPPORTED_PRODUCT_PACK_SUFFIXES
from .async_run_journal import AsyncRunJournal
from .result_loader import load_run_result


@dataclass(slots=True)
class RunnerConfig:
    product_url: str = ""
    product_files: tuple[str, ...] = ()
    expected_vertical: str = ""
    makro_cdp_port: int = 9222
    source_cdp_port: int = 9333
    source_use_current_page: bool = False
    provider: str = "openai-compatible"
    base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    local_model: str = "qwen3.7-plus"
    fact_model: str = "qwen3.7-max"
    web_model: str = "qwen3.7-max"
    api_key_env: str = "AI_API_KEY"
    ai_source: str = ""
    runtime_ai_env: dict[str, str] = field(default_factory=dict, repr=False, compare=False)


_PHASE_META = {
    "scan": (1, "Source Capture"),
    "cold": (2, "Step 1 · Vertical"),
    "hot": (3, "Step 2 · Brand"),
    "plan": (4, "Step 3 · Resolve / Fill Plan"),
}
_MODE_PHASES = {
    "step1": ("scan", "cold"),
    "step2": ("scan", "hot"),
    "step3": ("scan", "plan"),
    "full": ("scan", "cold", "hot", "plan"),
}
_PHASE_LINE = re.compile(
    r"^GUI_PHASE\s+(scan|cold|hot|plan)\s+(START|COMPLETE|FAILED|SKIPPED)"
    r"(?:\s+detail=(.*))?$"
)


class ReadOnlyRunner(QObject):
    """GUI bridge to the current staged one-link acceptance workflow.

    Browser lifecycle/readiness belongs to ``ManagedMakroBrowser`` in the formal
    GUI, and the child workflow owns the canonical CDP attach. This bridge does
    no network/CDP preflight on the Qt click stack: after cheap local validation
    it creates the run journal and starts QProcess immediately.
    """

    log = Signal(str)
    phase_changed = Signal(str)
    running_changed = Signal(bool)
    result_updated = Signal(object)
    completed = Signal(object)
    failed = Signal(str)
    progress_changed = Signal(int, str)
    phase_event = Signal(object)
    command_started = Signal(object)

    def __init__(self, project_root: Path, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.project_root = project_root.resolve()
        self.process: QProcess | None = None
        self.config: RunnerConfig | None = None
        self.run_dir: Path | None = None
        self.mode = "full"
        self.current_phase = "idle"
        self._stopping = False
        self._stdout_tail = ""
        self._phase_started: dict[str, tuple[float, str]] = {}
        self._completed_active: set[str] = set()
        self._journal: AsyncRunJournal | None = None
        self.last_journal_error = ""

    @property
    def is_running(self) -> bool:
        return self.process is not None and self.process.state() != QProcess.NotRunning

    # -- launch extensions -------------------------------------------------
    def register_launch_extension(self, name, *, configure=None, env=None, after_start=None) -> None:
        """Register explicit launch hooks instead of rebinding ``start``.

        ``configure(runner, config, mode) -> config|None`` and ``env(runner, config,
        mode, env_dict)`` run in reverse registration order (outermost wrapper
        first, as nested wrappers did); ``after_start(runner, config, mode)``
        runs in registration order once the process started. ``env`` values are
        injected into the child process only, never into ``os.environ``.
        """

        extensions = self.__dict__.setdefault("_launch_extensions", [])
        if any(item[0] == name for item in extensions):
            raise ValueError(f"launch extension already registered: {name}")
        extensions.append((name, configure, env, after_start))

    def launch_extension_names(self) -> list[str]:
        return [item[0] for item in self.__dict__.get("_launch_extensions", [])]

    def start(self, config: RunnerConfig, *, mode: str = "full") -> None:
        extensions = list(self.__dict__.get("_launch_extensions", []))
        child_env: dict[str, str] = {}
        for _name, configure, env_hook, _after in reversed(extensions):
            if configure is not None:
                config = configure(self, config, mode) or config
            if env_hook is not None:
                env_hook(self, config, mode, child_env)
        self._start_core(config, mode=mode, env=child_env)
        for _name, _configure, _env, after_start in extensions:
            if after_start is not None:
                after_start(self, config, mode)

    def _start_core(self, config: RunnerConfig, *, mode: str = "full", env: dict[str, str] | None = None) -> None:
        if self.is_running:
            raise RuntimeError("Makro workflow 已在运行。")
        if mode not in _MODE_PHASES:
            raise ValueError(f"未知 workflow mode={mode!r}")
        self._validate_config(config, mode=mode)
        freeze_ai_runtime_environment(config)

        self.config = config
        self.mode = mode
        self.current_phase = "idle"
        self._stopping = False
        self._stdout_tail = ""
        self._phase_started.clear()
        self._completed_active.clear()
        self.last_journal_error = ""

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        self.run_dir = self.project_root / "logs" / "gui-runs" / f"workflow-{mode}-{stamp}"
        self.run_dir.mkdir(parents=True, exist_ok=False)
        self._start_journal(self.run_dir / "gui-workflow.log")
        source_cache = self.run_dir / "_cache" / "source"
        semantic_cache = self.run_dir / "_cache" / "semantic"
        source_cache.mkdir(parents=True, exist_ok=True)
        semantic_cache.mkdir(parents=True, exist_ok=True)

        product_files = tuple(str(Path(value).resolve()) for value in config.product_files)
        is_pack = bool(product_files)
        script = "makro_product_pack_workflow.py" if is_pack else "makro_gui_workflow.py"
        args = [
            script,
            "--mode", mode,
            "--provider", config.provider,
            "--base-url", config.base_url,
            "--model", config.local_model,
            "--fact-model", config.fact_model,
            "--web-search-model", config.web_model,
            "--api-key-env", config.api_key_env,
            "--structured-mode", "json_object",
            "--disable-thinking",
            "--cdp-port", str(config.makro_cdp_port),
            "--source-cdp-port", str(config.source_cdp_port),
            "--source-cache-dir", str(source_cache),
            "--semantic-cache-dir", str(semantic_cache),
            "--output-dir", str(self.run_dir),
        ]
        if is_pack:
            for path in product_files:
                args.extend(["--product-file", path])
        else:
            args.extend(["--product-url", config.product_url])
            if config.source_use_current_page:
                args.append("--source-use-current-page")

        self.running_changed.emit(True)
        self.progress_changed.emit(0, f"{mode} · preparing")
        self._emit_log("===== GUI CURRENT MAKRO WORKFLOW =====")
        self._emit_log(f"mode={mode}")
        self._emit_log(f"run_dir={self.run_dir}")
        self._emit_log(f"input_mode={'customer_product_pack' if is_pack else 'supplier_url'}")
        if is_pack:
            self._emit_log(f"product_files={len(product_files)}")
            for path in product_files:
                self._emit_log(f"product_file={path}")
        else:
            self._emit_log(f"product_url={config.product_url}")
        if mode == "full":
            self._emit_log(
                "task_start=FRESH · GUI full run always creates a dedicated Makro tab; "
                "previous failed/old listing tabs are never auto-resumed"
            )
        else:
            self._emit_log(
                f"diagnostic_mode={mode.upper()} · stage-only probe; this is not a new full listing task"
            )
        self._emit_log(
            "Backend: normalized product input → current Step 1/2 → Resolver cold/hot → read-only Fill Plan."
        )
        self._emit_log("Safety: Step 3 writes=0 · Save=False · Send to QC=False.")
        self._start_process(args, env=env)

    def stop(self) -> None:
        process = self.process
        if self._stopping or process is None or process.state() == QProcess.NotRunning:
            return
        self._stopping = True
        self._emit_log("Stop requested. Terminating current workflow subprocess...")
        process.terminate()
        def kill_if_pending() -> None:
            if self.process is process and process.state() != QProcess.NotRunning:
                process.kill()
        QTimer.singleShot(2500, self, kill_if_pending)

    def _validate_config(self, config: RunnerConfig, *, mode: str) -> None:
        url = config.product_url.strip()
        files = tuple(str(value).strip() for value in config.product_files if str(value).strip())
        if bool(url) == bool(files):
            raise ValueError("请选择一种商品来源：供应商 URL 或客户资料包，不能同时为空或同时使用。")
        if files:
            if mode != "full":
                raise ValueError("客户资料包当前走完整新建任务；阶段诊断仍使用供应商 URL / 当前 Makro 页面。")
            for value in files:
                path = Path(value)
                if not path.is_file():
                    raise ValueError(f"商品资料文件不存在：{path}")
                if path.suffix.casefold() not in SUPPORTED_PRODUCT_PACK_SUFFIXES:
                    raise ValueError(f"不支持的商品资料格式：{path.name}")
            if config.source_use_current_page:
                raise ValueError("客户资料包模式不使用 Source Edge 当前页。")
        else:
            parsed = urlparse(url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("请输入完整的 1688 / 供应商 http(s) 商品 URL。")
        if not os.getenv(config.api_key_env, "").strip():
            raise ValueError(
                f"环境变量 {config.api_key_env} 未设置。GUI 不保存 API key，请先在当前终端/系统环境中设置。"
            )
        if not (1 <= int(config.makro_cdp_port) <= 65535):
            raise ValueError("Makro CDP 端口无效。")
        if not (1 <= int(config.source_cdp_port) <= 65535):
            raise ValueError("Source CDP 端口无效。")

    def _start_process(self, args: list[str], env: dict[str, str] | None = None) -> None:
        process = QProcess(self)
        self.process = process
        process.setWorkingDirectory(str(self.project_root))
        process.setProcessChannelMode(QProcess.MergedChannels)
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert("PYTHONUTF8", "1")
        environment.insert("PYTHONIOENCODING", "utf-8")
        assert self.config is not None
        apply_child_ai_environment(environment, self.config)
        for key, value in (env or {}).items():
            if value is None or value == "":
                environment.remove(key)
            else:
                environment.insert(key, str(value))
        process.setProcessEnvironment(environment)
        process.readyReadStandardOutput.connect(self._read_output)
        process.finished.connect(self._process_finished)
        process.errorOccurred.connect(self._process_error)

        full_argv = [sys.executable, *args]
        command = subprocess.list2cmdline(full_argv)
        self.command_started.emit(
            {
                "phase": "workflow",
                "command": command,
                "cwd": str(self.project_root),
                "output_dir": str(self.run_dir or ""),
                "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
        )
        self._emit_log("$ " + command)
        self._emit_log(f"cwd={self.project_root}")
        process.start(sys.executable, args)

    def _read_output(self) -> None:
        if self.process is None:
            return
        raw = bytes(self.process.readAllStandardOutput())
        if not raw:
            return
        text = self._stdout_tail + raw.decode("utf-8", errors="replace")
        self._stdout_tail = ""
        for part in text.splitlines(keepends=True):
            if part.endswith(("\n", "\r")):
                line = part.rstrip("\r\n")
                self._emit_log(line)
                self._observe_phase(line)
            else:
                self._stdout_tail = part

    def _flush_tail(self) -> None:
        if self._stdout_tail:
            line = self._stdout_tail
            self._stdout_tail = ""
            self._emit_log(line)
            self._observe_phase(line)

    def _observe_phase(self, line: str) -> None:
        match = _PHASE_LINE.match(line.strip())
        if match is None:
            return
        phase, state, detail = match.groups()
        state = state.casefold()
        detail = (detail or "").strip()
        index, label = _PHASE_META[phase]
        now_wall = datetime.now().astimezone().isoformat(timespec="seconds")
        if state == "start":
            self.current_phase = phase
            self._phase_started[phase] = (time.monotonic(), now_wall)
            self.phase_changed.emit(f"{label} · running")
            self.phase_event.emit(
                {
                    "phase": phase,
                    "index": index,
                    "label": label,
                    "status": "running",
                    "started_at": now_wall,
                    "output_dir": str(self.run_dir or ""),
                }
            )
            self._emit_progress(label)
            return

        started_mono, started_wall = self._phase_started.get(phase, (time.monotonic(), now_wall))
        elapsed = max(0.0, time.monotonic() - started_mono)
        status = {"complete": "completed", "failed": "failed", "skipped": "skipped"}[state]
        if status == "completed" and phase in _MODE_PHASES[self.mode]:
            self._completed_active.add(phase)
        self.phase_event.emit(
            {
                "phase": phase,
                "index": index,
                "label": label,
                "status": status,
                "started_at": started_wall,
                "elapsed_s": elapsed,
                "error": detail if status == "failed" else "",
                "output_dir": str(self.run_dir or ""),
            }
        )
        if status == "failed":
            self.phase_changed.emit(f"{label} · failed")
        self._emit_progress(detail or label)

    def _emit_progress(self, detail: str) -> None:
        active = _MODE_PHASES[self.mode]
        percent = round(100 * len(self._completed_active) / max(1, len(active)))
        self.progress_changed.emit(percent, f"{self.mode} · {len(self._completed_active)}/{len(active)} · {detail}")

    def _process_finished(self, exit_code: int, _exit_status: QProcess.ExitStatus) -> None:
        self._read_output()
        self._flush_tail()
        journal_error = self._close_journal()
        self.process = None
        if self._stopping:
            self.running_changed.emit(False)
            self.phase_changed.emit("已停止")
            message = "测试已由用户停止；浏览器现场保留。"
            if journal_error:
                message += f" 日志持久化异常：{journal_error}"
            self.failed.emit(message)
            return

        if exit_code != 0:
            message = self._manifest_error() or f"{self.mode} workflow 退出码={exit_code}。请查看 Live Console。"
            if journal_error:
                message += f" 日志持久化异常：{journal_error}"
            self.running_changed.emit(False)
            self.phase_changed.emit("失败")
            self.failed.emit(message)
            return

        if journal_error:
            self.running_changed.emit(False)
            self.phase_changed.emit("失败")
            self.failed.emit(
                "workflow 子进程已结束，但完整日志无法可靠落盘；"
                f"为保证遥测完整性本次不接受为成功：{journal_error}"
            )
            return

        try:
            if self.run_dir is None:
                raise RuntimeError("workflow run_dir 未初始化")
            result = load_run_result(self.run_dir)
        except Exception as exc:
            self.running_changed.emit(False)
            self.failed.emit(f"workflow 已结束，但读取结果失败：{exc}")
            return

        self.progress_changed.emit(100, f"{self.mode} · complete")
        self.phase_changed.emit(f"完成 · {self.mode}")
        self.result_updated.emit(result)
        self.running_changed.emit(False)
        self.completed.emit(result)

    def _manifest_error(self) -> str:
        if self.run_dir is None:
            return ""
        path = self.run_dir / "run-manifest.json"
        if not path.is_file():
            return ""
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return ""
        return str(payload.get("error") or "").strip()

    def _process_error(self, error: QProcess.ProcessError) -> None:
        if self._stopping or error != QProcess.FailedToStart:
            return
        process = self.process
        error_string = process.errorString() if process is not None else "unknown QProcess startup error"
        message = f"QProcess FailedToStart: {error_string}"
        self._emit_log(message)
        self.process = None
        journal_error = self._close_journal()
        self.running_changed.emit(False)
        if journal_error:
            message += f" | journal={journal_error}"
        self.failed.emit("GUI workflow Python 子进程启动失败。" + message)

    def _start_journal(self, path: Path) -> None:
        self._close_journal()
        self.last_journal_error = ""
        self._journal = AsyncRunJournal(path)

    def _close_journal(self) -> str:
        journal = self._journal
        self._journal = None
        if journal is None:
            return self.last_journal_error
        error = journal.close()
        if error is not None:
            self.last_journal_error = f"{type(error).__name__}: {error}"
        return self.last_journal_error

    def _emit_log(self, line: str) -> None:
        self.log.emit(line)
        journal = self._journal
        if journal is not None and not journal.append(line) and journal.error is not None:
            self.last_journal_error = journal.error_text
