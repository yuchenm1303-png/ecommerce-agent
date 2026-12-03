from __future__ import annotations

import subprocess
from pathlib import Path

from app import browser_session


def test_edge_never_inherits_the_installation_directory_as_cwd(tmp_path, monkeypatch) -> None:
    install_dir = tmp_path / "Smirel.ListingStudio" / "current"
    install_dir.mkdir(parents=True)
    data_dir = tmp_path / "EcommerceAgent"
    monkeypatch.setenv("ECOMMERCE_AGENT_DATA_DIR", str(data_dir))
    # Shortcut launches start the GUI with the versioned install folder as cwd.
    monkeypatch.chdir(install_dir)

    captured: dict[str, object] = {}

    def fake_popen(command, **kwargs):
        captured.update(kwargs)
        captured["command"] = command

        class _Proc:
            pid = 4242

        return _Proc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    browser_session._spawn_external(["msedge.exe", "--remote-debugging-port=9222"], creationflags=0)

    cwd = Path(str(captured["cwd"])).resolve()
    assert cwd == data_dir.resolve()
    assert install_dir.resolve() not in (cwd, *cwd.parents)


def test_external_cwd_falls_back_to_temp_when_data_root_is_unusable(monkeypatch, tmp_path) -> None:
    import tempfile

    blocker = tmp_path / "file-not-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("ECOMMERCE_AGENT_DATA_DIR", str(blocker / "nested"))
    assert browser_session.external_child_cwd() == tempfile.gettempdir()
