"""Faults in RaiGolmi itself, and features the owner wants in it, handed by the machine tab to
the keeper that repairs RaiGolmi.

The keeper (`keeper/keeper.py`) is a Claude Code agent outside the VM. The machine tab, meeting
a RaiGolmi bug during a run, pauses the tabs it affects and files it with `report_fault`; asked
by the owner for a feature in RaiGolmi, it files that with `request_feature`, which pauses
nothing. Each is one JSON file under `Paths.faults`, named by its id, whose `kind` is `fault`
or `feature` and whose `status` is

    open       filed, not yet taken
    taken      a keeper session is working on it
    awaiting_acceptance
               the keeper says the fix, or the feature, is in; the machine tab has yet to see it
    fixed      the machine tab saw it on this machine, and says what it saw in `seen`
    deferred   the keeper will take it up itself later, and says when and why in `answer`
    not_fixed  the keeper tried and could not fix it, and says why in `answer`

The keeper reaches the daemon over ssh through `rai keeper`: every probe of its loop says it
looked (`seen`, kept in `Paths.keeper`) and is answered with the faults open or taken; it
`take`s one before a session on it, a feature only when no fault waits, and `answer`s it with that session's verdict. A fault
waiting out the account's usage limit, which holds every agent (`keeper.py`), is answered
`deferred` and stays waiting, so nobody files it again. An answer is `fault.answered`, which the coordinator delivers to the
machine tab, or to whichever machine tab opens next when none is open; one handed over is
carried to its successor by the channel.

**The keeper's `fixed` is its word, and the machine tab's acceptance is what makes it so**: the
keeper works outside this machine, and the machine tab lives in it. It `accept`s with what it saw,
or `send_back`s with the evidence, which opens the fault again for a new session that is handed
that evidence. Each answer stays in `answers`, with what sent it back.

A keeper is reachable while it looked within `SEEN_SECONDS`, or is in a session it said may last
longer (`busy_seconds`), since its loop does not look while a session runs. One that reports from
its session (`report`, about once a minute) is reachable only while it does, so a keeper that dies
in one is missed in minutes. `report_fault` says
when none is; and a fault still waiting when its keeper stops being reachable is said to the
machine tab once (`stranded`), since the tabs it paused for it would otherwise wait on an answer
nobody gives. The keeper being gone is itself said once, fault or no fault, and so is its coming
back (`liveness`); a daemon just started gives it `SEEN_SECONDS` to look first (`gone`). Nobody
is there to report to while a run goes on: what the keeper cannot fix the machine tab works around.

What the two say to each other while a fault waits is its `notes`, in order, each `from` the
keeper or the machine and `read_at` when the other had it. The keeper's (`rai keeper note`) are
`fault.noted`, which the coordinator delivers to the machine tab. The machine tab's
(`keeper_direct`) are its directions: each report of a running session is answered with those it
has not read, `keeper.py` puts them into the session at its next tool call, and says which it has
read, so a reply lost on the way is given again.

`view` is all of it for the machine tab, read-only, with each session's transcript
(`keeper_sessions.py`) and where each request's time went (`time_spent`). An upgrade that was
undone is said to it too (`undone`): setup tells the daemon it went back to.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .events import EventLog
from .intent import load_json, save_json
from .keeper_sessions import KeeperSessions
from .limits import plan_view
from .localtime import clock
from .paths import Paths
from .session import SessionError

logger = logging.getLogger(__name__)

# The keeper looks every minute while the launcher runs the VM (keeper/keeper.py
# CHECK_SECONDS); five looks missed is a keeper that is gone, not one that is slow.
SEEN_SECONDS = 5 * 60
WAITING = ("open", "taken", "deferred")
VERDICTS = ("fixed", "not_fixed", "deferred")
AWAITING = "awaiting_acceptance"
KEEPER, MACHINE = "keeper", "machine"
# A note is a finding or a word on timing. A longer one belongs in the keeper's notes file or a
# fault's body, and would crowd a turn it is handed into (`channel.MIDTURN_CHARS`).
NOTE_CHARS = 4000
# What one report may carry: a session's transcript since the last one, or a past session whole.
REPORT_CHARS = 8_000_000
# How much of the running session `view` shows beside the fault it is on.
SESSION_TURNS = 5
# How many of the keeper's latest sessions `view` lists.
SESSIONS_SHOWN = 20
# How many of a fault's latest notes `view` shows by default.
NOTES_SHOWN = 20

# Every Faults reads and writes the same files; one daemon process holds them.
_lock = threading.Lock()


class Faults:
    def __init__(self, paths: Paths, events: EventLog) -> None:
        self.paths = paths
        self.events = events
        self.sessions = KeeperSessions(paths)

    def _path(self, id: str) -> Path:
        return self.paths.faults / f"{id}.json"

    def get(self, id: str) -> dict[str, Any]:
        fault = load_json(self._path(id), f"fault {id}")
        if fault is None:
            raise SessionError(f"no fault {id!r}")
        # A record with no kind was filed by `report_fault` on a daemon that knew no other.
        fault.setdefault("kind", "fault")
        # Nor has one filed on a daemon that kept no notes any.
        fault.setdefault("notes", [])
        # Nor one filed on a daemon that took the keeper's word for a fix, any of these.
        fault.setdefault("answers", [])
        fault.setdefault("first_taken_at", fault["taken_at"])
        fault.setdefault("accepted_at", None)
        fault.setdefault("seen", None)
        return fault

    def all(self) -> list[dict[str, Any]]:
        if not self.paths.faults.is_dir():
            return []
        return sorted((self.get(p.stem) for p in self.paths.faults.glob("*.json")),
                      key=lambda f: f["reported_at"])

    def _save(self, fault: dict[str, Any]) -> None:
        save_json(self._path(fault["id"]), fault)

    # --- the machine tab ------------------------------------------------------------------
    def report(self, tab: str, title: str, body: str, affects: list[str]) -> dict[str, Any]:
        if not title.strip() or not body.strip():
            raise SessionError("a fault needs a `title` and a `body`: what failed, the error "
                               "as it was seen, and what it stops")
        return self._file(tab, "fault", title, body, affects)

    def request(self, tab: str, title: str, body: str) -> dict[str, Any]:
        if not title.strip() or not body.strip():
            raise SessionError("a feature needs a `title` and a `body`: what the owner asked "
                               "for, in their words, and what it is for")
        return self._file(tab, "feature", title, body, [])

    def _file(self, tab: str, kind: str, title: str, body: str,
              affects: list[str]) -> dict[str, Any]:
        now = time.time()
        fault = {"id": f"{kind}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(now))}-"
                       f"{uuid.uuid4().hex[:6]}", "kind": kind,
                 "title": title.strip(), "body": body.strip(), "affects": list(affects),
                 "reported_by": tab, "reported_at": now, "status": "open", "taken_at": None,
                 "answered_at": None, "answer": None, "told": None, "stranded": None,
                 "notes": [], "answers": [], "first_taken_at": None, "accepted_at": None,
                 "seen": None}
        with _lock:
            self._save(fault)
        self.events.emit("fault.reported", tab=tab, id=fault["id"], kind=kind,
                         title=fault["title"], affects=fault["affects"])
        logger.info("%s %s filed by %s: %s", kind, fault["id"], tab, fault["title"])
        return fault

    def accept(self, id: str, seen: str) -> dict[str, Any]:
        """The machine tab saw the fix, or the feature, on this machine."""
        if not seen.strip():
            raise SessionError("accepting needs `seen`: what you did on this machine and what "
                               "it showed")
        with _lock:
            fault = self._awaiting(id)
            fault["status"], fault["accepted_at"] = "fixed", time.time()
            fault["seen"] = seen.strip()
            self._save(fault)
        self.events.emit("fault.accepted", id=id, seen=fault["seen"])
        return fault

    def send_back(self, id: str, evidence: str) -> dict[str, Any]:
        """It does not hold on this machine: open again, with the evidence the keeper's next
        session starts from."""
        if not evidence.strip():
            raise SessionError("sending it back needs `evidence`: what you did on this machine, "
                               "what it showed, and what it should have")
        with _lock:
            fault = self._awaiting(id)
            fault["answers"][-1].update(sent_back_at=time.time(), evidence=evidence.strip())
            fault["status"], fault["answered_at"] = "open", None
            fault["answer"] = fault["told"] = fault["stranded"] = None
            self._save(fault)
        self.events.emit("fault.sent_back", id=id, evidence=evidence.strip())
        return fault

    def _awaiting(self, id: str) -> dict[str, Any]:
        fault = self.get(id)
        if fault["status"] != AWAITING:
            raise SessionError(f"{id} does not await your acceptance: it is {fault['status']}")
        return fault

    def _look(self) -> dict[str, Any]:
        """The keeper as it last showed itself: when it looked, how long it said it would be
        busy, its own `report` with when it came, whether the machine tab was told it is
        gone, and an upgrade `undone` that the machine tab has not been told of. A file a daemon that kept fewer of these wrote has the rest unset."""
        kept = load_json(self.paths.keeper, "the keeper's last look") or {}
        return {"seen": None, "busy_until": None, "report": None, "reported_at": None,
                "told_gone": False, "undone": None, **kept}

    def _show(self, **changed: Any) -> None:
        with _lock:
            save_json(self.paths.keeper, {**self._look(), **changed})

    def keeper_reachable(self, now: float) -> tuple[bool, str]:
        """Whether a keeper will take a fault, and in words, when it last looked."""
        look = self._look()
        if look["seen"] is None:
            return False, "no keeper has ever looked at this machine"
        ago = now - look["seen"]
        in_session = look["report"] is not None and look["report"].get("session") is not None
        if ago < SEEN_SECONDS or now < look["busy_until"] and not in_session:
            return True, f"the keeper last looked {round(ago)} s ago"
        return False, f"the keeper last looked {round(ago / 60)} minutes ago"

    def gone(self, now: float, since: float) -> tuple[bool, str]:
        """Whether no keeper is reachable though this daemon, up `since`, has given one the time
        to look, and when it last did. A machine that was off is not a keeper that is gone."""
        reachable, when = self.keeper_reachable(now)
        return not reachable and now - since >= SEEN_SECONDS, when

    def liveness(self, now: float, since: float) -> tuple[str | None, str]:
        """What the machine tab has not heard of the keeper: "gone", "back", or None."""
        told = self._look()["told_gone"]
        gone, when = self.gone(now, since)
        if gone and not told:
            return "gone", when
        if told and self.keeper_reachable(now)[0]:
            return "back", when
        return None, when

    def running_on(self, now: float) -> str:
        """What the keeper's running session is on, or a refusal that says what to do instead."""
        report = self._look()["report"]
        session = None if report is None else report.get("session")
        if session is None or not self.keeper_reachable(now)[0]:
            raise SessionError("no keeper session is running: name what you filed with `id`, and "
                               "the session that takes it starts with your words")
        if session["on"] is None:
            raise SessionError("the keeper's session is repairing this machine, not something "
                               "you filed, so it takes no direction")
        return session["on"]

    def told_liveness(self, state: str) -> None:
        self._show(told_gone=state == "gone")

    # --- an upgrade undone ----------------------------------------------------------------
    def undone(self, release: str, back_on: str, why: str) -> dict[str, Any]:
        """Setup gave up the upgrade to `release` and this machine runs `back_on` again; kept
        until a machine tab is there to hear it."""
        undone = {"release": release, "back_on": back_on, "why": why, "at": time.time()}
        self._show(undone=undone)
        self.events.emit("machine.upgrade_undone", **{k: undone[k] for k in
                                                      ("release", "back_on", "why")})
        return undone

    def untold_undone(self) -> dict[str, Any] | None:
        return self._look()["undone"]

    def told_undone(self) -> None:
        self._show(undone=None)

    # --- notes ----------------------------------------------------------------------------
    def note(self, id: str, sender: str, text: str) -> dict[str, Any]:
        """A word on a fault still waiting, from the keeper or the machine tab to the other."""
        text = text.strip()
        if not text:
            raise SessionError("a note needs its `text`")
        if len(text) > NOTE_CHARS:
            raise SessionError(f"a note is at most {NOTE_CHARS} characters; this is {len(text)}")
        with _lock:
            fault = self.get(id)
            if fault["status"] not in WAITING:
                raise SessionError(f"{id} is answered already ({fault['status']}), so nobody "
                                   "reads a note on it"
                                   + ("; `keeper_send_back` it if it does not hold"
                                      if fault["status"] == AWAITING else ""))
            note = {"n": len(fault["notes"]) + 1, "from": sender, "at": time.time(),
                    "text": text, "read_at": None}
            fault["notes"].append(note)
            self._save(fault)
        self.events.emit("fault.noted", id=id, n=note["n"], sender=sender)
        return note

    def read(self, id: str, sender: str, through: int) -> dict[str, Any]:
        """`sender`'s notes up to number `through` have reached the other side."""
        with _lock:
            fault = self.get(id)
            unread = [n for n in fault["notes"] if n["from"] == sender and n["n"] <= through
                      and n["read_at"] is None]
            for note in unread:
                note["read_at"] = time.time()
            if unread:
                self._save(fault)
        return fault

    def untold_notes(self) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """The keeper's notes no machine tab has had; one answered since has its findings yet."""
        return [(f, n) for f in self.all() for n in f["notes"]
                if n["from"] == KEEPER and n["read_at"] is None]

    # --- the keeper -----------------------------------------------------------------------
    def seen(self, busy_seconds: float = 0) -> dict[str, Any]:
        """The keeper looked, and will not look again for up to `busy_seconds` (a session); it
        is answered with the faults waiting, each with the machine tab's notes it has not read,
        and the plan it paces them by."""
        now = time.time()
        self._show(seen=now, busy_until=now + busy_seconds)
        return {"faults": self.waiting(),
                "plan": plan_view(load_json(self.paths.plan, "plan"), now)}

    def waiting(self) -> list[dict[str, Any]]:
        """The faults waiting, each with the machine tab's notes the keeper has not read."""
        return [_for_keeper(f) for f in self.all() if f["status"] in WAITING]

    def report_state(self, report: str) -> dict[str, Any]:
        """The keeper's own account of itself, a JSON object: its `state` and `why`, the
        `source` of the keeper.py it runs, the `release` it believes the machine runs, and
        `session`, the one it is running (its `id`, the fault it is `on`, when it `started`) or
        null. Sending it is a look. With `transcript`, a session's entries and what the keeper
        says of that session, running or past (`KeeperSessions.add`), it is answered with how
        many are held; and always with the faults waiting."""
        if len(report) > REPORT_CHARS:
            raise SessionError(f"a keeper's report is at most {REPORT_CHARS} characters; this is "
                               f"{len(report)}")
        try:
            said = json.loads(report)
        except json.JSONDecodeError as exc:
            raise SessionError(f"a keeper's report is one JSON object: {exc}") from exc
        if not isinstance(said, dict) or not isinstance(said.get("state"), str):
            raise SessionError("a keeper's report is one JSON object naming its `state`")
        transcript = said.pop("transcript", None)
        held = None if transcript is None else self.sessions.add(**transcript)
        now = time.time()
        # `busy_until` stands: a session outlasts each report of it.
        busy_until = self._look()["busy_until"]
        self._show(seen=now, busy_until=now if busy_until is None else busy_until,
                   report=said, reported_at=now)
        return {"ok": True, "held": held, "faults": self.waiting()}

    def take(self, id: str, busy_seconds: float = 0) -> dict[str, Any]:
        with _lock:
            fault = self.get(id)
            if fault["status"] not in WAITING:
                raise SessionError(f"fault {id} is answered already ({fault['status']})")
            fault["status"], fault["taken_at"] = "taken", time.time()
            fault["first_taken_at"] = fault["first_taken_at"] or fault["taken_at"]
            self._save(fault)
        self.seen(busy_seconds)
        self.events.emit("fault.taken", id=id)
        return _for_keeper(fault)

    def answer(self, id: str, verdict: str, words: str = "") -> dict[str, Any]:
        """The keeper's verdict, once: the same verdict again (an answer whose reply the keeper
        never got) is the fault as answered, one sent back meanwhile included. `fixed` waits for
        the machine tab to accept it."""
        if verdict not in VERDICTS:
            raise SessionError(f"a verdict is one of {', '.join(VERDICTS)}, not {verdict!r}")
        if verdict == "not_fixed" and not words.strip():
            raise SessionError("`not_fixed` says in words what is wrong and what was tried")
        if verdict == "deferred" and not words.strip():
            raise SessionError("`deferred` says in words why and when the keeper takes it up")
        with _lock:
            fault = self.get(id)
            status = AWAITING if verdict == "fixed" else verdict
            last = fault["answers"][-1] if fault["answers"] else None
            repeated = (last is not None and last["verdict"] == verdict == "fixed"
                        and last["sent_back_at"] is not None
                        and last["sent_back_at"] > (fault["taken_at"] or 0))
            if fault["status"] in (status, verdict) or repeated:
                return fault
            if fault["status"] not in WAITING:
                raise SessionError(f"fault {id} is answered already ({fault['status']})")
            fault["status"], fault["answered_at"] = status, time.time()
            fault["answer"] = words.strip() or None
            if verdict != "deferred":
                fault["answers"].append({"verdict": verdict, "words": fault["answer"],
                                         "at": fault["answered_at"], "sent_back_at": None,
                                         "evidence": None})
            fault["told"] = None
            self._save(fault)
        self.events.emit("fault.answered", id=id, verdict=verdict, answer=fault["answer"])
        logger.info("fault %s answered by the keeper: %s", id, verdict)
        return fault

    # --- the coordinator ------------------------------------------------------------------
    def told(self, id: str, machine_tab: str) -> None:
        with _lock:
            fault = self.get(id)
            fault["told"] = machine_tab
            self._save(fault)

    def untold(self, machine_tab: str) -> list[dict[str, Any]]:
        """Answered while no machine tab was open to hear it, or still awaiting the acceptance
        of a machine tab since closed, which is now `machine_tab`'s to give."""
        return [f for f in self.all()
                if f["status"] in (*VERDICTS, AWAITING) and f["told"] is None
                or f["status"] == AWAITING and f["told"] != machine_tab]

    def stranded(self, now: float, since: float) -> tuple[list[dict[str, Any]], str]:
        """The faults still waiting while the keeper is `gone` that the machine tab has not
        been told of, and when the keeper last looked."""
        gone, when = self.gone(now, since)
        if not gone:
            return [], when
        return [f for f in self.all() if f["status"] in WAITING and f["stranded"] is None], when

    def told_stranded(self, id: str, machine_tab: str) -> None:
        with _lock:
            fault = self.get(id)
            fault["stranded"] = machine_tab
            self._save(fault)

    # --- what the machine tab can read ----------------------------------------------------
    def line(self, now: float) -> str:
        """The keeper in one line, for `status`."""
        reachable, when = self.keeper_reachable(now)
        waiting = [f for f in self.all() if f["status"] in WAITING]
        taken = [f["id"] for f in waiting if f["status"] == "taken"]
        yours = [f["id"] for f in self.all() if f["status"] == AWAITING]
        return (f"{'reachable' if reachable else 'NOT reachable'}: {when}"
                + (f"; working on {', '.join(taken)}" if taken else "")
                + (f"; {len(waiting) - len(taken)} waiting" if len(waiting) > len(taken) else "")
                + (f"; awaiting your acceptance: {', '.join(yours)}" if yours else ""))

    def view(self, now: float, id: str | None = None, notes: int = NOTES_SHOWN,
             session: str | None = None, turns: int = SESSION_TURNS,
             before: int | None = None) -> dict[str, Any]:
        """The keeper and everything filed for it, read and never a look of the keeper's. With
        `id`, that one whole with its last `notes` notes, and the last `turns` of the session on
        it now; with `session`, that session's transcript alone."""
        if session is not None:
            return {"session": self.sessions.view(session, turns, before)}
        look = self._look()
        reachable, when = self.keeper_reachable(now)
        keeper = {"reachable": reachable, "why": when, "last_seen": _utc(look["seen"]),
                  "seconds_ago": None if look["seen"] is None else round(now - look["seen"]),
                  "busy_until": _utc(look["busy_until"]), "reported_at": _utc(look["reported_at"]),
                  "report": look["report"]}
        sessions = self.sessions.all()
        if id is None:
            return {"keeper": keeper,
                    "filed": [_brief(f, sessions, now) for f in self.all()],
                    "sessions": sessions[-SESSIONS_SHOWN:]}
        fault = self.get(id)
        shown = fault["notes"][-notes:]
        mine = [s for s in sessions if id in s["on"]]
        running = next((s["id"] for s in mine if s["ended"] is None), None)
        return {"keeper": keeper,
                "filed": {**_brief(fault, sessions, now), "body": fault["body"],
                          "affects": fault["affects"], "seen": fault["seen"],
                          "answers": [{**a, "at": _utc(a["at"]),
                                       "sent_back_at": _utc(a["sent_back_at"])}
                                      for a in fault["answers"]],
                          "notes": [{**n, "at": _utc(n["at"]), "read_at": _utc(n["read_at"])}
                                    for n in shown],
                          "earlier_notes": len(fault["notes"]) - len(shown)},
                "sessions": mine,
                "session": None if running is None else self.sessions.view(running, turns)}


def time_spent(fault: dict[str, Any], sessions: list[dict[str, Any]],
               now: float) -> dict[str, float]:
    """Where a request's time went, in minutes: `queued` before a session first took it; what its
    sessions did, each by its own clock (`keeper.py`, `PHASES`), one that worked on several
    counted whole for each; `awaiting_acceptance`; and `between`, the rest, when none of these
    was happening to it."""
    closed = fault["accepted_at"] or (
        fault["answered_at"] if fault["status"] == "not_fixed" else None) or now
    taken = fault["first_taken_at"]
    spent = {"total": closed - fault["reported_at"],
             "queued": (taken or closed) - fault["reported_at"]}
    for session in sessions:
        if fault["id"] in session["on"]:
            for phase, seconds in session["time"].items():
                spent[phase] = spent.get(phase, 0) + seconds
    spent["awaiting_acceptance"] = sum(
        (a["sent_back_at"] or closed) - a["at"] for a in fault["answers"]
        if a["verdict"] == "fixed")
    spent["between"] = max(0.0, 2 * spent["total"] - sum(spent.values()))
    return {phase: round(seconds / 60, 1) for phase, seconds in spent.items()}


def _utc(at: float | None) -> str | None:
    return None if at is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def _brief(fault: dict[str, Any], sessions: list[dict[str, Any]],
           now: float) -> dict[str, Any]:
    return {**{k: fault[k] for k in ("id", "kind", "title", "status", "answer")},
            **{k: _utc(fault[k]) for k in ("reported_at", "taken_at", "answered_at",
                                           "accepted_at")},
            "minutes": time_spent(fault, sessions, now),
            "note_count": len(fault["notes"]),
            "unread_by_keeper": len(_for_keeper(fault)["notes"])}


def _for_keeper(fault: dict[str, Any]) -> dict[str, Any]:
    """A fault as the keeper is handed it: of its notes, the machine tab's it has not read."""
    return {**fault, "notes": [n for n in fault["notes"]
                               if n["from"] == MACHINE and n["read_at"] is None]}


def _around(tabs: str) -> str:
    return (f"Work around it: whether the tabs you paused for it ({tabs}) can go on around it is "
            f"yours to decide; `resume` each that can. Record it in your faults log, and file it "
            f"again only with something new about it, since a fault filed again is worked from "
            f"the start.")


def _accept(id: str) -> str:
    return (f"It awaits your acceptance, since the keeper works outside this machine: use it here, "
            f"then `keeper_accept` {id} with what you saw, or `keeper_send_back` it with the "
            f"evidence, which opens it again for the keeper.")


def answer_message(fault: dict[str, Any]) -> str:
    """The keeper's answer as the machine tab is told it."""
    if fault["kind"] == "feature":
        return _feature_answer(fault)
    tabs = ", ".join(fault["affects"]) or "none named"
    if fault["status"] == AWAITING:
        return (f"The keeper says fault {fault['id']} ({fault['title']}) is fixed: the fix is in, "
                f"on this machine's release. `resume` the tabs you paused for it ({tabs}). "
                + _accept(fault["id"]))
    if fault["status"] == "deferred":
        return (f"The keeper deferred fault {fault['id']} ({fault['title']}): "
                f"{fault['answer']}\n\nIt stays filed and the keeper takes it up itself; do not "
                f"file it again. You are told its answer. " + _around(tabs))
    return (f"The keeper tried and could not fix fault {fault['id']} ({fault['title']}): "
            f"{fault['answer']}\n\n" + _around(tabs))


def _feature_answer(fault: dict[str, Any]) -> str:
    what = f"feature {fault['id']} ({fault['title']})"
    if fault["status"] == AWAITING:
        return (f"The keeper says it built {what}: it is in, on this machine's release. "
                + _accept(fault["id"]) + " Then tell the owner, and record it in your faults log.")
    if fault["status"] == "deferred":
        return (f"The keeper deferred {what}: {fault['answer']}\n\nIt stays filed and the keeper "
                f"takes it up itself; do not file it again. You are told its answer.")
    return (f"The keeper could not build {what}: {fault['answer']}\n\nTell the owner, and file "
            f"it again only with something new about it.")


def stranded_message(fault: dict[str, Any], when: str) -> str:
    """A fault still waiting with no keeper reachable, as the machine tab is told it."""
    if fault["kind"] == "feature":
        return (f"From the daemon: no keeper is reachable for feature {fault['id']} "
                f"({fault['title']}) — {when} — so it is not being built. A keeper that comes "
                f"back takes it, and you are told its answer.")
    tabs = ", ".join(fault["affects"]) or "none named"
    return (f"From the daemon: no keeper is reachable for fault {fault['id']} "
            f"({fault['title']}) — {when} — so it is not being fixed. " + _around(tabs)
            + " A keeper that comes back takes it, and you are told its answer.")


def taken_message(fault: dict[str, Any]) -> str:
    return (f"The keeper took {fault['kind']} {fault['id']} ({fault['title']}): a session on it is "
            "starting. Its notes reach you as it works; `keeper` with `session` \"latest\" shows its "
            "transcript, and `keeper_direct` steers it.")


def note_message(fault: dict[str, Any], note: dict[str, Any]) -> str:
    return f"The keeper, on {fault['kind']} {fault['id']} ({fault['title']}): {note['text']}"


def undone_message(undone: dict[str, Any]) -> str:
    at = clock(undone["at"], "%Y-%m-%d %H:%M")
    return (f"From the daemon: an upgrade was undone at {at}. Release {undone['release']} was "
            f"tried and given up: {undone['why']}. This machine is back on release "
            f"{undone['back_on']}, without what the other brought.")


def liveness_message(state: str, when: str) -> str:
    if state == "back":
        return f"From the daemon: the keeper is reachable again ({when}). `keeper` shows it."
    return (f"From the daemon: no keeper is reachable ({when}). Until one looks, nothing outside "
            "this machine repairs it or takes what you file; a bug you meet in RaiGolmi you work "
            "around. Tell the owner when they are next here: the keeper is turned on under "
            "Settings → Keeper in RaiGolmi's window, and needs Docker Desktop running on the "
            "Windows PC. You are told when one looks.")
