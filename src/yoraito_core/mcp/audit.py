"""An append-only log of every MCP tool call.

The PRDs ask for an evidence trail of every AI action: input, action, result.
Each line records the tool, its arguments (secrets redacted), how it ended and
a short summary of the result, plus the SHA-256 of the previous line. Editing
or deleting a line breaks the chain, which :meth:`ToolAudit.verify` reports.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

_SECRET_WORDS = ("key", "token", "secret", "password", "authorization", "credential")
GENESIS = "0" * 64


def redact(arguments: dict) -> dict:
    out = {}
    for name, value in arguments.items():
        if any(word in name.lower() for word in _SECRET_WORDS):
            out[name] = "[redacted]"
        elif isinstance(value, dict):
            out[name] = redact(value)
        else:
            out[name] = value
    return out


class ToolAudit:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def _last_hash(self) -> str:
        if not self.path.exists():
            return GENESIS
        last = ""
        with self.path.open("rb") as fh:
            for line in fh:
                if line.strip():
                    last = line
        return hashlib.sha256(last.rstrip(b"\r\n")).hexdigest() if last else GENESIS

    def record(self, tool: str, arguments: dict, status: str, started_at: datetime,
               summary: str = "", error: str = "") -> dict:
        """Append one call. ``status`` is ``ok`` or ``error``."""
        entry = {
            "id": str(uuid.uuid4()),
            "tool": tool,
            "arguments": redact(arguments),
            "status": status,
            "started_at": started_at.isoformat(),
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "summary": summary[:500],
            "error": error[:500],
        }
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            entry["prev_sha256"] = self._last_hash()
            line = json.dumps(entry, sort_keys=True, default=str)
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
        return entry

    def entries(self, limit: int = 100) -> list[dict]:
        if not self.path.exists():
            return []
        lines = [line for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [json.loads(line) for line in lines[-limit:]][::-1]

    def verify(self) -> tuple[bool, int | None]:
        """``(True, None)`` if the chain is intact, else ``(False, line_number)`` of the first break."""
        if not self.path.exists():
            return True, None
        previous = GENESIS
        with self.path.open("rb") as fh:
            for number, raw in enumerate((line for line in fh if line.strip()), 1):
                line = raw.rstrip(b"\r\n")
                try:
                    entry = json.loads(line)
                except ValueError:
                    return False, number
                if entry.get("prev_sha256") != previous:
                    return False, number
                previous = hashlib.sha256(line).hexdigest()
        return True, None
