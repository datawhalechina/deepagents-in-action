"""The chapter 16 check must catch plausible summaries with missing or repeated work."""
import asyncio
import json
from pathlib import Path

import nbformat
import pytest

NOTEBOOK = Path(__file__).parents[1] / "ch16/01-dynamic-subagents.ipynb"


@pytest.fixture
def check_run():
    cells = nbformat.read(NOTEBOOK, as_version=4).cells
    source = next(c.source for c in cells if "check-dispatches" in c.metadata.get("tags", []))
    namespace = {"notices": {
        "poster.txt": "start=14:30\nroom=A201", "mail.txt": "start=14:30", "web.txt": "fee=20",
    }}
    exec(source, namespace)
    return namespace["check_run"]


def sample():
    events = []
    for role, items in [("reviewer", ["poster.txt", "mail.txt", "web.txt"]),
                        ("verifier", ["start=14:30", "room=A201"])]:
        for item in items:
            call = {"id": str(len(events)), "eval_id": "batch"}
            events.append(dict(call, phase="start", subagent_type=role, description=json.dumps(item)))
            events.append(dict(call, phase="complete"))
    return events, {"byFile": {"poster.txt": ["start=14:30", "room=A201"],
                               "mail.txt": ["start=14:30"], "web.txt": ["fee=20"]},
                    "found": 4, "confirmed": ["start=14:30"],
                    "rejected": ["room=A201"], "unreviewed": ["fee=20"]}


def test_all_files_and_both_checks_accounted_for(check_run):
    events, result = sample()
    check_run("batch", events, result, 2)


@pytest.mark.parametrize("problem", ["missing_file", "repeated_check", "error", "missing_end",
                                     "wrong_batch", "lost_item", "false_positive", "miscopied_mail"])
def test_counts_alone_do_not_prove_coverage(check_run, problem):
    events, result = sample()
    if problem == "missing_file":
        events[2]["description"] = events[0]["description"]
    elif problem == "repeated_check":
        events[8]["description"] = events[6]["description"]
    elif problem == "error":
        events[-1]["phase"] = "error"
    elif problem == "missing_end":
        events.pop()
    elif problem == "wrong_batch":
        events[1]["eval_id"] = "other"
    elif problem == "miscopied_mail":
        # The count, unique lines and final verdicts would still look correct.
        result["byFile"]["mail.txt"] = ["room=A201"]
    elif problem == "lost_item":
        result["unreviewed"] = []
    else:
        result["confirmed"], result["rejected"] = result["rejected"], result["confirmed"]
    with pytest.raises(AssertionError):
        check_run("batch", events, result, 2)


@pytest.fixture
def experiment(monkeypatch):
    monkeypatch.setenv("COURSE_MODE", "offline")
    ns = {}
    for cell in nbformat.read(NOTEBOOK, as_version=4).cells:
        if "ch16-setup" in cell.metadata.get("tags", []):
            exec(cell.source, ns)
    return ns


def test_other_batch_with_matching_roles_and_inputs(experiment):
    batch, first, result = asyncio.run(experiment["run_batch"](2))
    other, second, _ = asyncio.run(experiment["run_batch"](2))
    assert other != batch
    foreign_ids = {e["id"] for e in second if e.get("subagent_type") == "verifier"}
    current_ids = {e["id"] for e in first if e.get("subagent_type") == "reviewer"}
    mixed = [e for e in first if e["id"] in current_ids]
    mixed += [e for e in second if e["id"] in foreign_ids]
    with pytest.raises(AssertionError, match="混入另一轮"):
        experiment["check_run"](batch, mixed, result, 2)


def test_failed_task_identifies_this_run_without_dumping_its_error(experiment, capsys):
    review = experiment["review"]

    def fail_mail(messages, tools):
        if messages[-1].content == '"mail.txt"':
            raise RuntimeError("private-error-detail")
        return review(messages, tools)

    experiment["review"] = fail_mail
    with pytest.raises(RuntimeError, match="子任务"):
        asyncio.run(experiment["run_batch"](2))
    output = capsys.readouterr().out
    assert "mail.txt" in output and "error" in output
    assert "private-error-detail" not in output


def test_truthy_string_is_not_a_verdict(experiment):
    verify = experiment["verify"]

    def wrong_type(messages, tools):
        answer = verify(messages, tools)
        if answer.tool_calls[0]["args"]["confirmed"]:
            answer.tool_calls[0]["args"]["confirmed"] = "false"
        return answer

    experiment["verify"] = wrong_type
    with pytest.raises(RuntimeError, match="解释器|子任务"):
        asyncio.run(experiment["run_batch"](2))


def test_swapped_reads_cannot_hide_behind_correct_reports(experiment):
    request = experiment["request"]
    notices = experiment["notices"]

    def wrong_file(messages, tools):
        name = json.loads(next(m.content for m in messages if m.type == "human"))
        swap = {"mail.txt": "poster.txt", "poster.txt": "mail.txt"}
        if messages[-1].type == "human":
            return request("read_notice", {"name": swap.get(name, name)}, "read")
        return request("Findings", {"lines": notices[name].splitlines()}, "report")

    experiment["review"] = wrong_file
    with pytest.raises((AssertionError, RuntimeError), match="文件|子任务"):
        asyncio.run(experiment["run_batch"](2))


@pytest.mark.parametrize("limit, pending", [(2, ["fee=20"]), (3, [])])
def test_review_budget_with_reordered_completions(experiment, limit, pending):
    batch, events, result = asyncio.run(experiment["run_batch"](limit))
    # Replay the three independent reviewers finishing in reverse order.
    starts = [e for e in events if e.get("subagent_type") == "reviewer" and e["phase"] == "start"]
    ids = {e["id"] for e in starts}
    ends = [e for e in events if e["id"] in ids and e["phase"] == "complete"]
    rest = [e for e in events if e["id"] not in ids]
    experiment["check_run"](batch, starts + ends[::-1] + rest, result, limit)
    assert result["unreviewed"] == pending
