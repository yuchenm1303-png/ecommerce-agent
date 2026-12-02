from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
STATIC_VIEW = (ROOT / "gui" / "static_qml_view.py").read_text(encoding="utf-8")
STABILITY = (ROOT / "gui" / "startup_entrance_stability.py").read_text(encoding="utf-8")


def _body(source: str, start: str, end: str) -> str:
    return source.split(start, 1)[1].split(end, 1)[0]


def _without_comments(source: str) -> str:
    return "\n".join(
        line for line in source.splitlines() if not line.lstrip().startswith("#")
    )


def test_native_handoff_is_a_one_shot_quick_frame_commit() -> None:
    # The native overlay is removed only after Quick presented a real frame, and
    # the frameSwapped hook is disconnected before committing (one shot).
    assert "self.quick.frameSwapped.connect(self._commit_handoff)" in STATIC_VIEW
    assert "self.quick.frameSwapped.disconnect(self._commit_handoff)" in STATIC_VIEW
    # If the signal cannot be connected, fall back to the next event-loop turn.
    assert "QTimer.singleShot(0, self._commit_handoff)" in STATIC_VIEW

    commit = _without_comments(
        _body(STATIC_VIEW, "def _commit_handoff(self) -> None:", "def _activate_after_startup")
    )
    assert commit.index("self._disconnect_handoff()") < commit.index(
        "self.shell.set_overlay_presented(False)"
    )
    for forbidden in ("requestUpdate", "repaint", "update()"):
        assert forbidden not in commit


def test_reveal_frame_barrier_is_bounded_and_defers_entrance() -> None:
    assert "quick.frameSwapped.connect(self._on_reveal_frame_swapped)" in STABILITY
    assert "quick.frameSwapped.disconnect(self._on_reveal_frame_swapped)" in STABILITY
    assert "self._reveal_frames_remaining = _QUICK_SETTLE_FRAMES" in STABILITY

    frame_callback = _without_comments(
        _body(
            STABILITY,
            "def _on_reveal_frame_swapped(self) -> None:",
            "def _start_entrance",
        )
    )
    assert "self._reveal_frames_remaining -= 1" in frame_callback
    assert "self._disconnect_reveal_frame_barrier()" in frame_callback
    # The entrance animation never starts inside the frame callback itself.
    assert "QTimer.singleShot(0, self._start_entrance)" in frame_callback
    assert "start()" not in frame_callback.replace("_start_entrance", "")
    for forbidden in ("setProperty", "repaint", "update()"):
        assert forbidden not in frame_callback


def test_frame_boundary_sources_compile() -> None:
    compile(STATIC_VIEW, "gui/static_qml_view.py", "exec")
    compile(STABILITY, "gui/startup_entrance_stability.py", "exec")
