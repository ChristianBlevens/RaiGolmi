"""What the daemon sends into an agent tab's session.

Every tab's MCP server is also its **channel**: it polls `take` on its tab's socket and pushes what it is handed as
`notifications/claude/channel`, which starts a turn in an idle session. Three things travel
on it: a failure the janitor takes (`janitor.py`), the outcome of a question a tab put to the
user (`questions.py`), and a message between tabs or its answer (`messages.py`, held here as
`messages`). No producer calls this module: an event whose data carries `deliver`
(`{"content", "meta"}`) is queued on the channel of the tab it names.

A push to a busy session is refused as untrusted, so a tab is pushed one message at a time and
only while idle; what a person would type into it reaches a working tab at its next tool call
instead, through its `PostToolUse` hook (`take_midturn`) — its own call, never a subagent's,
whose conversation the tab does not read. A channel Claude Code has not registered drops a push silently, and nothing
tells the server when it is (a push even 9 ms early is lost). So a push counts as heard
only on positive evidence: the turn it starts, whose prompt hook reports the push's `seq`
(`agent.busy` with `channel_seq`). A turn the user typed carries none, so it never hears a
push. One not heard within `REPUSH_SECONDS` is pushed again, same seq; after
`PUSHES_BEFORE_DEAF` unheard pushes it is said as `channel.unheard`, and nothing more goes
into that channel until the tab's session comes up again, which puts it back at the front.
Nothing new is pushed while the account's usage limit holds (`account.limited`, `limits.py`)
but the usage-limit probe (`PROBE` in its meta), whose turn is what asks whether it still holds.

Its callers read it synchronously — a turn ending asks whether a message is on its way before
the tab is closed as done — so every read first catches up on the events already emitted, and
an answer given a moment before cannot be missed.

**The janitor takes each failure in a fresh conversation**: its memory is its documents,
and every failure it is handed is whole. So a failure due into a janitor session that has
already heard one is held, and `janitor.fresh_conversation` asks for a new session
(`janitor.py`), into which it is pushed once that session is up. Not while a question the
janitor asked is unanswered: the answer belongs to the conversation that asked. A failure whose
incident already has a message waiting is not queued again: that message sends the janitor to
the incident's doc, which holds every occurrence (`documents.record_incident`).

**What is on its way outlives a daemon restart**, as the tabs' sessions do: each tab's
queue, its push not yet heard, and the janitor's open questions are written to
`Paths.channels` on every change and read back at the start. A push the old daemon had not
heard is pushed again marked `redelivered`: its turn may have started while nothing was
listening for the hook that says so, and the agent is the one that can tell a repeat.

**What is on its way to a tab handed on goes to the tab that takes its work over**
(`tab.closed` with `continued_by`, `Session.succeed_tab`): its queue and its push not heard,
in order, marked `carried_from`, behind only the successor's opening message (`OPENING`);
not what spoke of the closed tab's own conversation, which ended with it
(`OWN_CONVERSATION`); what was said of its jobs goes too, since they are the successor's now. The
directions a tab took in its current turn are kept (`Tab.this_turn`), since a turn that ends in
a handover may not have acted on them; `handed_on` gives both to the coordinator, which tells
the machine tab.

**A message saying where something stands replaces the one before it** (`standing` in its
meta: a managed tab's turn end, a budget's reading): only the newest is still true, so one
queued, or carried at a handover, is dropped once a newer with the same `standing` is behind it,
said as `channel.superseded`. Each wakes its tab, and each wake would end a turn of its own.
An event that makes one untrue names its `standing` in `withdraws` (a job defended or ended
withdraws its overrun notice), and the queued one is dropped the same way. **And one is said
as it stands when it is pushed** (`restate_at_push`): what queued it says it afresh then, or it
is withdrawn as no longer holding (`channel.withdrawn`).
"""
from __future__ import annotations

import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from .events import Event, EventLog
from .intent import load_json, save_json
from .messages import Messages

if TYPE_CHECKING:
    from .session import Session

# A delivered push starts its turn within a second, so these only set how soon a lost push is
# repeated and how soon a deaf channel is said; neither decides whether delivery works.
REPUSH_SECONDS = 10.0
# The event that queues a failure for the janitor (`janitor.py`).
FAILURE = "janitor.queued"
PUSHES_BEFORE_DEAF = 3
# The channel asks every second, so this only sets how soon a poller that stopped is said.
SILENT_SECONDS = 30.0
# What reaches a working tab at its next tool call (`take_midturn`): words a person or another
# tab would type into it — a direction, the janitor's word, a tab's message and the answer to
# one, the user's words through a face, the keeper's note, which may say the machine is about to
# restart. And its own job paused past its prediction or gone, which nothing moves until the tab
# acts on it, the answer to one it asked to run or the time it asked for, and its session's time as it passes, which
# a tab working its session in one turn would otherwise hear once it is over. Everything else needs a turn of its own and waits for
# the tab to be idle, which a run tab working its session in one turn reaches only as it ends.
DIRECTED = "coordinator.directed"
KEEPER_NOTE = "coordinator.keeper_note"
MIDTURN = frozenset({DIRECTED, "janitor.told", "message.sent", "message.answered",
                     "face.asked", KEEPER_NOTE, "job.overrun", "job.gone", "job.answered",
                     "session.reminded", "session.over", "session.answered",
                     "permission.settled", "permission.failed"})
# The message that opens a tab taking over another's work (`coordinator.py`): it says to start
# from `SESSION-START.md`, so it goes ahead of what was carried over from the closed tab.
OPENING = frozenset({"coordinator.continued", "coordinator.restarted",
                     "coordinator.machine_restarted"})
# The meta key marking the usage-limit probe's continue (`limits.py`), pushed through the hold.
PROBE = "probe"
# What speaks of the closed tab's own conversation, ended by its handover: a nudge to continue a
# turn of its own, and an ask to make its documents ready and end (its budget, its wrap-up, its
# time, which the coordinator asks of the successor afresh where it holds of it too; its
# session's time, which starts again with the successor). Never
# carried to its successor, which starts fresh and would end at once.
OWN_CONVERSATION = frozenset({"limits.continued", "remote_control.continued", "tab.unstuck",
                              "coordinator.restart_asked", "coordinator.wrap_up",
                              "coordinator.time_up", "session.reminded", "session.over",
                              "session.answered"})


def _died_with(message: "Message") -> bool:
    return message.cause in OWN_CONVERSATION


# Claude Code's limit on what a hook adds to the conversation.
MIDTURN_CHARS = 10_000


@dataclass(slots=True)
class Message:
    content: str
    meta: dict[str, str]
    cause: str                      # the event type that queued it


@dataclass(slots=True)
class Pushed:
    seq: int
    message: Message
    at: float
    heard: bool = False
    pushes: int = 1


@dataclass
class Tab:
    queue: deque[Message] = field(default_factory=deque)
    pushed: Pushed | None = None
    deaf: bool = False
    # Whether the tab's current session has reported up. Its MCP server pushes from
    # `notifications/initialized`, which Claude Code answers before it registers the channel,
    # so a push made on that alone lands before anything listens.
    session_up: bool = False
    # The janitor's: whether this session has heard a failure, the questions it asked still
    # unanswered, and whether a fresh session has been asked for.
    took_failure: bool = False
    open_questions: set[str] = field(default_factory=set)
    fresh_asked: bool = False
    # When the tab's poller last asked, or its session came up: a channel is known alive
    # only by asking, so one that stops asking with something waiting is said (`silent`).
    asked_at: float = field(default_factory=time.time)
    silent: bool = False
    # The directions delivered to it in its current turn: taken mid-turn, or the push the turn
    # started on.
    this_turn: list[Message] = field(default_factory=list)


@dataclass(slots=True)
class HandedOn:
    """What a tab's handover moved (`Channels.handed_on`): what was on its way to the closed
    tab, now its successor's, and the directions the closed tab took in its last turn."""
    carried: list[Message]
    last_turn: list[Message]


# How Claude Code hands a push from this plugin to the session and to its prompt hook: the
# content wrapped in a tag carrying the source and every meta key.
CHANNEL_SOURCE = "plugin:raigolmi:raigolmi"
_PUSHED = re.compile(r'\A\s*<channel source="' + re.escape(CHANNEL_SOURCE)
                     + r'"[^>]*?\sseq="(\d+)"')


def pushed_seq(prompt: str) -> int | None:
    """The push a prompt is, or None for one the user typed."""
    found = _PUSHED.match(prompt)
    return None if found is None else int(found.group(1))


def silent_message(tab: str) -> str:
    return (f"Tab {tab} has a message waiting and its channel has not asked for one in "
            f"{SILENT_SECONDS:.0f} s: the tab's MCP server is not running. Restart the tab "
            f"(`rai ai restart {tab}`).")


def unheard_message(tab: str) -> str:
    return (f"Tab {tab}'s channel took a message and no turn started on it: Claude Code has "
            f"not registered the channel. Restart the tab (`rai ai restart {tab}`).")


def _saved(message: Message) -> dict[str, Any]:
    return {"content": message.content, "meta": message.meta, "cause": message.cause}


def _loaded(saved: dict[str, Any], session_up: bool) -> Tab:
    """A tab's channel as the daemon before this one left it. Its push not heard goes back to
    the front marked `redelivered`; one heard was taken, and its turn is over or will end."""
    tab = Tab(queue=deque(Message(**m) for m in saved["queue"]), session_up=session_up,
              open_questions=set(saved["open_questions"]),
              took_failure=saved["took_failure"], fresh_asked=saved["fresh_asked"],
              # A file from a daemon that kept no turn's directions has none to give; failing
              # here would stop a running machine's upgrade with its queued directions in it.
              this_turn=[Message(**m) for m in saved.get("this_turn", ())])
    pushed = saved["pushed"]
    if pushed is not None and not pushed["heard"]:
        tab.queue.appendleft(Message(content=pushed["content"],
                                     meta={**pushed["meta"], "redelivered": "true"},
                                     cause=pushed["cause"]))
    return tab


class Channels:
    """Subscribed at construction, so what the daemon's own start queues is not missed."""

    def __init__(self, session: "Session", events: EventLog) -> None:
        self.session = session
        self.events = events
        self._sub = events.subscribe()
        self._lock = threading.Lock()
        # Held while events are taken and applied, so they are applied in order by whichever
        # thread catches up.
        self._pump = threading.Lock()
        # A tab already running when the daemon starts kept its container, its session and
        # the MCP server that polls here, which outlives the daemon; it registered its channel
        # before this daemon existed and will not report up again.
        self._path = session.paths.channels
        saved = load_json(self._path, "the channels' queues") or {"seq": 0, "tabs": {}}
        self._seq = saved["seq"]
        self._tabs: dict[str, Tab] = {}
        for tab_id, tab in session.intent.tabs.items():
            up = tab.status == "running" and not tab.awaiting_session
            if tab_id in saved["tabs"]:
                self._tabs[tab_id] = _loaded(saved["tabs"][tab_id], session_up=up)
            elif up:
                self._tabs[tab_id] = Tab(session_up=True)
        self.messages = Messages(session, events, session.paths.messages)
        self._hold_until = 0.0
        # The API cannot be reached (`reach.py`): not even the probe is pushed.
        self._unreachable = False
        # Each handover's record until the coordinator asks for it, by the successor's id.
        self._handed_on: dict[str, HandedOn] = {}
        self._restaters: dict[str, Callable[[str, Message], str | None]] = {}

    def restate_at_push(self, cause: str,
                        restate: Callable[[str, Message], str | None]) -> None:
        """A message of `cause` said as it stands when it is pushed: `restate`, given the tab it
        is pushed into, gives its content then, or None when it no longer holds, and it is
        withdrawn instead."""
        self._restaters[cause] = restate

    # --- routing ----------------------------------------------------------------------
    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self._sub.wait(timeout=1.0)
            self._catch_up()
            self._say_silent()
            if self._sub.dropped:
                # A dropped event may be a message nobody will hear; the loss is said.
                count, self._sub.dropped = self._sub.dropped, 0
                self.events.emit("channel.events_dropped", count=count)

    def _catch_up(self) -> None:
        with self._pump:
            for event in self._sub.drain(timeout=0):
                self.on_event(event)

    def on_event(self, event: Event) -> None:
        if event.type in ("api.unreachable", "api.reached"):
            with self._lock:
                self._unreachable = event.type == "api.unreachable"
            return
        if event.type in ("account.limited", "account.resumed"):
            # A push while the account's usage limit holds would only fail (`limits.py`).
            with self._lock:
                self._hold_until = event.data.get("hold_until") or 0.0
            return
        if event.tab is None:
            return
        deliver = event.data.get("deliver")
        withdraws = event.data.get("withdraws")
        with self._lock:
            withdrawn = withdraws is not None and self._withdraw(event.tab, withdraws)
            if self._apply(event, deliver) or withdrawn:
                self._save()

    def _withdraw(self, tab_id: str, standing: str) -> bool:
        """Under `_lock`: the queued messages with this `standing` dropped, no longer true."""
        tab = self._tabs.get(tab_id)
        if tab is None:
            return False
        queued = len(tab.queue)
        self._supersede(tab_id, tab, standing)
        return len(tab.queue) != queued

    def _apply(self, event: Event, deliver: dict | None) -> bool:
        """Whether what is written to `Paths.channels` changed."""
        if deliver is not None:
            tab = self._tab(event.tab)
            incident = deliver["meta"].get("incident")
            if incident is not None and any(m.meta.get("incident") == incident
                                            for m in tab.queue):
                self.events.emit("channel.joined", tab=event.tab, incident=incident,
                                 cause=event.type)
                return False
            message = Message(content=deliver["content"], meta=dict(deliver["meta"]),
                              cause=event.type)
            self._supersede(event.tab, tab, message.meta.get("standing"))
            if event.type in OPENING:
                tab.queue.appendleft(message)
            else:
                tab.queue.append(message)
            tab.open_questions.discard(deliver["meta"].get("question"))
            return True
        if event.type == "question.asked" and event.data.get("kind") == "question":
            self._tab(event.tab).open_questions.add(event.data["id"])
            return True
        if event.type in ("question.withdrawn", "question.delivered"):
            self._tab(event.tab).open_questions.discard(event.data.get("id"))
            return True
        if event.type == "tab.resumed" and event.tab in self._tabs:
            # Its poller stood still with it, so silence counts from the thaw.
            self._tabs[event.tab].asked_at = event.ts
            return False
        if event.type == "tab.closed":
            closed = self._tabs.pop(event.tab, None)
            self._handed_on.pop(event.tab, None)
            successor = event.data.get("continued_by")
            if successor is None:
                return closed is not None
            self._carry(event.tab, closed or Tab(), successor)
            return True
        if event.type == "agent.started":
            self._tab(event.tab).session_up = False
            return False
        if event.type == "agent.busy":
            tab = self._tab(event.tab)
            began = bool(tab.this_turn)
            tab.this_turn = []
            if tab.pushed is None or tab.pushed.seq != event.data.get("channel_seq"):
                return began
            tab.pushed.heard = True
            if tab.pushed.message.cause == DIRECTED:
                tab.this_turn.append(tab.pushed.message)
            if tab.pushed.message.cause == FAILURE:
                tab.took_failure = True
            self.events.emit("channel.heard", tab=event.tab, seq=tab.pushed.seq,
                             cause=tab.pushed.message.cause, meta=tab.pushed.message.meta)
            return True
        if event.type == "agent.idle":
            tab = self._tab(event.tab)
            if tab.pushed is None or not tab.pushed.heard:
                return False
            tab.pushed = None
            return True
        if event.type == "agent.session_started":
            # A new session registers the channel afresh: whatever it did not hear goes
            # back to the front, to be pushed into the session that can.
            tab = self._tab(event.tab)
            if tab.pushed is not None and not tab.pushed.heard:
                tab.queue.appendleft(tab.pushed.message)
            tab.pushed = None
            tab.deaf = False
            tab.session_up = True
            tab.took_failure = tab.fresh_asked = False
            tab.asked_at, tab.silent = time.time(), False
            return True
        return False

    def _carry(self, closed_id: str, closed: Tab, successor: str) -> None:
        """Under `_lock`: what was on its way to the closed tab, its push not heard first, goes
        to the front of its successor's queue — each `standing` only its newest, nothing of the
        closed tab's own (`OWN_CONVERSATION`) — and the handover is kept for `handed_on`."""
        waiting = list(closed.queue)
        if closed.pushed is not None and not closed.pushed.heard:
            waiting.insert(0, closed.pushed.message)
        if dead := [m.cause for m in waiting if _died_with(m)]:
            self.events.emit("channel.not_carried", tab=successor, closed=closed_id, causes=dead)
        carried = [Message(content=m.content, meta={**m.meta, "carried_from": closed_id},
                           cause=m.cause) for m in waiting if not _died_with(m)]
        tab = self._tab(successor)
        tab.queue.extendleft(reversed(carried))
        for standing in {m.meta.get("standing") for m in tab.queue} - {None}:
            self._supersede(successor, tab, standing, keep_last=True)
        self._handed_on[successor] = HandedOn(carried=carried, last_turn=list(closed.this_turn))

    def _supersede(self, tab_id: str, tab: Tab, standing: str | None,
                   keep_last: bool = False) -> None:
        """Under `_lock`: the queued messages with this `standing` dropped as a newer one is
        queued; with `keep_last`, all but the newest of them, last in the queue."""
        if standing is None:
            return
        same = [m for m in tab.queue if m.meta.get("standing") == standing]
        if keep_last:
            same = same[:-1]
        if not same:
            return
        tab.queue = deque(m for m in tab.queue if not any(m is s for s in same))
        self.events.emit("channel.superseded", tab=tab_id, standing=standing,
                         dropped=len(same), causes=[m.cause for m in same])

    def handed_on(self, successor: str) -> HandedOn:
        """The handover that `successor` took over in, asked for once by whoever tells of it."""
        self._catch_up()
        with self._lock:
            handed = self._handed_on.pop(successor, None)
        if handed is None:
            raise RuntimeError(f"the channel has seen no tab handed on to {successor}")
        return handed

    def _save(self) -> None:
        """Under `_lock`."""
        save_json(self._path, {"seq": self._seq, "tabs": {
            tab_id: {
                "queue": [_saved(m) for m in tab.queue],
                "pushed": None if tab.pushed is None else {
                    **_saved(tab.pushed.message), "seq": tab.pushed.seq,
                    "heard": tab.pushed.heard},
                "open_questions": sorted(tab.open_questions),
                "took_failure": tab.took_failure,
                "fresh_asked": tab.fresh_asked,
                "this_turn": [_saved(m) for m in tab.this_turn],
            } for tab_id, tab in self._tabs.items()}})

    def _say_silent(self) -> None:
        """A tab whose poller has stopped cannot hear anything, and only the daemon can
        notice: `take` is the one place a channel shows it is alive. Said once, with
        something waiting and the tab idle, which is when a live poller would have asked."""
        now = time.time()
        with self._lock:
            for tab_id, tab in self._tabs.items():
                waiting = bool(tab.queue) or (tab.pushed is not None and not tab.pushed.heard)
                agent = self.session.intent.tabs.get(tab_id)
                idle = agent is not None and agent.status == "running" and not agent.busy
                if (tab.silent or not tab.session_up or not waiting or not idle
                        or now - tab.asked_at <= SILENT_SECONDS):
                    continue
                tab.silent = True
                self.events.emit("channel.silent", tab=tab_id, since=tab.asked_at,
                                 message=silent_message(tab_id))

    def _tab(self, tab_id: str) -> Tab:
        return self._tabs.setdefault(tab_id, Tab())

    # --- delivery (the tab's MCP server asks) ------------------------------------------
    def take(self, tab_id: str) -> dict[str, Any] | None:
        """The next message to push into this tab, or None. Handed out only to an idle tab
        with nothing still unheard, because a push into a busy turn is refused."""
        self._catch_up()
        agent = self.session.intent.tabs.get(tab_id)
        idle = agent is not None and agent.status == "running" and not agent.busy
        if idle:
            self._restate_head(tab_id)
        with self._lock:
            tab = self._tabs.get(tab_id)
            if tab is None:
                return None
            tab.asked_at, tab.silent = time.time(), False
            pushed = tab.pushed
            if pushed is not None:
                if pushed.heard or tab.deaf or time.time() - pushed.at <= REPUSH_SECONDS:
                    return None
                if pushed.pushes >= PUSHES_BEFORE_DEAF:
                    tab.deaf = True
                    self.events.emit("channel.unheard", tab=tab_id, seq=pushed.seq,
                                     cause=pushed.message.cause, pushes=pushed.pushes,
                                     message=unheard_message(tab_id))
                    return None
                # A session still coming up cannot hear it, so a push into it is no evidence
                # the tab is deaf: it waits, and `session_started` puts it back in front.
                if not idle or not tab.session_up:
                    return None
                pushed.pushes += 1
                pushed.at = time.time()
                self.events.emit("channel.repushed", tab=tab_id, seq=pushed.seq,
                                 cause=pushed.message.cause, pushes=pushed.pushes)
                return self._item(pushed)
            if not idle or not tab.session_up or not tab.queue or self._unreachable:
                return None
            if time.time() < self._hold_until:
                probe = next((m for m in tab.queue if m.meta.get(PROBE)), None)
                if probe is None:
                    return None
                tab.queue.remove(probe)
                message = probe
            elif tab.queue[0].cause == FAILURE and tab.took_failure and not tab.open_questions:
                if not tab.fresh_asked:
                    tab.fresh_asked = True
                    self._save()
                    self.events.emit("janitor.fresh_conversation", tab=tab_id,
                                     failure=tab.queue[0].meta.get("failure"))
                return None
            else:
                message = tab.queue.popleft()
            self._seq += 1
            tab.pushed = Pushed(seq=self._seq, message=message, at=time.time())
            self._save()
            self.events.emit("channel.pushed", tab=tab_id, seq=self._seq,
                             cause=tab.pushed.message.cause)
            return self._item(tab.pushed)

    def _restate_head(self, tab_id: str) -> None:
        """The message `take` pushes next, said as it stands now (`restate_at_push`), each
        withdrawn until the head is one that holds. Outside `_lock`: a restater reads the
        channel too."""
        while True:
            with self._lock:
                tab = self._tabs.get(tab_id)
                if (tab is None or tab.pushed is not None or not tab.session_up
                        or not tab.queue or self._unreachable
                        or time.time() < self._hold_until):
                    return
                head = tab.queue[0]
                restate = self._restaters.get(head.cause)
            if restate is None:
                return
            content = restate(tab_id, head)
            with self._lock:
                if self._tabs.get(tab_id) is not tab or not tab.queue or tab.queue[0] is not head:
                    continue        # taken or replaced meanwhile
                if content == head.content:
                    return
                tab.queue.popleft()
                if content is not None:
                    tab.queue.appendleft(Message(content=content, meta=head.meta,
                                                 cause=head.cause))
                    self._save()
                    return
                self._save()
                self.events.emit("channel.withdrawn", tab=tab_id, cause=head.cause,
                                 meta=head.meta)

    def take_midturn(self, tab_id: str) -> list[str]:
        """What a working tab is handed at its next tool call, by its `PostToolUse` hook,
        which Claude Code adds to the turn as the harness's own context: a push into a busy
        session arrives as an untrusted channel event the model does not act on, while what
        a person types is read at that same boundary. Taken in order, up to `MIDTURN_CHARS`,
        passing over what must wait for the tab to be idle: a run tab can work a whole session
        in one turn, so a notice waiting at the head would hold every direction until it ends."""
        self._catch_up()
        agent = self.session.intent.tabs.get(tab_id)
        if agent is None or not agent.busy or self._unreachable or time.time() < self._hold_until:
            return []
        taken: list[str] = []
        with self._lock:
            tab = self._tabs.get(tab_id)
            if tab is None:
                return []
            waiting: deque[Message] = deque()
            while tab.queue:
                message = tab.queue.popleft()
                if message.cause not in MIDTURN:
                    waiting.append(message)
                    continue
                if sum(map(len, taken)) + len(message.content) > MIDTURN_CHARS and taken:
                    tab.queue.appendleft(message)
                    break
                taken.append(message.content[:MIDTURN_CHARS])
                if message.cause == DIRECTED:
                    tab.this_turn.append(message)
                self.events.emit("channel.midturn", tab=tab_id, cause=message.cause,
                                 meta=message.meta)
            tab.queue.extendleft(reversed(waiting))
            if taken:
                self._save()
        return taken

    @staticmethod
    def _item(pushed: Pushed) -> dict[str, Any]:
        return {"seq": pushed.seq, "content": pushed.message.content,
                "meta": {**pushed.message.meta, "seq": str(pushed.seq)}}

    def has_mail(self, tab_id: str) -> bool:
        """Whether a message is on its way into this tab: queued, or pushed and not heard."""
        self._catch_up()
        with self._lock:
            tab = self._tabs.get(tab_id)
            return tab is not None and (bool(tab.queue) or (
                tab.pushed is not None and not tab.pushed.heard))

    def turn_done(self, tab_id: str, quiet: bool) -> bool:
        """Whether a turn that ended is done: `quiet` (nothing asked of the user), nothing on its
        way to the tab, and nothing it sent another tab still open (`Messages.end_turn`)."""
        return self.messages.end_turn(tab_id, lambda: quiet and not self.has_mail(tab_id))

    def state(self, tab_id: str) -> dict[str, Any]:
        self._catch_up()
        with self._lock:
            tab = self._tabs.get(tab_id) or Tab()
            return {
                "queued": [{"cause": m.cause, "meta": m.meta, "content": m.content}
                           for m in tab.queue],
                "pushed": None if tab.pushed is None else {
                    "seq": tab.pushed.seq, "cause": tab.pushed.message.cause,
                    "heard": tab.pushed.heard},
                "deaf": tab.deaf,
            }

