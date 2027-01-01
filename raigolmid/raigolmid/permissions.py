"""The actions the daemon gates on the user's yes.

A tab's tool call that would change something the user uses does not act: it raises a
permission (`Questions.ask_permission`) and returns, and the tab ends its turn. This carries
the gated action out when they answer yes, and in every case tells the tab what came of it
on its channel, as its next message, including when a remembered *always* answered for them
(`questions.py`). No answer — dismissed, or left 30 minutes — is a no. The gated actions are a
tab swapping the toolbelt of the sandbox the user's face is on, which ends their language
servers and their face terminals' shells, and, of a tab nobody manages, a long job (`jobs.py`)
and more time for its session (`sessiontime.py`), which `coordinator.py` puts to them.
"""
from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, Callable

from .events import Event, EventLog
from .jobs import JobError
from .sessiontime import WRAP_UP, SessionTimeError

if TYPE_CHECKING:
    from .session import Session

logger = logging.getLogger(__name__)

TOOLBELT_SWAP = "toolbelt_swap"
JOB_START = "job_start"
MORE_TIME = "time_request"


def swap_message(toolbelt: str) -> str:
    return (f"The agent wants to swap this sandbox's toolbelt to '{toolbelt}'. Its language "
            "servers and your terminals' shells in the sandbox end, and the body keeps "
            "running.")


def job_message(ask: str) -> str:
    """`ask` is `jobs.ask_line`."""
    return f"The agent wants to run a long job, {ask}"


def time_message(ask: str) -> str:
    """`ask` is `sessiontime.request_line`."""
    return f"The agent's session {ask}"


class Permissions:
    def __init__(self, session: "Session", events: EventLog) -> None:
        self.session = session
        self.events = events
        self._sub = events.subscribe()
        self._actions: dict[str, Callable[[str, dict], str]] = {
            TOOLBELT_SWAP: self._swap,
            JOB_START: self._job,
            MORE_TIME: self._time,
        }

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            for event in self._sub.drain(timeout=1.0):
                self.on_event(event)
            if self._sub.dropped:
                # A dropped answer is an action nobody carries out and a tab never told.
                count, self._sub.dropped = self._sub.dropped, 0
                self.events.emit("permissions.events_dropped", count=count)

    def on_event(self, event: Event) -> None:
        if event.data.get("kind") != "permission" or event.type not in (
                "question.answered", "question.lapsed"):
            return
        action, tab = event.data["action"], event.tab
        who = ("The user's standing answer (always)" if event.data.get("by") == "always"
               else "The user")
        if event.data["answer"] != "yes":
            if action["do"] in (JOB_START, MORE_TIME):
                self._refuse(event, tab, action)
            self._tell(event, tab, f"{who} did not allow it ({event.data['answer']}): "
                                   f"nothing was done. {self._what(action)}")
            return
        try:
            done = self._actions[action["do"]](tab, action)
        except Exception as exc:                        # noqa: BLE001
            # Said to the tab that asked, whose work it is, and logged: nothing else waits.
            logger.error("permission %s: %s", event.data["id"], exc)
            self._tell(event, tab, f"{who} allowed it, and it failed: {exc}. "
                                   f"{self._what(action)}", failed=True)
            return
        self._tell(event, tab, f"{who} allowed it, and it is done: {done}")

    def _swap(self, tab: str, action: dict) -> str:
        self.session.toolbelt_swap(tab, action["toolbelt"])
        return f"the sandbox's toolbelt is now '{action['toolbelt']}'."

    def _job(self, tab: str, action: dict) -> str:
        self.session.jobs.approve(tab, action["job"], "the user", "", action["ask"])
        return f"job {action['job']!r} runs; `job_wait` waits on it."

    def _time(self, tab: str, action: dict) -> str:
        return "the time " + self.session.session_time.answer(tab, True, "the user", "",
                                                              action["ask"])

    def _refuse(self, event: Event, tab: str, action: dict) -> None:
        try:
            if action["do"] == JOB_START:
                self.session.jobs.refuse(tab, action["job"], "the user", event.data["answer"],
                                         action["ask"])
            else:
                self.session.session_time.answer(tab, False, "the user", event.data["answer"],
                                                 action["ask"])
        except (JobError, SessionTimeError) as exc:
            # Withdrawn by its tab as they answered: nothing is left to refuse.
            logger.info("permission %s: %s", event.data["id"], exc)

    @staticmethod
    def _what(action: dict) -> str:
        if action["do"] == JOB_START:
            return (f"(asked: to run job {action['job']!r}. Find a smaller test that answers its "
                    "question.)")
        if action["do"] == MORE_TIME:
            return f"(asked: {action['minutes']} min more for this session.) {WRAP_UP}"
        return f"(asked: {action['do']} {action.get('toolbelt', '')})".rstrip()

    def _tell(self, event: Event, tab: str, content: str, failed: bool = False) -> None:
        self.events.emit("permission.failed" if failed else "permission.settled", tab=tab,
                         id=event.data["id"], action=event.data["action"],
                         answer=event.data["answer"], deliver={
                             "content": f"Permission {event.data['id']}: {content}",
                             "meta": {"permission": event.data["id"]}})
