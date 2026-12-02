"""Build a redacted diagnostic bundle the user can send when something fails.

The bundle is a single zip with only text artifacts:

* recent session logs (``logs/app``), crash markers, native fault logs and the
  last startup report (``logs/diagnostics``);
* the Velopack install/update transition log;
* recent run manifests and batch state files (JSON only; no screenshots,
  product images or browser profiles);
* ``system.json`` with platform, versions and the paths in use.

Every file passes through the same secret redaction used for telemetry, and
large logs keep only their tail. No Qt dependency, so it is unit-testable.
"""

from __future__ import annotations

import json
import os
import platform
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Iterable

from .task_failure_diagnostics import sanitize_telemetry_text

_MAX_FILE_CHARS = 2_000_000
_RECENT_LOGS = 5
_RECENT_RUN_FILES = 5
_RUN_FILE_NAMES = ("run-manifest.json", "batch.json", "report.json", "last-startup.json")
_TRANSITION_LOG = "listing-studio-velopack-transition.log"


def _newest(paths: Iterable[Path], limit: int) -> list[Path]:
    existing: list[tuple[float, Path]] = []
    for path in paths:
        try:
            if path.is_file():
                existing.append((path.stat().st_mtime, path))
        except OSError:
            continue
    existing.sort(key=lambda item: item[0], reverse=True)
    return [path for _mtime, path in existing[:limit]]


def _read_tail(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"[unreadable: {exc}]"
    if len(text) > _MAX_FILE_CHARS:
        text = "[…truncated, last part kept…]\n" + text[-_MAX_FILE_CHARS:]
    return sanitize_telemetry_text(text, limit=_MAX_FILE_CHARS + 64)


def _system_info(runtime_root: Path) -> dict[str, object]:
    info: dict[str, object] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": sys.version.split()[0],
        "frozen": bool(getattr(sys, "frozen", False)),
        "executable": sys.executable,
        "data_dir": str(runtime_root),
        "cwd": os.getcwd(),
    }
    try:
        from app.crash_diagnostics import _application_version

        info["app_version"] = _application_version()
    except Exception:
        pass
    try:
        from app.runtime_paths import installed_application_dir

        install_dir = installed_application_dir()
        info["install_dir"] = str(install_dir) if install_dir else ""
    except Exception:
        pass
    try:
        from app.browser_session import find_edge_executable

        info["edge_executable"] = str(find_edge_executable())
    except Exception as exc:
        info["edge_executable"] = f"[not found: {exc}]"
    return info


def _collect(runtime_root: Path) -> list[tuple[str, Path]]:
    logs = runtime_root / "logs"
    entries: list[tuple[str, Path]] = []
    for path in _newest((logs / "app").glob("*.log"), _RECENT_LOGS):
        entries.append((f"logs/app/{path.name}", path))
    diagnostics = logs / "diagnostics"
    for path in _newest(diagnostics.glob("*.json"), 20):
        entries.append((f"logs/diagnostics/{path.name}", path))
    for path in _newest(diagnostics.glob("native-*.log"), _RECENT_LOGS):
        entries.append((f"logs/diagnostics/{path.name}", path))
    transition = Path(tempfile.gettempdir()) / _TRANSITION_LOG
    if transition.is_file():
        entries.append((f"update/{_TRANSITION_LOG}", transition))

    seen = {path.resolve() for _name, path in entries}
    for file_name in _RUN_FILE_NAMES:
        candidates = (
            path
            for path in logs.rglob(file_name)
            if path.resolve() not in seen and not _skipped(path)
        )
        for path in _newest(candidates, _RECENT_RUN_FILES):
            try:
                relative = path.relative_to(runtime_root).as_posix()
            except ValueError:
                relative = f"runs/{path.parent.name}/{path.name}"
            entries.append((relative, path))
    return entries


def _skipped(path: Path) -> bool:
    # Browser profiles and content caches are large and may hold credentials.
    return any(part == "browser_profiles" or part.endswith("cache") for part in path.parts)


def default_destination() -> Path:
    desktop = Path.home() / "Desktop"
    return desktop if desktop.is_dir() else Path.home()


def build_diagnostic_bundle(
    runtime_root: Path,
    *,
    destination_dir: Path | None = None,
    note: str = "",
) -> Path:
    """Write the bundle zip and return its path."""

    runtime_root = Path(runtime_root)
    target_dir = Path(destination_dir) if destination_dir is not None else default_destination()
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = target_dir / f"ListingStudio-diagnostics-{stamp}.zip"

    manifest: list[str] = []
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        system = _system_info(runtime_root)
        if note:
            system["user_visible_error"] = sanitize_telemetry_text(note, limit=8000)
        archive.writestr("system.json", json.dumps(system, ensure_ascii=False, indent=2))
        manifest.append("system.json")
        for name, path in _collect(runtime_root):
            archive.writestr(name, _read_tail(path))
            manifest.append(name)
        archive.writestr("MANIFEST.txt", "\n".join(manifest) + "\n")
    return target


__all__ = ["build_diagnostic_bundle", "default_destination"]
