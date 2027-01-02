"""A tab's long jobs: a command started under a name in its sandbox's toolbelt, outliving the
call that started it, and waited on with a deadline that also ends when the job does.

`exec` stops everything a call started when the call ends, so a job meant to outlive it had to
be detached by hand, and a wait on it written by hand; each was a trap a long run kept falling
into — a job killed with its call, a wait with no deadline, a poll that matched itself, a wait
on a line a crashed run never printed. A job is the launcher's own child, started like a
language server (`LauncherClient.start_job`), so it outlives the call, the agent and the
daemon; its exit code and the tail of what it printed are the launcher's to say
(`LauncherClient.process`, `scrollback`). `wait` ends on the first of: the job exiting, the job
gone — the toolbelt container recreated or the machine restarted, which leave no exit code to
read and are said as such — or its deadline, which is kept under the stall watch's so a tab
waiting on a live job is never taken for a hung one.

A job starts with a prediction and is defended when it runs past it. A job that takes far
longer than its tab expected is a fault until shown otherwise, and a tab waiting on it only
says "still running"; so `start` takes `expect` (seconds) and a `basis` for it, and handed back
are the body's last rows for the same command from its ledger. When `expect` runs out the
watch pauses the job (SIGSTOP to every process it started, so its work so far is kept) and tells the
tab; `wait` and `list` then say OVERRUN, never a status, until `defend` names a cause and the
evidence it is progressing, beside the daemon's own reading of the job (CPU seconds and bytes
printed since the last defence), and gives a new prediction — or `stop` ends it. A later
defence repeating an earlier cause carries `confirmed`. The job and its defence are the tab's
that started it, and no one else's. Three overruns end it: a task whose prediction was wrong
three times is not the task its tab thinks it is, so the third is struck out and the
tab told to find out what it is before starting it again. A turn that ends with a job
undefended is said in the tab's history. Each job's end writes a row
to its body's ledger (`Paths.job_ledger`), a run under a third of its prediction included,
since a prediction far too long hides a fault as well as one too short. The end is kept on the
job as first seen, so a toolbelt recreated later never turns an exit into "gone", and it
withdraws an overrun notice still waiting in the tab's channel (`withdraws`).

**A job is argued before it runs** (`propose`, a tab's `job_start`): its brief says what the run
is to learn and what that decides (`question`), why nothing cheaper answers it (`smallest`), and
the case against running it (`against`). One predicted past its body's `[pace]`
`unapproved_job_minutes` is an ask, not yet a job (`_asks`, kept in `Paths.job_asks`): the machine
tab answers it for a tab it manages and the user for any other (`coordinator.py` puts it to them),
and a yes starts it (`approve`): it is listed as `starting` until the launcher has it
(`_starting`), so a job with a yes is never missing from its tab's list. A no is kept with its
reason (`_refusals`), so `list` and `wait` say it until the job is asked for or started again, or
the tab's work ends or passes on; a yes whose start fails is kept the same way, as the
daemon's. A short job whose defence takes it past that is the same ask, since a low prediction
would otherwise be the way around it; it stays paused until the yes. The
machine tab's own jobs start on their brief while it manages tabs, since nobody is there to ask.
The brief, who approved it and how many times the same command ran before are in its ledger row,
which the machine tab and the janitor read (`ledger`).

A job belongs to the tab that holds its sandbox. When that tab hands its work on, both pass to the
tab that takes it over as they stand (`hand_on`), and its opening message names the jobs still
running (`handed_on_line`). A tab that closes with no successor ends its jobs (`close`), each end
not yet seen a ledger row saying why.

The watch looks at every job each `POLL_SECONDS`, asked about or not, and keeps when it was last
seen running (`seen`), written every `SEEN_SECONDS` and as the daemon stops. A job that is gone
ran until then: the machine may have been off for hours since, which is no time of the job's. Its
tab is told (`job.gone`), since a tab whose turn was cut off with the machine may not ask, and a
job gone unsaid reads as one that hung. A paused tab's jobs are frozen with it and not looked at.
What the machine was doing as a job ran past its prediction is read before the pause and kept
on `job.overrun` (`overrun.py`).

A machine restart ends every job, so one the keeper plans for an upgrade waits on them: the
launcher asks `restarting` until none runs, and each ask holds new starts for `HOLD_SECONDS`,
long enough for the upgrade to reach its shutdown. The cause is kept for the stop record
(`Session.close`), so the history says why the machine restarted.

A job printing while it is waited on is said as `job.progressed`, at most once a
`PROGRESS_SECONDS`, which the stall watch reads as the tab's work moving (`stalls.py`); a
defence is not, so a tab defending a job that does nothing is still taken for spinning. The
jobs are written to `Paths.jobs`, so a daemon restart still knows them.
"""
from __future__ import annotations

import json
import re
import shlex
import signal
import threading
import time
from collections import deque
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from . import boot, naming, overrun
from .events import Event, EventLog, append_lines, read_lines
from .intent import load_json, save_json
from .launcher.client import LauncherError, LauncherUnreachable
from .runtime import RuntimeError_

if TYPE_CHECKING:
    from .session import Session

# The longest one `wait` holds its call, under the stall watch's `STALL_SECONDS`; a longer
# wait is the tab calling again. How often a waited job is read, and how often the watch
# looks for a job past its prediction. Neither decides an outcome.
WAIT_MOST = 300.0
POLL_SECONDS = 5.0
PROGRESS_SECONDS = 60.0
# How often `seen` is written while a job runs: how far off a gone job's time can be after a
# machine that lost power. And how far back an overrun's CPU and output are read.
SEEN_SECONDS = 60.0
RECENT_SECONDS = 300.0
# How much of the end of what a job printed `wait` and `jobs` hand back.
TAIL_CHARS = 3000
# What a job's brief says, each with words.
BRIEF = ("question", "smallest", "against")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# The overrun that ends a job, and how many ledger rows `start` gives.
STRIKES = 3
SIMILAR_ROWS = 5
# A reason that says only that the job is going, which names no cause.
NO_CAUSE = re.compile(r"(it'?s |it is )?(still )?(running|building|compiling|working|"
                      r"progressing|in progress|going|busy|not done|not finished)"
                      r"( fine| normally| as expected| along)?[.! ]*", re.IGNORECASE)
SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
# How long one `restarting` holds new jobs: past the upgrade's download, staging and shutdown.
HOLD_SECONDS = 20 * 60.0


# A launcher asked about a job that refused, could not be reached, or did not answer in time.
UNANSWERED = (LauncherError, LauncherUnreachable, OSError)


class JobError(Exception):
    pass


def command_key(cmd: list[str]) -> list[str]:
    """The first two words of what runs: a shell's `-c` script is read for its own, and
    leading `NAME=value` assignments are skipped, so `bash -lc "cargo build"` is `cargo build`."""
    words = list(cmd)
    if len(words) >= 3 and PurePosixPath(words[0]).name in SHELLS \
            and words[1].startswith("-") and "c" in words[1]:
        try:
            words = shlex.split(words[2])
        except ValueError:
            words = words[2].split()
    while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
        words = words[1:]
    return [PurePosixPath(words[0]).name, *words[1:2]] if words else []


def brief_lines(brief: dict[str, str] | None) -> str:
    if brief is None:
        return "It has no brief: it was started by `exec`."
    return (f"To learn: {brief['question']}\nWhy nothing cheaper: {brief['smallest']}\n"
            f"Against it: {brief['against']}")


def ask_line(ask: dict[str, Any]) -> str:
    """A job waiting for a yes, as whoever gives it reads it."""
    said = f"{ask['name']!r} ({' '.join(ask['cmd'])}), "
    if (defence := ask["defence"]) is None:
        said += f"predicted to take {ask['expect']} s: {ask['basis']}"
    else:
        said += (f"started on a prediction of {ask['expect']} s, is paused past it and asks for "
                 f"{defence['expect_more']} s more: {defence['reason']} "
                 f"(seen: {defence['observed']})")
    if ask["reruns"]:
        said += f". The same command has run {ask['reruns']} time(s) before"
    return f"{said}.\n{brief_lines(ask['brief'])}"


def cause_words(reason: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", reason.lower()).split())


class Jobs:
    def __init__(self, session: "Session", events: EventLog) -> None:
        self.session = session
        self.events = events
        self.path = session.paths.jobs
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, dict[str, Any]]] = load_json(self.path, "jobs") or {}
        # Jobs waiting for a yes, by tab and name.
        self._asks: dict[str, dict[str, dict[str, Any]]] = (
            load_json(session.paths.job_asks, "jobs waiting for approval") or {})
        # Jobs answered yes whose launcher does not have them yet, by (tab, name).
        self._starting: dict[tuple[str, str], dict[str, Any]] = {}
        # Jobs answered no, by tab and name.
        self._refusals: dict[str, dict[str, dict[str, Any]]] = (
            load_json(session.paths.job_refusals, "jobs refused") or {})
        # The planned restart's cause and when its hold on new jobs ends (`restarting`).
        self._restart: tuple[str, float] | None = None
        self._seen_saved = 0.0
        # Each running job's (time, CPU seconds, bytes printed) over `RECENT_SECONDS`, and the
        # jobs whose launcher did not answer the last look.
        self._recent: dict[tuple[str, str], deque[tuple[float, float | None, int]]] = {}
        self._unread: set[tuple[str, str]] = set()
        # A job started with no prediction cannot be timed, and one with no body has no ledger
        # to end in (both written by an earlier daemon); its tab is told it is forgotten.
        for tab, named in self._jobs.items():
            for name in [n for n, job in named.items() if "expect" not in job or "body" not in job]:
                del named[name]
                self.events.emit("job.forgotten", tab=tab, name=name, deliver={
                    "content": f"Your job {name!r} was started by an earlier daemon and is no "
                               "longer tracked; it still runs in your toolbelt container",
                    "meta": {"from": "daemon"}})
            for job in named.values():
                # One an earlier daemon started was last known running as it started.
                job.setdefault("seen", job["started"])
                # And one started before jobs were argued has no brief.
                for key, unsaid in (("brief", None), ("approved", None), ("reruns", 0)):
                    job.setdefault(key, unsaid)

    def _save(self) -> None:
        save_json(self.path, self._jobs)

    def _save_asks(self) -> None:
        """Under `_lock`."""
        save_json(self.session.paths.job_asks, self._asks)

    def _save_refusals(self) -> None:
        """Under `_lock`."""
        save_json(self.session.paths.job_refusals, self._refusals)

    def _keep_refusal(self, tab_id: str, name: str, ask: dict[str, Any], by: str,
                      reason: str) -> None:
        """Under `_lock`."""
        self._refusals.setdefault(tab_id, {})[name] = {
            "by": by, "reason": reason, "cmd": ask["cmd"], "cwd": ask["cwd"],
            "expect": ask["expect"], "defence": ask["defence"] is not None}
        self._save_refusals()

    def _not_starting(self, tab_id: str, name: str) -> None:
        """Under `_lock`. Refuses a call on a job between its yes and its launcher having it."""
        if (tab_id, name) in self._starting:
            raise JobError(f"job {name!r} has its yes and is starting now: ask again in a few "
                           "seconds")

    def _forget_refusal(self, tab_id: str, name: str) -> None:
        """Under `_lock`. What was refused is asked again, or is over."""
        named = self._refusals.get(tab_id, {})
        if named.pop(name, None) is None:
            return
        if not named:
            del self._refusals[tab_id]
        self._save_refusals()

    def _refused(self, tab_id: str, name: str) -> dict[str, Any]:
        """Under `_lock`. `refused` for a job's answer: who said no to it, and why; else empty."""
        no = self._refusals.get(tab_id, {}).get(name)
        return {} if no is None else {"refused": {"by": no["by"], "reason": no["reason"]}}

    # --- the ledger --------------------------------------------------------------------

    def _body(self, tab_id: str) -> str | None:
        tab = self.session.intent.tabs.get(tab_id)
        return tab.body if tab is not None else None

    def _rows(self, body: str | None) -> list[dict[str, Any]]:
        if body is None:
            return []
        path = self.session.paths.job_ledger(body)
        return list(read_lines(path)) if path.exists() else []

    def similar(self, body: str | None, cmd: list[str]) -> list[dict[str, Any]]:
        key = command_key(cmd)
        return [r for r in self._rows(body) if command_key(r["cmd"]) == key][-SIMILAR_ROWS:]

    def _reruns(self, body: str | None, cmd: list[str]) -> int:
        """How many jobs of this very command the body's tabs have run."""
        return sum(r["cmd"] == cmd for r in self._rows(body))

    def ledger(self, body: str, rows: int = 60) -> dict[str, Any]:
        """The body's last jobs, each with its brief and how it ended, and those waiting for a
        yes: which tests answered what they were for, and which were run again."""
        if body not in self.session.catalogue.bodies:
            raise JobError(f"no body {body!r} is defined; defined: "
                           f"{', '.join(sorted(self.session.catalogue.bodies)) or 'none'}")
        every = self._rows(body)
        return {"body": body, "jobs": every[-rows:], "omitted": max(0, len(every) - rows),
                "waiting": [{"tab": tab, **ask} for tab, ask in self.asks()
                            if self._body(tab) == body]}

    def ran(self, tab_id: str, since: float) -> list[str]:
        """What the tab's jobs took since then, a line per command, the longest first."""
        took: dict[tuple[str, ...], list[int]] = {}
        for row in self._rows(self._body(tab_id)):
            if row.get("tab") == tab_id and row["at"] >= since:
                took.setdefault(tuple(row["cmd"]), []).append(row["seconds"])
        with self._lock:
            for job in self._jobs.get(tab_id, {}).values():
                if "end" not in job:
                    took.setdefault(tuple(job["cmd"]), []).append(self._seconds(job))
        return [f"`{' '.join(cmd)}`: {len(runs)} run(s), {round(sum(runs) / 60)} min"
                for cmd, runs in sorted(took.items(), key=lambda t: -sum(t[1]))]

    def running(self, tab_id: str) -> bool:
        """Whether a job of the tab's was running when last seen; one paused past its
        prediction is not."""
        with self._lock:
            return any("end" not in job and job["overrun"] is None
                       for job in self._jobs.get(tab_id, {}).values())

    def _end(self, tab_id: str, name: str, job: dict[str, Any], ended: str,
             exit_code: int | None = None, why: str | None = None, tail: str = "",
             printed: int = 0, tell: bool = False) -> None:
        """Once per job, when its end is first seen: kept on the job as it was then, and a row
        in its body's ledger. A gone job ran until it was last seen running. `tell` says a gone
        one to its tab, for an end the tab did not ask about."""
        with self._lock:
            if "end" in job:
                return
            seconds = round((job["seen"] if ended == "gone" else time.time()) - job["started"])
            job["end"] = {"ended": ended, "exit_code": exit_code, "why": why, "tail": tail,
                          "printed": printed, "seconds": seconds}
            if name in self._asks.get(tab_id, {}):
                self._take_ask(tab_id, name)        # its defence, which nothing is left to hear
            self._forget_refusal(tab_id, name)
            self._save()
        row = {"name": name, "tab": tab_id, "brief": job["brief"],
               "approved": job["approved"], "reruns": job["reruns"], "cmd": job["cmd"], "expect": job["expect"], "basis": job["basis"],
               "seconds": seconds, "defences": len(job["defences"]), "ended": ended,
               "exit_code": exit_code, "reasons": [d["reason"] for d in job["defences"]],
               "under": not job["defences"] and seconds < job["expect"] / 3,
               "at": round(time.time()), **({} if why is None else {"why": why})}
        if job["body"] is not None:
            path = self.session.paths.job_ledger(job["body"])
            path.parent.mkdir(parents=True, exist_ok=True)
            append_lines(path, [json.dumps(row)])
        self.events.emit("job.ended", tab=tab_id, instance=job["instance"], name=name,
                         ended=ended, exit_code=exit_code, withdraws=f"job {name}")
        if ended == "gone":
            self.events.emit("job.gone", tab=tab_id, instance=job["instance"], name=name,
                             why=why, seconds=seconds, expect=job["expect"],
                             **({"deliver": {
                                 "content": f"Your job {name!r} ({' '.join(job['cmd'])}) is "
                                            f"gone: {why}. It was last seen running {seconds} s "
                                            f"after it started, against a prediction of "
                                            f"{job['expect']} s, and nothing of it runs any "
                                            "more. Start it again if you still need it; what it "
                                            "was writing when it was ended may be half-written, "
                                            "a build tool's incremental cache included.",
                                 "meta": {"from": "daemon"}}} if tell else {}))
        elif row["under"]:
            self.events.emit("job.under", tab=tab_id, instance=job["instance"], name=name,
                             expect=job["expect"], seconds=seconds)

    # --- starting ----------------------------------------------------------------------

    def _startable(self, tab_id: str, name: str, cmd: list[str], expect: int,
                   basis: str) -> None:
        if not NAME.fullmatch(name):
            raise JobError(f"a job's name is letters, digits, '.', '_' and '-': {name!r}")
        if not cmd:
            raise JobError("a job runs a command")
        if not isinstance(expect, int) or expect <= 0:
            raise JobError("a job starts with `expect`: how many seconds you predict it takes")
        if not basis.strip():
            raise JobError("a job starts with `basis`: one line on why it takes `expect` — "
                           "its ledger rows, or what it runs")
        cause = self.restart_cause()
        if cause is not None:
            raise JobError(f"the machine restarts within minutes ({cause}), which would end "
                           f"{name!r}: start it once the machine is back")
        with self._lock:
            known = self._jobs.get(tab_id, {}).get(name)
            asked = name in self._asks.get(tab_id, {})
        if asked:
            raise JobError(f"job {name!r} waits for a yes before it runs; `job_stop` withdraws "
                           "it")
        if known is not None and self._state(tab_id, name, known)["state"] in ("running",
                                                                               "OVERRUN"):
            raise JobError(f"job {name!r} is still running; wait on it, or give this one "
                           "another name")

    def start(self, tab_id: str, instance_id: str, name: str, cmd: list[str], expect: int,
              basis: str, cwd: str = "/work", brief: dict[str, str] | None = None,
              approved: dict[str, str] | None = None) -> dict[str, Any]:
        """`brief` None: an `exec` given a prediction. `approved` is who said yes, and why."""
        self._startable(tab_id, name, cmd, expect, basis)
        self.session.await_open(instance_id)
        if self.session.views.get(instance_id) is None:
            raise JobError(f"{instance_id}'s toolbelt container is not running, so there is "
                           f"nowhere to run {cmd[0]!r}")
        similar = self.similar(self._body(tab_id), cmd)
        reruns = self._reruns(self._body(tab_id), cmd)
        proc, launcher = self.session.views.client(instance_id).start_job(cmd, cwd=cwd)
        now = time.time()
        job = {"instance": instance_id, "launcher": launcher, "proc": proc, "cmd": cmd,
               "cwd": cwd, "body": self._body(tab_id), "started": now, "expect": expect, "basis": basis,
               "brief": brief, "approved": approved, "reruns": reruns,
               "until": now + expect, "overruns": 0, "overrun": None, "defences": [],
               "mark": {"cpu": 0.0, "printed": 0}, "seen": now}
        with self._lock:
            self._recent.pop((tab_id, name), None)
            self._jobs.setdefault(tab_id, {})[name] = job
            self._starting.pop((tab_id, name), None)
            self._forget_refusal(tab_id, name)
            self._save()
        self.events.emit("job.started", tab=tab_id, instance=instance_id, name=name, cmd=cmd,
                         expect=expect, basis=basis, brief=brief, reruns=reruns)
        return {"name": name, "state": "running", "expect": expect, "history": similar}

    # --- the brief, and a yes ------------------------------------------------------------

    def propose(self, tab_id: str, instance_id: str, name: str, cmd: list[str], expect: int,
                basis: str, question: str, smallest: str, against: str,
                cwd: str = "/work") -> dict[str, Any]:
        """A tab's `job_start`: started on its brief, or put to whoever approves a long one."""
        with self._lock:
            self._not_starting(tab_id, name)
        self._startable(tab_id, name, cmd, expect, basis)
        brief = dict(zip(BRIEF, (question, smallest, against)))
        empty = [f"`{part}`" for part, said in brief.items() if not said.strip()]
        if empty:
            raise JobError(f"a job is argued before it runs, and {', '.join(empty)} has no "
                           "words: `question` is what it is to learn and the decision that "
                           "changes, `smallest` why this is the cheapest test that answers it "
                           "and the result you predict, `against` the case for a shorter run, a "
                           "unit test, a trace of a run you have, or not running it again")
        if not self._needs_yes(tab_id, expect):
            return self.start(tab_id, instance_id, name, cmd, expect, basis, cwd, brief)
        return {**self._ask(tab_id, name, cmd, cwd, expect, basis, brief),
                "history": self.similar(self._body(tab_id), cmd)}

    def _needs_yes(self, tab_id: str, seconds: float) -> bool:
        tab = self.session.intent.tabs.get(tab_id)
        if tab is not None and tab.machine and self.session.intent.hands_off(tab_id):
            return False
        return seconds > self.session.pace(tab_id).unapproved_job_minutes * 60

    def _ask(self, tab_id: str, name: str, cmd: list[str], cwd: str, expect: int, basis: str,
             brief: dict[str, str] | None,
             defence: dict[str, Any] | None = None) -> dict[str, Any]:
        now = time.time()
        ask = {"id": f"{name}@{int(now * 1000)}", "name": name, "cmd": cmd, "cwd": cwd,
               "expect": expect, "basis": basis, "brief": brief, "defence": defence,
               "reruns": self._reruns(self._body(tab_id), cmd), "at": now, "permission": None}
        with self._lock:
            self._asks.setdefault(tab_id, {})[name] = ask
            self._forget_refusal(tab_id, name)
            self._save_asks()
        self.events.emit("job.asked", tab=tab_id, name=name, cmd=cmd, expect=expect,
                         brief=brief, defence=defence)
        tab = self.session.intent.tabs.get(tab_id)
        who = "the machine tab" if tab is not None and tab.managed else "the user"
        limit = self.session.pace(tab_id).unapproved_job_minutes
        return {"name": name, "state": "awaiting approval",
                "next": f"It would run past {limit} min, so it waits for {who}'s yes, and "
                        + ("starts" if defence is None else "goes on")
                        + " by itself on one. Go on with what does not need it, or end your "
                          "turn: the answer comes to you as a message. A test that answers the "
                          f"question within {limit} min needs no yes; `job_stop` withdraws this "
                          "one."}

    def asks(self) -> list[tuple[str, dict[str, Any]]]:
        """Every job waiting for a yes, with its tab."""
        with self._lock:
            return [(tab, dict(ask)) for tab, named in self._asks.items()
                    for ask in named.values()]

    def asked_by(self, tab_id: str) -> list[str]:
        """The names of the tab's jobs waiting for a yes."""
        with self._lock:
            return list(self._asks.get(tab_id, {}))

    def put_to_user(self, tab_id: str, ask_id: str, permission: str) -> None:
        """The permission that puts this ask to the user (`coordinator.py`)."""
        with self._lock:
            for ask in self._asks.get(tab_id, {}).values():
                if ask["id"] == ask_id:
                    ask["permission"] = permission
            self._save_asks()

    def _take_ask(self, tab_id: str, name: str) -> dict[str, Any] | None:
        with self._lock:
            ask = self._asks.get(tab_id, {}).pop(name, None)
            if not self._asks.get(tab_id):
                self._asks.pop(tab_id, None)
            self._save_asks()
        return ask

    def _answered(self, tab_id: str, name: str, ask_id: str | None) -> dict[str, Any]:
        """The ask, taken as it is answered. `ask_id` given: only that one, since a job
        withdrawn and asked for again under its name is another question."""
        with self._lock:
            ask = self._asks.get(tab_id, {}).get(name)
            if ask is None or ask_id not in (None, ask["id"]):
                raise JobError(f"{tab_id} has no job {name!r} waiting for a yes: it was answered "
                               "or withdrawn")
            return self._take_ask(tab_id, name)

    def approve(self, tab_id: str, name: str, by: str, reason: str,
                ask_id: str | None = None) -> None:
        """A yes: the job starts in the sandbox its tab has open now, or its defence stands."""
        with self._lock:
            ask = self._answered(tab_id, name, ask_id)
            if ask["defence"] is None:
                self._starting[tab_id, name] = ask
        approved = {"by": by, "reason": reason}
        if (defence := ask["defence"]) is not None:
            job = self._job(tab_id, name)
            with self._lock:
                job["approved"] = approved
            self.defend(tab_id, name, **defence)
        else:
            try:
                sandbox = self.session.intent.sandbox_of(tab_id)
                if sandbox is None:
                    raise JobError(f"{tab_id} has no sandbox open to run {name!r} in")
                self.start(tab_id, sandbox, name, ask["cmd"], ask["expect"], ask["basis"],
                           ask["cwd"], ask["brief"], approved)
            except Exception as exc:
                with self._lock:
                    if self._starting.pop((tab_id, name), None) is not None:
                        self._keep_refusal(tab_id, name, ask, "the daemon",
                                           f"{by} said yes, and it could not start: {exc}")
                raise
        self.events.emit("job.approved", tab=tab_id, name=name, **approved)

    def refuse(self, tab_id: str, name: str, by: str, reason: str,
               ask_id: str | None = None) -> None:
        """A no: nothing runs, and one paused past its prediction stays paused."""
        with self._lock:
            ask = self._answered(tab_id, name, ask_id)
            self._keep_refusal(tab_id, name, ask, by, reason)
        self.events.emit("job.refused", tab=tab_id, name=name, by=by, reason=reason)

    # --- a planned restart ---------------------------------------------------------------

    def restarting(self, cause: str) -> dict[str, Any]:
        """The keeper's upgrade is about to restart the machine: new jobs are held for
        `HOLD_SECONDS` from now, and the jobs still running, which the restart would end, are
        handed back so the caller waits on them."""
        if not cause.strip():
            raise JobError("a restart is planned with its cause")
        with self._lock:
            first = self.restart_cause() is None
            self._restart = (cause, time.time() + HOLD_SECONDS)
            mine = [(tab, name, job) for tab, named in self._jobs.items()
                    for name, job in named.items()]
        running = []
        for tab_id, name, job in mine:
            state = self._state(tab_id, name, job)["state"]
            if state in ("running", "OVERRUN"):
                running.append({"tab": tab_id, "name": name, "state": state,
                                "seconds": self._seconds(job), "expect": job["expect"]})
        if first:
            self.events.emit("machine.restarting", cause=cause,
                             running=[f"{j['tab']} {j['name']}" for j in running])
        return {"running": running, "held_until": self._restart[1]}

    def restart_cause(self) -> str | None:
        """The cause of a planned restart whose hold has not run out."""
        with self._lock:
            if self._restart is None or self._restart[1] < time.time():
                return None
            return self._restart[0]

    def _job(self, tab_id: str, name: str) -> dict[str, Any]:
        with self._lock:
            self._not_starting(tab_id, name)
            job = self._jobs.get(tab_id, {}).get(name)
            asked = name in self._asks.get(tab_id, {})
            no = self._refusals.get(tab_id, {}).get(name)
        if job is None and no is not None:
            raise JobError(f"job {name!r} was refused by {no['by']}, and nothing of it runs: "
                           f"{no['reason']}")
        if job is None and asked:
            raise JobError(f"job {name!r} waits for a yes before it runs, and nothing of it "
                           "runs yet: the answer comes to you as a message")
        if job is None:
            raise JobError(f"no job {name!r}; `jobs` lists yours")
        return job

    # --- what a job is doing -----------------------------------------------------------

    def _known(self, job: dict[str, Any]) -> dict[str, Any] | str:
        """The launcher's record of the job, or why there is none."""
        instance = job["instance"]
        booted = boot.started()
        if job["seen"] < booted.timestamp():
            return (f"the machine restarted (it came up at {booted:%Y-%m-%d %H:%M:%S} UTC), "
                    "which ended the job and left no exit code")
        if self.session.views.get(instance) is None:
            return (f"{instance}'s toolbelt container is not running: the job ended with it, "
                    "and left no exit code")
        try:
            known = self.session.views.client(instance).process(job["launcher"], job["proc"])
        except UNANSWERED as exc:
            raise JobError(f"the toolbelt's launcher could not be asked about the job: {exc}"
                           ) from exc
        if known is None:
            return (f"{instance}'s toolbelt container was recreated since it started: the job "
                    "ended with the old one, and left no exit code")
        return known

    def _tail(self, job: dict[str, Any]) -> str:
        try:
            printed = self.session.views.client(job["instance"]).scrollback(job["proc"])
        except UNANSWERED as exc:
            raise JobError(f"the toolbelt's launcher could not give what the job printed: "
                           f"{exc}") from exc
        # Read back from a terminal, whose line ends are \r\n.
        return printed.replace("\r\n", "\n")[-TAIL_CHARS:]

    def _state(self, tab_id: str, name: str, job: dict[str, Any],
               tail: bool = False) -> dict[str, Any]:
        """running, OVERRUN (paused past its prediction, undefended), exited (with its code)
        or gone (no launcher knows it any more); an ended job as its end was first seen."""
        if "end" not in job:
            known = self._known(job)
            if isinstance(known, str):
                self._end(tab_id, name, job, "gone", why=known)
            elif known["exit"] is not None:
                self._end(tab_id, name, job, "struck out" if job.get("struck")
                          else "stopped" if job.get("stopped") else "exited",
                          known["exit"], tail=self._tail(job), printed=known["printed"])
            else:
                out = ({"state": "OVERRUN", **self._overrun_said(job)}
                       if job["overrun"] is not None else {"state": "running"})
                out["printed"] = known["printed"]
                if tail:
                    out["tail"] = self._tail(job)
                    if job["overrun"] is not None:
                        out["evidence"] = job["overrun"]["evidence"]
                return out
        end = job["end"]
        if end["ended"] == "gone":
            return {"state": "gone", "why": end["why"]}
        out = {"state": "exited", "exit_code": end["exit_code"], "printed": end["printed"]}
        if job.get("stopped"):
            out["stopped"] = job["stopped"]
        if tail:
            out["tail"] = end["tail"]
        return out

    @staticmethod
    def _seconds(job: dict[str, Any]) -> int:
        """How long it ran: to its end once that is seen."""
        if "end" in job:
            return job["end"]["seconds"]
        return round(time.time() - job["started"])

    def _overrun_said(self, job: dict[str, Any]) -> dict[str, Any]:
        run_past = job["overrun"]
        said = {"overrun": run_past["count"], "predicted": run_past["predicted"],
                "daemon_reading": run_past["reading"],
                "to_do": ("paused: say why it is taking longer with `job_defend` (a cause, "
                          "evidence it is progressing, and a new prediction), or end it with "
                          "`job_stop`")}
        if run_past["count"] == STRIKES - 1:
            said["to_do"] += (f"; a prediction wrong {STRIKES} times ends it, so check what it "
                              "is really doing before you defend it again")
        return said

    # --- the timer ---------------------------------------------------------------------

    def _is_of(self, tab_id: str, name: str, job: dict[str, Any]) -> bool:
        """Under `_lock`: whether the job is still this tab's. One handed on since the caller
        read it is its new tab's to be told of, at the next look."""
        return self._jobs.get(tab_id, {}).get(name) is job

    def _due(self, tab_id: str, name: str, job: dict[str, Any]) -> None:
        """Pauses the job if its prediction has run out and it is still running, and ends it
        at its third."""
        with self._lock:
            if not self._is_of(tab_id, name, job) or job["overrun"] is not None \
                    or "end" in job or job.get("stopped") or time.time() < job["until"]:
                return
            known = self._known(job)
            if isinstance(known, str) or known["exit"] is not None:
                return
            struck = job["overruns"] + 1 >= STRIKES
            evidence = self._evidence(tab_id, name, job)
            client = self.session.views.client(job["instance"])
            try:
                if struck:
                    client.end(job["proc"])
                else:
                    client.signal(job["proc"], signal.SIGSTOP, tree=True)
            except LauncherError as exc:
                known = self._known(job)
                if isinstance(known, str) or known["exit"] is not None:
                    return                  # it ended between the read and the signal
                raise JobError(f"job {name!r} ran past its prediction and could not be "
                               f"{'ended' if struck else 'paused'}: {exc}") from exc
            mark = job["mark"]
            cpu = known["cpu"]
            reading = {"cpu_seconds": (None if cpu is None
                                       else round(cpu - mark["cpu"], 1)),
                       "bytes_printed": known["printed"] - mark["printed"]}
            job["mark"] = {"cpu": cpu if cpu is not None else mark["cpu"],
                           "printed": known["printed"]}
            job["overruns"] += 1
            predicted = (job["defences"][-1]["expect_more"] if job["defences"]
                         else job["expect"])
            if struck:
                job["stopped"] = (f"struck out: its prediction was wrong {STRIKES} times, so "
                                  "it is not the task you think it is")
                job["struck"] = True
            else:
                job["overrun"] = {"count": job["overruns"], "at": time.time(),
                                  "predicted": predicted, "reading": reading,
                                  "evidence": evidence}
            self._save()
            seconds = round(time.time() - job["started"])
            message = (f"Your job {name!r} ({' '.join(job['cmd'])}) has run {seconds} s against "
                       f"a prediction of {predicted} s. Since the last check it used "
                       f"{reading['cpu_seconds']} CPU seconds and printed "
                       f"{reading['bytes_printed']} bytes. ")
            if struck:
                message += (f"Its prediction was wrong {STRIKES} times, so it is ended: it is not "
                            "the task you think it is. Find out what it actually does — its tail, "
                            "the defences you gave — before you start it again.")
            else:
                message += "It is paused, its work kept: " + self._overrun_said(job)["to_do"] + "."
            self.events.emit("job.overrun", tab=tab_id, instance=job["instance"], name=name,
                             count=job["overruns"], seconds=seconds, predicted=predicted,
                             reading=reading, struck=struck, evidence=evidence,
                             deliver={"content": message,
                                      "meta": {"from": "daemon", "standing": f"job {name}"}})

    def _evidence(self, tab_id: str, name: str, job: dict[str, Any]) -> dict[str, Any]:
        """The machine as the job runs past its prediction, with the job's own last minutes and
        the end of what it printed."""
        recent = self._recent.get((tab_id, name))
        moved = None
        if recent and len(recent) > 1:
            (t0, cpu0, printed0), (t1, cpu1, printed1) = recent[0], recent[-1]
            moved = {"over_seconds": round(t1 - t0),
                     "cpu_seconds": (None if cpu0 is None or cpu1 is None
                                     else round(cpu1 - cpu0, 1)),
                     "bytes_printed": printed1 - printed0}
        try:
            tail = self._tail(job)
        except JobError as exc:
            tail = f"(not read: {exc})"
        return {"recent": moved, "tail": tail,
                **overrun.evidence(self.session.runtime, naming.view(job["instance"]),
                                   job["started"])}

    def _look(self, tab_id: str, name: str, job: dict[str, Any]) -> None:
        """The job seen running, or its end recorded; a gone one is told to its tab."""
        key = (tab_id, name)
        with self._lock:
            if not self._is_of(tab_id, name, job):
                return
            if "end" in job:
                self._recent.pop(key, None)
                self._unread.discard(key)
                return
            try:
                known = self._known(job)
                if isinstance(known, str):
                    self._end(tab_id, name, job, "gone", why=known, tell=True)
                    return
                if known["exit"] is not None:
                    self._state(tab_id, name, job)
                    return
            except (JobError, RuntimeError_) as exc:
                # Not an end: a launcher may be slow to answer or its container stopping. Past
                # the prediction, `_due` says it as the fault it is then.
                if key not in self._unread:
                    self._unread.add(key)
                    self.events.emit("job.unread", tab=tab_id, instance=job["instance"],
                                     name=name, error=f"{type(exc).__name__}: {exc}")
                return
            self._unread.discard(key)
            now = time.time()
            job["seen"] = now
            recent = self._recent.setdefault(key, deque())
            recent.append((now, known["cpu"], known["printed"]))
            while recent[0][0] < now - RECENT_SECONDS:
                recent.popleft()
            if now - self._seen_saved >= SEEN_SECONDS:
                self._seen_saved = now
                self._save()

    def stopping(self) -> None:
        """The daemon stops, often with the machine: when each job was last seen is written."""
        with self._lock:
            self._save()

    def tick(self) -> None:
        # A tab gone from the intent with its jobs still here closed while the daemon was
        # down, between `Session._close` and `close`.
        with self._lock:
            unclosed = ((self._jobs.keys() | self._asks.keys() | self._refusals.keys())
                        - set(list(self.session.intent.tabs)))
        for tab_id in unclosed:
            try:
                self.close(tab_id)
            except Exception as exc:                       # noqa: BLE001
                # Said rather than raised: this thread ending would end the daemon.
                self.events.emit("job.watch_failed", tab=tab_id,
                                 error=f"{type(exc).__name__}: {exc}")
        with self._lock:
            mine = [(tab, name, job) for tab, named in self._jobs.items()
                    for name, job in named.items()]
        for tab_id, name, job in mine:
            tab = self.session.intent.tabs.get(tab_id)
            if tab is not None and tab.status == "paused":
                continue
            try:
                self._look(tab_id, name, job)
                self._due(tab_id, name, job)
            except Exception as exc:                       # noqa: BLE001
                # Said rather than raised: this thread ending would end the daemon.
                self.events.emit("job.pause_failed", tab=tab_id, name=name,
                                 error=f"{type(exc).__name__}: {exc}")

    def hand_on(self, tab_id: str, successor: str) -> None:
        """The tab hands its work on to `successor`, whose jobs these are from here on, as they
        stand: a running one runs on in the sandbox that passes with it, under its prediction
        and defences. One that ended is kept for the next tab to read its end, and no further."""
        with self._lock:
            kept = {name: job for name, job in self._jobs.pop(tab_id, {}).items()
                    if not job.get("handed_on_ended")}
            for name, job in kept.items():
                if "end" in job:
                    job["handed_on_ended"] = True
                if (recent := self._recent.pop((tab_id, name), None)) is not None:
                    self._recent[(successor, name)] = recent
                self._unread.discard((tab_id, name))
            if kept:
                self._jobs[successor] = kept
            if (asks := self._asks.pop(tab_id, None)) is not None:
                self._asks[successor] = asks
                self._save_asks()
            if self._refusals.pop(tab_id, None) is not None:
                self._save_refusals()
            self._save()
        if kept:
            self.events.emit("job.handed_on", tab=successor, closed=tab_id,
                             running=[n for n, job in kept.items() if "end" not in job],
                             ended=[n for n, job in kept.items() if "end" in job])

    def handed_on_line(self, tab_id: str) -> str:
        """What the opening message of a tab that took work over says of the jobs that came
        with it, as last seen, and of those still waiting for a yes; empty with neither."""
        with self._lock:
            running = {n: job for n, job in self._jobs.get(tab_id, {}).items()
                       if "end" not in job}
            lines = [f"- {name!r} ({' '.join(job['cmd'])}): "
                     + ("paused past its prediction; `job_defend` or `job_stop` it"
                        if job["overrun"] is not None else
                        f"running for {self._seconds(job)} s, with "
                        f"{max(round(job['until'] - time.time()), 0)} s of its prediction left")
                     for name, job in running.items()]
            lines += [f"- {name!r} ({' '.join(ask['cmd'])}): waits for a yes, and "
                      "starts by itself on one" for name, ask in
                      self._asks.get(tab_id, {}).items() if ask["defence"] is None]
        if not lines:
            return ""
        return ("\n\nIts sandbox and its jobs are yours now, untouched by the hand-on. Do not "
                "start these again; `job_wait` waits on them:\n" + "\n".join(lines))

    def close(self, tab_id: str) -> None:
        """The tab closes with no tab taking its work over: its jobs end with it, since its
        sandbox stops; each end not yet seen is recorded with why."""
        why = f"tab {tab_id} closed, and a job ends with the tab that holds it"
        said = []
        with self._lock:
            mine = self._jobs.pop(tab_id, {})
            if self._asks.pop(tab_id, None) is not None:
                self._save_asks()
            if self._refusals.pop(tab_id, None) is not None:
                self._save_refusals()
            for name, job in mine.items():
                if "end" not in job:
                    said.append({"name": name, "cmd": job["cmd"],
                                 "how": self._end_with_tab(tab_id, name, job, why)})
            self._save()
        if said:
            self.events.emit("job.ended_with_tab", tab=tab_id, closed=tab_id, jobs=said)

    def _end_with_tab(self, tab_id: str, name: str, job: dict[str, Any],
                      why: str) -> str:
        """Under `_lock`: the job's end recorded as its tab closes, and how it ended, said."""
        try:
            known = self._known(job)
            if isinstance(known, str):
                self._end(tab_id, name, job, "gone", why=known)
                return f"gone before the close: {known}"
            if known["exit"] is not None:
                self._state(tab_id, name, job)
                return f"exited with code {known['exit']} before the close"
            self.session.views.client(job["instance"]).end(job["proc"])
        except (JobError, LauncherError) as exc:
            self._end(tab_id, name, job, "closed",
                      why=f"{why}; it could not be ended ({exc}), so it ends as its sandbox "
                          "stops")
            return f"could not be ended ({exc}); it ends as the sandbox stops"
        self._end(tab_id, name, job, "closed", why=why)
        return (f"ended after {self._seconds(job)} s of a predicted "
                f"{job['expect']} s")

    def on_event(self, event: Event) -> None:
        """A turn that ends with a job undefended."""
        if event.type != "agent.idle" or event.tab is None:
            return
        with self._lock:
            mine = dict(self._jobs.get(event.tab, {}))
        for name, job in mine.items():
            if job["overrun"] is not None:
                self.events.emit("job.undefended", tab=event.tab, instance=job["instance"],
                                 name=name, count=job["overrun"]["count"])

    def run(self, stop: threading.Event) -> None:
        sub = self.events.subscribe()
        try:
            next_tick = 0.0
            while not stop.is_set():
                for event in sub.drain(timeout=1.0):
                    try:
                        self.on_event(event)
                    except Exception as exc:               # noqa: BLE001
                        # Said rather than raised: this thread ending would end the daemon.
                        self.events.emit("job.watch_failed", tab=event.tab,
                                         error=f"{type(exc).__name__}: {exc}")
                if time.time() >= next_tick:
                    next_tick = time.time() + POLL_SECONDS
                    self.tick()
        finally:
            self.events.unsubscribe(sub)

    # --- the tab's verbs ---------------------------------------------------------------

    def defend(self, tab_id: str, name: str, reason: str, observed: str,
               expect_more: int) -> dict[str, Any]:
        job = self._job(tab_id, name)
        with self._lock:
            overrun = job["overrun"]
            if overrun is None:
                raise JobError(f"job {name!r} has not run past its prediction; nothing to "
                               "defend")
            if not reason.strip() or NO_CAUSE.fullmatch(reason.strip()):
                raise JobError("a defence names why it is taking longer than predicted — a "
                               "cause, not that it is still running")
            if not observed.strip():
                raise JobError("a defence carries `observed`: evidence it is progressing")
            if not isinstance(expect_more, int) or expect_more <= 0:
                raise JobError("a defence predicts again: `expect_more` seconds")
            confirmed = "confirmed" in reason.lower()
            if not confirmed and any(cause_words(d["reason"]) == cause_words(reason)
                                     for d in job["defences"]):
                raise JobError("that cause was given before and the job ran past it again: "
                               "name a different cause, or say `confirmed` with evidence the "
                               "first is real")
            if name in self._asks.get(tab_id, {}):
                raise JobError(f"job {name!r} stays paused until its defence is answered")
            # One predicted past the limit had its yes as it started.
            if (job["approved"] is None and not self._needs_yes(tab_id, job["expect"])
                    and self._needs_yes(tab_id, self._seconds(job) + expect_more)):
                return self._ask(tab_id, name, job["cmd"], job["cwd"], job["expect"],
                                 job["basis"], job["brief"],
                                 {"reason": reason, "observed": observed,
                                  "expect_more": expect_more})
            defence = {"reason": reason, "observed": observed, "expect_more": expect_more,
                       "at": time.time(), "reading": overrun["reading"]}
            client = self.session.views.client(job["instance"])
            try:
                client.signal(job["proc"], signal.SIGCONT, tree=True)
            except LauncherError as exc:
                raise JobError(f"job {name!r} could not be continued: {exc}") from exc
            job["defences"].append(defence)
            job["overrun"] = None
            job["until"] = time.time() + expect_more
            self._forget_refusal(tab_id, name)
            self._save()
        self.events.emit("job.defended", tab=tab_id, instance=job["instance"], name=name,
                         reason=reason, observed=observed, expect_more=expect_more,
                         reading=defence["reading"], withdraws=f"job {name}")
        return {"name": name, "state": "running", "timer_until": round(job["until"]),
                "daemon_reading": defence["reading"]}

    def stop(self, tab_id: str, name: str, reason: str) -> dict[str, Any]:
        if not reason.strip():
            raise JobError("a job is stopped with a reason")
        ask = self._take_ask(tab_id, name)
        if ask is not None and ask["defence"] is None:
            self.events.emit("job.withdrawn", tab=tab_id, name=name, reason=reason)
            return {"name": name, "state": "withdrawn"}
        job = self._job(tab_id, name)
        with self._lock:
            client = self.session.views.client(job["instance"])
            try:
                # Answered once nothing the job started runs, children that left its
                # session included.
                client.end(job["proc"])
            except LauncherError as exc:
                raise JobError(f"job {name!r} could not be stopped: {exc}") from exc
            job["stopped"], job["overrun"] = reason, None
            self._forget_refusal(tab_id, name)
            self._save()
        self.events.emit("job.stopped", tab=tab_id, instance=job["instance"], name=name,
                         reason=reason, withdraws=f"job {name}")
        return {"name": name, "state": "stopped"}

    def wait(self, tab_id: str, name: str, timeout: float = WAIT_MOST) -> dict[str, Any]:
        """Until the job exits, is gone or runs past its prediction, or `timeout` (at most
        `WAIT_MOST`) passes."""
        job = self._job(tab_id, name)
        deadline = time.monotonic() + min(max(timeout, 0.0), WAIT_MOST)
        said, printed = 0.0, None
        while True:
            self._due(tab_id, name, job)
            state = self._state(tab_id, name, job, tail=True)
            if state["state"] != "running" or time.monotonic() >= deadline:
                break
            if printed is not None and state["printed"] != printed \
                    and time.monotonic() - said >= PROGRESS_SECONDS:
                said = time.monotonic()
                self.events.emit("job.progressed", tab=tab_id, name=name)
            printed = state["printed"]
            time.sleep(min(POLL_SECONDS, max(deadline - time.monotonic(), 0.0)))
        state.pop("printed", None)
        with self._lock:
            refused = self._refused(tab_id, name)
        return {"name": name, "seconds": self._seconds(job), **state, **refused}

    def list(self, tab_id: str) -> list[dict[str, Any]]:
        with self._lock:
            mine = dict(self._jobs.get(tab_id, {}))
            out = [{"name": name, "cmd": ask["cmd"], "cwd": ask["cwd"],
                    "expect": ask["expect"], "state": "awaiting approval"}
                   for name, ask in self._asks.get(tab_id, {}).items()
                   if ask["defence"] is None]
            out += [{"name": name, "cmd": ask["cmd"], "cwd": ask["cwd"],
                     "expect": ask["expect"], "state": "starting"}
                    for (tab, name), ask in self._starting.items() if tab == tab_id]
            out += [{"name": name, "cmd": no["cmd"], "cwd": no["cwd"], "expect": no["expect"],
                     "state": "refused", **self._refused(tab_id, name)}
                    for name, no in self._refusals.get(tab_id, {}).items()
                    if not no["defence"]]
            # A refused defence is said on its job, which stays paused.
            paused = {name: self._refused(tab_id, name)
                      for name, no in self._refusals.get(tab_id, {}).items() if no["defence"]}
        for name, job in mine.items():
            self._due(tab_id, name, job)
            state = self._state(tab_id, name, job)
            state.pop("printed", None)
            out.append({"name": name, "cmd": job["cmd"], "cwd": job["cwd"],
                        "seconds": self._seconds(job),
                        "expect": job["expect"], "defences": len(job["defences"]), **state,
                        **paused.get(name, {})})
        return out

    def recorded(self, tab_id: str) -> list[dict[str, Any]]:
        """The tab's jobs as recorded, without asking a launcher: a defence repeating its cause
        with nothing moving in its reading is a tab waiting on nothing."""
        with self._lock:
            mine = dict(self._jobs.get(tab_id, {}))
        return [{"name": name, "cmd": job["cmd"], "expect": job["expect"],
                 "basis": job["basis"], "brief": job["brief"], "reruns": job["reruns"],
                 "approved": job["approved"], "overruns": job["overruns"],
                 "paused": job["overrun"] is not None, "defences": job["defences"]}
                for name, job in mine.items()]

    def exec(self, tab_id: str, instance_id: str, cmd: list[str], cwd: str, expect: int,
             basis: str) -> dict[str, Any]:
        """An `exec` given a prediction: run as a job, since a call that blocks cannot be
        defended while it blocks, and waited on as `job_wait` would be. A long one is a
        `job_start`, which carries a brief."""
        if self._needs_yes(tab_id, expect):
            limit = self.session.pace(tab_id).unapproved_job_minutes
            raise JobError(f"predicted past {limit} min, it is argued before it runs: start it "
                           "with `job_start` and its brief, or run a smaller test")
        name = f"exec-{int(time.time() * 1000)}"
        started = self.start(tab_id, instance_id, name, cmd, expect, basis, cwd)
        return {**self.wait(tab_id, name), "history": started["history"]}
