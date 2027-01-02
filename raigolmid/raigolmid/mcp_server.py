"""The scoped MCP server.

An agent container's MCP server is `rai mcp`, shipped as the approved plugin
`raigolmi@raigolmi`: a stdio server proxying to raigolmid through the only socket the
container has, its tab's own. The scope is enforced
there, by the daemon (`scopes.py`): this side names no tab and no sandbox. **Never raw Docker
socket access.**

What the scope buys, beyond isolation: `history` gives an agent asked to fix a failing
rebuild the last failure to read instead of guessing, and `search_packages` lets
it find a package name in the nixpkgs index before writing it into a toolbelt.
Both are things it cannot reconstruct from the repository.

`--scope machine` is the janitor tab's: the whole machine to diagnose, the daemon's
repairs, and closing a tab no repair recovers (`scopes.MACHINE`). Either scope is also its tab's **channel**: it pushes what
`raigolmid` hands it — a failure for the janitor, a question's outcome for any tab — into the
session (`channel.py`).
"""
from __future__ import annotations

import functools
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints

from .client import ApiClient, ApiError
from .paths import Paths

# What an argument accepts, in its tool's schema: the model reads it there, and the MCP server
# refuses a call outside it, naming the argument and what it takes, before the daemon is asked.
Count = Annotated[int, Field(ge=1)]
Words = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Kind = Literal["face", "toolbelt", "body"]

INSTRUCTIONS = """\
You are working inside a RaiGolmi agent container, scoped to one sandbox. `index` is
where to start: the documents for this tab and every layer on the machine.

Durable changes go in the definition files, never into a running container: a body's
Dockerfile or dependency files, then `rebuild_body` when your sandbox has a body, or a
toolbelt's package list. Nothing is persisted with `docker commit`.

To run anything, open your sandbox first with `sandbox_open` and the toolbelt the work
needs. You may experiment in it with `exec` — those writes land in the body's writable
layer and are discarded on the next rebuild, which is the correct semantics for an
experiment.

Before adding a package to a toolbelt, find its name with `search_packages`. nixpkgs
holds about 100,000 packages, and Nixery refuses a guessed name by name.

If a rebuild fails, read `history` for this sandbox: it has the last build's outcome and
log, which is what actually happened on this machine.

A choice that is the user's, you put to them with `ask_user` and end your turn. Their answer
is your next message, typed by them in this tab; an answer from their preferences, or their
overturning of one, arrives as a <channel source="plugin:raigolmi:raigolmi" question="...">
message. "no answer" means they dismissed it or let it lapse; decide without their choice and
say what you decided.
"""


MACHINE = "machine"

MACHINE_INSTRUCTIONS = """\
Failures arrive as <channel source="plugin:raigolmi:raigolmi" seq="..." failure="...">
messages. They come from raigolmid itself and are your work, as your CLAUDE.md says.
The answer to an `ask_user` is your next message, typed in this tab or arriving as a
<channel ... question="..."> message. "no answer" means the user dismissed it or let it
lapse; decide without their choice.
"""


def tool(server, **options: Any):
    """`server.tool`, with the daemon's refusals reaching the agent. mcp 2.2.0 treats any
    exception but its own `ToolError` as a crash and hands the model only "Error executing
    tool <name>" (`mcpserver/exceptions.py`), so a refusal that says what to do instead would
    arrive as the tool's name."""
    from mcp.server.mcpserver.exceptions import ToolError

    def register(fn):
        @functools.wraps(fn)
        def said(*args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            except ApiError as exc:
                raise ToolError(str(exc)) from exc
        return server.tool(**options)(said)
    return register


ASK_USER = ("Put a question to the user, then end your turn: your tab in their terminal is "
            "marked until they answer, and this returns at once. Their answer is your next "
            "message, typed by them in this tab. `choices` are options to offer; they can "
            "always answer in words instead. Their preferences may answer first, which arrives "
            "as a channel message naming the question. \"no answer\" means they dismissed it "
            "or left it 30 minutes: go with your own choice.")


def ask_user(client: ApiClient, message: str, choices: list[str] | None) -> dict:
    """The question is registered and the asker goes on; it does not wait."""
    question = client.call("ask", message=message, choices=choices or [])
    return {"status": "asked", "question": question,
            "next": "End your turn now. The answer is your next message."}


def as_seen_inside(value: Any, mounts: list[tuple[str, str]]) -> Any:
    """The daemon answers in host paths; the agent reaches its project only through its
    mounts, so a host path it is handed reads as some other copy. Each mounted host
    directory is rewritten to where the container mounts it, in order — `/work` before
    `/definitions`, which the bare host state mounts from one directory."""
    if isinstance(value, str):
        for host, inside in mounts:
            if value == host:
                return inside
            value = value.replace(host + "/", inside + "/")
        return value
    if isinstance(value, list):
        return [as_seen_inside(v, mounts) for v in value]
    if isinstance(value, dict):
        # Keys too: `builds` is keyed by working copy.
        return {as_seen_inside(k, mounts): as_seen_inside(v, mounts) for k, v in value.items()}
    return value


def container_mounts() -> list[tuple[str, str]]:
    """Set by `Agents.start` from the mounts it gives the container. Outside one, there is
    nothing to translate, and the answers are left as the host's."""
    raw = os.environ.get("RAIGOLMI_MOUNTS")
    return [] if raw is None else [(host, inside) for host, inside in json.loads(raw)]


class SeenInside:
    """raigolmid as this container sees it: every answer, refusal and channel item in the
    paths the agent reaches (`as_seen_inside`)."""

    def __init__(self, client: ApiClient) -> None:
        self.client = client
        self.mounts = container_mounts()

    def call(self, method: str, **params: Any) -> Any:
        try:
            return as_seen_inside(self.client.call(method, **params), self.mounts)
        except ApiError as exc:
            raise ApiError(as_seen_inside(str(exc), self.mounts), kind=exc.kind) from exc


def register_declare(server) -> None:
    """The stop hook's question answered (`agent_stop`): every tab and the janitor read
    documents, so both servers carry it. It is answered in the conversation's transcript, which
    the hook reads, so the daemon is not asked."""
    @tool(server, description="Declare the documents (`.md`) you read: `current` when "
                             "nothing you learned or changed makes it stale, `updated` once "
                             "you have brought it up to date within its header's purpose. "
                             "Each doc you read and can change is asked about at the end of "
                             "your turn until it is declared. `documents` is a list of "
                             "{path, state}, each path absolute.")
    def declare_documents(documents: list[dict[str, str]]) -> str:
        from mcp.server.mcpserver.exceptions import ToolError
        for doc in documents:
            path, state = doc.get("path", ""), doc.get("state")
            if not path.startswith("/") or not path.endswith(".md"):
                raise ToolError(f"{path!r}: a document is an absolute path to a `.md` file")
            if not Path(path).is_file():
                raise ToolError(f"{path}: no such file; a document no longer at its path "
                                "is not asked about and needs no declaring")
            if state not in ("current", "updated"):
                raise ToolError(f"{path}: state is `current` or `updated`, not {state!r}")
            if state == "updated" and not os.access(path, os.W_OK):
                raise ToolError(f"{path}: read-only to you, so it cannot have been updated")
        return f"declared {len(documents)}"


def build_server(client: ApiClient):
    from mcp.server.mcpserver import MCPServer

    client = SeenInside(client)
    server = MCPServer(
        name="raigolmi",
        version="0.1.0",
        instructions=INSTRUCTIONS,
    )
    call = client.call

    @tool(server, description="What is running on this machine, scoped to your sandbox: "
                             "its body, toolbelt, health, and the state of any build. "
                             "Works in the bare host state too, where it tells you what "
                             "is selected and what is broken.")
    def status() -> dict[str, Any]:
        return call("status")

    @tool(server, description="Where to start: this tab's documents, each with what it is "
                             "for — those that exist, a layer doc with the files changed "
                             "since it, and those expected but unwritten — and every face, "
                             "toolbelt and body with its definition directory and whether "
                             "it can be selected. Generated at each call, so never stale.")
    def index() -> dict[str, Any]:
        return call("index")

    @tool(server, description="The user's catalog: every document an agent reads, each with "
                             "its id, its group (Settings, Machine, Layers, Projects, Janitor, "
                             "Runs, Thoughts, Shipped) and whether it can be edited. Runs holds "
                             "every run's reports and records; Thoughts, every tab's thought "
                             "doc and the archived ones. Read one with `document`.")
    def documents() -> list[dict[str, Any]]:
        return call("documents")

    @tool(server, description="One catalog document by its id from `documents`: its text and "
                             "the version a save names. A document not written yet opens on "
                             "the text its reader uses without it.")
    def document(id: str) -> dict[str, Any]:
        return call("document", id=id)

    register_declare(server)

    @tool(server, description="The faces, toolbelts and bodies as the user's selector shows "
                             "them: whether each is selected and selectable and why not, a "
                             "toolbelt's capabilities, and the sandboxes running on each body; "
                             "`definition_errors` names each layer refused as malformed, which "
                             "is in no row. `kind` is face, toolbelt or body; omitted, all three.")
    def list_items(kind: Kind | None = None) -> dict[str, Any]:
        return call("list_items", kind=kind)

    @tool(server, description="Run a command in your sandbox's toolbelt container, where the "
                             "toolbelt and the language servers run. Returns stdout, "
                             "stderr and the exit code. `timeout` is how long it may go "
                             "without output; when it passes, everything the command started "
                             "is stopped, background jobs included. Anything that may run "
                             "longer than a few minutes — a build, a test suite, a long run — "
                             "is a job (`job_start`), never a background `&` here. Given "
                             "`expect` (seconds you predict) and `basis` (why), it runs as a "
                             "job held to that prediction and returns as `job_wait` does; one "
                             "predicted past your body's limit is a `job_start`, with a brief.")
    def exec(cmd: list[str], cwd: str = "/work", timeout: float = 300.0,
             expect: int | None = None, basis: str = "") -> dict[str, Any]:
        return client.call("exec", cmd=cmd, cwd=cwd, timeout=timeout, expect=expect,
                           basis=basis)

    @tool(server, description="Start a long command in your sandbox's toolbelt container as a "
                             "job under `name`: it runs on whatever happens to this call, your "
                             "turn or your session, until it exits, and passes to the tab that "
                             "takes your work over. Wait on it with `job_wait`. "
                             "Its output is kept (the last 256 KB); a job whose output you "
                             "need whole writes it to a file itself. `expect` is how many "
                             "seconds you predict it takes and `basis` one line on why — "
                             "returned are your body's last runs of the same command, to "
                             "predict the next from. When `expect` runs out the job is "
                             "paused until you defend it (`job_defend`) or stop it. A job is "
                             "argued before it runs: `question` is what it is meant to learn and "
                             "the decision the answer changes; `smallest` why this is the "
                             "cheapest test that answers it, with the result you predict; "
                             "`against` the case against it — a shorter run, a unit test, a "
                             "trace of a run you have, a question already answered. Past your "
                             "body's limit (`[pace] unapproved_job_minutes`, 5 unless set) it "
                             "waits for a yes, from the machine tab when it manages you and the "
                             "user otherwise, and starts by itself on one.")
    def job_start(name: str, cmd: list[str], expect: int, basis: str, question: str,
                  smallest: str, against: str, cwd: str = "/work") -> dict[str, Any]:
        return client.call("job_start", name=name, cmd=cmd, expect=expect, basis=basis,
                           question=question, smallest=smallest, against=against, cwd=cwd)

    @tool(server, description="Wait on a job: returns when it exits (with its exit code), when it "
                             "is gone (its toolbelt container was recreated or the machine "
                             "restarted, so it left no exit code), or after `timeout` seconds "
                             "(at most 300) with it still running — then call again — or as "
                             "OVERRUN when it ran past its prediction and is paused, with "
                             "`evidence` of what it and the machine were doing just before "
                             "the pause (also in `history`). Always "
                             "returns the end of what it printed, so a run that crashed says "
                             "how.")
    def job_wait(name: str, timeout: float = 300.0) -> dict[str, Any]:
        return client.call("job_wait", name=name, timeout=timeout)

    @tool(server, description="Your jobs: each one's command, how long since it started, its "
                             "prediction and defences, and whether it is running, OVERRUN, "
                             "exited (with its code), gone, awaiting approval, starting (it "
                             "has its yes), or refused (by whom, and why).")
    def jobs() -> list[dict[str, Any]]:
        return client.call("jobs")

    @tool(server, description="Continue a job paused past its prediction. `reason` names the "
                             "cause of it taking longer — never only that it is still running; "
                             "a cause given before carries `confirmed` with evidence it is "
                             "real. `observed` is evidence it is progressing (what it is "
                             "working on now, output since you last looked), set beside the "
                             "daemon's own reading of its CPU and output. `expect_more` is "
                             "the new prediction in seconds; one that takes a job started as a "
                             "short one past your body's limit waits for a yes, as a long "
                             "`job_start` does.")
    def job_defend(name: str, reason: str, observed: str,
                   expect_more: int) -> dict[str, Any]:
        return client.call("job_defend", name=name, reason=reason, observed=observed,
                           expect_more=expect_more)

    @tool(server, description="End a job, saying why; its process group is sent SIGTERM. One "
                             "still waiting for a yes is withdrawn.")
    def job_stop(name: str, reason: str) -> dict[str, Any]:
        return client.call("job_stop", name=name, reason=reason)

    @tool(server, description="Ask for more time for this session (`status`'s `session_time` "
                             "has what is granted and worked): `minutes` more, and `reason`, why "
                             "the time granted is not enough — a cause, never one given before. "
                             "The machine tab answers it when it manages you, the user "
                             "otherwise, and the answer comes as a message. Refused, you wrap "
                             "up.")
    def time_request(minutes: int, reason: Words) -> dict[str, Any]:
        return client.call("time_request", minutes=minutes, reason=reason)

    @tool(server, description="What this session learned from running past its first grant, "
                             "required before it closes or its work is handed on: `cause`, what "
                             "took the time (a test too big for its question, a rerun, a wait), "
                             "and `change`, what is done differently from now on. Every later "
                             "tab of your body starts with it.")
    def session_lesson(cause: Words, change: Words) -> dict[str, Any]:
        return client.call("session_lesson", cause=cause, change=change)

    @tool(server, description="Close this session and start the next in the same conversation: "
                             "what it set out to do is finished and committed, and `did` says "
                             "what, in a line the user and the machine tab read. Its time starts "
                             "again. `end_conversation` closes one too, with a fresh "
                             "conversation after it.")
    def session_close(did: str) -> dict[str, Any]:
        return client.call("session_close", did=did)

    @tool(server, description="Machine tab only: answer a job a tab you manage asks to run past "
                             "its body's limit. `approve` true starts it, or continues it when "
                             "it is paused past its prediction; false refuses it. `reason` goes "
                             "to the tab either way: of a refusal, the smaller test that answers "
                             "its question.")
    def approve_job(tab: str, job: str, approve: bool, reason: Words) -> dict[str, Any]:
        return client.call("approve_job", tab=tab, job=job, approve=approve, reason=reason)

    @tool(server, description="Machine tab only: answer a tab you manage that asks for more "
                             "time for its session. `approve` true adds the minutes it asked "
                             "for; false has it wrap up, its lesson written. `reason` goes to "
                             "the tab either way.")
    def approve_time(tab: str, approve: bool, reason: Words) -> dict[str, Any]:
        return client.call("approve_time", tab=tab, approve=approve, reason=reason)

    @tool(server, description="Machine tab only: a body's last `rows` sessions, each with the "
                             "time it was granted and worked and what it finished, and the "
                             "lessons those that ran over left, in order: what followed a lesson "
                             "says whether it was acted on.")
    def session_ledger(body: str, rows: Count = 60) -> dict[str, Any]:
        return client.call("session_ledger", body=body, rows=rows)

    @tool(server, description="Machine tab only: mark a lesson from `session_ledger`, by its "
                             "`id`: `scope` \"project\" when it is about that project's own "
                             "work, \"general\" when it would hold on any. A general one carries "
                             "`guidance`, what every agent is to be told, in words that name no "
                             "project; it is filed for the keeper to build into what every "
                             "RaiGolmi ships.")
    def lesson_mark(body: str, lesson: str, scope: Literal["project", "general"],
                    guidance: str = "") -> dict[str, Any]:
        return client.call("lesson_mark", body=body, lesson=lesson, scope=scope,
                           guidance=guidance)

    @tool(server, description="Machine tab only: a body's last `rows` jobs, each with its brief "
                             "(`question`, `smallest`, `against`), who approved it, how many "
                             "times the same command ran before (`reruns`), what it took against "
                             "its prediction and how it ended; and those waiting for a yes.")
    def job_ledger(body: str, rows: Count = 60) -> dict[str, Any]:
        return client.call("job_ledger", body=body, rows=rows)

    @tool(server, description="Rebuild your sandbox's body from its definition and swap "
                             "it in. Returns exactly one of rebuilt, already_current or "
                             "build_failed (with the log). It never reports success "
                             "without a completed swap.")
    def rebuild_body() -> dict[str, Any]:
        return call("rebuild_body")

    @tool(server, description="Recent lifecycle events for your sandbox: builds and their "
                             "outcomes, its jobs and how each ended, view restarts and their "
                             "timings, crashes, and degraded reasons. Read this before guessing why something "
                             "failed.")
    def history(n: Count = 50) -> list[dict[str, Any]]:
        return call("history", n=n)

    @tool(server, description="Container logs for your sandbox's body and toolbelt container.")
    def logs(tail: Count = 100) -> dict[str, Any]:
        return call("logs", tail=tail)

    @tool(server, description="Find package names in the nixpkgs-unstable index. Use this "
                             "before putting a name in a toolbelt's package list. A hint: "
                             "Nixery builds from its own pinned snapshot, and a name it "
                             "cannot build fails the pull with its answer naming it.")
    def search_packages(query: Words, limit: Count = 20) -> list[str]:
        return client.call("search_packages", query=query, limit=limit)

    @tool(server, description="Start your sandbox's body again from the image it runs, "
                             "without a build: its container is replaced and the toolbelt's "
                             "view comes back over it. `rebuild_body` is the one that builds.")
    def restart_body() -> dict[str, Any]:
        return client.call("restart_body")

    @tool(server, description="Tear your sandbox down and recreate it from its recorded "
                             "intent — its anchor, body and view — when a restart or rebuild "
                             "did not bring it back.")
    def repair() -> dict[str, Any]:
        return call("repair")

    @tool(server, description="What your project holds on disk: everything under /work, its "
                             "build caches, its output (what its git ignores) with the largest "
                             "paths, its `[budget]`, and what the machine has free.")
    def disk() -> dict[str, Any]:
        return call("disk")

    @tool(server, description="Your project's peak working memory, a program of its run on the "
                             "user's face included (`on_face`), its share of the machine's "
                             "CPU (percent) over the last minute, its memory and "
                             "cpu budgets, and the machine's total and available memory now.")
    def memory() -> dict[str, Any]:
        return call("memory")

    @tool(server, description="Open a file under /work at a line in the editor on the user's "
                             "screen, to show them something. Only while your sandbox is the "
                             "one on their screen.")
    def show_file(path: str, line: Count = 1) -> dict[str, Any]:
        return client.call("show_file", path=path, line=line)

    @tool(server, description="Open a URL in the browser of the face on the user's screen. A "
                             "localhost URL is your sandbox's page, on any port its body or "
                             "toolbelt listens on, whether or not it is on their screen; any "
                             "other URL, from any tab.")
    def show_url(url: str) -> dict[str, Any]:
        return client.call("show_url", url=url)

    @tool(server, description="Machine tab only: the windows open on the user's face, each "
                             "with its app, title and command, to judge whether restarting "
                             "the face would lose work of theirs.")
    def face_windows() -> dict[str, Any]:
        return {"windows": client.call("face_windows")}

    @tool(server, description="Machine tab only: start the user's face again on its definition "
                             "as it is now, so a change to it takes effect. It waits until the "
                             "user is away from the keyboard, and opens again the windows "
                             "they had open; it answers with the windows `open` after, those it "
                             "`reopened`, and those `missing`. What was in them that the app "
                             "does not restore itself is lost, so read `face_windows` first "
                             "and ask the user "
                             "only when a window may hold unsaved work. A face that is not "
                             "up is started from nothing (`was_up` false), with no window to "
                             "open again.")
    def restart_face() -> dict[str, Any]:
        return client.call("restart_face")

    @tool(server, description="Capture the face, the desktop on the user's screen, as a PNG. "
                             "Returns its path; read that file to see it, for instance to "
                             "check a UI you built. `trial` captures the face you are trying "
                             "off their screen instead (`try_face`).")
    def screenshot(trial: bool = False) -> dict[str, Any]:
        return call("screenshot", trial=trial)

    @tool(server, description="Machine tab only: run a face off the user's screen, as its "
                             "definition is on disk now, to try a change to it before they "
                             "see it. Its own compositor on a headless output the size of "
                             "their screen, with its apps and editor window; see and drive it "
                             "with `screenshot` and `face_input` given `trial`. One trial at "
                             "a time: this replaces any before it. The user never sees it.")
    def try_face(face: str) -> dict[str, Any]:
        return call("try_face", face=face)

    @tool(server, description="Machine tab only: replace a face's app settings (`face`) "
                             "with a copy of another face's (`source`). Each face's apps keep "
                             "their own config and state; this is how a new face starts from "
                             "an existing one's. Refused for the face on the user's screen.")
    def seed_face_settings(face: str, source: str) -> dict[str, Any]:
        return call("seed_face_settings", face=face, source=source)

    @tool(server, description="Machine tab only: stop the face you are trying off the "
                             "user's screen.")
    def stop_trial() -> dict[str, Any]:
        return call("stop_trial")

    @tool(server, description="Machine tab only: mark a body tab (`tab`) as one you manage "
                             "(`on` true) or give it back (`on` false). Only when the user "
                             "hands you the tab: a managed tab's questions come to you rather "
                             "than to them, and you are told each time its turn ends. "
                             "`stop_when` is where they said it stops for them, in their "
                             "words — a goal, or a decision that is theirs — and you `hold` it "
                             "there. `hours` is how long they give it, when they say: the "
                             "daemon then has it make its documents ready and gives it back.")
    def manage(tab: str, on: bool = True, stop_when: str | None = None,
               hours: float | None = None) -> dict[str, Any]:
        return call("manage", tab=tab, on=on, stop_when=stop_when, hours=hours)

    @tool(server, description="Machine tab only: hold a tab you manage for the user, at the "
                             "stop they gave. It is told to put `situation` to them — where the "
                             "work stands, what is theirs to decide, the options. Nothing of "
                             "yours reaches it until they answer in it, which only they can do; "
                             "you are told then. Never for a pause the user asks of you: that is `pause`.")
    def hold(tab: str, situation: str) -> dict[str, Any]:
        return call("hold", tab=tab, situation=situation)

    @tool(server, description="Machine tab only: when the user asks you to pause a tab you "
                             "manage, freeze its work where it stands — its turn, its jobs, "
                             "its sandbox — so it puts no load on the machine. Nothing reaches "
                             "it and their time for it stands still until you `resume` it at "
                             "their word.")
    def pause(tab: str) -> dict[str, Any]:
        return call("pause", tab=tab)

    @tool(server, description="Machine tab only: a tab you paused goes on exactly where it "
                             "stood.")
    def resume(tab: str) -> dict[str, Any]:
        return call("resume", tab=tab)

    @tool(server, description="Machine tab only: every tab you manage — its state, the "
                             "questions it waits on you for, and its context use against the "
                             "budget.")
    def managed() -> list[dict[str, Any]]:
        return call("managed")

    @tool(server, description="Machine tab only: one tab you manage closer — its state, "
                             "its SESSION-START.md's size and, unless `session_start` is "
                             "false, its text; the tail of this conversation's thought doc "
                             "(`lines`) and its last `turns` turns, the last one whole; and "
                             "the directions it has not yet been handed (`direct`), so none "
                             "is sent twice.")
    def managed_tab(tab: str, turns: Count = 20, lines: Count = 60,
                    session_start: bool = True) -> dict[str, Any]:
        return call("managed_tab", tab=tab, turns=turns, lines=lines,
                    session_start=session_start)

    @tool(server, description="Machine tab only: tell a tab you manage what to do. A working "
                             "tab reads it at its next tool call, an idle one starts on it; "
                             "nothing comes back but the note that its turn ended. One to a "
                             "tab that has handed on goes to the tab continuing its work.")
    def direct(tab: str, content: str) -> dict[str, Any]:
        return call("direct", tab=tab, content=content)

    @tool(server, description="Machine tab only: answer a question a tab you manage asked "
                             "the user, which their preferences did not answer. They see your "
                             "answer in their history and may overturn it.")
    def answer_question(id: str, answer: str) -> dict[str, Any]:
        return call("answer_question", id=id, answer=answer)

    @tool(server, description="Machine tab only: hand a tab you manage over to a fresh "
                             "conversation, in two calls. The first has it make its documents "
                             "ready; once told that turn ended, read its SESSION-START.md "
                             "(`managed_tab`), and the second closes it, its conversation and "
                             "thought doc archived, and opens a new tab on the same body, "
                             "still managed, that starts from SESSION-START.md alone, as it "
                             "would for the user: a direction that outlasts this conversation "
                             "goes in that document. `documents_ready` makes it one call, for "
                             "a tab whose last turn already left its documents ready and whose "
                             "SESSION-START.md you have read. You manage the new tab by its new "
                             "id. Only while it is idle with nothing asked — except with "
                             "`documents_ready` while it finishes a turn, when it is restarted "
                             "as that turn ends and you are told.")
    def restart_fresh(tab: str, documents_ready: bool = False) -> dict[str, Any]:
        return call("restart_fresh", tab=tab, documents_ready=documents_ready)

    @tool(server, description="Machine tab only: save a catalog document by its id, with "
                             "the `version` `document` gave, the way the user's own save in "
                             "the catalog does: a document with rules (the settings, the "
                             "permissions, a primer) is refused with why if it breaks them, "
                             "and a save over a newer write is refused. Runs, Thoughts and "
                             "Shipped are shown and never edited.")
    def document_save(id: str, text: str, version: str | None = None) -> dict[str, Any]:
        return call("document_save", id=id, text=text, version=version)

    @tool(server, description="Machine tab only: every face, toolbelt and body on this "
                             "machine — `downloaded` (its definition is here) or `installed` "
                             "(its images are built) — with whose it is and what holds it in "
                             "use; with `server`, the registry's too (`server`: there, not "
                             "here), from its index.")
    def layers(server: bool = False) -> dict[str, Any]:
        return call("layers", server=server)

    @tool(server, description="Machine tab only: fetch a registry layer's definition into "
                             "/definitions, by `kind` (face, toolbelt, body) and `id` from "
                             "`layers`. Refused for one already here.")
    def layer_download(kind: str, id: str) -> dict[str, Any]:
        return call("layer_download", kind=kind, id=id)

    @tool(server, description="Machine tab only: build or pull a layer's images, as the "
                             "user's catalog does. It runs on its own; you are told when it is "
                             "installed or why it failed.")
    def layer_install(kind: str, id: str) -> dict[str, Any]:
        return call("layer_install", kind=kind, id=id)

    @tool(server, description="Machine tab only, when the user asks or for a layer you made "
                             "that nothing needs: delete a layer, in two calls as the user's "
                             "catalog does — the first removes its images, the next its "
                             "definition. Refused while anything uses it. No tab uploads a "
                             "layer: that is the user's, from their catalog.")
    def layer_delete(kind: str, id: str) -> dict[str, Any]:
        return call("layer_delete", kind=kind, id=id)

    @tool(server, description="Machine tab only: when the user asks, or on your own only when "
                             "the Claude Code agents run is failing — an update fixes a failure "
                             "you are hitting, or the API refuses this version. Moves every "
                             "agent to the newest Claude Code, or back to the one this release "
                             "pins with `pinned`, as `rai claude-update` does. It builds the "
                             "agent image, a minute or two; idle tabs then restart on their "
                             "conversations, and working ones, you included, as their turns "
                             "end. A newer one that fails its first session is gone back from "
                             "by the daemon, which tells you.")
    def update_claude_code(pinned: bool = False) -> dict[str, Any]:
        return call("update_claude_code", pinned=pinned)

    @tool(server, description="Machine tab only, when the user asks to move this machine to "
                             "another computer: write this machine's own things — preferences, "
                             "history, lessons, the machine's direction, layers and each body's "
                             "unpushed work, never a credential — into one file in the user's "
                             "transfer folder, as `rai export` does. Answers its name and size.")
    def export_machine() -> dict[str, Any]:
        return call("export_machine")

    @tool(server, description="End this conversation: call it last, once /work/SESSION-START.md "
                             "is ready to start the next one from and ~/thoughts.md is finished "
                             "as this one's record. When this turn ends the tab closes, its "
                             "conversation archived, and a new tab takes over the work from "
                             "SESSION-START.md alone. The machine tab during a run hands over "
                             "`report`, the user's progress report on this stretch of it, "
                             "filed in their catalog with /work/run.md and the daemon's record "
                             "of the stretch.")
    def end_conversation(report: str | None = None) -> dict[str, Any]:
        return call("end_conversation", report=report)

    @tool(server, description="Machine tab only: the user's report on the run that is over, "
                             "once the daemon asks for it — for each tab what it did, where it "
                             "stands and what is theirs next; what you decided for them; what "
                             "went wrong. Filed in their catalog with /work/run.md, the "
                             "daemon's record and the progress reports of earlier stretches.")
    def report_run(report: str) -> dict[str, Any]:
        return call("report_run", report=report)

    @tool(server, description="Machine tab only: a bug in RaiGolmi itself, for the keeper — "
                             "the Claude Code agent outside the VM that fixes RaiGolmi. "
                             "`pause` the tabs it affects first and name them in `affects`; "
                             "`title` is one line, `body` the error as seen and what it stops. "
                             "You are told the keeper's answer, and `resume` them when it says "
                             "the fix is in, which you then accept or send back. The answer "
                             "says when no keeper is reachable.")
    def report_fault(title: str, body: str, affects: list[str] | None = None) -> dict[str, Any]:
        return call("report_fault", title=title, body=body, affects=affects)

    @tool(server, description="Machine tab only: a feature the owner asked for in RaiGolmi "
                             "itself, for the keeper to build and release on this machine. "
                             "`title` is one line, `body` what they asked for in their words "
                             "and what it is for. Nothing is paused; the keeper takes it once no "
                             "fault waits, and you are told its answer.")
    def request_feature(title: str, body: str) -> dict[str, Any]:
        return call("request_feature", title=title, body=body)

    @tool(server, description="Machine tab only: the keeper, read-only: whether it is reachable "
                             "and when it last looked, what it says of itself (its state, the "
                             "release it believes runs, the session it is in), its latest "
                             "sessions, and every fault and feature you filed with its status, "
                             "its answer and where its time went, in `minutes`. With `id`, that "
                             "one with its last `notes` notes, its sessions, and the last "
                             "`turns` of the one running. With `session` (an id, or \"latest\"), "
                             "that session's transcript, running or past: its last `turns` "
                             "entries, or those before entry `before` — what it said, each tool "
                             "call and what came back.")
    def keeper(id: str | None = None, notes: Count = 20, session: str | None = None,
               turns: Count = 20, before: Count | None = None) -> dict[str, Any]:
        return call("keeper", id=id, notes=notes, session_id=session, turns=turns,
                    before=before)

    @tool(server, description="Machine tab only: tell the keeper what to do on a fault or "
                             "feature you filed: its priorities, what to test, what evidence to "
                             "bring you, when a restart is safe or must wait. Its running "
                             "session has it at its next tool call; a request no session is on "
                             "keeps it for the one that takes it. Without `id`, it goes to the "
                             "session running now. It steers the keeper within its own rules and "
                             "does not widen them. The work is not started over, as filing again "
                             "would.")
    def keeper_direct(text: Words, id: str | None = None) -> dict[str, Any]:
        return call("keeper_direct", text=text, id=id)

    @tool(server, description="Machine tab only: a fix or feature the keeper says is in, seen to "
                             "hold on this machine: `seen` is what you did here and what it "
                             "showed. Only this makes it fixed.")
    def keeper_accept(id: str, seen: Words) -> dict[str, Any]:
        return call("keeper_accept", id=id, seen=seen)

    @tool(server, description="Machine tab only: a fix or feature the keeper says is in that does "
                             "not hold on this machine: it is open again, and the keeper's next "
                             "session starts from your `evidence` — what you did here, what it "
                             "showed, and what it should have.")
    def keeper_send_back(id: str, evidence: Words) -> dict[str, Any]:
        return call("keeper_send_back", id=id, evidence=evidence)

    @tool(server, description="Declare your commits against your project's principles doc "
                             "(`[principles] doc` in its body.toml), as the end of your turn "
                             "asks once HEAD has moved. `commits` is a list of {commit, for, "
                             "judged_by, holds, note}: what it was for, what it was judged by, "
                             "whether that holds (true or false), and a note (a false says what "
                             "comes next). `set_aside` is a list of {what, why} for work set "
                             "aside or reverted. One line each.")
    def declare_principles(commits: list[dict[str, Any]],
                           set_aside: list[dict[str, str]] | None = None) -> dict[str, Any]:
        return call("declare_principles", commits=commits, set_aside=set_aside)

    @tool(server, description="Machine tab only: a body's principles doc and its ledger since "
                             "your last check: each commit its tabs declared, work set aside, "
                             "commits that arrived from another copy (asked of no tab), "
                             "and the directions you sent its tabs. Read when the daemon asks "
                             "for a principles check or audit.")
    def principles(body: str, rows: Count = 60) -> dict[str, Any]:
        return call("principles", body=body, rows=rows)

    @tool(server, description="Machine tab only: say what a principles check found for a body: "
                             "`tabs` the tabs and sessions read, `drift` \"none\" or what drifted, "
                             "`direction` what you sent to correct it, `deep` true for the audit "
                             "every ten sessions. Shown to the user in the history menu.")
    def principles_checked(body: str, tabs: str, drift: str, direction: str = "",
                           deep: bool = False) -> dict[str, Any]:
        return call("principles_checked", body=body, tabs=tabs, drift=drift,
                    direction=direction, deep=deep)

    @tool(server, description="Your hands on the face on the user's screen: `type` text, "
                             "press a `key` (`ctrl+s`, `Return`), `move` the pointer or "
                             "`click` (`button` left, middle or right) at `x`, `y` — the "
                             "screenshot's pixels. One tab drives at a time: your first input "
                             "holds the face until your turn ends, and another tab's waits. "
                             "Waits until they have paused for 2.5 s; refused while they are "
                             "using the machine, while another tab keeps driving, and when "
                             "they have switched it off. `trial` drives the face you are "
                             "trying off their screen instead (`try_face`), with none of "
                             "those waits.")
    def face_input(action: str, text: str | None = None, x: int | None = None,
                   y: int | None = None, button: str = "left",
                   trial: bool = False) -> dict[str, Any]:
        return call("face_input", action=action, text=text, x=x, y=y, button=button,
                    trial=trial)

    @tool(server, description="Ask another agent tab for what needs its judgement — the "
                             "machine tab (`to` \"machine\") for a change to a face, "
                             "toolbelt or body definition, or the tab working on a body (`to` "
                             "the body's id). Returns at once; end your turn, and its answer "
                             "is your next message.")
    def message(to: str, content: str) -> dict[str, Any]:
        return client.call("message", to=to, content=content)

    @tool(server, description="Answer a message another tab sent you, by its id (`m…`). "
                             "Ending your turn without replying tells the sender you did not "
                             "answer.")
    def reply(message: str, content: str) -> dict[str, Any]:
        return client.call("reply", message=message, content=content)

    @tool(server, description="Select a face or body (`kind`) by id, as the user does in the "
                             "selector: the layers on their screen change, and nothing is "
                             "built. A body with no tab gets one, where its own agent works on "
                             "it; you stay the tab you are, on the /work you have, and their "
                             "terminal stays where they left it.")
    def select(kind: str, id: str) -> dict[str, Any]:
        return call("select", kind=kind, id=id)

    @tool(server, description="Open your sandbox — your body on your /work, with the toolbelt "
                             "you name — when you need to run something: `exec`, a build, the "
                             "body's page. One per tab, kept until the tab closes. `status` "
                             "lists the toolbelts it may run. When your body is the selected "
                             "one, yours is the sandbox the user's editor and terminals are "
                             "on.")
    def sandbox_open(toolbelt: str) -> dict[str, Any]:
        return call("sandbox_open", toolbelt=toolbelt)

    @tool(server, description="Swap your open sandbox's toolbelt in place: the body keeps "
                             "running, and what ran in the old toolbelt ends. When it is the "
                             "sandbox the user's face is on, this asks them first, in this "
                             "tab's window, and returns at once: end your turn, and whether "
                             "they allowed it is your next message.")
    def toolbelt_swap(toolbelt: str) -> dict[str, Any]:
        return call("toolbelt_swap", toolbelt=toolbelt)

    @tool(server, description="Deselect the face or body (`kind`). The same rules as "
                             "`select`.")
    def deselect(kind: str) -> dict[str, Any]:
        return call("deselect", kind=kind)

    @tool(server, name="ask_user", description=ASK_USER)
    def ask_user_tool(message: str, choices: list[str] | None = None) -> dict[str, Any]:
        return ask_user(client, message, choices)

    return server


def build_machine_server(client: ApiClient):
    from mcp.server.mcpserver import MCPServer

    client = SeenInside(client)
    server = MCPServer(name="raigolmi", version="0.1.0", instructions=MACHINE_INSTRUCTIONS)
    call = client.call

    @tool(server, description="The whole machine: selection, every sandbox and its health, "
                             "builds, queues, every agent tab, the face and host surfaces.")
    def status() -> dict[str, Any]:
        return call("status")

    @tool(server, description="Where to start: your incidents (open, and fixed), this "
                             "machine's failure patterns, each layer's doc with the files "
                             "changed since it, the docs expected but unwritten, and every "
                             "face, toolbelt and body. Generated at each call.")
    def index() -> dict[str, Any]:
        return call("index")

    @tool(server, description="The user's catalog: every document an agent reads, each with "
                             "its id, its group (Settings, Machine, Layers, Projects, Janitor, "
                             "Runs, Thoughts, Shipped) and whether it can be edited. Runs holds "
                             "every run's reports and records; Thoughts, every tab's thought "
                             "doc and the archived ones. Read one with `document`.")
    def documents() -> list[dict[str, Any]]:
        return call("documents")

    @tool(server, description="One catalog document by its id from `documents`: its text and "
                             "the version a save names. A document not written yet opens on "
                             "the text its reader uses without it.")
    def document(id: str) -> dict[str, Any]:
        return call("document", id=id)

    register_declare(server)

    @tool(server, description="The machine's recent events, newest last: every failure, crash, "
                             "reconcile and start, with its reason.")
    def events(n: Count = 100) -> list[dict[str, Any]]:
        return call("events", n=n)

    @tool(server, description="Output of any container raigolmid manages (agent, body, view, "
                             "face, selector, control), with whether it runs and its exit "
                             "code. Names are in `status` and the events.")
    def container_logs(container: str, tail: Count = 200) -> dict[str, Any]:
        return call("container_logs", container=container, tail=tail)

    @tool(server, description="raigolmid's own journal: what the daemon logged, including the "
                             "tracebacks events point at.")
    def journal(n: Count = 200) -> dict[str, Any]:
        return call("journal", n=n)

    @tool(server, description="The evidence each container that exited on its own left: "
                             "with no name, the list; with a name, that log (exit code and "
                             "the dead container's output).")
    def crash_logs(name: str | None = None) -> dict[str, Any]:
        return call("crash_logs", name=name)

    @tool(server, description="What runs beside raigolmid's own record: every container it "
                             "manages as docker has it (role, image, status, exit code, "
                             "start), the sign-ins and when each ends, and the host "
                             "compositor's outputs and every window on it, by workspace, as "
                             "sway has them.")
    def machine_state() -> dict[str, Any]:
        return call("machine_state")

    @tool(server, description="Capture the face, the desktop on the user's screen, as a PNG. "
                             "Returns its path; read that file to see it.")
    def screenshot() -> dict[str, Any]:
        return call("screenshot")

    @tool(server, description="The faces, toolbelts and bodies as the user's selector shows "
                             "them, each with whether it can be used with the rest; "
                             "`definition_errors` names each layer refused as malformed, which "
                             "is in no row. `kind` is face, toolbelt or body; omitted, all three.")
    def list_items(kind: Kind | None = None) -> dict[str, Any]:
        return call("list_items", kind=kind)

    @tool(server, description="Find package names in the nixpkgs-unstable index, before "
                             "putting a name in a toolbelt's package list in a repair.")
    def search_packages(query: Words, limit: Count = 20) -> list[str]:
        return call("search_packages", query=query, limit=limit)

    @tool(server, description="Close a tab failing in a way no `restart_agent`, `unstick` or "
                             "`repair` recovered: its agent stops, its conversation is "
                             "archived, and the tabs that always exist open fresh. `why` is "
                             "said in the user's history. Never a tab the machine tab manages; "
                             "`tell` the machine tab instead.")
    def close_tab(tab: str, why: str) -> dict[str, Any]:
        return call("close_tab", tab=tab, why=why)

    @tool(server, name="ask_user", description=ASK_USER)
    def ask_user_tool(message: str, choices: list[str] | None = None) -> dict[str, Any]:
        return ask_user(client, message, choices)

    @tool(server, description="What raigolmid holds for your channel — failures, and answers "
                             "to your questions — and the one last pushed.")
    def failures() -> dict[str, Any]:
        return call("channel_state")

    @tool(server, description="Restart an agent tab's agent, resuming its conversation.")
    def restart_agent(tab_id: str, resume: bool = True) -> dict[str, Any]:
        return call("restart_agent", tab_id=tab_id, resume=resume)

    @tool(server, description="Stop a stuck tab's turn and every background task in its "
                             "session, and start its next turn on your note: what had stopped "
                             "and what to do instead. Its conversation is kept.")
    def unstick(tab_id: str, note: str) -> dict[str, Any]:
        return call("unstick", tab_id=tab_id, note=note)

    @tool(server, description="Say something to a tab without stopping it, marked as from you: "
                             "a working tab reads it at its next tool call, an idle one starts "
                             "on it.")
    def tell(tab_id: str, note: str) -> dict[str, Any]:
        return call("tell", tab_id=tab_id, note=note)

    @tool(server, description="What holds the disk now, in bytes: the filesystem's used and "
                             "free, each holder (images, build cache, closures, archives, "
                             "homes, journal, each body with what its git ignores and the "
                             "largest of that, and the body's tab), what is unused and could "
                             "go, the unnamed rest, and each holder's change since growth was "
                             "last said.")
    def disk() -> dict[str, Any]:
        return call("disk")

    @tool(server, description="Memory and CPU by project: each one's peak working memory (what "
                             "its programs on the user's face held of it is `on_face`) and "
                             "share of the machine's CPU (percent) over the last minute, the "
                             "budgets its tab set, and the machine's total and available "
                             "memory now.")
    def memory() -> dict[str, Any]:
        return call("memory")

    @tool(server, description="A body's last `rows` jobs, each with its brief (what it was to "
                             "learn, why nothing cheaper, the case against it), how many times "
                             "the same command ran before, what it took against its prediction "
                             "and how it ended; and those waiting for a yes.")
    def job_ledger(body: str, rows: Count = 60) -> dict[str, Any]:
        return call("job_ledger", body=body, rows=rows)

    @tool(server, description="A body's last `rows` sessions, each with the time it was granted "
                             "and worked, and the lessons those that ran over left, in order: "
                             "what followed a lesson says whether it was acted on.")
    def session_ledger(body: str, rows: Count = 60) -> dict[str, Any]:
        return call("session_ledger", body=body, rows=rows)

    @tool(server, description="Recreate a sandbox from its recorded intent: its anchor, body "
                             "and view.")
    def repair(instance: str) -> dict[str, Any]:
        return call("repair", instance=instance)

    @tool(server, description="Start a sandbox's body again from the image it runs, without "
                             "a build: its container is replaced and its view comes back "
                             "over it.")
    def restart_body(instance: str) -> dict[str, Any]:
        return call("restart_body", instance=instance)

    @tool(server, description="Rebuild a sandbox's body from its definition and swap it in; "
                             "`already_current` when nothing changed, and a failed build's "
                             "log.")
    def rebuild_body(instance: str) -> dict[str, Any]:
        return call("rebuild_body", instance=instance)

    @tool(server, description="Bring what runs back in line with what is intended, machine-wide: "
                             "the sandboxes, the user's face, the door, and a selector, control "
                             "or popup that exited.")
    def reconcile() -> dict[str, Any]:
        return call("reconcile")

    @tool(server, description="Re-read every face, toolbelt and body definition; returns the "
                             "definition errors.")
    def rediscover() -> dict[str, Any]:
        return call("rediscover")

    return server


def serve_with_channel(client: ApiClient, server) -> None:
    """The tools, and the channel beside them: once Claude Code has initialized, whatever
    `channel_take` hands out is pushed as `notifications/claude/channel`. The daemon decides
    what and when (only to an idle tab; words for a working one go by its `PostToolUse` hook,
    `Channels.take_midturn`); this only carries it.

    Claude Code takes a channel only on the handshake era: on the 2026-07-28 revision, which
    a feature flag of its own decides to ask for, it skips it ("no unsolicited notification
    path"). So only that era is served (`serve_loop`): its `server/discover` probe gets
    METHOD_NOT_FOUND and it falls back to `initialize`.

    ⚠ Two private seams of mcp 2.2.0, pinned in `pyproject.toml`: the low-level server under
    `MCPServer` (`_lowlevel_server`), whose initialization options are the only place the
    channel capability can be declared, and the connection a notification is sent on
    (`session._connection`), because `send_notification` refuses anything off-spec."""
    import anyio
    import mcp.types as types
    from mcp.server.runner import serve_loop
    from mcp.server.stdio import stdio_server

    client = SeenInside(client)
    lowlevel = server._lowlevel_server
    ready = anyio.Event()
    state: dict[str, Any] = {}

    async def on_initialized(ctx, params) -> None:
        # Raised here, mcp would log it and serve on with the channel never ready.
        try:
            state["connection"] = ctx.session._connection
        except AttributeError:
            traceback.print_exc(file=sys.stderr)
            sys.stderr.flush()
            os._exit(70)
        ready.set()

    lowlevel.add_notification_handler("notifications/initialized", types.NotificationParams,
                                      on_initialized)

    async def push() -> None:
        """Anything but the daemon being away ends the process, loudly. Left to the task
        group, it cancels the server and then waits on stdin's reader, a worker thread
        blocked in `readline()` that cancellation cannot reach (python-sdk #3551): the
        process stays up with its tools and channel dead, and an idle tab never says why.
        `os._exit` is the one exit that thread cannot hold, and Claude Code shows the
        server as failed with this traceback on its stderr."""
        try:
            await _push()
        except Exception:                              # noqa: BLE001 - said, then exited
            traceback.print_exc(file=sys.stderr)
            sys.stderr.flush()
            os._exit(70)

    async def _push() -> None:
        await ready.wait()
        said = None
        while True:
            try:
                item = await anyio.to_thread.run_sync(lambda: client.call("channel_take"))
                said = None
            except ApiError as exc:
                # raigolmid restarting is a state this outlives; each new reason is said once,
                # on the stderr Claude Code keeps for the server.
                if str(exc) != said:
                    print(json.dumps({"channel_take": str(exc)}), file=sys.stderr, flush=True)
                    said = str(exc)
                item = None
            if item is not None:
                await state["connection"].notify(
                    "notifications/claude/channel",
                    {"content": item["content"], "meta": item["meta"]})
            await anyio.sleep(1.0)

    async def main() -> None:
        options = lowlevel.create_initialization_options(
            experimental_capabilities={"claude/channel": {}})
        async with (stdio_server() as (read, write), lowlevel.lifespan(lowlevel) as state_,
                    anyio.create_task_group() as tg):
            tg.start_soon(push)
            await serve_loop(lowlevel, read, write, lifespan_state=state_, init_options=options)
            # The session is over. Cancelling would wait out a `channel_take` in its worker
            # thread, up to the client's timeout, for an item nobody is left to hear.
            sys.stdout.flush()
            os._exit(0)

    anyio.run(main)


def serve(scope: str, socket_path: str | None = None) -> int:
    client = ApiClient(Paths.from_env().api_socket if socket_path is None
                       else __import__("pathlib").Path(socket_path))
    try:
        client.call("version")
    except ApiError as exc:
        # stdio MCP servers are read by an agent, so the failure has to be legible there.
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    serve_with_channel(client, build_machine_server(client) if scope == MACHINE
                       else build_server(client))
    return 0
