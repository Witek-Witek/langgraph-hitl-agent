"""Contract test: every recorded wire event must validate against server/events.py."""
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from server.events import TERMINAL_TYPES, UNLOGGED_TYPES, EventAdapter

FIXTURE = Path(__file__).parent / "fixtures" / "run_v2.jsonl"
REQUIRED = {"hello", "token", "tool_start", "tool_end", "gate", "done", "cancelled"}


def _lines() -> list[dict]:
    return [json.loads(l) for l in FIXTURE.read_text(encoding="utf-8").splitlines() if l.strip()]


def _validate(line: dict):
    return EventAdapter.validate_python({"type": line["event"], **line["data"]})


@pytest.mark.parametrize("line", _lines(), ids=lambda l: f"{l['event']}:{l['id']}")
def test_event_matches_contract(line):
    _validate(line)


def test_fixture_covers_contract():
    missing = REQUIRED - {l["event"] for l in _lines()}
    assert not missing, f"fixture lacks: {missing} — record more runs"


def test_ids_follow_rules():
    last = 0
    for l in _lines():
        if l["event"] == "hello":
            last = 0                                    # new connection, new run
        if l["event"] in UNLOGGED_TYPES:
            assert l["id"] is None, f"{l['event']} must not carry an id"
            continue
        assert l["id"] is not None and l["id"] > last, f"non-increasing id at {l}"
        last = l["id"]


def test_each_run_ends_with_terminal():
    runs, current = [], []
    for l in _lines():
        if l["event"] == "hello" and current:
            runs.append(current)
            current = []
        current.append(l)
    runs.append(current)
    for run in runs:
        assert run[-1]["event"] in TERMINAL_TYPES, f"run without terminal: {run[0]['data'].get('run_id')}"


def test_contract_rejects_drift():
    """Guard: the test must be able to fail. A renamed field is a contract break."""
    with pytest.raises(ValidationError):
        EventAdapter.validate_python({"type": "tool_end", "id": "x", "name": "n", "resutl": "r", "status": "ok"})