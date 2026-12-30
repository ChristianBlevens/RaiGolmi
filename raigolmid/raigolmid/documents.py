"""The agent's documents: where each lives, what it is for,
and whether it is current.

The index is generated here at each call and never stored, so it cannot go stale. It names
the documents that exist for a tab and the ones its work expects but nobody has written, so
an agent knows to write them. A layer's description doc is **stale** when a file of the layer
was written after it: modification time is the evidence, because a layer need not be a git
repository.

Every document opens with a header (`HEADER_FORMAT`) naming its purpose, what does not belong
in it, its shape, and the size its last audit left; a doc without one, or grown well past that
size, is due an audit against it.

The janitor's documents are the machine's, not a tab's, so they live in the daemon's state and
outlive every janitor session (`Paths.janitor_documents`, mounted at `/janitor`). The daemon
opens an incident's doc as it hands the janitor the failure, so there is one per incident
whether or not the janitor remembers to write it; the janitor moves it to `fixed/` when it is
repaired, and keeps `patterns.md`, the failures this machine has shown and what fixed them.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import docwrite, git
from .events import Event
from .localtime import clock

LAYER_DOC = "LAYER.md"
SESSION_START = "SESSION-START.md"
THOUGHTS = "thoughts.md"
# The machine tab's record of a run, in its `/work`, kept across every machine tab's
# conversation until the run is reported.
RUN_RECORD = "run.md"
INCIDENTS = "incidents"
FIXED = "fixed"
PATTERNS = "patterns.md"
# Written by the daemon when a toolbelt resolves, so it moves without the layer changing.
_NOT_THE_LAYERS = {LAYER_DOC, "toolbelt.lock"}
_SINGULAR = {"faces": "face", "toolbelts": "toolbelt", "bodies": "body"}


@dataclass(frozen=True, slots=True)
class Layer:
    kind: str           # faces, toolbelts or bodies
    id: str
    directory: Path


def _layer_files(directory: Path) -> list[Path]:
    """What the layer is made of. When the layer is its own repository, git's own answer, so
    a build's ignored output is not the layer; otherwise every file not hidden. Only the
    layer's own `.git` is asked, never one above it: the definitions are every agent's to
    write. A repository inside the layer is a project of its own, a body's working copy, and
    none of it is the layer's."""
    if git.is_repo(directory):
        listed = git.run(["ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                         directory).stdout
        return [directory / name for name in listed.split("\0") if name]
    files = []
    for root, dirs, names in os.walk(directory):
        dirs[:] = [d for d in dirs
                   if not d.startswith(".") and not (Path(root) / d / ".git").exists()]
        files.extend(Path(root) / n for n in names if not n.startswith("."))
    return files


def of_the_layer(directory: Path, paths: list[Path]) -> list[Path]:
    """Which of `paths`, under `directory`, are the layer's by `_layer_files`' answer — existing
    or just removed, so a deletion counts as a change to the layer too."""
    if git.is_repo(directory):
        candidates = [p for p in paths if p.relative_to(directory).parts[0] != ".git"]
        if not candidates:
            return []
        proc = git.run(["check-ignore", "-z", "--stdin"], directory, check=False,
                       input="\0".join(str(p.relative_to(directory)) for p in candidates))
        # 0: some are ignored, 1: none is; anything else is git failing.
        if proc.returncode not in (0, 1):
            raise git.GitError(f"git check-ignore in {directory} exited {proc.returncode}: "
                               f"{proc.stderr.strip()}")
        ignored = {directory / name for name in proc.stdout.split("\0") if name}
        return [p for p in candidates if p not in ignored]
    return [p for p in paths
            if not any(part.startswith(".") for part in p.relative_to(directory).parts)
            and not _in_a_project(directory, p)]


def _in_a_project(directory: Path, path: Path) -> bool:
    """Whether `path` is inside a repository of its own under `directory`."""
    return any((parent / ".git").exists() for parent in path.parents
               if parent != directory and parent.is_relative_to(directory))


def markdown(directory: Path) -> list[Path]:
    """Every document in a layer or working copy, by the same answer as its files."""
    return sorted(f for f in _layer_files(directory) if f.suffix == ".md" and f.is_file())


# Every agent commits as this (`agents/claude/agent-session.sh`).
AGENT_EMAIL = "agent@raigolmi.local"


def the_projects_own(working_copy: Path, doc: Path) -> bool:
    """A document the project came with rather than one an agent wrote: git first saw it in a
    commit no agent made. It is the project's, for its readers, and is never held to the
    agents' header."""
    if not git.is_repo(working_copy):
        return False
    added = git.run(["log", "--diff-filter=A", "--format=%ae", "--",
                     str(doc.relative_to(working_copy))], working_copy).stdout.split()
    return bool(added) and added[-1] != AGENT_EMAIL


def changed_after(doc: Path, directory: Path) -> list[str]:
    """The layer's files written after its doc, relative to the layer. The doc's own
    temporaries (`LAYER.md.tmp.*`, an editor's atomic write) are the doc, not the layer, and
    its other documents describe it rather than make it: an audit writing one is no change."""
    written = doc.stat().st_mtime
    return sorted(str(f.relative_to(directory)) for f in _layer_files(directory)
                  if f.name not in _NOT_THE_LAYERS and not f.name.startswith(LAYER_DOC)
                  and f.suffix != ".md"
                  and f.is_file() and f.stat().st_mtime > written)


def index(working_copy: Path, home: Path, layers: list[Layer]) -> dict[str, Any]:
    """`documents` exist; `missing` are expected and unwritten. A layer doc's
    `changed_after` lists the layer's files written since it, and is empty when it is current.
    Every other document in the working copy is listed by its header's purpose, so which to
    read is chosen from the index rather than by opening each."""
    expected = [
        (working_copy / SESSION_START, None,
         "where the work in this working copy stands, rewritten each session: the one document "
         "the next conversation starts from. Read it before acting; the user's words outrank "
         "it. When their instruction changes what the next session should do, rewrite it "
         "first, then work."),
        (home / THOUGHTS, None,
         "this conversation's thought doc: the goal, what you found, what you decided, written "
         "as you work — its record, archived with it when the tab closes, never what a "
         "conversation starts from."),
        *_layer_rows(layers),
    ]
    named = {path for path, _, _ in expected}
    expected += [(doc, None, purpose(doc)) for doc in markdown(working_copy) if doc not in named]
    return _route(expected)


def purpose(doc: Path) -> str:
    fields = read_header(doc.read_text(encoding="utf-8", errors="replace"))
    if fields is None or not fields.get("purpose"):
        return "no purpose header yet: what it is for is unwritten"
    return fields["purpose"]


def _route(expected: list[tuple[Path, Path | None, str]]) -> dict[str, Any]:
    documents: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for path, layer_directory, what in expected:
        if not path.is_file():
            missing.append({"path": str(path), "what": what})
            continue
        row: dict[str, Any] = {"path": str(path), "what": what}
        if layer_directory is not None:
            row["changed_after"] = changed_after(path, layer_directory)
        documents.append(row)
    return {"documents": documents, "missing": missing}

def _layer_rows(layers: list[Layer]) -> list[tuple[Path, Path | None, str]]:
    return [(layer.directory / LAYER_DOC, layer.directory,
             f"the {_SINGULAR[layer.kind]} {layer.id}: its design, its goals, and a general "
             "account of how it is built, pointing at the real files") for layer in layers]


def incident_key(event: Event) -> str:
    """An incident is what failed: every failure of the same instance, tab, surface, unit or
    document while its doc is open is an occurrence in it, since one failure is often said
    twice (a sandbox part's failed restart degrades the sandbox and spends its restart). A
    failure with no subject is its own."""
    subject = (event.instance or event.tab or event.data.get("role")
               or event.data.get("unit") or event.data.get("document") or "")
    return re.sub(r"[^A-Za-z0-9.@_-]", "_", subject or event.type)


def record_incident(root: Path, event: Event) -> Path:
    """The open incident's doc, with this occurrence in it: a new doc for a new incident,
    or the occurrence added to the one still open."""
    incidents = root / INCIDENTS
    (incidents / FIXED).mkdir(parents=True, exist_ok=True)
    key = incident_key(event)
    at = clock(event.ts, "%Y-%m-%d %H:%M:%S")
    occurrence = f"```json\n{event.to_json()}\n```\n"
    # `<stamp>-<key>.md`, and the stamp holds no hyphen.
    open_ = sorted(d for d in incidents.glob("*.md") if d.name.split("-", 1)[1] == f"{key}.md")
    if open_:
        docwrite.update(open_[-1], lambda text: f"{text or ''}\n## Again at {at}\n\n{occurrence}")
        return open_[-1]
    doc = incidents / f"{time.strftime('%Y%m%dT%H%M%S', time.localtime(event.ts))}-{key}.md"
    docwrite.update(doc, lambda _: (
        f"# `{event.type}` at {at}\n\n{occurrence}\n## Diagnosis\n\n## Repair\n\n"
        f"When it is repaired, move this file to `{FIXED}/` and add the pattern to "
        f"`{PATTERNS}`.\n"))
    return doc


def janitor_index(root: Path, layers: list[Layer]) -> dict[str, Any]:
    incidents = root / INCIDENTS
    expected: list[tuple[Path, Path | None, str]] = [
        *((doc, None, "an open incident: the failure, and your diagnosis and repair as you "
                      "make them. Move it to fixed/ when it is repaired.")
          for doc in sorted(incidents.glob("*.md"))),
        (root / PATTERNS, None,
         "the failures this machine has shown and what fixed them, one entry per pattern. "
         "Read it before diagnosing; add to it when an incident is fixed."),
        *_layer_rows(layers),
    ]
    found = _route(expected)
    found["fixed"] = sorted(str(d) for d in (incidents / FIXED).glob("*.md"))
    return found


# A document is kept small so it is read whole; its budget says how small for
# its kind. Past it, the janitor is sent to cut it down.
BUDGET = {LAYER_DOC: 8 * 1024, SESSION_START: 16 * 1024, PATTERNS: 32 * 1024}

# Every document opens with its header: what it is for, what is not, and how it grows. It is an
# HTML comment, so an agent reading the file sees it and a rendered page (a public README) does
# not. An audit holds the doc to its purpose and moves out what `not-here` names; a `log` rolls
# its oldest entries into an `archive`, which is never trimmed and never audited for growth.
HEADER_FORMAT = ("<!-- purpose: what this document is for, in one sentence\n"
                 "not-here: what does not belong in it, and where each goes instead\n"
                 "shape: bounded | log | archive\n"
                 "audited: <bytes> <YYYY-MM-DD>\n"
                 "-->")
SHAPES = ("bounded", "log", "archive")
_HEADER_KEYS = ("purpose", "not-here", "shape", "audited")
_HEADER_OPEN = "<!-- purpose:"
_AUDITED = re.compile(r"^(\d+) (\d{4}-\d{2}-\d{2})$")
# A doc is audited again once it has grown by a quarter since the last audit, whatever its size:
# a design doc and a starting guide drift at the same rate relative to what they hold. Growth of
# under a few pages is still cheap to read whole, so it never pages the janitor.
GROWTH = 1.25
GROWTH_FLOOR = 4 * 1024


def read_header(text: str) -> dict[str, str] | None:
    """The header's fields, or None when the doc does not open with one. A doc that must open
    with YAML frontmatter — a Claude Code skill, which does not load otherwise — carries its
    header right after it."""
    if text.startswith("---\n") and (close := text.find("\n---\n", 4)) >= 0:
        text = text[close + len("\n---\n"):]
    end = text.find("-->")
    if not text.startswith(_HEADER_OPEN) or end < 0:
        return None
    fields = {}
    for line in text[len("<!-- "):end].splitlines():
        key, sep, value = line.partition(":")
        if sep:
            fields[key.strip()] = value.strip()
    return fields


def header_reasons(text: str, size: int) -> list[str]:
    """Why the doc's header does not serve, or why it is due an audit against it, or nothing."""
    fields = read_header(text)
    if fields is None:
        return [f"{_HEADER}it does not open with its purpose header"]
    missing = [key for key in _HEADER_KEYS if not fields.get(key)]
    if missing:
        return [f"{_HEADER}its header has no {', '.join(missing)}"]
    if fields["shape"] not in SHAPES:
        return [f"{_HEADER}its shape `{fields['shape']}` is not one of {', '.join(SHAPES)}"]
    audited = _AUDITED.match(fields["audited"])
    if audited is None:
        return [f"{_HEADER}its `audited` is not `<bytes> <YYYY-MM-DD>`"]
    was = int(audited[1])
    if fields["shape"] != "archive" and size >= was * GROWTH and size - was >= GROWTH_FLOOR:
        return [f"{_GROWN}from {was} bytes at its audit on {audited[2]} to {size}: hold it to its "
                "purpose and its not-here"]
    return []

# What reads as a file in backticks: a path with a slash, a name with one of these
# extensions, or one of the bare names. Anything else in backticks — a tool, a word, a
# command — is not a claim that something exists, so it is never checked.
_FILE_EXTENSIONS = {"md", "py", "toml", "lock", "json", "yaml", "yml", "txt", "sh", "lua",
                    "js", "ts", "rs", "go", "c", "h", "nix", "cfg", "ini", "conf", "html",
                    "css", "sql"}
_BARE_FILES = {"Dockerfile", "Makefile", "Containerfile"}
_CITED = re.compile(r"`([^`\s]+)`")
_REFERENCE = re.compile(r"^(?P<path>[^:]+?)(?::(?P<at>\d+(?:-\d+)?|[A-Za-z_][\w.]*))?$")


def _is_file_reference(path: str, base: Path) -> bool:
    """A file by its name, or a relative path into what lies beside the doc. A slash alone is
    no claim — a branch (`agent/tab-2`), an import path (`runtime/cgo`) and an image
    (`raigolmi/face-sway`) have one — so a relative path with no file name is checked only
    when its first component is there. `toolbelt.lock` is written by the daemon when the
    toolbelt resolves, so a doc may name it before it exists."""
    if "://" in path or any(c in path for c in "*?{}<>$"):
        return False
    name = path.rstrip("/").rsplit("/", 1)[-1]
    if name == "toolbelt.lock":
        return False
    if name in _BARE_FILES or ("." in name and name.rsplit(".", 1)[1] in _FILE_EXTENSIONS):
        return True
    if path.startswith("/"):
        return True
    return "/" in path and (base / path.split("/", 1)[0]).exists()


# `/work` is the definitions to the janitor and a working copy to a tab, so a file under it is a
# different file to each reader. A doc cites from its own directory or `/definitions`. `/work`
# alone names the mount point, which a body's own command may quote, and is no file claim.
_AMBIGUOUS = "/work"


def dead_references(doc: Path, mounts: dict[str, Path]) -> list[str]:
    """Every backticked path the doc names that does not exist, and every `path:line` or
    `path:symbol` whose line or symbol is not in the file. A relative path resolves from the
    doc's directory; a container path (`/definitions/…`) through `mounts`, and a file under
    `/work` is named as ambiguous. An absolute path outside the mounts cannot be answered from
    here and is not checked."""
    dead = []
    for cited in dict.fromkeys(_CITED.findall(doc.read_text(encoding="utf-8"))):
        match = _REFERENCE.match(cited)
        if match is None or not _is_file_reference(match["path"], doc.parent):
            continue
        under = match["path"].removeprefix(_AMBIGUOUS + "/")
        if under != match["path"] and under.strip("/"):
            dead.append(f"`{cited}`: `/work` is a different directory to each agent; cite it "
                        "relative to this doc's directory or under `/definitions`")
            continue
        target = _resolve(match["path"], doc.parent, mounts)
        if target is None:
            continue
        if not target.exists():
            dead.append(f"`{cited}`: no such path")
        elif match["at"] and target.is_file():
            text = target.read_text(encoding="utf-8", errors="replace")
            at = match["at"]
            if at[0].isdigit():
                if int(at.split("-")[-1]) > len(text.splitlines()):
                    dead.append(f"`{cited}`: the file has {len(text.splitlines())} lines")
            elif not re.search(rf"\b{re.escape(at.rsplit('.', 1)[-1])}\b", text):
                dead.append(f"`{cited}`: `{at}` is not in the file")
    return dead


def _resolve(path: str, base: Path, mounts: dict[str, Path]) -> Path | None:
    if not path.startswith("/"):
        return base / path
    for inside, host in mounts.items():
        if path == inside or path.startswith(inside + "/"):
            return host / path[len(inside):].lstrip("/")
    return None


def fact(reason: str) -> str:
    """What a reason is a fact of, for telling a new fact from the same one restated: a stale
    doc is one fact whichever of its layer's files moved, and a growing doc one fact however
    far it has grown."""
    for prefix in (_STALE, _GROWN):
        if reason.startswith(prefix):
            return prefix.rstrip(": ")
    return reason


_STALE = "stale: "
_GROWN = "grown since its audit: "
_HEADER = "header: "


def maintenance(doc: Path, budget: int | None, mounts: dict[str, Path] | None,
                layer_directory: Path | None = None) -> list[str]:
    """Why this doc needs its maintenance job, or nothing. `budget` is its kind's, where its
    kind has one. With `mounts` None, what the doc names is not checked."""
    text = doc.read_text(encoding="utf-8")
    size = len(text.encode("utf-8"))
    reasons = header_reasons(text, size)
    if budget is not None and size > budget:
        reasons.append(f"{size} bytes, over its budget of {budget}")
    if layer_directory is not None:
        changed = changed_after(doc, layer_directory)
        if changed:
            reasons.append(f"{_STALE}changed since it was written: " + ", ".join(changed))
    if mounts is not None:
        reasons.extend(dead_references(doc, mounts))
    return reasons
