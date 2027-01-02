from pathlib import Path

import nbformat
import pytest


@pytest.fixture
def sources():
    nb = nbformat.read(Path(__file__).parent.parent / "ch15/01-interpreters.ipynb", as_version=4)
    return {tag: cell.source for cell in nb.cells if cell.cell_type == "code"
            for tag in cell.metadata.get("tags", [])}


def run(scope, sources, *tags):
    for tag in tags:
        exec(sources[tag], scope)
    return scope


def test_in_memory_eval_filters_and_aggregates(monkeypatch, sources):
    monkeypatch.setenv("COURSE_MODE", "offline")
    scope = run({}, sources, "ch15-imports", "ch15-memory-run", "ch15-memory-check")
    return_message = scope["memory_returns"][0]
    assert return_message.tool_call_id == "memory-1"
    assert "totalAmount: 2560" in return_message.content


def test_ptc_batches_queries_and_returns_only_summary(monkeypatch, sources):
    monkeypatch.setenv("COURSE_MODE", "offline")
    scope = run({}, sources, "ch15-imports", "ch15-order-tool", "ch15-order-run", "ch15-order-check")
    assert len(scope["order_executions"]) == 7
    assert sorted(scope["order_executions"]) == sorted(
        ["A-100", "A-101", "A-102", "A-103", "A-104", "A-105", "A-999"]
    )
    assert "riskyIds" in scope["order_return"].content
    assert "refunds" not in scope["order_return"].content


def test_thread_snapshot_persists_and_new_thread_is_isolated(monkeypatch, sources):
    monkeypatch.setenv("COURSE_MODE", "offline")
    scope = run({}, sources, "ch15-imports", "ch15-thread-run", "ch15-thread-check")
    assert scope["thread_config"]["configurable"]["thread_id"] == "order-review-001"
    assert scope["isolated_config"]["configurable"]["thread_id"] == "order-review-002"
    assert scope["tool_result"](scope["second_turn"], "thread-2").content == "<result>15</result>"
    assert "ReferenceError" in scope["tool_result"](scope["isolated_turn"], "thread-new").content


def test_default_runtime_is_closed_and_budget_blocks_extra_calls(monkeypatch, sources):
    monkeypatch.setenv("COURSE_MODE", "offline")
    scope = run({}, sources, "ch15-imports", "ch15-order-tool",
                "ch15-sandbox-run", "ch15-sandbox-check", "ch15-budget-run", "ch15-budget-check")
    assert "PTCCallBudgetExceeded" in scope["budget_return"].content
    assert scope["budget_executions"] == ["A-100", "A-100"]


def test_unexposed_tool_never_executes_host_function(monkeypatch, sources):
    monkeypatch.setenv("COURSE_MODE", "offline")
    scope = run({}, sources, "ch15-imports", "ch15-order-tool", "ch15-unexposed-run", "ch15-unexposed-check")
    assert scope["unexposed_executions"] == []
    assert 'lookupType: "undefined"' in scope["tool_result"](scope["unexposed_result"], "unexposed-1").content


def test_thread_exercise_call_mode_loses_variable(monkeypatch, sources):
    monkeypatch.setenv("COURSE_MODE", "offline")
    call_mode_source = sources["ch15-thread-run"].replace('mode="thread"', 'mode="call"')
    assert 'mode="call"' in call_mode_source
    scope = run({}, sources, "ch15-imports")
    exec(call_mode_source, scope)
    second = scope["tool_result"](scope["second_turn"], "thread-2")
    assert '<error type="ReferenceError">' in second.content
    with pytest.raises(AssertionError):
        exec(sources["ch15-thread-check"], scope)


def test_live_mode_is_explicitly_rejected(monkeypatch, sources):
    monkeypatch.setenv("COURSE_MODE", "live")
    with pytest.raises(NotImplementedError, match="offline"):
        exec(sources["ch15-imports"], {})
