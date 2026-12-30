"""The keeper's sessions as the machine tab reads them: each one's transcript, live and past.

A session runs outside the VM, where no tab can read, so the keeper sends its transcript in with
each report (`Faults.report_state`): the entries `keeper.py` made of the session's own log
(`Log.entries`), in order, secrets taken out there. Each is numbered by its place, and every
report is answered with how many this side holds, so what a lost report carried is sent again and
nothing is held twice. A session that ran while the VM did not answer is sent whole once it does.

Per session, `Paths.keeper_sessions` holds `<id>.jsonl`, its entries, and `<id>.json`, what the
keeper says of it: what it is `on` (the ids it took), when it `started` and `ended`, its `verdict`
and its `time`, in seconds by what it was doing (`keeper.py`, `PHASES`). The newest `KEPT` stay.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .intent import load_json, save_json
from .paths import Paths
from .session import SessionError

# A session's transcript is a few hundred kilobytes, and the oldest one asked about is that of a
# fix sent back days later.
KEPT = 100
LATEST = "latest"
_ID = re.compile(r"[0-9a-f-]{8,64}")


class KeeperSessions:
    def __init__(self, paths: Paths) -> None:
        self.dir = paths.keeper_sessions

    def _file(self, id: str, suffix: str) -> Path:
        if not _ID.fullmatch(id):
            raise SessionError(f"{id!r} is not a keeper session's id")
        return self.dir / f"{id}{suffix}"

    def all(self) -> list[dict[str, Any]]:
        """What the keeper said of each session, oldest first."""
        if not self.dir.is_dir():
            return []
        kept = [load_json(p, f"keeper session {p.stem}") for p in self.dir.glob("*.json")]
        return sorted((s for s in kept if s is not None), key=lambda s: s["started"])

    def _entries(self, id: str) -> list[dict[str, Any]]:
        path = self._file(id, ".jsonl")
        if not path.exists():
            return []
        entries = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                break       # torn by a power cut: it and what follows are sent again
        return entries

    def add(self, session: dict[str, Any], after: int, entries: list[dict[str, Any]]) -> int:
        """The session as it stands, and its entries after the first `after`. Answers how many
        are held; entries past a gap are left, to be sent again from there."""
        id = session["id"]
        path = self._file(id, ".jsonl")
        held = self._entries(id)
        new = entries[len(held) - after:] if after <= len(held) else []
        if new:
            self.dir.mkdir(parents=True, exist_ok=True)
            lines = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in held + new)
            partial = path.with_suffix(".partial")
            partial.write_text(lines, encoding="utf-8")
            partial.replace(path)
        save_json(self._file(id, ".json"), session)
        for old in self.all()[:-KEPT]:
            self._file(old["id"], ".jsonl").unlink(missing_ok=True)
            self._file(old["id"], ".json").unlink()
        return len(held) + len(new)

    def view(self, id: str, turns: int, before: int | None = None) -> dict[str, Any]:
        """One session with the `turns` entries before entry `before`, or its last."""
        sessions = self.all()
        if id == LATEST and sessions:
            id = sessions[-1]["id"]
        session = next((s for s in sessions if s["id"] == id), None)
        if session is None:
            raise SessionError(f"no keeper session {id!r}; `keeper` lists them")
        entries = self._entries(id)
        end = len(entries) if before is None else max(0, min(before - 1, len(entries)))
        start = max(0, end - turns)
        return {**session, "entries": len(entries),
                "transcript": [{"n": n, **e} for n, e in enumerate(entries[start:end], start + 1)]}
