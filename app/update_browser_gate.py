"""Close only Listing Studio's own Edge instances before an in-place Windows upgrade.

Listing Studio owns several dedicated Microsoft Edge instances, each on its own
localhost CDP port: one per Makro account (derived/persisted ports, not 9222),
the Source Edge on 9333 and the historical 9222. Update shutdown must never kill
arbitrary user Edge windows by image name; ownership is proven by the TCP
listener PID on one of those ports and then by that PID's exact ``msedge.exe``
image identity.

This module intentionally depends only on the Python standard library. Velopack
executes lifecycle hooks before the Qt application is started, so the same
browser cleanup must also be safe to call from that fast, headless process.
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

DEFAULT_CDP_PORT = 9222
# Kept in sync with app.source_capture_engine.DEFAULT_SOURCE_CDP_PORT (tested);
# that module imports Playwright, which this stdlib-only gate must not.
SOURCE_CDP_PORT = 9333
OWNED_BROWSER_IMAGE = "msedge.exe"
_CREATE_NO_WINDOW = 0x08000000
_DEFAULT_COMMAND_TIMEOUT_S = 4.0
_VELOPACK_HOOK_COMMAND_TIMEOUT_S = 2.0
_VELOPACK_HOOK_CLOSE_DEADLINE_S = 2.5
ProgressCallback = Callable[[str], None]


@dataclass(frozen=True)
class BrowserCloseResult:
    ok: bool
    detail: str = ""
    pid: int = 0


def _log(path: str | Path | None, message: str) -> None:
    if not path:
        return
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with target.open("a", encoding="utf-8") as handle:
            handle.write(f"{stamp}\t{message}\n")
    except OSError:
        pass


def _endpoint_port(value: str) -> int:
    text = str(value or "").strip()
    if ":" not in text:
        return 0
    try:
        return int(text.rsplit(":", 1)[1])
    except ValueError:
        return 0


def listener_pid(port: int, *, command_timeout_s: float = _DEFAULT_COMMAND_TIMEOUT_S) -> int:
    """Return the PID listening on the reserved local CDP port, or 0."""

    wanted = int(port)
    if wanted <= 0 or os.name != "nt":
        return 0
    try:
        probe = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            timeout=max(0.5, float(command_timeout_s)),
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return 0

    for raw in (probe.stdout or "").splitlines():
        parts = raw.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if _endpoint_port(parts[1]) != wanted:
            continue
        host = parts[1].rsplit(":", 1)[0].strip("[]").lower()
        if host not in {"127.0.0.1", "0.0.0.0", "::1", "::"}:
            continue
        if parts[-2].upper() != "LISTENING":
            continue
        try:
            pid = int(parts[-1])
        except ValueError:
            continue
        if pid > 0:
            return pid
    return 0


def _pid_image_name(pid: int, *, command_timeout_s: float = _DEFAULT_COMMAND_TIMEOUT_S) -> str:
    if int(pid) <= 0 or os.name != "nt":
        return ""
    try:
        probe = subprocess.run(
            ["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=max(0.5, float(command_timeout_s)),
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    try:
        for row in csv.reader((probe.stdout or "").splitlines()):
            if len(row) < 2:
                continue
            try:
                process_id = int(str(row[1]).replace(",", "").strip())
            except ValueError:
                continue
            if process_id == int(pid):
                return str(row[0] or "").strip().lower()
    except csv.Error:
        pass
    return ""


def _wait_listener_closed(
    port: int,
    deadline_s: float,
    *,
    command_timeout_s: float = _DEFAULT_COMMAND_TIMEOUT_S,
) -> bool:
    deadline = time.monotonic() + max(0.0, float(deadline_s))
    while time.monotonic() < deadline:
        remaining = max(0.5, deadline - time.monotonic())
        if listener_pid(port, command_timeout_s=min(float(command_timeout_s), remaining)) <= 0:
            return True
        time.sleep(0.15)
    return listener_pid(port, command_timeout_s=min(float(command_timeout_s), 0.75)) <= 0


def close_managed_browser(
    *,
    port: int = DEFAULT_CDP_PORT,
    deadline_s: float = 6.0,
    command_timeout_s: float = _DEFAULT_COMMAND_TIMEOUT_S,
    log_path: str | Path | None = None,
    progress: ProgressCallback | None = None,
) -> BrowserCloseResult:
    """Close the one managed Edge process tree and nothing else.

    No listener means there is nothing to close. If another image owns the CDP
    port, fail closed and leave it untouched. This keeps normal user Edge windows
    out of updater process management.
    """

    pid = listener_pid(port, command_timeout_s=command_timeout_s)
    if pid <= 0:
        _log(log_path, f"browser gate: no managed Edge listener on CDP {port}")
        return BrowserCloseResult(True)

    image = _pid_image_name(pid, command_timeout_s=command_timeout_s)
    if image != OWNED_BROWSER_IMAGE:
        detail = (
            f"CDP port {port} is owned by unexpected process "
            f"{image or 'unknown'} pid={pid}; refusing to terminate it"
        )
        _log(log_path, f"browser gate failed: {detail}")
        return BrowserCloseResult(False, detail, pid)

    if progress is not None:
        try:
            progress("正在关闭 Makro Browser，释放更新文件…")
        except Exception:
            pass
    _log(log_path, f"browser gate closing managed Edge pid={pid} cdp_port={port}")
    try:
        probe = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=max(0.5, float(command_timeout_s)),
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = f"failed to terminate managed Edge pid={pid}: {exc}"
        _log(log_path, f"browser gate failed: {detail}")
        return BrowserCloseResult(False, detail, pid)

    if probe.returncode != 0 and listener_pid(port, command_timeout_s=command_timeout_s) > 0:
        detail = f"taskkill failed for managed Edge pid={pid} exit={probe.returncode}"
        _log(log_path, f"browser gate failed: {detail}")
        return BrowserCloseResult(False, detail, pid)
    if not _wait_listener_closed(
        port,
        deadline_s,
        command_timeout_s=command_timeout_s,
    ):
        detail = f"managed Edge CDP port {port} remained open after termination"
        _log(log_path, f"browser gate failed: {detail}")
        return BrowserCloseResult(False, detail, pid)

    _log(log_path, f"browser gate closed managed Edge pid={pid} cdp_port={port}")
    return BrowserCloseResult(True, pid=pid)


def _read_json_rows(path: Path) -> list[dict[str, object]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = payload.get("accounts") if isinstance(payload, dict) else None
    return [row for row in rows or [] if isinstance(row, dict)]


def owned_cdp_ports(runtime_root: str | Path | None = None) -> list[int]:
    """Every localhost CDP port on which Listing Studio may run its own Edge.

    Sources: the historical 9222, the Source Edge port, the derived default
    Makro port for this data root, and every port persisted per Makro account.
    """

    ports: list[int] = [DEFAULT_CDP_PORT, SOURCE_CDP_PORT]
    try:
        if runtime_root is None:
            from app.runtime_paths import runtime_root as _runtime_root

            root = Path(_runtime_root())
        else:
            root = Path(runtime_root)
    except Exception:
        return ports
    try:
        from app.browser_instance import managed_makro_cdp_port

        ports.append(int(managed_makro_cdp_port(root)))
    except Exception:
        pass
    state_root = root / "channel_accounts"
    try:
        state_files = sorted(state_root.glob("*.json"))
    except OSError:
        state_files = []
    for path in state_files:
        for row in _read_json_rows(path):
            try:
                port = int(row.get("cdp_port") or 0)
            except (TypeError, ValueError):
                continue
            if 1 <= port <= 65535:
                ports.append(port)
    return list(dict.fromkeys(ports))


def _listening_pids(ports: set[int], *, command_timeout_s: float) -> dict[int, int]:
    """Map each wanted local port to its listening PID with one netstat call."""

    if not ports or os.name != "nt":
        return {}
    try:
        probe = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            timeout=max(0.5, float(command_timeout_s)),
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    found: dict[int, int] = {}
    for raw in (probe.stdout or "").splitlines():
        parts = raw.split()
        if len(parts) < 5 or parts[0].upper() != "TCP" or parts[-2].upper() != "LISTENING":
            continue
        port = _endpoint_port(parts[1])
        if port not in ports or port in found:
            continue
        host = parts[1].rsplit(":", 1)[0].strip("[]").lower()
        if host not in {"127.0.0.1", "0.0.0.0", "::1", "::"}:
            continue
        try:
            pid = int(parts[-1])
        except ValueError:
            continue
        if pid > 0:
            found[port] = pid
    return found


def _image_names(*, command_timeout_s: float) -> dict[int, str]:
    """All running PIDs to lower-case image names with one tasklist call."""

    if os.name != "nt":
        return {}
    try:
        probe = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=max(0.5, float(command_timeout_s)),
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    names: dict[int, str] = {}
    try:
        for row in csv.reader((probe.stdout or "").splitlines()):
            if len(row) < 2:
                continue
            try:
                names[int(str(row[1]).replace(",", "").strip())] = str(row[0] or "").strip().lower()
            except ValueError:
                continue
    except csv.Error:
        pass
    return names


def close_owned_browsers(
    *,
    runtime_root: str | Path | None = None,
    ports: list[int] | None = None,
    deadline_s: float = 6.0,
    command_timeout_s: float = _DEFAULT_COMMAND_TIMEOUT_S,
    log_path: str | Path | None = None,
    progress: ProgressCallback | None = None,
) -> BrowserCloseResult:
    """Close every Listing Studio-owned Edge tree before files are replaced.

    Only ``msedge.exe`` listeners on owned CDP ports are terminated; a port held
    by another program is logged and left untouched (it cannot be one of our
    install-folder locks). ``ok`` is False only if an owned Edge survives.
    """

    wanted = list(dict.fromkeys(ports if ports is not None else owned_cdp_ports(runtime_root)))
    listeners = _listening_pids(set(wanted), command_timeout_s=command_timeout_s)
    if not listeners:
        _log(log_path, f"browser gate: no Edge listener on owned CDP ports {wanted}")
        return BrowserCloseResult(True)

    images = _image_names(command_timeout_s=command_timeout_s)
    targets: dict[int, int] = {}
    for port, pid in listeners.items():
        image = images.get(pid, "")
        if image == OWNED_BROWSER_IMAGE:
            targets[port] = pid
        else:
            _log(
                log_path,
                f"browser gate: CDP {port} owned by {image or 'unknown'} pid={pid}; left untouched",
            )
    if not targets:
        return BrowserCloseResult(True)

    if progress is not None:
        try:
            progress("正在关闭 Listing Studio 的浏览器，释放更新文件…")
        except Exception:
            pass
    for port, pid in targets.items():
        _log(log_path, f"browser gate closing owned Edge pid={pid} cdp_port={port}")
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=max(0.5, float(command_timeout_s)),
                creationflags=_CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            _log(log_path, f"browser gate: taskkill pid={pid} raised {exc}")

    deadline = time.monotonic() + max(0.0, float(deadline_s))
    remaining_ports = set(targets)
    while remaining_ports:
        still = _listening_pids(
            remaining_ports,
            command_timeout_s=min(float(command_timeout_s), max(0.5, deadline - time.monotonic())),
        )
        remaining_ports = {port for port in remaining_ports if still.get(port) == targets[port]}
        if not remaining_ports or time.monotonic() >= deadline:
            break
        time.sleep(0.15)

    if remaining_ports:
        detail = f"owned Edge still listening on CDP ports {sorted(remaining_ports)} after termination"
        _log(log_path, f"browser gate failed: {detail}")
        return BrowserCloseResult(False, detail, targets[min(remaining_ports)])
    _log(log_path, f"browser gate closed owned Edge on CDP ports {sorted(targets)}")
    return BrowserCloseResult(True, pid=next(iter(targets.values())))


def prepare_for_velopack_transition(
    *,
    port: int | None = None,
    log_path: str | Path | None = None,
) -> BrowserCloseResult:
    """Fast, headless cleanup for Velopack install/update/uninstall hooks.

    Velopack itself owns processes whose executable lives under the installation
    root. The processes it cannot infer from that path are Listing Studio's
    dedicated Edge trees (all Makro accounts and the Source Edge), so close all
    of them here before files are replaced. Keep the time budget comfortably
    below Velopack's fast-hook limit. ``port`` adds one extra port to the set.
    """

    ports = owned_cdp_ports()
    if port is not None and int(port) not in ports:
        ports.append(int(port))
    return close_owned_browsers(
        ports=ports,
        deadline_s=_VELOPACK_HOOK_CLOSE_DEADLINE_S,
        command_timeout_s=_VELOPACK_HOOK_COMMAND_TIMEOUT_S,
        log_path=log_path,
    )


__all__ = [
    "BrowserCloseResult",
    "DEFAULT_CDP_PORT",
    "OWNED_BROWSER_IMAGE",
    "SOURCE_CDP_PORT",
    "close_managed_browser",
    "close_owned_browsers",
    "owned_cdp_ports",
    "listener_pid",
    "prepare_for_velopack_transition",
]
