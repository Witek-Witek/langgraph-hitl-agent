import hashlib
import os
from datetime import datetime, timezone
from functools import cache
from pathlib import Path

from langchain_core.tools import tool

SENSITIVE = {"save_note"}          # policy: tools that require human approval


@cache
def workspace_dir() -> Path:
    """Boundary of what tools may touch, validated fail-fast."""
    raw = os.environ.get("WORKSPACE_DIR")
    if not raw:
        raise RuntimeError("WORKSPACE_DIR is not set — set the tool workspace directory in .env.")
    path = Path(raw)
    path.mkdir(parents=True, exist_ok=True)
    try:
        probe = path / ".write_probe"
        probe.write_text("ok", encoding="utf-8")      # real write-permission test
        probe.unlink()
        return path
    except PermissionError as e:
        raise RuntimeError(
            f"No write permission for directory: {path}. "
            f"System error: {e}. Change the folder permissions."
        )


@tool
def get_time() -> str:
    """Return the current UTC time in ISO 8601 format."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@tool
def save_note(text: str) -> str:
    """Save a text note to a file in the workspace directory. Return the file name."""
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    target = workspace_dir() / f"note_{digest}.txt"
    target.write_text(text, encoding="utf-8")     # retry-safe: same text → same file
    return f"Saved: {target.name}"


TOOLS = [get_time, save_note]


def has_sensitive(tool_calls) -> bool:
    """Whether the batch contains at least one sensitive tool."""
    return any(call["name"] in SENSITIVE for call in tool_calls)
