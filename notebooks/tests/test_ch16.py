"""The chapter 16 check must catch plausible summaries with missing or repeated work."""
import json
from pathlib import Path

import nbformat
import pytest


@pytest.fixture
def check_run():
    path = Path(__file__).parents[1] / "ch16/01-dynamic-subagents.ipynb"
    cells = nbformat.read(path, as_version=4).cells
    source = next(c.source for c in cells if "check-dispatches" in c.metadata.get("tags", []))
    namespace = {}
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
    return events, {"found": 4, "confirmed": ["start=14:30"],
                    "rejected": ["room=A201"], "unreviewed": ["fee=20"]}


def test_all_files_and_both_checks_accounted_for(check_run):
    events, result = sample()
    check_run(events, result, 2)


@pytest.mark.parametrize("problem", ["missing_file", "repeated_check", "error", "missing_end",
                                     "wrong_batch", "lost_item", "false_positive"])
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
    elif problem == "lost_item":
        result["unreviewed"] = []
    else:
        result["confirmed"], result["rejected"] = result["rejected"], result["confirmed"]
    with pytest.raises(AssertionError):
        check_run(events, result, 2)
