"""A dead root branch must not exhaust the search for the other root branches.

Replays the 2026-12-03 incident shape: the chooser entered one root category,
every child there was a dead end, and the bounded search ended without ever
offering the other root categories.
"""

from __future__ import annotations

from app.makro.taxonomy_navigation import navigate_live_taxonomy

TREE = {
    "Automotive Care & Accessories": {
        f"Branch {i}": {f"Dead leaf {i}": None} for i in range(8)
    },
    "Home & Kitchen": {"Home Fragrance": {"Air Freshener": None}},
}


class _Page:
    def wait_for_timeout(self, _ms):
        pass


def _run(*, max_node_attempts: int, max_backtracks: int):
    state: list[str] = []
    decisions: list[tuple[str, ...]] = []

    def columns():
        cols = [list(TREE)]
        node = TREE
        for item in state:
            node = node[item]
            if node is None:
                break
            cols.append(list(node))
        return cols

    def click(level, text):
        del state[level:]
        state.append(text)
        return True

    def leaf_ready(name):
        node = TREE
        for item in state:
            node = node[item]
        return node is None and state[-1] == name

    def choose(path, candidates):
        decisions.append(tuple(path))
        if not path:
            for root in TREE:
                if root in candidates:
                    return root
            return ""
        if path[0] == "Automotive Care & Accessories" and len(path) == 1:
            return candidates[0]
        if path == ["Home & Kitchen"]:
            return "Home Fragrance"
        if path == ["Home & Kitchen", "Home Fragrance"]:
            return "Air Freshener"
        return ""

    result = navigate_live_taxonomy(
        _Page(),
        columns_fn=columns,
        click_fn=click,
        choose_fn=choose,
        leaf_ready_fn=leaf_ready,
        complete_leaf_fn=lambda name: name,
        wait_ms=0,
        max_node_attempts=max_node_attempts,
        max_backtracks=max_backtracks,
        transition_polls=1,
    )
    return result, decisions, state


def test_second_root_branch_is_tried_after_first_root_dead_ends() -> None:
    result, decisions, _ = _run(max_node_attempts=20, max_backtracks=6)

    assert result == "Air Freshener"
    assert decisions.count(()) == 2


def test_total_clicks_stay_bounded() -> None:
    result, _, _ = _run(max_node_attempts=4, max_backtracks=6)

    assert result == ""
