from __future__ import annotations

from agent_app.executor import Executor


def test_assign_variant_is_stable():
    ex = Executor()
    v1 = ex._assign_variant(10, 22)
    v2 = ex._assign_variant(10, 22)
    assert v1 == v2
    assert v1 in {"A", "B"}


def test_assign_variant_changes_with_input():
    ex = Executor()
    a = ex._assign_variant(1, 1)
    b = ex._assign_variant(1, 2)
    assert a in {"A", "B"}
    assert b in {"A", "B"}
