"""Edge auto-translation must not rewrite the pages automation reads.

Field case: Makro's English portal was translated into Chinese ("主页 / 列表 /
选择垂直方向 …"), so Step 1 could not recognise its own state.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import browser_session


def test_translate_preference_is_disabled_in_new_profile(tmp_path: Path) -> None:
    assert browser_session.disable_translate_preference(tmp_path) is True
    prefs = json.loads((tmp_path / "Default" / "Preferences").read_text(encoding="utf-8"))
    assert prefs["translate"]["enabled"] is False


def test_translate_preference_merge_keeps_existing_settings(tmp_path: Path) -> None:
    prefs_path = tmp_path / "Default" / "Preferences"
    prefs_path.parent.mkdir(parents=True)
    prefs_path.write_text(
        json.dumps({"profile": {"name": "Makro"}, "translate": {"enabled": True, "x": 1}}),
        encoding="utf-8",
    )
    assert browser_session.disable_translate_preference(tmp_path) is True
    prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
    assert prefs["profile"] == {"name": "Makro"}
    assert prefs["translate"] == {"enabled": False, "x": 1}


def test_corrupt_preferences_are_left_untouched(tmp_path: Path) -> None:
    prefs_path = tmp_path / "Default" / "Preferences"
    prefs_path.parent.mkdir(parents=True)
    prefs_path.write_text("{corrupt", encoding="utf-8")
    assert browser_session.disable_translate_preference(tmp_path) is False
    assert prefs_path.read_text(encoding="utf-8") == "{corrupt"


def test_launch_disables_translation_before_starting_edge(tmp_path: Path, monkeypatch) -> None:
    order: list[str] = []
    monkeypatch.setattr(
        browser_session,
        "disable_translate_preference",
        lambda profile: order.append("prefs") or True,
    )
    monkeypatch.setattr(browser_session, "find_edge_executable", lambda: Path("msedge.exe"))
    monkeypatch.setattr(
        browser_session,
        "_spawn_external",
        lambda command, **kwargs: order.append("spawn") or type("P", (), {"pid": 1})(),
    )
    monkeypatch.setattr(browser_session, "is_cdp_ready", lambda port: True)

    browser_session.launch_detached_edge(profile_dir=tmp_path / "profile", port=12345)
    assert order == ["prefs", "spawn"]


class _FakePage:
    def __init__(self) -> None:
        self.scripts: list[str] = []

    def is_closed(self) -> bool:
        return False

    def evaluate(self, script: str) -> None:
        self.scripts.append(script)


class _FakeContext:
    def __init__(self) -> None:
        self.init_scripts: list[str] = []
        self.pages = [_FakePage(), _FakePage()]

    def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)


def test_guard_covers_existing_and_future_pages() -> None:
    context = _FakeContext()
    browser_session.disable_page_translation(context)  # type: ignore[arg-type]
    assert len(context.init_scripts) == 1
    assert "translate" in context.init_scripts[0]
    assert all(page.scripts == context.init_scripts for page in context.pages)


@pytest.mark.probe
def test_guard_marks_real_documents_untranslatable() -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    try:
        playwright = sync_api.sync_playwright().start()
        browser = playwright.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"Chromium unavailable: {exc}")
    try:
        context = browser.new_context()
        page = context.new_page()
        page.set_content("<html lang='en'><body><h1>Select Vertical</h1></body></html>")
        browser_session.disable_page_translation(context)
        # Existing document is marked immediately ...
        assert page.evaluate("document.documentElement.getAttribute('translate')") == "no"
        # ... and every later navigation is marked by the init script.
        page.goto("data:text/html,<html lang='en'><body>Add Product Information</body></html>")
        assert page.evaluate("document.documentElement.getAttribute('translate')") == "no"
        assert page.evaluate("document.documentElement.classList.contains('notranslate')") is True
    finally:
        browser.close()
        playwright.stop()
