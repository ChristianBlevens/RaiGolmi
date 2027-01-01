"""How long a body tab's session works: a grant of time it is reminded of, asks to have
extended, and learns from when it was not enough.

A session is a tab's work from its opening, or from its last `session_close`, to the next close or
the tab that takes its work over. One that runs long is usually not hard work but a fault in how it
is done: a long wait, the same run again, a test too big for its question. So each session is
granted its body's `[pace] session_minutes` (an hour unless set). **The tab knows it from the
start**, by `status` and by the opening message of a tab taking work over (`opening_line`), and at
every quarter of the first grant it is told the time used and the time left, and asked whether it
is on schedule (`session.reminded`).

**What is measured is working time**: the wall time in which the tab's turn runs, or a job of its
does (`Jobs.running`). A tab waiting at its prompt for the user, held or paused, is not working, and
neither is a machine that is off. The watch adds it up each `TICK_SECONDS` and keeps it in
`Paths.session_times`, so a daemon restart goes on from where it was.

**More time is asked for and approved** (`request`, a tab's `time_request`): by the machine tab for
a tab it manages and by the user for any other, as a long job is (`coordinator.py` puts both to
them). A yes adds to the grant and the reminders go on against its new end; a no has the tab wrap
up. Nothing is ever stopped: a session past its grant that neither asks nor closes within
`GRACE_SECONDS` more of work is reported with what its jobs took (`Jobs.ran`), to the machine tab
(`session.unexplained`) or the user (`session.unattended`).

**A session that worked past its first grant leaves a lesson** (`lesson`): what took the time, and
what the next one does differently. It is not closed, and its work not handed on, without one
(`owes_lesson`). Lessons are rows of the body's session ledger (`Paths.session_ledger`) beside
each session's own row, and the last `LESSONS_SHOWN` are in every later tab's opening message and
`status`, so they reach it whether or not it goes looking. One written by a body that already had
some is `session.overran_again`, the janitor's: lessons are on record and a session ran over all
the same, so it judges whether they are acted on.

**A lesson is the project's until the machine tab marks it** (`mark`, its `lesson_mark`): one about
how any work is done, on any project, is general, and is marked with the guidance it should become,
which the keeper is asked to build into what every RaiGolmi ships (`coordinator.py`). The machine
tab and the janitor have no sessions
of a project's.
"""
from __future__ import annotations

import json
import threading
import time
from typing import TYPE_CHECKING, Any

from .events import EventLog, append_lines, read_lines
from .intent import TabIntent, load_json, save_json
from .jobs import NO_CAUSE, cause_words

if TYPE_CHECKING:
    from .session import Session

# How often the time is added up, which sets how soon a mark is noticed, never whether.
TICK_SECONDS = 30.0
# The reminders in one first grant: at 15, 30 and 45 minutes of an hour.
QUARTERS = 4
# How much longer a tab told its time is up works before it is reported: past its longest
# `job_wait`, so it has reached a tool call and read it.
GRACE_SECONDS = 10 * 60.0
LESSONS_SHOWN = 5
STANDING = "session time"
SCOPES = ("project", "general")
WRAP_UP = ("Wrap up: write what took the time and what you will do differently with "
           "`session_lesson`, commit what should be, bring SESSION-START.md current, and close "
           "with `end_conversation`, or `session_close` to go on in this conversation.")


class SessionTimeError(Exception):
    pass


def _minutes(seconds: float) -> int:
    return round(seconds / 60)


def request_line(ask: dict[str, Any]) -> str:
    """A request for more time, as whoever answers it reads it."""
    ran = "".join(f"\n- {r}" for r in ask["ran"])
    return (f"asks for {ask['minutes']} min more: it has worked {ask['worked']} of the "
            f"{ask['granted']} min granted. Its reason: {ask['reason']}"
            + (f"\nIts jobs this session took:{ran}" if ran else "\nIt ran no job this session."))


class SessionTime:
    def __init__(self, session: "Session", events: EventLog) -> None:
        self.session = session
        self.events = events
        self._lock = threading.RLock()
        self._tabs: dict[str, dict[str, Any]] = load_json(session.paths.session_times,
                                                          "session times") or {}
        self._last = time.monotonic()

    def _save(self) -> None:
        save_json(self.session.paths.session_times, self._tabs)

    def _first_grant(self, tab_id: str) -> float:
        return self.session.pace(tab_id).session_minutes * 60.0

    def _fresh(self, tab_id: str) -> dict[str, Any]:
        """`over_at`: the working time it had when last told its time is up, None while it has
        time left. `request` is the one waiting for an answer."""
        grant = self._first_grant(tab_id)
        return {"body": self.session.intent.tabs[tab_id].body, "since": time.time(),
                "worked": 0.0, "first": grant, "granted": grant, "marked": 0, "over_at": None,
                "reported": False, "request": None, "asked": [], "lesson": False}

    def _of(self, tab_id: str) -> dict[str, Any]:
        """Under `_lock`: the tab's session, begun now if it has none."""
        tab = self.session.intent.tabs.get(tab_id)
        if tab is None or tab.body is None:
            raise SessionTimeError("only a body's tab has sessions: this one works on no project")
        if tab_id not in self._tabs:
            self._tabs[tab_id] = self._fresh(tab_id)
        return self._tabs[tab_id]

    # --- the body's ledger ---------------------------------------------------------------

    def _rows(self, body: str) -> list[dict[str, Any]]:
        path = self.session.paths.session_ledger(body)
        return list(read_lines(path)) if path.exists() else []

    def _append(self, body: str, row: dict[str, Any]) -> None:
        path = self.session.paths.session_ledger(body)
        path.parent.mkdir(parents=True, exist_ok=True)
        append_lines(path, [json.dumps({"at": round(time.time()), **row})])

    def _lessons(self, body: str) -> list[dict[str, Any]]:
        return [r for r in self._rows(body) if r["kind"] == "lesson"]

    def ledger(self, body: str, rows: int = 60) -> dict[str, Any]:
        """The body's last sessions, each with its time and what it finished, and every lesson
        in its place among them, so what came after a lesson says whether it was acted on."""
        if body not in self.session.catalogue.bodies:
            raise SessionTimeError(
                f"no body {body!r} is defined; defined: "
                f"{', '.join(sorted(self.session.catalogue.bodies)) or 'none'}")
        every = self._rows(body)
        return {"body": body, "rows": every[-rows:], "omitted": max(0, len(every) - rows)}

    def _ended(self, tab_id: str, mine: dict[str, Any], did: str) -> None:
        self._append(mine["body"], {
            "kind": "session", "tab": tab_id, "since": round(mine["since"]),
            "worked_minutes": _minutes(mine["worked"]),
            "first_grant_minutes": _minutes(mine["first"]),
            "granted_minutes": _minutes(mine["granted"]), "requests": mine["asked"], "did": did})

    # --- the watch ---------------------------------------------------------------------

    def run(self, stop: threading.Event) -> None:
        self._last = time.monotonic()
        while not stop.wait(TICK_SECONDS):
            now = time.monotonic()
            passed, self._last = now - self._last, now
            try:
                self.tick(passed)
            except Exception as exc:                       # noqa: BLE001
                # Said rather than raised: this thread ending would end the daemon.
                self.events.emit("session.watch_failed", error=f"{type(exc).__name__}: {exc}")

    def stopping(self) -> None:
        with self._lock:
            self._save()

    def tick(self, passed: float) -> None:
        """`passed` seconds since the last look, which each tab at work has worked."""
        with self._lock:
            tabs = dict(self.session.intent.tabs)
            for gone in self._tabs.keys() - tabs.keys():
                self._ended(gone, self._tabs[gone], "its tab closed or handed its work on")
                del self._tabs[gone]
            for tab_id, tab in tabs.items():
                if tab.body is None or tab_id not in self.session.intent.tabs:
                    continue
                mine = self._of(tab_id)
                if tab.status != "running" or tab.held is not None or not (
                        tab.busy or self.session.jobs.running(tab_id)):
                    continue
                mine["worked"] += passed
                # One making its documents ready, or ending, is closing its session already.
                if tab.handover is None:
                    self._hold_to_grant(tab_id, tab, mine)
            self._save()

    def _hold_to_grant(self, tab_id: str, tab: TabIntent, mine: dict[str, Any]) -> None:
        worked, granted = mine["worked"], mine["granted"]
        who = "the machine tab" if tab.managed else "the user"
        if mine["over_at"] is not None:
            if (mine["request"] is None and not mine["reported"]
                    and worked >= mine["over_at"] + GRACE_SECONDS):
                mine["reported"] = True
                self._report(tab_id, tab, mine)
            return
        if worked >= granted:
            mine["over_at"] = worked
            if mine["request"] is not None:
                return          # its answer, on its way, says what comes next
            ran = "".join(f"\n- {r}" for r in self.session.jobs.ran(tab_id, mine["since"]))
            self.events.emit("session.over", tab=tab_id, **self._told(mine, (
                f"From the daemon: this session's time is up: it has worked {_minutes(worked)} "
                f"min of the {_minutes(granted)} min granted."
                + (f" Its jobs took:{ran}\n" if ran else " ")
                + "If it should go on, ask with `time_request`: the minutes, and why the time was "
                f"not enough. {who[0].upper()}{who[1:]} answers it. Otherwise: {WRAP_UP} Neither "
                f"is reported to {who}.")))
            return
        mark = int(worked // (mine["first"] / QUARTERS))
        if mark > mine["marked"]:
            mine["marked"] = mark
            left = _minutes(granted - worked)
            last = granted - worked <= mine["first"] / QUARTERS
            self.events.emit("session.reminded", tab=tab_id, **self._told(mine, (
                f"From the daemon: this session has worked {_minutes(worked)} min, with {left} of "
                f"its {_minutes(granted)} min left. Is the work on schedule to close by then? If "
                "not, cut it now: the smaller test, the step that can wait for the next session."
                + (" Start nothing that does not end in the time left; if it is truly needed, "
                   "ask for more now with `time_request`." if last else ""))))

    def _told(self, mine: dict[str, Any], content: str) -> dict[str, Any]:
        return {"worked": _minutes(mine["worked"]), "granted": _minutes(mine["granted"]),
                "deliver": {"content": content,
                            "meta": {"from": "daemon", "standing": STANDING}}}

    def _report(self, tab_id: str, tab: TabIntent, mine: dict[str, Any]) -> None:
        ran = self.session.jobs.ran(tab_id, mine["since"])
        said = (f"Tab {tab_id} ({tab.body}) has worked {_minutes(mine['worked'])} min on one "
                f"session, past the {_minutes(mine['granted'])} min granted, and has neither "
                "closed it nor asked for more. "
                + (f"Its jobs took: {'; '.join(ran)}." if ran else "It ran no job."))
        if tab.managed:
            self.events.emit("session.unexplained", tab=tab_id, message=said)
        else:
            self.events.emit("session.unattended", tab=tab_id, message=said)

    # --- more time -----------------------------------------------------------------------

    def request(self, tab_id: str, minutes: int, reason: str) -> dict[str, Any]:
        with self._lock:
            mine = self._of(tab_id)
            if mine["request"] is not None:
                raise SessionTimeError("your last request waits for its answer")
            if minutes < 1:
                raise SessionTimeError("`minutes` is how much more you need, 1 or more")
            if not reason.strip() or NO_CAUSE.fullmatch(reason.strip()):
                raise SessionTimeError("`reason` names why the time granted is not enough — a "
                                       "cause, not that the work is still going")
            if any(cause_words(r["reason"]) == cause_words(reason) for r in mine["asked"]):
                raise SessionTimeError("that reason was given before: say what is different now, "
                                       "or wrap up")
            now = time.time()
            mine["request"] = {
                "id": f"time@{int(now * 1000)}", "minutes": minutes, "reason": reason, "at": now,
                "worked": _minutes(mine["worked"]), "granted": _minutes(mine["granted"]),
                "ran": self.session.jobs.ran(tab_id, mine["since"]), "permission": None}
            self._save()
        self.events.emit("session.time_asked", tab=tab_id, minutes=minutes, reason=reason,
                         withdraws=STANDING)
        who = "the machine tab" if self.session.intent.tabs[tab_id].managed else "the user"
        return {"state": "awaiting approval",
                "next": f"It waits for {who}, and the answer comes to you as a message. Go on "
                        "with what closes this session either way."}

    def requests(self) -> list[tuple[str, dict[str, Any]]]:
        """Every request waiting for an answer, with its tab."""
        with self._lock:
            return [(tab, dict(mine["request"])) for tab, mine in self._tabs.items()
                    if mine["request"] is not None]

    def put_to_user(self, tab_id: str, ask_id: str, permission: str) -> None:
        """The permission that puts this request to the user (`coordinator.py`)."""
        with self._lock:
            mine = self._tabs.get(tab_id)
            if mine is not None and mine["request"] and mine["request"]["id"] == ask_id:
                mine["request"]["permission"] = permission
                self._save()

    def answer(self, tab_id: str, yes: bool, by: str, reason: str,
               ask_id: str | None = None) -> str:
        """The request answered, and what its tab is told of it. `ask_id` given: only that one."""
        with self._lock:
            mine = self._tabs.get(tab_id)
            ask = mine["request"] if mine is not None else None
            if ask is None or ask_id not in (None, ask["id"]):
                raise SessionTimeError(f"{tab_id} has no request for time waiting: it was "
                                       "answered, or its session closed")
            mine["request"] = None
            mine["asked"].append({"minutes": ask["minutes"], "reason": ask["reason"],
                                  "approved": yes, "by": by, "why": reason})
            if yes:
                # From now when its time had run out as it waited.
                mine["granted"] = max(mine["granted"], mine["worked"]) + ask["minutes"] * 60.0
                mine["over_at"] = None
            elif mine["over_at"] is not None:
                mine["over_at"] = mine["worked"]
            mine["reported"] = False
            left = _minutes(mine["granted"] - mine["worked"])
            self._save()
        self.events.emit("session.time_answered", tab=tab_id, approved=yes, by=by,
                         minutes=ask["minutes"], reason=reason)
        if yes:
            return f"is approved: this session has {left} min left."
        return "is refused. " + WRAP_UP

    # --- the lesson, and the close ---------------------------------------------------------

    def owes_lesson(self, tab_id: str) -> bool:
        """Whether its session worked past its first grant and has no lesson yet."""
        with self._lock:
            mine = self._tabs.get(tab_id)
            return mine is not None and mine["worked"] > mine["first"] and not mine["lesson"]

    def require_lesson(self, tab_id: str) -> None:
        if self.owes_lesson(tab_id):
            raise SessionTimeError(
                f"{tab_id}'s session ran past its first grant, so it leaves a lesson before it "
                "ends: `session_lesson` with what took the time and what is done differently "
                "next")

    def lesson(self, tab_id: str, cause: str, change: str) -> dict[str, Any]:
        if not cause.strip() or NO_CAUSE.fullmatch(cause.strip()):
            raise SessionTimeError("`cause` names what took the time: a test too big for its "
                                   "question, a rerun, a wait")
        if not change.strip():
            raise SessionTimeError("`change` is what the next session does differently")
        with self._lock:
            mine = self._of(tab_id)
            body, worked = mine["body"], _minutes(mine["worked"])
            before = self._lessons(body)
            self._append(body, {"kind": "lesson", "id": f"{tab_id}-{int(time.time() * 1000)}",
                                "tab": tab_id, "worked_minutes": worked,
                                "first_grant_minutes": _minutes(mine["first"]),
                                "cause": cause, "change": change})
            # One written before the time ran out is kept, and the overrun still owes its own.
            overran = mine["lesson"] = mine["worked"] > mine["first"]
            ran = self.session.jobs.ran(tab_id, mine["since"])
            self._save()
        self.events.emit("session.lesson", tab=tab_id, body=body, cause=cause, change=change)
        if overran and before:
            self.events.emit(
                "session.overran_again", tab=tab_id, body=body, cause=cause, change=change,
                ran=ran, earlier=before[-LESSONS_SHOWN:],
                message=(f"Tab {tab_id} ({body}) ran past its session's first grant ({worked} "
                         "min) with lessons from earlier overruns already on record. Judge "
                         "whether those are acted on or only written: `session_ledger` has every "
                         "session and lesson in order, `job_ledger` the tests they ran. Where "
                         "one is not, `tell` the tab — the machine tab, when it manages it — "
                         "which lesson, and what following it would have changed here. One that "
                         "would hold on any project, `tell` the machine tab to mark general."))
        return {"lesson": "kept", "earlier": before[-LESSONS_SHOWN:],
                "next": "Every later tab of this body starts with it. If an earlier one names "
                        "the same cause, make the change one that cannot be forgotten: in the "
                        "code, a test, or the project's own documents."}

    def mark(self, body: str, lesson: str, scope: str, guidance: str) -> dict[str, Any]:
        """The lesson marked the project's own or general, which it is once; the lesson."""
        if scope not in SCOPES:
            raise SessionTimeError(f"`scope` is one of {', '.join(SCOPES)}, not {scope!r}")
        if scope == "general" and not guidance.strip():
            raise SessionTimeError("a general lesson carries `guidance`: what every agent on any "
                                   "project is to be told, written as guidance and naming no "
                                   "project")
        with self._lock:
            rows = self._rows(body)
            found = next((r for r in rows if r["kind"] == "lesson" and r["id"] == lesson), None)
            if found is None:
                raise SessionTimeError(f"{body} has no lesson {lesson!r}; `session_ledger` has "
                                       "each one's `id`")
            if any(r["kind"] == "mark" and r["lesson"] == lesson for r in rows):
                raise SessionTimeError(f"{lesson} is marked already")
            self._append(body, {"kind": "mark", "lesson": lesson, "scope": scope,
                                "guidance": guidance})
        return found

    def close(self, tab_id: str, did: str) -> dict[str, Any]:
        if not did.strip():
            raise SessionTimeError("a session closes with `did`: what it finished")
        with self._lock:
            mine = self._of(tab_id)
            self.require_lesson(tab_id)
            self._ended(tab_id, mine, did)
            self._tabs[tab_id] = self._fresh(tab_id)
            self._save()
        worked = _minutes(mine["worked"])
        self.events.emit("session.closed", tab=tab_id, did=did, worked=worked,
                         withdraws=STANDING)
        return {"closed_after_minutes": worked, **self.view(tab_id)}

    # --- what is read of it ----------------------------------------------------------------

    def view(self, tab_id: str) -> dict[str, Any] | None:
        """The tab's session as `status` and `managed` give it; None for a tab with none."""
        tab = self.session.intent.tabs.get(tab_id)
        if tab is None or tab.body is None:
            return None
        with self._lock:
            mine = self._of(tab_id)
            return {"worked_minutes": _minutes(mine["worked"]),
                    "granted_minutes": _minutes(mine["granted"]),
                    "first_grant_minutes": _minutes(mine["first"]),
                    "over": mine["over_at"] is not None, "request": mine["request"],
                    "asked": list(mine["asked"]), "owes_lesson": self.owes_lesson(tab_id),
                    "lessons": self._lessons(mine["body"])[-LESSONS_SHOWN:]}

    def opening_line(self, tab_id: str) -> str:
        """The grant and the body's lessons, in the opening message of a tab taking work over."""
        seen = self.view(tab_id)
        if seen is None:
            return ""
        said = (f"\n\nThis session is granted {seen['granted_minutes']} min of work. Plan what "
                "fits it; you are reminded as it passes, and `time_request` asks for more.")
        if seen["lessons"]:
            said += (" Earlier sessions here ran over, and left these lessons to act on:\n"
                     + "\n".join(f"- {r['cause']} Instead: {r['change']}"
                                 for r in seen["lessons"]))
        return said

    def line(self, tab_id: str) -> str:
        """The tab's session beside its context use, for the machine tab."""
        seen = self.view(tab_id)
        if seen is None:
            return ""
        said = (f"Its session has worked {seen['worked_minutes']} min of the "
                f"{seen['granted_minutes']} min granted")
        if seen["request"] is not None:
            said += "; its request for more waits for your `approve_time`"
        elif seen["over"]:
            said += ("; its time is up and it has not asked for more: `direct` it to wrap up, or "
                     "to ask")
        if seen["owes_lesson"]:
            said += "; it ran over, and owes its `session_lesson` before it ends"
        return said + "."
