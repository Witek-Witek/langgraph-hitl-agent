"""Record a run's SSE stream, as the client receives it, into a JSONL fixture.

Usage:  CONTRACT_TOKEN=<jwt> uv run python tests/contract/record_run.py <run_id> [<run_id> ...]
The token is read from the environment and never written to the fixture.
"""
import json
import os
import sys
import urllib.request
from pathlib import Path

API = os.environ.get("API_URL", "http://localhost:8000")
OUT = Path(__file__).parent / "fixtures" / "run_v2.jsonl"


def parse_sse(lines):
    event, ev_id, data = None, None, []
    for raw in lines:
        line = raw.decode("utf-8").rstrip("\r\n")
        if line == "":
            if event is not None:
                yield {"event": event, "id": int(ev_id) if ev_id else None, "data": json.loads("".join(data) or "{}")}
            event, ev_id, data = None, None, []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("id:"):
            ev_id = line[3:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].strip())


def record(run_id: str, token: str) -> list[dict]:
    req = urllib.request.Request(f"{API}/runs/{run_id}/stream", headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return list(parse_sse(resp))


if __name__ == "__main__":
    token = os.environ["CONTRACT_TOKEN"]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", encoding="utf-8") as f:
        for rid in sys.argv[1:]:
            for ev in record(rid, token):
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            print(f"recorded {rid}")