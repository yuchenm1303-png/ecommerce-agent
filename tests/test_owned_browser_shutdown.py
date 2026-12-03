"""Update/install shutdown must close every Listing Studio Edge, not only 9222.

Makro account browsers use derived/persisted ports (12000-31999), so a gate
that only closed 9222 left them running; their working directory then kept the
install folder busy and Setup failed with "拒绝访问 (os error 5)".
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import app.update_browser_gate as gate
from app.browser_instance import managed_makro_cdp_port


class _Proc:
    def __init__(self, *, returncode: int = 0, stdout: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout


def _netstat(listeners: dict[int, int]) -> str:
    return "\n".join(
        f"  TCP    127.0.0.1:{port}      0.0.0.0:0      LISTENING       {pid}"
        for port, pid in listeners.items()
    )


def _tasklist(images: dict[int, str]) -> str:
    return "\n".join(f'"{name}","{pid}","Console","1","120,000 K"' for pid, name in images.items())


class _FakeWindows:
    """Simulates netstat/tasklist/taskkill; killed PIDs stop listening."""

    def __init__(self, listeners: dict[int, int], images: dict[int, str]) -> None:
        self.listeners = dict(listeners)
        self.images = dict(images)
        self.killed: list[int] = []

    def run(self, command, **_kwargs):
        name = command[0]
        if name == "netstat":
            return _Proc(stdout=_netstat(self.listeners))
        if name == "tasklist":
            return _Proc(stdout=_tasklist(self.images))
        if name == "taskkill":
            pid = int(command[2])
            self.killed.append(pid)
            self.listeners = {port: owner for port, owner in self.listeners.items() if owner != pid}
            return _Proc(returncode=0)
        raise AssertionError(f"unexpected command {command}")


def test_owned_ports_include_derived_and_every_persisted_account_port(tmp_path: Path) -> None:
    accounts = tmp_path / "channel_accounts"
    accounts.mkdir()
    (accounts / "scope-a.json").write_text(
        json.dumps(
            {
                "accounts": [
                    {"account_id": "a", "channel": "makro", "cdp_port": 17001},
                    {"account_id": "b", "channel": "makro", "cdp_port": 23456},
                    {"account_id": "c", "channel": "makro"},
                ]
            }
        ),
        encoding="utf-8",
    )
    (accounts / "broken.json").write_text("{not json", encoding="utf-8")

    ports = gate.owned_cdp_ports(tmp_path)

    assert ports[:2] == [9222, 9333]
    assert managed_makro_cdp_port(tmp_path) in ports
    assert {17001, 23456} <= set(ports)
    assert len(ports) == len(set(ports))


def test_source_port_constant_matches_capture_engine() -> None:
    pytest.importorskip("playwright")
    from app.source_capture_engine import DEFAULT_SOURCE_CDP_PORT

    assert gate.SOURCE_CDP_PORT == DEFAULT_SOURCE_CDP_PORT


def test_closes_all_owned_edges_and_leaves_foreign_listener(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(gate.os, "name", "nt")
    fake = _FakeWindows(
        listeners={17001: 100, 23456: 200, 9333: 300, 9222: 400},
        images={100: "msedge.exe", 200: "msedge.exe", 300: "msedge.exe", 400: "chrome.exe"},
    )
    monkeypatch.setattr(gate.subprocess, "run", fake.run)
    messages: list[str] = []
    # Path() cannot build a WindowsPath on this host once os.name is faked.
    monkeypatch.setattr(gate, "_log", lambda _path, message: messages.append(message))

    result = gate.close_owned_browsers(ports=[9222, 9333, 17001, 23456], log_path="x", deadline_s=1.0)

    assert result.ok is True
    assert sorted(fake.killed) == [100, 200, 300]
    assert 9222 in fake.listeners  # someone else's Chrome stays untouched
    text = "\n".join(messages)
    assert "owned by chrome.exe pid=400; left untouched" in text
    assert "closed owned Edge on CDP ports [9333, 17001, 23456]" in text


def test_nothing_listening_is_ok_without_killing(monkeypatch) -> None:
    monkeypatch.setattr(gate.os, "name", "nt")
    fake = _FakeWindows(listeners={}, images={})
    monkeypatch.setattr(gate.subprocess, "run", fake.run)
    assert gate.close_owned_browsers(ports=[9222, 9333]).ok is True
    assert fake.killed == []


def test_surviving_owned_edge_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr(gate.os, "name", "nt")
    fake = _FakeWindows(listeners={17001: 100}, images={100: "msedge.exe"})

    def stubborn(command, **kwargs):
        if command[0] == "taskkill":
            fake.killed.append(int(command[2]))
            return _Proc(returncode=1)  # listener survives
        return fake.run(command, **kwargs)

    monkeypatch.setattr(gate.subprocess, "run", stubborn)
    result = gate.close_owned_browsers(ports=[17001], deadline_s=0.3, command_timeout_s=0.5)
    assert result.ok is False
    assert "17001" in result.detail


def test_velopack_hook_targets_real_account_ports_not_only_9222(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ECOMMERCE_AGENT_DATA_DIR", str(tmp_path))
    accounts = tmp_path / "channel_accounts"
    accounts.mkdir()
    (accounts / "s.json").write_text(
        json.dumps({"accounts": [{"channel": "makro", "cdp_port": 21212}]}), encoding="utf-8"
    )
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        gate,
        "close_owned_browsers",
        lambda **kwargs: captured.update(kwargs) or gate.BrowserCloseResult(True),
    )

    gate.prepare_for_velopack_transition(log_path=tmp_path / "t.log")

    ports = captured["ports"]
    assert 21212 in ports
    assert managed_makro_cdp_port(tmp_path.resolve()) in ports
    assert 9333 in ports
