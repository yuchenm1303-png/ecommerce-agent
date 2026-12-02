from __future__ import annotations

import pytest

from app.makro import sections


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def advance_ms(self, value: int) -> None:
        self.now += value / 1000.0


class _SaveControl:
    def __init__(self, page: "_Page") -> None:
        self.page = page
        self.first = self

    def filter(self, **_kwargs):
        return self

    def count(self) -> int:
        return 1

    def is_visible(self) -> bool:
        return True

    def scroll_into_view_if_needed(self) -> None:
        return None

    def click(self) -> None:
        self.page.save_clicked = True


class _Card:
    def __init__(self, page: "_Page") -> None:
        self.page = page

    def locator(self, _selector: str) -> _SaveControl:
        return _SaveControl(self.page)


class _Page:
    def __init__(self, clock: _Clock) -> None:
        self.clock = clock
        self.save_clicked = False

    def locator(self, _path: str) -> _Card:
        return _Card(self)

    def wait_for_timeout(self, value: int) -> None:
        self.clock.advance_ms(value)


def test_save_accepts_late_async_collapse(monkeypatch) -> None:
    clock = _Clock()
    page = _Page(clock)

    monkeypatch.setattr(sections.time, "monotonic", clock.monotonic)

    def fake_find(_page, _title):
        if not page.save_clicked:
            return {"path": "card", "has_edit": False}
        return {
            "path": "card",
            "has_edit": clock.now >= 20.0,
        }

    monkeypatch.setattr(sections, "find_section", fake_find)
    monkeypatch.setattr(sections, "collapsed_error_badges", lambda *_args: [])

    sections.save_section(page, "Product Description")

    assert page.save_clicked is True
    assert clock.now >= 20.0


def test_collapsed_section_is_the_save_boundary_even_with_completeness_badge(monkeypatch) -> None:
    """A red completeness badge on a collapsed card is not a failed Save.

    Makro collapses a saved card back to EDIT while still showing badges such as
    15/16 mandatory attributes. Field-level persistence is proven afterwards by
    the reopen verification, so save_section must neither reopen nor fail here.
    """

    clock = _Clock()
    page = _Page(clock)

    monkeypatch.setattr(sections.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(
        sections,
        "find_section",
        lambda *_args: {"path": "card", "has_edit": bool(page.save_clicked)},
    )
    monkeypatch.setattr(sections, "collapsed_error_badges", lambda *_args: ["1 Error"])
    monkeypatch.setattr(
        sections,
        "open_section_for_edit",
        lambda *_args: pytest.fail("save_section must not reopen a collapsed section"),
    )

    sections.save_section(page, "Price, Stock and Shipping Information", timeout_s=5.0)

    assert page.save_clicked is True
    # Two consecutive collapsed samples (250 ms each) prove the boundary.
    assert clock.now == pytest.approx(0.5)


def test_save_that_never_collapses_fails_closed_with_visible_errors(monkeypatch) -> None:
    clock = _Clock()
    page = _Page(clock)

    monkeypatch.setattr(sections.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(
        sections,
        "find_section",
        lambda *_args: {"path": "card", "has_edit": False},
    )
    monkeypatch.setattr(sections, "visible_section_errors", lambda *_args: ["SKU already used"])

    with pytest.raises(RuntimeError, match="未恢复 EDIT：SKU already used"):
        sections.save_section(page, "Price, Stock and Shipping Information", timeout_s=1.0)
