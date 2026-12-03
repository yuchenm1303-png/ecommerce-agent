from __future__ import annotations

from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "gui" / "ai_settings_pool_surface.py").read_text(encoding="utf-8")


def test_official_qwen_base_url_is_editable_for_workspace_keys() -> None:
    assert "self.qwen_base = self._input(read_only=True)" not in SOURCE
    assert "业务空间" in SOURCE


def test_official_qwen_save_persists_validated_base_url() -> None:
    save = SOURCE.split("def _save_current", 1)[1].split("save_active_ai_source(AI_SOURCE_QWEN)", 1)[0]
    assert "self.qwen_base.text()" in save
    assert "save_ai_service_settings(replace(current, base_url=base_url))" in save
