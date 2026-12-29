"""The session: what is selected, what is running, and who owns it.

This is the object every API method lands on. It holds the catalogue, the
intent, the instances and the queues, and it is where the rules that span them live:

* **Every state is intentional**. Faces and bodies never constrain each other,
  so any selection is a working state and builds nothing. What is judged, with a
  reason, is the toolbelt a tab's sandbox opens with.
* **A machine tab and one tab per body**. The machine tab is always there; a body's
  tab opens when the body is selected and stays until the user closes it. One tab per body is
  what makes sharing their working copy safe: the agents writing a body's tree number zero or
  one.
* **Sandbox lifetime is derived from references, not locks**. A sandbox runs while its
  tab holds it, whatever is selected; the face is on the selected body's tab's.
* **Mutating operations are serialized per instance; builds are coalesced per definition**.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import shlex
import socket
import threading
import time
import traceback
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import (activity, boot, claudecode, compatibility, compose, credential, documents,
               flakes, git, hostimages, hostsurfaces, keep, labels, naming, settings)
from .agents import AgentError, Agents, AgentSpec, definition_protection
from .anchors import DEFAULT_ANCHOR_IMAGE, Anchors
from .catalog import Catalog
from .closures import Closures
from .definitions import Body, Catalogue, Face, SearchPaths, Toolbelt, discover
from .doors import Door, DoorError
from .events import EventLog
from .faces import FaceError, Faces
from .facemounts import FaceMounts, FaceMountError
from .instances import Instance, Instances, RebuildResult
from .jobs import Jobs
from .principles import Principles
from .library import run_id
from .intent import (CLOSED, CUT, JANITOR, Intent, InstanceIntent, IntentStore, Run, StopRecord, TabIntent,
                     load_json)
from .limits import plan_view
from .localtime import clock
from .launcher import LauncherError, LauncherOutputHeld, LauncherUnreachable
from .paths import Paths
from .presence import Presence, PresenceError
from .queues import BuildLock, BuildOutcome, Debouncer, InstanceQueues, Superseded
from .reconcile import Reconciler, Report, mark_crashed
from .runtime import ContainerRuntime, ImageInUse, RuntimeError_
from .supervisor import HOST_SURFACES, SANDBOX_PARTS, Supervisor, Unit
from .toolbelts import NIXERY, PackageIndex, ToolbeltResolver, nixery_reference
from .views import Views

# An agent's input waits for the user's pause this long; past it the agent is told they are
# using the machine, so its turn never hangs on them.
INPUT_PATIENCE = 30.0
# A sandbox's open, its body built and its toolbelt fetched, is given this long.
OPEN_TIMEOUT = 900.0


def _run_name(run: Run) -> str:
    """The stem every file of a run is kept under in `Paths.runs`: when it started."""
    return time.strftime("%Y%m%dT%H%M%S", time.localtime(run.started))


def _span(start: float, end: float) -> str:
    return " to ".join(clock(t, "%Y-%m-%d %H:%M")
                       for t in (start, end))


class SessionError(Exception):
    pass


class NotSelectable(SessionError):
    """A selection was refused with the reason the selector shows on focus."""


@dataclass(frozen=True, slots=True)
class Place:
    """Where a tab works (`Session._place`): its sandbox's id, open or not, and the body and
    working copy that sandbox is, or would be, of."""
    sandbox: str
    body: str | None
    working_copy: Path
    branch: str


@dataclass(frozen=True, slots=True)
class RebuildReport:
    result: RebuildResult
    instance: str
    digest: str
    seconds: float = 0.0
    log: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = {"result": self.result, "instance": self.instance, "digest": self.digest,
             "seconds": round(self.seconds, 2)}
        if self.log:
            d["log"] = self.log[-8000:]
        if self.reason:
            d["reason"] = self.reason
        return d


class Session:
    def __init__(self, runtime: ContainerRuntime, paths: Paths, search: SearchPaths,
                 events: EventLog, epoch: int,
                 compose_cli: compose.ComposeCLI | None = None,
                 anchor_image: str | None = None) -> None:
        self.runtime = runtime
        self.paths = paths
        self.search = search
        self.events = events
        self.epoch = epoch

        self.catalogue: Catalogue = discover(search)
        self.store = IntentStore(paths.intent)
        self.intent: Intent = self.store.load(
            p.name for d in (paths.agent_homes, paths.agent_archive) if d.is_dir()
            for p in d.iterdir())
        self.intent.epoch = epoch
        self._recover_run_tabs()

        self.anchors = Anchors(runtime, epoch, image=anchor_image or DEFAULT_ANCHOR_IMAGE)
        self.views = Views(runtime, paths, epoch)
        self.jobs = Jobs(self, events)
        self.principles = Principles(self, events)
        self.index = PackageIndex(paths.data / "nixpkgs-names.json")
        self.resolver = ToolbeltResolver(flakes=paths.state / "flakes")
        self.compose_cli = compose_cli or compose.ComposeCLI()
        self.closures = Closures(runtime, paths, events, epoch)
        self.face_mounts = FaceMounts(runtime, events, epoch, self.closures,
                                      working_copy=self._face_work,
                                      focused_view=paths.focused_view,
                                      face_runtimes=paths.face_runtimes())
        self.instances = Instances(runtime, paths, events, self.anchors, self.views,
                                   self.face_mounts, self.resolver, self.compose_cli, epoch)
        self.agents = Agents(runtime, paths, events, epoch)
        self._read_agent_activity()
        self.supervisor = Supervisor(runtime, paths, events, prune=self._prune_kept)
        self.faces = Faces(runtime, paths, events, epoch=epoch, closures=self.closures)
        self.presence = Presence(events, paths.runtime, os.environ.get("WAYLAND_DISPLAY"))
        # The tab that last drove the user's face; it holds the face while that turn goes on, and
        # another tab's input waits on `_face_free` until it ends.
        self._driver: str | None = None
        self._face_free = threading.Condition()
        # The machine tab's face off the user's screen: one trial, started and stopped in turn.
        self._trial_lock = threading.Lock()
        self.door = Door(runtime, events, epoch)
        self._door_failure: str | None = None
        self.reconciler = Reconciler(runtime, self.views, self.instances, events, epoch)

        self.queues = InstanceQueues()
        # A sandbox claimed and not yet up, set once its open ends either way: a tab's agent
        # may call its tools before a carried sandbox (`succeed_tab`) is up, and they wait
        # for it rather than meet the intent holding a sandbox with no containers yet.
        self._opening: dict[str, threading.Event] = {}
        self.builds = BuildLock()
        self.debouncer = Debouncer()
        self._lock = threading.RLock()
        # Which Claude Code the agent image installs is changed by one caller at a time.
        self._choosing = threading.Lock()
        self._face_failure: str | None = None
        # A face started with an editor whose window waits for the face's first sync.
        self._editor_window_due: Face | None = None
        self.catalog = Catalog(self)

    # --- catalogue -------------------------------------------------------------------
    def collect_garbage(self, bodies: bool = True) -> None:
        """Removes the toolbelt images — Nixery's and flake builds' — and closures nothing
        names: no container, no toolbelt (its lock, its package list now, or its flake build)
        and no face's apps. Each edit to a package list makes a new image and closure, and
        nothing else would ever remove the old ones; the build cache only they held goes too.
        With `bodies`, a body's images go once no body names them — built for a body with no
        definition any more, or pulled as the image of one that names another now — for an
        image nothing claims is abandoned; a newer build of a body still defined replaces its
        older ones as it is built (`superseded.py`).

        Everything at the daemon's start; while it runs, the toolbelts' and closures part
        (`garbage.py`). A Nixery pull is named by the package list it was pulled for the
        moment it lands and a closure is copied under the closures' own lock, so the one
        image with a name nothing reads is a flake build's between its load and its record,
        which `flakes.BUILDING` holds for this whole collection.
        """
        with flakes.BUILDING:
            self._collect_garbage(bodies)

    def _collect_garbage(self, bodies: bool) -> None:
        keep: set[str] = set()
        for container in self.runtime.list(labels.managed_filter()):
            keep.add(container.image_id)
            if labels.FACE_CLOSURE in container.labels:
                keep.add(container.labels[labels.FACE_CLOSURE])
        references = [self.faces.apps_reference(face) for face in self.catalogue.faces.values()]
        for toolbelt in self.catalogue.toolbelts.values():
            lock = self.resolver.read_lock(toolbelt)
            if lock is not None:
                references.append(lock.image)
            references.append(nixery_reference(toolbelt.packages))
            built = flakes.record_of(self.resolver.flakes, toolbelt)
            if built is not None:
                references.append(built.image)
        for reference in references:
            image = self.runtime.image(reference)
            if image is not None:
                keep.add(image.id)
        images = self._collect_body_images(keep) if bodies else 0
        for image in self.runtime.list_images():
            names = image.tags or image.repo_digests
            if (image.id in keep or not names
                    or not all(name.startswith((f"{NIXERY}/", flakes.IMAGE_PREFIX))
                               for name in names)):
                continue
            try:
                for name in names:
                    self.runtime.remove_image(name)
            except ImageInUse:
                continue  # a container outside the daemon's labels still runs it
            images += 1
        if images:
            self.runtime.prune_build_cache()
        closures, store_paths = self.closures.collect(keep)
        self.events.emit("garbage.collected", images=images, closures=closures,
                         store_paths=store_paths)

    def _collect_body_images(self, keep: set[str]) -> int:
        """`collect_garbage`'s bodies: how many images went. One a container outside the
        daemon's labels still runs is left for the next start."""
        bodies = self.catalogue.bodies.values()
        defined = {naming.body_repository(body.id) for body in bodies}
        named = {body.image for body in bodies if not body.builds_from_source and body.image}
        abandoned = [tag for image in self.runtime.list_images() if image.id not in keep
                     for tag in image.tags
                     if tag.startswith(naming.BODY_REPOSITORIES)
                     and tag.rsplit(":", 1)[0] not in defined]
        pulls = self.instances.body_pulls()
        gone: set[str] = set()
        for reference in pulls:
            if reference in named:
                continue
            image = self.runtime.image(reference)
            if image is None:
                gone.add(reference)
            elif image.id not in keep:
                abandoned.append(reference)
        images = 0
        for reference in abandoned:
            try:
                self.runtime.remove_image(reference)
            except ImageInUse:
                continue
            gone.add(reference)
            images += 1
        self.instances.forget_pulls(gone & pulls.keys())
        return images

    def rediscover(self) -> Catalogue:
        with self._lock:
            before = self.catalogue.bodies
            self.catalogue = discover(self.search)
            if self.catalogue.errors:
                for error in self.catalogue.errors:
                    self.events.emit("definition.error", message=error)
            for body_id in sorted(before.keys() - self.catalogue.bodies.keys()):
                self._tell_body_undefined(body_id, before[body_id])
            return self.catalogue

    def _tell_body_undefined(self, body_id: str, body: Body) -> None:
        """A body whose definition went while its tab is open: the tab is told, and stays
        until the user closes it, since no tab closes itself; its sandboxes run on and stay
        listed (`list_items`)."""
        tab = self.intent.body_tab(body_id)
        if tab is None:
            return
        sandboxes = sorted(i.instance_id for i in self.instances.all().values()
                           if i.body == body_id)
        running = (f"Your sandbox {', '.join(sandboxes)} runs on as it is, but cannot be "
                   "rebuilt or restarted" if sandboxes else "You have no sandbox")
        self.events.emit("body.undefined", tab=tab.tab_id, body=body_id, sandboxes=sandboxes,
                         deliver={"content": (
                             f"Your body '{body_id}' is no longer defined: {body.directory} "
                             f"no longer holds its body.toml. {running}. This tab stays "
                             "open until the user closes it; the body comes back if its "
                             "definition does."), "meta": {"from": "daemon"}})

    def definition_roots(self) -> list[Path]:
        """Where definitions are discovered. They are user-owned and agent-editable, so
        a change here is read again while the daemon runs."""
        return [p for p in (*self.search.faces, *self.search.toolbelts, *self.search.bodies)
                if p.is_dir()]

    def list_items(self, kind: str | None = None) -> dict[str, list[Any]]:
        """The layers as the selector shows them, and every definition refused as malformed
        (`definition_errors`, as `status` carries them): a refused layer is in no row, and
        would otherwise be missing without a word. The errors are not by kind, so each answer
        carries them all."""
        return {**self.layer_rows(kind), "definition_errors": list(self.catalogue.errors)}

    def layer_rows(self, kind: str | None = None) -> dict[str, list[dict[str, Any]]]:
        """Each row of layers that loaded, `kind`'s alone when it is given."""
        out: dict[str, list[dict[str, Any]]] = {}
        verdicts = compatibility.evaluate(self.catalogue, self.intent.selection)
        wanted = {"face": "faces", "toolbelt": "toolbelts", "body": "bodies"}
        if kind is not None and kind not in wanted:
            raise SessionError(f"no kind {kind!r}; the kinds are {', '.join(wanted)}")
        rows = wanted.values() if kind is None else [wanted[kind]]
        for row in rows:
            table = getattr(self.catalogue, row)
            out[row] = [self._item_row(row, item_id, item, verdicts[row][item_id])
                        for item_id, item in table.items()]
        if "bodies" in rows:
            out["bodies"] += [self._undefined_body_row(body_id)
                              for body_id in sorted(self._undefined_bodies())]
        return out

    def _undefined_bodies(self) -> set[str]:
        """Bodies no longer defined that a tab or a sandbox is still on."""
        held = {t.body for t in self.intent.tabs.values() if t.body is not None}
        held |= {i.body for i in self.instances.all().values() if i.body is not None}
        return held - self.catalogue.bodies.keys()

    def _undefined_body_row(self, body_id: str) -> dict[str, Any]:
        """Listed while its tab or sandboxes last, so what still runs on it can be seen and
        stopped."""
        tab = self.intent.body_tab(body_id)
        return {
            "id": body_id, "name": body_id,
            "selected": self.intent.selection.body == body_id, "selectable": False,
            "reason": "it is no longer defined", "warning": "", "directory": None,
            "tab": tab.tab_id if tab is not None else None,
            "instances": self._instance_rows(body_id),
        }

    def _instance_rows(self, body_id: str) -> list[dict[str, Any]]:
        return [{"instance": inst.instance_id, "health": inst.health,
                 "reason": inst.reason, "refs": inst.refs}
                for inst in self.instances.all().values() if inst.body == body_id]

    def document_index(self, tab_id: str) -> dict[str, Any]:
        """The router the primer points at — the tab's documents, those
        expected and unwritten, and every layer with its directory and verdict."""
        tab = self.intent.tabs.get(tab_id)
        if tab is None:
            raise SessionError(f"no tab {tab_id}")
        layers = self.layer_rows()
        rows = self._layers_of(layers)
        if tab.body is not None:
            # A body tab has the faces read-only: a face doc it cannot write is not expected
            # of it, and one that is written is still its to read.
            rows = [r for r in rows
                    if r.kind != "faces" or (r.directory / documents.LAYER_DOC).is_file()]
        found = documents.index(self._place(tab).working_copy, self.agents.home(tab_id), rows)
        return {**found, "layers": layers}

    def machine_index(self) -> dict[str, Any]:
        """The janitor's router — its incidents, open and fixed, this
        machine's failure patterns, and every layer."""
        layers = self.layer_rows()
        return {**documents.janitor_index(self.paths.janitor_documents,
                                          self._layers_of(layers)), "layers": layers}

    @staticmethod
    def _layers_of(layers: dict[str, list[dict[str, Any]]]) -> list[documents.Layer]:
        return [documents.Layer(kind, row["id"], Path(row["directory"]))
                for kind, rows in layers.items() for row in rows if row["directory"]]

    def _item_row(self, row: str, item_id: str, item: Any,
                  verdict: compatibility.Verdict) -> dict[str, Any]:
        # A toolbelt is not selected; the one marked is the active sandbox's.
        selected = (self.active_toolbelt() if row == "toolbelts" else self.intent.selection.get(
            {"faces": labels.Kind.FACE, "bodies": labels.Kind.BODY}[row])) == item_id
        entry: dict[str, Any] = {
            "id": item_id, "name": item.name, "selected": selected,
            "selectable": verdict.selectable, "reason": verdict.reason,
            "warning": verdict.warning,
            "directory": str(item.directory) if item.directory else None,
        }
        if row == "bodies":
            tab = self.intent.body_tab(item_id)
            entry["tab"] = tab.tab_id if tab is not None else None
            entry["instances"] = self._instance_rows(item_id)
        if row == "toolbelts":
            entry["capabilities"] = list(item.capabilities)
        if row == "faces":
            entry["requires"] = list(item.requires_toolbelt_capabilities)
        return entry

    # --- selection -------------------------------------------------------------
    def select(self, kind: str, item_id: str, by_tab: str | None = None) -> dict[str, Any]:
        """`by_tab` is the agent tab asking, when an agent does."""
        with self._lock:
            self._may_select(by_tab)
            k = self._kind(kind)
            if item_id not in self._table(k):
                raise SessionError(f"no {kind} named '{item_id}'")
            verdict = compatibility.evaluate(self.catalogue,
                                             self.intent.selection)[self._row(k)][item_id]
            if not verdict.selectable:
                raise NotSelectable(verdict.reason)
            previous, before = self.intent.selection, self.intent.focused_instance
            self.intent.selection = previous.with_(k, item_id)
            self.events.emit("selection.changed", kind=kind, id=item_id, by=by_tab or "user",
                             selection=dataclasses.asdict(self.intent.selection))
            return self._apply(previous, before, by_tab)

    def deselect(self, kind: str, by_tab: str | None = None) -> dict[str, Any]:
        with self._lock:
            self._may_select(by_tab)
            k = self._kind(kind)
            previous, before = self.intent.selection, self.intent.focused_instance
            if previous.get(k) is None:
                return self.status()
            self.intent.selection = previous.without(k)
            self.events.emit("selection.changed", kind=kind, id=None, by=by_tab or "user",
                             selection=dataclasses.asdict(self.intent.selection))
            return self._apply(previous, before, by_tab)

    def active_toolbelt(self) -> str | None:
        """The active sandbox's toolbelt, which the selector shows in place of a toolbelt
        row: None when the face tab has none open."""
        focused = self.intent.focused_instance
        want = self.intent.instances.get(focused) if focused else None
        return want.toolbelt if want is not None else None

    def _kind(self, kind: str) -> labels.Kind:
        k = labels.Kind(kind)
        if k is labels.Kind.TOOLBELT:
            raise SessionError(
                "the toolbelt is not selected: an agent names one when it opens its sandbox "
                "(`sandbox_open`), and changes it with `toolbelt_swap`")
        return k

    def _may_select(self, by_tab: str | None) -> None:
        """Any tab the user works in selects for them, and stays the tab it was; the
        janitor selects nothing."""
        if by_tab is None:
            return
        tab = self.intent.tabs.get(by_tab)
        if tab is None:
            raise SessionError(f"no tab {by_tab}")
        if tab.janitor:
            raise SessionError("the janitor changes no layer: it repairs the machine")

    @staticmethod
    def _row(kind: labels.Kind) -> str:
        return {labels.Kind.FACE: "faces", labels.Kind.TOOLBELT: "toolbelts",
                labels.Kind.BODY: "bodies"}[kind]

    def _table(self, kind: labels.Kind) -> dict[str, Any]:
        return getattr(self.catalogue, self._row(kind))

    # --- applying a selection -----------------------------------------------------------
    def _apply(self, previous: compatibility.Selection, before: str | None,
               by_tab: str | None = None) -> dict[str, Any]:
        """Bring the world to the selection. **A selection starts no sandbox**: a face
        is put on the screen, and a body gets its tab if it has none. The face goes to
        the selected body's tab's sandbox; every other tab keeps its own. `before` is the
        active sandbox under `previous`, taken before the selection moved it."""
        self._apply_face(previous)
        if previous.body != self.intent.selection.body:
            self.ensure_tabs(by="user" if by_tab is None else by_tab)
        self._refocus(before, always_show=True)
        self.store.save(self.intent)
        return self.status()

    def _refocus(self, before: str | None, always_show: bool = False) -> None:
        """The face follows the active sandbox, which is derived: said when it moved.
        The face's `/work` follows the selection even with no sandbox open, so a selection
        shows it either way."""
        focused = self.intent.focused_instance
        if focused != before:
            self.events.emit("focus.changed", instance=focused)
        if focused != before or always_show:
            self._show(focused)

    def _refocus_said(self, before: str | None) -> None:
        """`_refocus` for a tab letting go: `FaceMounts` has said a failed sync, and `status`
        carries it until one succeeds, so the face failing to show what is focused is the
        face's failure and not the tab's. Raised, it would leave a closing tab half closed,
        its agent stopped."""
        try:
            self._refocus(before)
        except FaceMountError:
            pass

    def _apply_face(self, previous: compatibility.Selection) -> None:
        """Bring the nested compositor to the selected face.

        A face that will not start does **not** fail the selection, and that is not
        leniency: the bare host state is the one the user lands in when a face will not
        come up, and it has to be reachable in order to repair the face. So the reason is
        emitted with the failure and carried in `status()`, where `rai status` shows it — it
        is reported, never swallowed.
        """
        selection = self.intent.selection
        if selection.face == previous.face and self._face_desktop_is_up(selection.face):
            return

        face = self.catalogue.faces.get(selection.face) if selection.face else None
        if face is None or face.desktop is None:
            # Deselected, or an editor-only face: there is nothing to nest, and
            # whatever was on the screen is no longer the selection.
            self._face_failure = None
            self.faces.stop()
            return

        if not self.faces.host.available:
            # No host compositor, where `[desktop]` does not apply.
            self._face_failure = None
            self.events.emit("face.desktop.skipped", face=face.id,
                             message="no host compositor, so the face's desktop half does "
                                     "not apply: a face's [desktop] needs a host compositor")
            return

        self._bring_up_face(face)

    def _face_desktop_is_up(self, face_id: str | None) -> bool:
        """Whether the screen already shows the face the selection names.

        ⚠ **Asked of the runtime, never inferred from the selection.** The selection is what
        the user asked for and `faces.current()` is what is actually nested, and after a
        daemon restart those are two different things: the session comes back saying
        `face: minimal` and nothing is on the screen, because a face's container is the
        daemon's to start and nothing started it. Treating the two as one makes picking the
        selected face again do nothing — ignoring the one gesture that repairs it.
        """
        if not self.faces.host.available:
            # No host compositor means no desktop half at all, so there is never one to bring up.
            return True
        running = self.faces.current()
        if face_id is None:
            return running is None
        return running is not None and running.face_id == face_id

    def _bring_up_face(self, face) -> None:
        """Nest the face, and report a refusal rather than raising it.

        The bare host state is the one the user lands in when a face will not come up,
        and it has to stay reachable so the face can be repaired from it."""
        try:
            self.faces.switch(face)
            self._face_failure = None
        except FaceError as exc:
            self._face_failure = str(exc)
            self.events.emit("face.failed", face=face.id, error=str(exc))
            return
        if face.editor is not None:
            self._editor_window_due = face

    def _show(self, instance: str | None) -> None:
        """The face shows `instance`, and a face that has just started opens its editor
        window now: the editor is in the apps closure, which is not in the face's
        `/nix/store` until this sync has put it there."""
        self._open_door()
        self.face_mounts.show(instance)
        face, self._editor_window_due = self._editor_window_due, None
        if face is not None:
            self.faces.open_editor_window(face)

    def _open_door(self) -> None:
        """The active sandbox's ports reach the host. A door that cannot open does
        not fail what moved the face, for `_bring_up_face`'s reason: the reason is said and
        carried in `status`."""
        focused = self.intent.focused_instance
        instance = self.instances.get(focused) if focused is not None else None
        try:
            self.door.show(focused, instance.ports if instance is not None else ())
            self._door_failure = None
        except (DoorError, RuntimeError_) as exc:
            self._door_failure = str(exc)
            self.events.emit("door.failed", instance=focused, error=str(exc))

    def _restore_face_desktop(self) -> None:
        """Put the selected face back on the screen when the daemon starts.

        ⚠ The daemon comes back with the session it saved; the nested compositor does not come
        back with it. Without this, every restart leaves `status` saying a face is selected
        over a screen with no face on it — the selection and the world disagreeing about the
        one thing the user can actually see."""
        selection = self.intent.selection
        if selection.face is None or self._face_desktop_is_up(selection.face):
            return
        face = self.catalogue.faces.get(selection.face)
        if face is None or face.desktop is None:
            return
        self.events.emit("face.restoring", face=face.id,
                         message="the session names this face and nothing is nested")
        self._bring_up_face(face)

    def _release(self, instance_id: str, tab_id: str) -> str | None:
        """The tab lets go of its sandbox, which stops unless another tab still holds it.
        Intent only, under the session lock: the sandbox to
        stop is returned for `_stop_released` to stop once the lock is let go."""
        before = self.intent.focused_instance
        self.intent.drop_ref(instance_id, naming.tab_ref(tab_id))
        self._refocus_said(before)
        want = self.intent.instances.get(instance_id)
        if want is None:
            return None
        if want.referenced():
            self.events.emit("instance.kept", instance=instance_id, refs=want.refs,
                             message="another tab still references this sandbox")
            return None
        self.intent.instances.pop(instance_id, None)
        return instance_id

    def _stop_released(self, instance_id: str | None) -> None:
        """Stops what `_release` let go, on the sandbox's queue and **never under the session
        lock**: the lock guards intent, the queue serialises an instance's containers, and a
        lock held across a queue wait would stall every tab behind one sandbox."""
        if instance_id is None:
            return
        self.queues.run(instance_id, lambda: self.instances.stop(instance_id), "stop",
                        timeout=180)

    # --- sandboxes, opened by agents -------------------------------------------------
    def sandbox_open(self, tab_id: str, toolbelt_id: str) -> None:
        """A tab opens its sandbox — the body on the tab's own working copy, with the
        toolbelt it names — when it needs to run something. At most one per tab, held by the
        tab's reference until it closes. The face tab's is the active sandbox: the one the
        face shows and the only one whose ports reach the host."""
        self._await_own(tab_id)
        with self._lock:
            bring_up = self._claim_sandbox(tab_id, toolbelt_id)
        bring_up()

    def _await_own(self, tab_id: str) -> None:
        with self._lock:
            sandbox = self._place(self._tab(tab_id)).sandbox
        self.await_open(sandbox)

    def await_open(self, instance_id: str) -> None:
        """Returns once `instance_id` is not being opened. Never under the session lock,
        which the open takes to finish."""
        opening = self._opening.get(instance_id)
        if opening is not None and not opening.wait(OPEN_TIMEOUT):
            raise SessionError(f"{instance_id} is still opening after {OPEN_TIMEOUT:.0f} s")

    def opening(self, instance_id: str) -> bool:
        return instance_id in self._opening

    def _claim_sandbox(self, tab_id: str, toolbelt_id: str) -> Callable[[], None]:
        """Under the session lock: the tab holds its sandbox in the intent, so a second open
        is refused from here on. What brings it up is returned, to be called once the lock is
        let go."""
        tab = self._tab(tab_id)
        place = self._place(tab)
        if self._holds(tab_id, place.sandbox):
            raise SessionError(
                f"this tab's sandbox {place.sandbox} is already open, with toolbelt "
                f"'{self.intent.instances[place.sandbox].toolbelt}'. Change its toolbelt "
                "with `toolbelt_swap`.")
        toolbelt = self._toolbelt_for(tab, place, toolbelt_id)
        want = InstanceIntent(
            instance_id=place.sandbox, body=place.body, toolbelt=toolbelt.id,
            working_copy=str(place.working_copy), branch=place.branch)
        self.intent.instances[place.sandbox] = want
        before = self.intent.focused_instance
        ref = naming.tab_ref(tab_id)
        self.intent.add_ref(place.sandbox, ref)
        self._opening[place.sandbox] = threading.Event()
        body = self.catalogue.bodies[place.body] if place.body is not None else None
        return lambda: self._bring_up_sandbox(tab_id, place, body, want, ref, before)

    def _bring_up_sandbox(self, tab_id: str, place: Place, body: Body | None,
                          want: InstanceIntent, ref: str, before: str | None) -> None:
        try:
            try:
                self.queues.run(
                    place.sandbox,
                    lambda: self._create(place.sandbox, body, want, [ref], tab_id),
                    "sandbox-open", timeout=OPEN_TIMEOUT)
            except BaseException:
                # A sandbox that did not come up is not held: the tab may open it again.
                with self._lock:
                    released = self._release(place.sandbox, tab_id)
                self._stop_released(released)
                raise
            with self._lock:
                if not self._holds(tab_id, place.sandbox):
                    # Closed while it opened; the close's stop was queued behind this create.
                    raise SessionError(f"tab {tab_id} was closed while its sandbox opened")
                self._refocus(before)
                self.store.save(self.intent)
                self.events.emit("sandbox.opened", tab=tab_id, instance=place.sandbox,
                                 toolbelt=want.toolbelt)
        finally:
            self._opening.pop(place.sandbox).set()

    def check_toolbelt_swap(self, tab_id: str, toolbelt_id: str) -> bool:
        """What `toolbelt_swap` would refuse, asked before the user is: a permission for a
        swap that cannot happen would waste their answer. False when the sandbox already has
        that toolbelt as it is defined now, so there is nothing to ask."""
        self._await_own(tab_id)
        with self._lock:
            tab = self._tab(tab_id)
            place = self._place(tab)
            if not self._holds(tab_id, place.sandbox):
                raise SessionError(f"this tab has no sandbox open; open {place.sandbox} "
                                   "with `sandbox_open`")
            return not self._runs(place.sandbox, self._toolbelt_for(tab, place, toolbelt_id))

    def toolbelt_swap(self, tab_id: str, toolbelt_id: str) -> None:
        """The toolbelt swapped in place: the body keeps running and the views
        are recreated, which ends whatever ran in the toolbelt's container. The active
        sandbox is the one the user works in, so its swap waits on their permission, asked
        before this is called (`scopes.py`)."""
        self._await_own(tab_id)
        with self._lock:
            tab = self._tab(tab_id)
            place = self._place(tab)
            if not self._holds(tab_id, place.sandbox):
                raise SessionError(f"this tab has no sandbox open; open {place.sandbox} "
                                   "with `sandbox_open`")
            toolbelt = self._toolbelt_for(tab, place, toolbelt_id)
            if self._runs(place.sandbox, toolbelt):
                return
        # Build first: the image is fetched while the old view still serves, and
        # only a fetched toolbelt becomes the sandbox's. The fetch touches no container of the
        # sandbox, so it is off its queue; the intent is written under the lock and never on the
        # queue, since a lock holder (reconcile) waits on the queue.
        self.instances.fetch_toolbelt(toolbelt)
        with self._lock:
            if not self._holds(tab_id, place.sandbox):
                raise SessionError(f"{place.sandbox} was let go while its toolbelt was fetched")
            self.intent.instances[place.sandbox].toolbelt = toolbelt.id
            self.store.save(self.intent)
        self.queues.run(place.sandbox, lambda: self._recreate_view(place.sandbox),
                        "toolbelt-swap", timeout=300)
        with self._lock:
            if self.intent.focused_instance == place.sandbox:
                self._show(place.sandbox)
            self.events.emit("toolbelt.swapped", tab=tab_id, instance=place.sandbox,
                             toolbelt=toolbelt.id)

    def _runs(self, sandbox: str, toolbelt: Toolbelt) -> bool:
        """Whether the sandbox's view is `toolbelt` as defined now. A changed package list is
        a swap to the same toolbelt: the view is recreated on the list's new closure."""
        return (self.intent.instances[sandbox].toolbelt == toolbelt.id
                and self.views.toolbelt_digest_of(sandbox) == toolbelt.package_digest)

    def toolbelts_for(self, tab_id: str) -> dict[str, dict[str, Any]]:
        """Every toolbelt with whether this tab's sandbox may run it, and why not."""
        with self._lock:
            tab = self._tab(tab_id)
            place = self._place(tab)
            body = self.catalogue.bodies.get(place.body) if place.body is not None else None
            face = self._face_judging(tab)
            out = {}
            for tb_id, toolbelt in self.catalogue.toolbelts.items():
                verdict = compatibility.sandbox_toolbelt(body, face, toolbelt)
                out[tb_id] = {"selectable": verdict.selectable, "reason": verdict.reason,
                              "warning": verdict.warning}
            return out

    def _toolbelt_for(self, tab: TabIntent, place: Place, toolbelt_id: str) -> Toolbelt:
        """The toolbelt a sandbox of this place may run, or the reason it may not: judged
        against its body, and against the user's face for the face tab, whose tools the
        face shows."""
        toolbelt = self.catalogue.toolbelts.get(toolbelt_id)
        if toolbelt is None:
            raise SessionError(f"no toolbelt named '{toolbelt_id}'")
        body = self.catalogue.bodies.get(place.body) if place.body is not None else None
        face = self._face_judging(tab)
        verdict = compatibility.sandbox_toolbelt(body, face, toolbelt)
        if not verdict.selectable:
            raise NotSelectable(verdict.reason)
        return toolbelt

    def _face_judging(self, tab: TabIntent) -> Face | None:
        """The selected face, for the tab whose sandbox it is on; None for any other."""
        face_tab = self.intent.face_tab()
        if face_tab is None or face_tab.tab_id != tab.tab_id or not self.intent.selection.face:
            return None
        return self.catalogue.faces.get(self.intent.selection.face)

    def _create(self, instance_id: str, body: Body | None, want: InstanceIntent,
                refs: list[str], tab: str | None = None,
                view_generation: int = 0) -> Instance:
        image = digest = None
        toolbelt = self._defined_toolbelt(instance_id, want)
        # The toolbelt's pull and the body's build share nothing, so neither waits on the other.
        with ThreadPoolExecutor(1, thread_name_prefix="toolbelt-fetch") as pool:
            fetched = pool.submit(self.instances.fetch_toolbelt, toolbelt)
            if body is not None:
                body = self._rooted(body, want.working_copy)
                digest, fresh = self.instances.body_digest(body)
                outcome = self.builds.build(
                    str(body.source_root), digest,
                    lambda: self.instances.build_image(body, digest, fresh))
                if not outcome.succeeded:
                    raise SessionError(
                        f"the body '{body.id}' did not build:\n{outcome.log[-4000:]}")
                image = outcome.image
            fetched.result()
        # Before the view is built, because the snapshot is what creates an absent `hooks`
        # for the view's entrypoint to protect (`git.protected_paths`).
        watch = None
        if git.is_repo(Path(want.working_copy)):
            watch = git.ProtectionWatch(Path(want.working_copy))
            watch.snapshot()
        instance = self.instances.create(
            instance_id=instance_id, body=body, toolbelt=toolbelt,
            working_copy=Path(want.working_copy), branch=want.branch,
            image=image, digest=digest, refs=refs, tab=tab,
            view_generation=view_generation)
        if watch is not None:
            self.instances.protect(instance_id, watch)
        return instance

    def _recreate_view(self, instance_id: str) -> Instance:
        instance = self.instances.get(instance_id)
        if instance is None:
            raise SessionError(f"no running sandbox {instance_id}")
        want = self.intent.instances[instance_id]
        toolbelt = self._defined_toolbelt(instance_id, want)
        self.views.teardown(instance_id)
        instance.toolbelt = want.toolbelt
        self.instances.start_view(instance, toolbelt)
        return instance

    def _defined_toolbelt(self, instance_id: str, want: InstanceIntent) -> Toolbelt:
        """A sandbox runs only with its toolbelt: one whose definition is gone is
        refused, never run as a body with no view."""
        toolbelt = self.catalogue.toolbelts.get(want.toolbelt) if want.toolbelt else None
        if toolbelt is None:
            raise SessionError(
                f"sandbox {instance_id} refers to toolbelt '{want.toolbelt}', which is not "
                "defined. Its containers are left alone; restore the definition, or close "
                "the tab holding it.")
        return toolbelt

    def _face_work(self, instance_id: str | None) -> str | None:
        """The face's `/work`: the active sandbox's working copy, or with none open the one
        its tab works on — the selected body's, or `Paths.work`."""
        if instance_id is None:
            body = (self.catalogue.bodies.get(self.intent.selection.body)
                    if self.intent.selection.body else None)
            return str(self._working_copy(body) if body is not None else self.paths.work)
        instance = self.instances.get(instance_id)
        return instance.working_copy if instance is not None else None

    def body_on_face(self) -> str:
        """The project whose `/work` and `/body` the face holds now (`_face_work`), or
        `naming.WORK` when they are the machine tab's."""
        shown = self.face_mounts.shown
        body = naming.split(shown)[0] if shown is not None else self.intent.selection.body
        return body or naming.WORK

    def _working_copy(self, body: Body) -> Path:
        root = body.source_root
        if root is None:
            raise SessionError(
                f"body '{body.id}' has no directory and no working_copy, so there is "
                "nothing to mount at /work"
            )
        return root

    @staticmethod
    def _rooted(body: Body, working_copy: str) -> Body:
        """The body as one instance builds it: its definition, resolved from that
        instance's own working copy. The build is per copy, and the copy's path is
        its build key.

        Refuses a working copy that is not a directory, because `source_root` would then
        resolve from the definition's directory and build a tree the instance does not
        mount."""
        path = Path(working_copy)
        if not path.is_dir():
            raise SessionError(f"the working copy {path} of body '{body.id}' is not a "
                               "directory, so there is nothing to build it from")
        return dataclasses.replace(body, working_copy=path)

    # --- tabs: where each works, opening and closing -------------------------
    def _tab(self, tab_id: str) -> TabIntent:
        tab = self.intent.tabs.get(tab_id)
        if tab is None:
            raise SessionError(f"tab '{tab_id}' is not open")
        if tab.janitor:
            raise SessionError("the janitor tab is scoped to the machine and opens no "
                               "sandbox")
        return tab

    def session_start(self, tab_id: str) -> str | None:
        """The `SESSION-START.md` at the root of the tab's `/work`, or None while it has
        none, or its body is no longer defined and names no working copy: the one document
        its next conversation starts from."""
        with self._lock:
            tab = self.intent.tabs.get(tab_id)
            if tab is None:
                raise SessionError(f"no tab {tab_id}")
            if tab.body is not None and tab.body not in self.catalogue.bodies:
                return None
            doc = self._place(tab).working_copy / documents.SESSION_START
        return doc.read_text(encoding="utf-8") if doc.is_file() else None

    def working_copy(self, tab_id: str) -> Path | None:
        """A body tab's working copy; None for a tab with no body, whose `/work` holds no
        work of its own."""
        with self._lock:
            tab = self.intent.tabs.get(tab_id)
            if tab is None:
                raise SessionError(f"no tab {tab_id}")
            return None if tab.body is None else self._place(tab).working_copy

    def _place(self, tab: TabIntent) -> Place:
        """Where a tab works, sandbox open or not: a body tab on its body's working copy, the
        machine tab on the no-body `/work`. The sandbox id is its sandbox's whether or
        not it is open."""
        if tab.body is None:
            return Place(naming.WORK, None, self.paths.work, "main")
        body = self.catalogue.bodies.get(tab.body)
        if body is None:
            raise SessionError(f"tab {tab.tab_id} works on body '{tab.body}', which is no "
                               "longer defined")
        working_copy = self._working_copy(body)
        branch = git.current_branch(working_copy) if git.is_repo(working_copy) else "main"
        return Place(naming.instance_id(tab.body, tab.tab_id), tab.body, working_copy, branch)

    def _holds(self, tab_id: str, sandbox: str) -> bool:
        want = self.intent.instances.get(sandbox)
        return want is not None and naming.tab_ref(tab_id) in want.refs

    def _open_sandbox_of(self, tab: TabIntent) -> str | None:
        return None if tab.janitor else self.intent.sandbox_of(tab.tab_id)

    def ensure_tabs(self, by: str = "daemon") -> dict[str, Any]:
        """The tabs that always exist: the machine tab, and the selected body's. None
        opens without a credential, since no agent could start; the terminal says why
        (`rai ai ready`). A crashed tab is still its tab and is reopened, never replaced.
        `by` is who made it needed: "user" for the user's selection or close, "daemon", or
        the tab whose selection it was."""
        with self._lock:
            if not credential.is_set(self.paths.agent_credentials):
                return self.status()
            if self.intent.machine_tab() is None:
                self._open_tab(None, by)
            body = self.intent.selection.body
            if body is not None and self.intent.body_tab(body) is None:
                self._open_tab(body, by)
            return self.status()

    def _open_tab(self, body: str | None, by: str) -> TabIntent:
        """An agent starts even with nothing selected. The bare host state is the one the user
        lands in when a face won't start, a toolbelt closure is malformed, or a body
        definition is wrong, and it must run an agent that can repair all
        three — which is the machine tab."""
        tab = TabIntent(tab_id=self.intent.new_tab_id(), body=body)
        self.intent.tabs[tab.tab_id] = tab
        self.store.save(self.intent)
        self.events.emit("tab.opened", tab=tab.tab_id, body=body, by=by)
        try:
            self._start_agent(tab, resume=False)
        except Exception:
            # A tab whose agent never started is not a tab.
            del self.intent.tabs[tab.tab_id]
            self.store.save(self.intent)
            self.events.emit("tab.closed", tab=tab.tab_id, body=body,
                             reason="agent did not start")
            raise
        return tab

    def open_janitor(self) -> bool:
        """The janitor tab, opened for the first failure it takes. False when it is
        already open — a crashed one reopens on its own path and is not replaced."""
        with self._lock:
            if JANITOR in self.intent.tabs:
                return False
            tab = TabIntent(tab_id=JANITOR)
            self.intent.tabs[JANITOR] = tab
            self.store.save(self.intent)
            self.events.emit("tab.opened", tab=JANITOR, instance=None)
            try:
                self.agents.start(self._agent_spec(tab), fresh_home=True)
            except Exception:
                del self.intent.tabs[JANITOR]
                self.events.emit("tab.closed", tab=JANITOR, reason="agent did not start")
                raise
            finally:
                self.store.save(self.intent)
            return True

    def definitions_root(self) -> Path:
        """The directories the three layers are defined in, which every agent can edit:
        a bare-host agent gets it as `/work` to repair a face, toolbelt or body, and
        a tab's agent at `/definitions` to change its own toolbelt or body."""
        roots = [*self.search.faces, *self.search.toolbelts, *self.search.bodies]
        existing = [r for r in roots if r.is_dir()]
        if not existing:
            raise SessionError(
                "none of the configured search paths exist, so there are no definitions "
                "for a recovery agent to repair. Check RAIGOLMID_FACE_PATH, "
                "RAIGOLMID_TOOLBELT_PATH and RAIGOLMID_BODY_PATH."
            )
        # The common parent of the definition directories — the repository root in the
        # ordinary layout.
        import os
        return Path(os.path.commonpath([str(r) for r in existing]))

    def _start_agent(self, tab: TabIntent, resume: bool) -> str:
        """The agent's ref state is recorded before it starts, so "what did it move" is
        answerable afterwards. This is the whole mitigation for the accepted
        history risk of an agent in the user's working copy, so it happens before the container
        exists. `resume` is
        a reopened tab, whose restored home holds the conversation to continue."""
        spec = self._agent_spec(tab)
        if git.is_repo(spec.working_copy):
            self.events.emit("git.refs_before_agent", tab=tab.tab_id,
                             instance=spec.instance_id or None,
                             refs=git.ref_state(spec.working_copy))
        if resume:
            return self.agents.restart(spec, resume=True)[0]
        return self.agents.start(spec, fresh_home=True)

    def _agent_spec(self, tab: TabIntent) -> AgentSpec:
        """The container a tab's agent runs in: its working copy at `/work`, whether or not
        its sandbox is open — the sandbox is reached through the tab's socket, not mounted.
        The janitor's `/work` is the definitions. Only the machine tab edits faces,
        so a body tab has them read-only."""
        definitions = self.definitions_root()
        repos = self._definition_repos(definitions)
        if tab.janitor:
            return AgentSpec(tab=tab, instance_id="", working_copy=definitions,
                             definitions=definitions, definition_repos=repos)
        place = self._place(tab)
        opened = place.sandbox if self._holds(tab.tab_id, place.sandbox) else ""
        faces = (tuple(f for f in self.search.faces if f.is_dir())
                 if tab.body is not None else ())
        return AgentSpec(tab=tab, instance_id=opened, working_copy=place.working_copy,
                         definitions=definitions, read_only_definitions=faces,
                         definition_repos=repos)

    def _definition_repos(self, definitions: Path) -> tuple[Path, ...]:
        """The definitions root and each layer directory that is a git repository."""
        catalogue = self.catalogue
        candidates = {definitions, *(item.directory for table in (
            catalogue.faces, catalogue.toolbelts, catalogue.bodies) for item in table.values()
            if item.directory is not None)}
        return tuple(sorted(p for p in candidates
                            if (p == definitions or definitions in p.parents) and git.is_repo(p)))

    def restart_agent(self, tab_id: str, resume: bool = True) -> dict[str, Any]:
        """A crashed tab's reopen, the user's Restart, and the janitor's fresh restart."""
        with self._lock:
            tab = self.intent.tabs.get(tab_id)
            if tab is None:
                raise SessionError(f"no tab {tab_id}")
            if tab.status == "paused":
                raise SessionError(f"{tab_id} is paused for the user, frozen where it stood; "
                                   "the machine tab resumes it")
            try:
                container, resumed = self.agents.restart(self._agent_spec(tab), resume=resume)
            finally:
                self.store.save(self.intent)
            return {"tab": tab_id, "container": container, "resumed": resumed}

    def hold(self, tab_id: str, situation: str) -> dict[str, Any]:
        """A managed tab stopped for the user, until their own words in it release it
        (`release`). It is on Remote Control while the user's claude.ai sign-in is set, as
        every tab is then (`remotecontrol.py`)."""
        with self._lock:
            tab = self.intent.tabs.get(tab_id)
            if tab is None:
                raise SessionError(f"no tab {tab_id}")
            tab.held = situation
            self.store.save(self.intent)
        self.events.emit("tab.held", tab=tab_id, body=tab.body, situation=situation)
        return {"tab": tab_id, "held": situation}

    def release(self, tab_id: str) -> None:
        """The user answered in a held tab."""
        with self._lock:
            tab = self.intent.tabs.get(tab_id)
            if tab is None or tab.held is None:
                return
            tab.held = None
            self.store.save(self.intent)
        self.events.emit("tab.released", tab=tab_id, body=tab.body)

    def pause(self, tab_id: str) -> dict[str, Any]:
        """A tab's work frozen where it stands, at the user's word to the machine tab: its
        agent, then its sandbox's toolbelt and body, so nothing of it runs — no turn, no job,
        no load — until `resume` thaws it exactly where it was."""
        with self._lock:
            tab = self._tab(tab_id)
            if tab.status != "running":
                raise SessionError(f"{tab_id} is {tab.status}; only a running tab pauses")
            frozen: list[str] = []
            try:
                self.runtime.pause(naming.agent(tab_id))
                frozen.append(naming.agent(tab_id))
                if (sandbox := self.intent.sandbox_of(tab_id)) is not None:
                    frozen += self.queues.run(sandbox, lambda: self._freeze(sandbox), "pause",
                                              timeout=60)
            except BaseException:
                for name in reversed(frozen):
                    self.runtime.unpause(name)
                raise
            tab.status, tab.paused_at = "paused", time.time()
            self.store.save(self.intent)
        self.events.emit("tab.paused", tab=tab_id, body=tab.body)
        return {"tab": tab_id, "status": "paused", "frozen": frozen}

    def resume(self, tab_id: str) -> dict[str, Any]:
        """A paused tab thawed, its sandbox before its agent, and the user's time for it moved
        on by the pause. A boot ends every container, so a tab paused across one is started
        again on its conversation instead."""
        with self._lock:
            tab = self._tab(tab_id)
            if tab.status != "paused":
                raise SessionError(f"{tab_id} is {tab.status}, not paused")
            if (sandbox := self.intent.sandbox_of(tab_id)) is not None:
                self.queues.run(sandbox, lambda: self._thaw(sandbox), "resume", timeout=60)
            paused_for = time.time() - tab.paused_at
            if tab.until is not None:
                tab.until += paused_for
            tab.paused_at = None
            agent = self.runtime.inspect(naming.agent(tab_id))
            if agent is not None and agent.status in ("paused", "running"):
                if agent.status == "paused":
                    self.runtime.unpause(agent.name)
                tab.status = "running"
                self.store.save(self.intent)
                how = "thawed"
            else:
                tab.status = "starting"
                self.restart_agent(tab_id, resume=True)
                how = "restarted"
        self.events.emit("tab.resumed", tab=tab_id, body=tab.body, how=how,
                         paused_for=round(paused_for))
        return {"tab": tab_id, "status": how, "paused_for": round(paused_for),
                "until": tab.until}

    def _freeze(self, sandbox: str) -> list[str]:
        """The sandbox's running toolbelt and body, frozen; its anchor holds no process."""
        frozen: list[str] = []
        try:
            for name in self._sandbox_parts(sandbox):
                info = self.runtime.inspect(name)
                if info is not None and info.running:
                    self.runtime.pause(name)
                    frozen.append(name)
        except BaseException:
            for name in reversed(frozen):
                self.runtime.unpause(name)
            raise
        return frozen

    def _thaw(self, sandbox: str) -> None:
        for name in reversed(self._sandbox_parts(sandbox)):
            info = self.runtime.inspect(name)
            if info is not None and info.status == "paused":
                self.runtime.unpause(name)

    @staticmethod
    def _sandbox_parts(sandbox: str) -> list[str]:
        """Frozen in this order, thawed in the reverse: the toolbelt runs the body's work."""
        return [naming.view(sandbox), *([naming.body_container(sandbox)]
                                        if naming.has_body(sandbox) else [])]

    def paused_sandbox(self, instance_id: str) -> None:
        """Refuses changing a paused tab's sandbox, which would end the processes the pause
        keeps where they stood."""
        owner = next((t for t in self.intent.tabs.values()
                      if t.status == "paused" and self.intent.sandbox_of(t.tab_id) == instance_id),
                     None)
        if owner is not None:
            raise SessionError(f"{instance_id} is {owner.tab_id}'s, which is paused for the "
                               "user; the machine tab resumes it")

    def context_budget(self, tab_id: str) -> int:
        """The context this tab keeps to now, and the one place that is decided; both numbers
        are the user's settings. The machine tab managing tabs with the user away keeps to its
        own: it wakes once per event, so each wake reads its whole context uncached. Every
        other tab, and the machine tab working with the user, keeps to the agents' budget."""
        held = settings.current(self.paths, self.events)
        tab = self.intent.tabs.get(tab_id)
        if tab is not None and tab.machine and self.intent.hands_off(tab_id):
            return held.machine_budget_tokens
        return held.budget_tokens

    def hand_over(self, tab_id: str, state: str | None) -> None:
        """Where a tab's handover to a fresh conversation stands (`TabIntent.handover`)."""
        with self._lock:
            tab = self.intent.tabs.get(tab_id)
            if tab is None:
                raise SessionError(f"no tab {tab_id}")
            tab.handover = state
            self.store.save(self.intent)

    # --- containers that exit on their own (`supervisor.py`) --------------------------
    def on_exit(self, unit: Unit, container_id: str) -> str:
        """A supervised container's `die`, on `unit.queue`: restarted once, or the janitor's."""
        if unit.kind == labels.Role.AGENT:
            return self.on_agent_exit(unit.name, container_id)
        if unit.kind in SANDBOX_PARTS:
            return self._on_sandbox_exit(unit, container_id)
        if unit.kind in HOST_SURFACES:
            role = labels.Role(unit.kind)
            name = hostsurfaces.CONTAINERS[role]
            return self.supervisor.handle(unit, name, container_id, lambda: (
                hostsurfaces.start_at_rest(self.runtime, self.paths, role),
                self.supervisor.running_id(name))[1])
        # The user's face and the door start and stop under the session lock (`_apply_face`,
        # `_open_door`), so their exit is judged under it too. Nothing holding the lock waits
        # on these units' queues.
        with self._lock:
            if unit.kind == labels.Role.FACE:
                return self.supervisor.handle(unit, naming.face(unit.name), container_id,
                                              lambda: self._restart_face(unit.name))
            if unit.kind == labels.Role.DOOR:
                return self.supervisor.handle(unit, naming.door(), container_id,
                                              self._restart_door)
        raise SessionError(f"{unit.kind} is not a container the daemon keeps running")

    def on_agent_exit(self, tab_id: str, container_id: str) -> str:
        """An agent that exits on its own is a crash, said when it happens, and the tab
        reopens. Under the lock, because every stop and restart of an agent holds it and
        removes or replaces the container before letting go (`Agents.stop`)."""
        with self._lock:
            tab = self.intent.tabs.get(tab_id)
            if tab is None or tab.status != "running":
                return "not_an_exit"
            exit = self.supervisor.exited(Unit(labels.Role.AGENT, tab_id),
                                          naming.agent(tab_id), container_id)
            if exit is None:
                return "not_an_exit"
            if exit.container.exit_code == 0:
                # Claude Code exits 0 only when told to quit (`agent-session.sh` execs it):
                # the user's Ctrl+C twice or `/exit`. That is their act, not a crash, so it spends
                # no restart and calls no janitor; the tab reopens on their conversation.
                self.events.emit("agent.quit", tab=tab_id, container=exit.container.name)
                try:
                    self._restart_or_crash(tab_id, "quit and did not reopen", continues=False)
                finally:
                    self.store.save(self.intent)
                return "quit"
            mark_crashed(self.events, tab_id, tab, self._open_sandbox_of(tab),
                         exit_code=exit.container.exit_code, log=exit.evidence)
            try:
                return self.supervisor.settle(exit, lambda: self._reopen(tab_id))
            finally:
                self.store.save(self.intent)

    def _prune_kept(self) -> None:
        """Said, never raised: the close or crash it follows has already happened."""
        try:
            keep.prune(self.paths, self.events)
        except keep.KeepError as exc:
            self.events.emit("kept.prune_failed", reason=str(exc))

    def _reopen(self, tab_id: str, continues: bool = True, at_start: bool = False) -> str:
        """A crashed tab reopens with its conversation. Returns its new container's id;
        a failure leaves the tab crashed, said, and raises. `--continue` reopens a
        conversation idle, so a turn its session ended under is said as `mid_turn`
        (`limits.py` continues it) — read before the new session's start overwrites it, and
        never for the user's own quit (`continues` false). `at_start`: reopened by the
        daemon's start, which says all its reopens at once (`tabs.reopened`)."""
        tab = self.intent.tabs[tab_id]
        mid_turn = continues and self._mid_turn(tab_id)
        tab.status = "starting"
        try:
            container = self.restart_agent(tab_id, resume=True)["container"]
        except Exception as exc:
            # `Agents.restart` has said it already when the container was what failed.
            if tab.status != "crashed":
                tab.status = "crashed"
                self.events.emit("agent.crashed", tab=tab_id,
                                 instance=self._open_sandbox_of(tab),
                                 message=f"Agent in tab {tab_id} did not reopen: {exc}")
            raise
        self.events.emit("agent.reopened", tab=tab_id, mid_turn=mid_turn, at_start=at_start)
        return container

    def _mid_turn(self, tab_id: str) -> bool:
        """Whether the tab's agent last said it was between a prompt and its answer."""
        return activity.read(self.agents.home(tab_id)).busy

    def _restart_or_crash(self, tab_id: str, failed: str, continues: bool = True,
                          at_start: bool = False) -> None:
        """A reopen with no exit of its own to answer for — the machine shut it down, or its
        container is gone. Its failure goes to the janitor, as a restart's would."""
        try:
            self._reopen(tab_id, continues, at_start)
        except Exception as exc:                       # noqa: BLE001 - said as unfixable
            self.supervisor.unfixable(Unit(labels.Role.AGENT, tab_id), naming.agent(tab_id),
                                      f"Agent in tab {tab_id} {failed}: {exc}")

    def _read_agent_activity(self) -> None:
        """At the start: whether each tab's agent is working, and whether its running
        container's session has come up, as it last said (`activity.py`)."""
        for tab_id, tab in self.intent.tabs.items():
            said = activity.read(self.agents.home(tab_id))
            container = self.runtime.inspect(naming.agent(tab_id))
            running = container is not None and container.running
            tab.busy = running and said.busy
            tab.awaiting_session = running and not container.id.startswith(said.session or "\0")

    def agent_session_started(self, tab_id: str) -> dict[str, Any]:
        """The agent's SessionStart hook: its Claude Code session is up, and hears its
        channel (`channel.py`)."""
        with self._lock:
            tab = self.intent.tabs.get(tab_id)
            if tab is None:
                raise SessionError(f"no tab {tab_id}")
            tab.awaiting_session = False
            self.events.emit("agent.session_started", tab=tab_id)
            return {"tab": tab_id}

    def agent_activity(self, tab_id: str, busy: bool, channel_seq: int | None = None,
                       done: bool = False, error: str | None = None) -> dict[str, Any]:
        """The agent's hooks report a prompt taken and an answer finished. A prompt
        its channel pushed carries the push's `channel_seq`; `done` is a turn that ended with
        nothing asked of the user and nothing on its way to it; `error` is the API error that
        ended one (`limits.py`). A turn ending closes nothing: a tab ends its conversation by
        saying so (`coordinator.end_conversation`).

        A report made while the tab's container is replaced waits on this lock and arrives
        after it: one before the new session's start is the old container's, and is no
        evidence about the new one — taken, it would mark the new one busy and a push the
        killed turn never kept as heard (`channel.py`), so it is said and dropped."""
        with self._lock:
            tab = self.intent.tabs.get(tab_id)
            if tab is None:
                raise SessionError(f"no tab {tab_id}")
            if tab.awaiting_session:
                self.events.emit("agent.activity_stale", tab=tab_id, busy=busy,
                                 channel_seq=channel_seq, error=error)
                return self.status()
            tab.busy = busy
            if not busy:
                with self._face_free:
                    self._face_free.notify_all()
            if busy:
                self.events.emit("agent.busy", tab=tab_id, channel_seq=channel_seq)
            else:
                self.events.emit("agent.idle", tab=tab_id, done=done, error=error)
                self._renew()
            return self.status()

    def _renew(self) -> list[str]:
        """An agent whose container is not what it would be made as now is restarted on its
        conversation once it is idle; the tabs queued. Two things make one out of date: every
        definition repository is protected in every agent, and its binds are made with its
        container, so one made before a repository (or a submodule in one) appeared; and one
        made from another agent image than the current, a newer Claude Code chosen
        (`update_claude_code`). Checked as each turn ends: the turn that made the repository
        ends here, and the definitions watch never hears inside a `.git`. Queued, because the
        ending turn's own hook is the caller, inside a container this may replace."""
        queued = []
        for tab_id, tab in self.intent.tabs.items():
            if tab.busy or tab.status != "running":
                continue
            reason = self._outdated(tab_id)
            if reason is None:
                continue
            self.events.emit("agent.renewing", tab=tab_id, reason=reason)
            self.queues.submit(Unit(labels.Role.AGENT, tab_id).queue,
                               lambda t=tab_id: self._renew_one(t), "renew")
            queued.append(tab_id)
        return queued

    def _outdated(self, tab_id: str) -> str | None:
        """Why this tab's running agent is out of date, or None when it is not."""
        container = self.runtime.inspect(naming.agent(tab_id))
        if container is None or not container.running:
            return None
        # A tab whose body is no longer defined has nothing to be remade from; it was told
        # (`body.undefined`), and asking would fail every tab's turn end with it.
        body = self.intent.tabs[tab_id].body
        if body is not None and body not in self.catalogue.bodies:
            return None
        if (container.labels.get(labels.GIT_PROTECTED)
                != definition_protection(self._agent_spec(self.intent.tabs[tab_id]))):
            return "protection"
        current = self.agents.current_image
        if current is not None and container.image != current:
            return "image"
        return None

    def _renew_one(self, tab_id: str) -> None:
        """Nobody waits on the queued job, so its failure is said here or not at all. A tab
        busy again by now is left to its own turn's end."""
        try:
            with self._lock:
                tab = self.intent.tabs.get(tab_id)
                if tab is not None and not tab.busy and self._outdated(tab_id) is not None:
                    self.restart_agent(tab_id, resume=True)
        except Exception as exc:
            self.events.emit("agent.renew_failed", tab=tab_id,
                             error=f"{type(exc).__name__}: {exc}")

    def update_claude_code(self, pinned: bool = False) -> dict[str, Any]:
        """`rai claude-update`: the agent image moves to the newest Claude Code, or back to
        the release's with `pinned`, and every tab follows it, an idle one now and a working
        one as its turn ends (`_renew`). Built outside the session's lock, since a build takes
        minutes and the tabs go on working meanwhile. A build that fails puts the earlier
        choice back, so the next tab to start is not refused for it. A move to a newer version
        is on trial, going back to the last one that worked if its first session fails
        (`rollback.py`)."""
        containerfile = hostimages.agent(None).containerfile
        newest = None if pinned else claudecode.latest()
        with self._choosing:
            earlier = claudecode.chosen(self.paths.claude_code)
            was = claudecode.on_trial(self.paths.claude_code)
            # An update during a trial goes back, if it fails, to what last worked.
            worked = (was["from"] if was is not None
                      else claudecode.newer_than_pin(self.paths.claude_code, containerfile))
            image = self._choose_claude_code(newest, earlier, was, containerfile)
            version = claudecode.newer_than_pin(self.paths.claude_code, containerfile)
            trial = version is not None and version != worked
            if trial:
                claudecode.choose(self.paths.claude_code, version, containerfile,
                                  trial={"from": worked, "image": image})
        version = version or claudecode.pinned(containerfile)
        self.events.emit("claude_code.chosen", version=version, image=image, trial=trial)
        with self._lock:
            moving = self._renew()
            working = sorted(t for t, tab in self.intent.tabs.items()
                             if tab.busy and self._outdated(t) is not None)
        return {"version": version, "pinned": claudecode.pinned(containerfile),
                "image": image, "moving": moving, "working": working}

    def _choose_claude_code(self, version: str | None, earlier: str | None,
                            trial: dict[str, str | None] | None, containerfile: Path) -> str:
        """`version` recorded and its agent image built; a failed build puts `earlier`, and
        its `trial`, back."""
        claudecode.choose(self.paths.claude_code, version, containerfile)
        try:
            return self.agents.image()
        except Exception:
            claudecode.choose(self.paths.claude_code, earlier, containerfile, trial)
            raise

    def claude_code_proven(self, tab_id: str) -> None:
        """A first turn on the version on trial answered: it stays (`rollback.py`)."""
        containerfile = hostimages.agent(None).containerfile
        with self._choosing:
            if claudecode.on_trial(self.paths.claude_code) is None:
                return
            version = claudecode.chosen(self.paths.claude_code)
            claudecode.choose(self.paths.claude_code, version, containerfile)
        self.events.emit("claude_code.proven", tab=tab_id, version=version)

    def roll_back_claude_code(self, tab_id: str, why: str) -> dict[str, Any] | None:
        """The version on trial failed its first session in `tab_id`: the agent image goes back
        to the version it replaced, every tab follows it as on an update, and the machine tab
        is told. None when no version is on trial."""
        containerfile = hostimages.agent(None).containerfile
        with self._choosing:
            trial = claudecode.on_trial(self.paths.claude_code)
            if trial is None:
                return None
            failed = claudecode.chosen(self.paths.claude_code)
            image = self._choose_claude_code(trial["from"], failed, trial, containerfile)
        version = trial["from"] or claudecode.pinned(containerfile)
        machine = self.intent.machine_tab()
        told = {} if machine is None else {"tab": machine.tab_id, "deliver": {
            "content": f"Claude Code {failed} failed its first session (tab {tab_id}: {why}), "
                       f"so every agent is going back to {version}, the one before it. "
                       "Update again only once a newer release fixes what failed.",
            "meta": {"from": "daemon"}}}
        self.events.emit("claude_code.rolled_back", failed=failed, version=version,
                         image=image, failed_in=tab_id, why=why, **told)
        with self._lock:
            moving = self._renew()
        return {"failed": failed, "version": version, "image": image, "moving": moving}

    def close_tab(self, tab_id: str, why: str | None = None) -> dict[str, Any]:
        """The user closes a tab: its sandbox stops and its home, with the conversation in it,
        is archived. The tabs that always exist open afresh — the machine tab, or the
        selected body's — so closing one is how its context is cleared. With `why`, the
        janitor closes a tab failing in a way no restart or repair recovers; never one the
        machine tab manages, which is the machine tab's to hand on."""
        by = "user" if why is None else "janitor"
        with self._lock:
            tab = self._closable(tab_id)
            if by == "janitor":
                if tab.managed:
                    raise SessionError(f"{tab_id} is managed by the machine tab, which hands "
                                       "it on: `tell` the machine tab instead")
                if not why.strip():
                    raise SessionError("a close needs why: the failure no restart or repair "
                                       "recovered")
            closed, released = self._close(tab)
            ended = self._end_run_if_over()
            self.store.save(self.intent)
            self.events.emit("tab.closed", **closed, by=by,
                             **({} if why is None else {"why": why}))
        self._say_run_ended(ended)
        self._stop_released(released)
        return self.ensure_tabs(by="user" if by == "user" else "daemon")

    def succeed_tab(self, tab_id: str, by: str) -> TabIntent:
        """A fresh conversation is a new tab: this one closes as the user's close does, its
        home archived with its thought doc as that conversation's record, and a new tab on
        the same body takes over its work, the user's handing-over carried (`managed`,
        `stop_when`, `until`). The new tab is in the intent before this one leaves it, so a
        run is never seen to end between them. `by` is who handed the work on: "machine", or
        "self" for a tab that ended its own conversation. A successor whose agent does not
        start is still the work's tab: crashed, and the janitor's as an unfixable restart is,
        while what is on its way to it waits in its channel.

        A sandbox the tab had open is the successor's from the start, with the same toolbelt:
        the work's sandbox stays open across the hand-on, so the face's `/body` is gone only
        while the old one stops and the new one starts, not until the new agent first needs
        to run something."""
        with self._lock:
            tab = self._closable(tab_id)
            if tab.held is not None:
                raise SessionError(f"{tab_id} is held for the user; theirs until they answer")
            successor = TabIntent(tab_id=self.intent.new_tab_id(), body=tab.body,
                                  managed=tab.managed, stop_when=tab.stop_when,
                                  until=tab.until, continues=tab_id)
            self.intent.tabs[successor.tab_id] = successor
            if successor.managed and self.intent.run is not None:
                self.intent.run.tabs.setdefault(successor.tab_id, successor.body)
            held = self.intent.sandbox_of(tab_id)
            toolbelt = self.intent.instances[held].toolbelt if held is not None else None
            closed, released = self._close(tab, successor=successor.tab_id)
            bring_up = None
            if toolbelt is not None:
                try:
                    bring_up = self._claim_sandbox(successor.tab_id, toolbelt)
                except SessionError as exc:
                    # Its own `sandbox_open` meets the same refusal, so the agent is told then.
                    self.events.emit("sandbox.carry_failed", tab=successor.tab_id,
                                     continues=tab_id, toolbelt=toolbelt, error=str(exc))
            self.store.save(self.intent)
            self.events.emit("tab.closed", **closed, reason="continued",
                             continued_by=successor.tab_id, by=by)
            self.events.emit("tab.opened", tab=successor.tab_id, body=tab.body, by=by,
                             continues=tab_id)
            if successor.managed:
                self.events.emit("tab.managed", tab=successor.tab_id, body=tab.body, on=True,
                                 why="continued", stop_when=successor.stop_when,
                                 until=successor.until)
            try:
                self._start_agent(successor, resume=False)
            except Exception as exc:                   # noqa: BLE001 - said as unfixable
                mark_crashed(self.events, successor.tab_id, successor, None, error=str(exc))
                self.supervisor.unfixable(
                    Unit(labels.Role.AGENT, successor.tab_id), naming.agent(successor.tab_id),
                    f"Agent in tab {successor.tab_id}, taking over {tab_id}'s work, did not "
                    f"start: {exc}")
            finally:
                self.store.save(self.intent)
        self._stop_released(released)
        if bring_up is not None:
            # Off the caller's thread: the coordinator hands the successor its first message
            # once this returns, and a body's start can take minutes.
            threading.Thread(target=self._carry_sandbox,
                             args=(bring_up, successor.tab_id, tab_id, toolbelt),
                             name=f"carry-{successor.tab_id}", daemon=True).start()
        return successor

    def _carry_sandbox(self, bring_up: Callable[[], None], tab_id: str, continues: str,
                       toolbelt: str) -> None:
        try:
            bring_up()
        except Exception as exc:                       # noqa: BLE001 - said, and the tab opens it
            # The hand-on is done whether or not the sandbox came up: the successor's own
            # `sandbox_open` builds it again and meets whatever stopped this one.
            self.events.emit("sandbox.carry_failed", tab=tab_id, continues=continues,
                             toolbelt=toolbelt, error=str(exc))

    def _closable(self, tab_id: str) -> TabIntent:
        tab = self.intent.tabs.get(tab_id)
        if tab is None:
            raise SessionError(f"no tab {tab_id}")
        if tab.janitor:
            raise SessionError("the janitor tab is the daemon's and is never closed; "
                               "`rai ai restart janitor` reopens it")
        return tab

    def _close(self, tab: TabIntent, successor: str | None = None
               ) -> tuple[dict[str, Any], str | None]:
        """Under the lock: the tab's agent stopped, its home archived, its jobs ended with it
        (told to `successor`, the tab taking its work over), its sandbox released and the tab
        gone from the intent. What `tab.closed` says, and the released sandbox for
        `_stop_released` once the lock is let go."""
        try:
            self.agents.stop(tab.tab_id)
        except AgentError as exc:
            self.events.emit("agent.stop_failed", tab=tab.tab_id, reason=str(exc))
        archive = None
        try:
            archive = self.agents.archive_home(tab.tab_id, {"tab": tab.tab_id,
                                                            "body": tab.body})
        except AgentError as exc:
            self.events.emit("agent.home_archive_failed", tab=tab.tab_id, reason=str(exc))
        self._prune_kept()
        self.jobs.close(tab.tab_id, successor)
        held = self.intent.sandbox_of(tab.tab_id)
        released = None
        if held is not None:
            # While the tab is still the face tab, so the face is seen to leave its sandbox.
            released = self._release(held, tab.tab_id)
        before = self.intent.focused_instance
        del self.intent.tabs[tab.tab_id]
        # The face tab may be another of the body's tabs now, and the active sandbox its.
        self._refocus_said(before)
        return {"tab": tab.tab_id, "body": tab.body, "instance": held,
                "archive": archive}, released

    # --- rebuilds ----------------------------------------------------
    def rebuild_body(self, instance_id: str, why: str) -> RebuildReport:
        """`why` is what asked for it, as the history says it: "your request", "a
        watched file", or a tab's request."""
        self.paused_sandbox(instance_id)
        report = self._rebuild(instance_id)
        self.events.emit("rebuild.finished", instance=instance_id, why=why,
                         report=report.to_dict())
        return report

    def _rebuild(self, instance_id: str) -> RebuildReport:
        """Returns exactly one of `rebuilt`, `already_current` or `build_failed`. It never
        reports success without a completed swap."""
        instance = self.instances.get(instance_id)
        if instance is None:
            raise SessionError(f"no running sandbox {instance_id}")
        if instance.body is None:
            raise SessionError(f"{instance_id} has no body to rebuild")
        body = self.catalogue.bodies.get(instance.body)
        if body is None:
            raise SessionError(f"body '{instance.body}' is no longer defined")
        body = self._rooted(body, instance.working_copy)

        digest, fresh = self.instances.body_digest(body)
        if digest == instance.definition_digest:
            return RebuildReport(result="already_current", instance=instance_id,
                                 digest=digest)

        started = time.monotonic()
        try:
            outcome: BuildOutcome = self.builds.build(
                str(body.source_root), digest,
                lambda: self.instances.build_image(body, digest, fresh), timeout=3600)
        except Superseded as exc:
            return RebuildReport(result="already_current", instance=instance_id,
                                 digest=digest, reason=str(exc))
        if not outcome.succeeded:
            return RebuildReport(result="build_failed", instance=instance_id,
                                 digest=digest, log=outcome.log,
                                 seconds=time.monotonic() - started)

        def swap() -> tuple[RebuildResult, str]:
            # Read in the sandbox's queue: a toolbelt swap queued before this one has
            # changed the toolbelt and the view by the time it runs.
            current = self.instances.get(instance_id)
            if current is None:
                raise SessionError(f"{instance_id} closed before its rebuild could swap in")
            toolbelt = (self.catalogue.toolbelts.get(current.toolbelt)
                        if current.toolbelt else None)
            return self.instances.swap(current, body, toolbelt, outcome.image, digest)

        result, reason = self.queues.run(instance_id, swap, "swap", timeout=900)
        with self._lock:
            if self.intent.focused_instance == instance_id:
                # The definition may have changed the body's ports.
                self._open_door()
        return RebuildReport(result=result, instance=instance_id, digest=digest,
                             seconds=time.monotonic() - started, reason=reason)

    def watched_paths(self) -> dict[str, list[Path]]:
        out: dict[str, list[Path]] = {}
        for instance in self.instances.all().values():
            body = self.catalogue.bodies.get(instance.body)
            # A working copy already gone has nothing left to watch.
            if body is None or not body.watch or not Path(instance.working_copy).is_dir():
                continue
            out[instance.instance_id] = self._rooted(
                body, instance.working_copy).all_watched_files()
        return out

    def on_watched_change(self, instance_id: str) -> None:
        """A file-watch trigger. Debounced, so a multi-file save produces one build."""
        self.debouncer.trigger(instance_id, lambda: self._watched_rebuild(instance_id))

    def _watched_rebuild(self, instance_id: str) -> None:
        """No caller waits on a watched file's rebuild, so its end is said as an event: a
        refusal as one, and any other failure as the watch's, for the janitor."""
        why = "a watched file"
        try:
            self.rebuild_body(instance_id, why)
        except SessionError as exc:
            self.events.emit("rebuild.refused", instance=instance_id, why=why,
                             error=str(exc))
        except Exception as exc:                       # noqa: BLE001 - said, for the janitor
            self.events.emit("watch.failed", instance=instance_id,
                             error=f"{type(exc).__name__}: {exc}",
                             traceback=traceback.format_exc()[-4000:])

    # --- running things ---------------------------------------------------------------
    def open_launcher(self, instance_id: str) -> socket.socket:
        """A connection to `instance_id`'s launcher, for a caller that names the sandbox and
        is handed the pipe (`api.Handoff`). Any sandbox, not only the focused one: a face
        works with every body."""
        self.await_open(instance_id)
        if self.instances.get(instance_id) is None:
            raise SessionError(f"no running sandbox {instance_id}; running: "
                               f"{', '.join(sorted(self.instances.all())) or 'none'}")
        try:
            return self.views.client(instance_id).connect(timeout=None)
        except LauncherUnreachable as exc:
            raise SessionError(f"{instance_id}'s toolbelt does not answer: {exc}") from exc

    def exec(self, instance_id: str, cmd: list[str], cwd: str = "/work",
             timeout: float = 300.0) -> dict[str, Any]:
        """Reads do not queue behind writes, so this runs directly."""
        self.await_open(instance_id)
        instance = self.instances.get(instance_id)
        if instance is None:
            raise SessionError(f"no running sandbox {instance_id}")
        if self.views.get(instance_id) is None:
            # Commands run in the toolbelt's container, never in the body, whose image is what
            # deploys and carries no tools.
            raise SessionError(
                f"{instance_id}'s toolbelt container is not running, so there is nowhere "
                f"to run {cmd[0]!r}")
        try:
            output = self.views.client(instance_id).exec(cmd, cwd=cwd, timeout=timeout)
        except LauncherOutputHeld as exc:
            raise SessionError(str(exc)) from exc
        except LauncherError as exc:
            # A command that ends without an exit code says nothing about *why*. The two
            # cases behave identically here and need opposite investigations: the launcher
            # died, or it is alive and one request's handler failed. It is asked.
            raise SessionError(
                f"{exc}{self.views.launcher_state(instance_id)}"
                f"{self._recent_view_events(instance_id)}") from exc
        return {"exit_code": output.exit_code, "stdout": output.stdout,
                "stderr": output.stderr, "through": "session-view"}

    def search_packages(self, query: str, limit: int = 20) -> list[str]:
        return self.index.search(query, limit)

    def history(self, instance_id: str, n: int = 50) -> list[dict[str, Any]]:
        """A sandbox's lifecycle and its body's builds. A sandbox id names its body, and the
        body's working copy is what its builds are keyed by; a body no longer defined, or
        with no directory, has no copy built, so only the sandbox's own events are read."""
        body_id, _ = naming.split(instance_id)
        body = self.catalogue.bodies.get(body_id) if body_id is not None else None
        root = body.source_root if body is not None else None
        copy = str(root) if root is not None else None
        return [json.loads(e.to_json()) for e in self.events.history(instance_id, n, copy)]

    def tab_history(self, tab_id: str, n: int = 50) -> list[dict[str, Any]]:
        """A tab's sandbox's history, open or not: a sandbox that failed to open is released,
        and its failed build is what the tab most needs to read."""
        with self._lock:
            sandbox = self._place(self._tab(tab_id)).sandbox
        return self.history(sandbox, n)

    def _on_sandbox_exit(self, unit: Unit, container_id: str) -> str:
        """A sandbox's body, view or anchor that exits on its own.

        On the sandbox's queue and never under the session lock: every lock-holding caller
        waits on a queue, so a queue job waiting on the lock is a lock-order inversion. The
        queue is also what serialises this with the sandbox's own swaps and stops.

        A body or view with no running anchor did not exit on its own: they share its PID
        namespace, which the kernel empties when the anchor's init exits, and the anchor's
        restart is theirs."""
        instance_id = unit.name
        if unit.kind != labels.Role.ANCHOR:
            anchor = self.anchors.get(instance_id)
            if anchor is None or not anchor.running:
                return "anchor"
        if unit.kind == labels.Role.BODY:
            return self.supervisor.handle(unit, naming.body_container(instance_id),
                                          container_id, lambda: self._restart_body(instance_id))
        if unit.kind == labels.Role.VIEW:
            return self.supervisor.handle(unit, naming.view(instance_id), container_id,
                                          lambda: self._restart_view(instance_id))
        return self.supervisor.handle(unit, naming.anchor(instance_id), container_id,
                                      lambda: self._restart_anchor(instance_id))

    def _held_on_its_anchor(self, instance_id: str) -> Instance | None:
        """The running sandbox a body or view comes back in: still held, and on a running
        anchor. An anchor's exit takes its body and view with it, and its restart is what
        brings them back."""
        instance = self.instances.get(instance_id)
        want = self.intent.instances.get(instance_id)
        anchor = self.anchors.get(instance_id)
        if (instance is None or want is None or not want.referenced()
                or anchor is None or not anchor.running):
            return None
        return instance

    def _restart_body(self, instance_id: str) -> str | None:
        instance = self._held_on_its_anchor(instance_id)
        if instance is None:
            return None
        self.events.emit("view.restart_pending", instance=instance_id,
                         reason="the body exited on its own")
        self._replace_body(instance, "recovered after the body exited")
        return self.supervisor.running_id(naming.body_container(instance_id))

    def _restart_view(self, instance_id: str) -> str | None:
        if self._held_on_its_anchor(instance_id) is None:
            return None
        self._recreate_view(instance_id)
        return self.supervisor.running_id(naming.view(instance_id))

    def _restart_anchor(self, instance_id: str) -> str | None:
        want = self.intent.instances.get(instance_id)
        if want is None or not want.referenced():
            return None
        self._recreate_from_intent(instance_id)
        return self.supervisor.running_id(naming.anchor(instance_id))

    def _restart_face(self, face_id: str) -> str | None:
        """The user's face again, if it is still the selected one. Under the session lock."""
        face = self.catalogue.faces.get(face_id)
        if (self.intent.selection.face != face_id or face is None or face.desktop is None
                or not self.faces.host.available):
            return None
        try:
            state = self.faces.switch(face)
        except FaceError as exc:
            self._face_failure = str(exc)
            raise
        self._face_failure = None
        started = self.supervisor.running_id(state.container)
        if face.editor is not None:
            self._editor_window_due = face
        try:
            self._show(self.intent.focused_instance)
        except FaceMountError:
            # `FaceMounts` has said it, and `status` carries it until a sync succeeds: the
            # face is up, showing nothing, which is the face's failure and not its restart's.
            pass
        return started

    def face_windows(self, tab_id: str) -> list[dict[str, Any]]:
        """The windows open on the user's face, for the machine tab to judge whether a restart
        would lose anything of theirs."""
        self._machine_only(tab_id, "reads the face's windows")
        try:
            return [{k: w[k] for k in ("app", "title", "command")} for w in self.faces.windows()]
        except FaceError as exc:
            raise SessionError(str(exc)) from exc

    def restart_face(self, tab_id: str) -> dict[str, Any]:
        """The user's face started again on its definition as it is now, once they are away
        from the keyboard, with the windows they had open opened again; it answers with the
        windows open once that is done, as `Faces.reopen` reads them. A face that is not up
        (its container gone, or its compositor not listening) is started from nothing: no
        window of it can be read, so none is opened again, and `was_up` says so."""
        self._machine_only(tab_id, "restarts the face")
        face_id = self.intent.selection.face
        if face_id is None:
            raise SessionError("no face is selected, so there is none to restart")
        was_up = self.faces.up()
        try:
            open_ = self.faces.windows() if was_up else []
            self.presence.wait_until_away(INPUT_PATIENCE)
        except PresenceError as exc:
            raise SessionError(f"not restarted: {exc}. Try again when the user has stepped "
                               "away") from exc
        except FaceError as exc:
            raise SessionError(str(exc)) from exc
        if was_up:
            self.faces.close_windows()
        with self._lock:
            if self._restart_face(face_id) is None:
                raise SessionError(f"face '{face_id}' is no longer the selected one, or has no "
                                   "desktop to restart")
        after = self.faces.reopen(open_)
        self.events.emit("face.restarted", face=face_id, by=tab_id,
                         reopened=len(after["reopened"]), missing=len(after["missing"]))
        return {"restarted": face_id,
                "was_up": was_up,
                "open": after["open"],
                "reopened": [shlex.join(c) for c in after["reopened"]],
                "missing": [shlex.join(c) for c in after["missing"]]}

    def _machine_only(self, tab_id: str, what: str) -> None:
        tab = self.intent.tabs.get(tab_id)
        if tab is None or not tab.machine:
            raise SessionError(f"only the machine tab {what}; message it (`to` \"machine\") "
                               "instead")

    def _restart_door(self) -> str | None:
        """The active sandbox's ports again, if it still has any. Under the session lock."""
        focused = self.intent.focused_instance
        instance = self.instances.get(focused) if focused is not None else None
        if instance is None or not instance.ports:
            return None
        try:
            self.door.show(focused, instance.ports)
        except (DoorError, RuntimeError_) as exc:
            self._door_failure = str(exc)
            raise
        self._door_failure = None
        return self.supervisor.running_id(naming.door())

    def _replace_body(self, instance: Instance, reason: str) -> None:
        """The body swap, with the image the body already has (`Instances.replace_body`).
        Never a restart in place, which leaves a view over a body whose mounts the design
        does not account for. On the instance's queue."""
        instance_id = instance.instance_id
        if instance.body is None:
            raise SessionError(f"{instance_id} has no body to restart")
        body = self.catalogue.bodies.get(instance.body)
        if body is None:
            raise SessionError(f"body '{instance.body}' is no longer defined")
        toolbelt = (self.catalogue.toolbelts.get(instance.toolbelt)
                    if instance.toolbelt else None)
        self.instances.replace_body(instance, body, toolbelt, instance.image or "",
                                    instance.definition_digest)
        self.events.emit("view.restarted", instance=instance_id,
                         generation=instance.view_generation, reason=reason)

    def restart_body(self, instance_id: str) -> dict[str, Any]:
        """The body started again from the image it runs, without a build, so an
        agent can close its own loop (`rebuild_body` is the one that builds)."""
        self.await_open(instance_id)
        instance = self.instances.get(instance_id)
        if instance is None:
            raise SessionError(f"no running sandbox {instance_id}")
        self.queues.run(instance_id,
                        lambda: self._replace_body(instance, "restarted on request"),
                        "restart-body", timeout=300)
        return {"instance": instance_id, "result": "restarted"}

    def show_file(self, instance_id: str, path: str, line: int = 1) -> dict[str, Any]:
        """A file shown to the user in the face's editor. The face shows the
        focused sandbox alone, and its `/work` is that sandbox's, so any other
        sandbox is refused rather than having a path open some other copy."""
        focused = self.intent.focused_instance
        if instance_id != focused:
            raise SessionError(
                f"{instance_id} is not the sandbox on the face "
                f"({focused or 'nothing'} is), so the face cannot show its files")
        if not path.startswith("/work/") or "\n" in path:
            raise SessionError(f"{path!r} is not a file under /work, where the face sees it")
        if line < 1:
            raise SessionError(f"line {line}: lines count from 1")
        face_id = self.intent.selection.face
        if face_id is None or face_id not in self.catalogue.faces:
            raise SessionError("no face is selected, so there is no editor to show it in")
        self.faces.show_file(self.catalogue.faces[face_id], path, line)
        return {"shown": path, "line": line}

    def show_url(self, instance_id: str | None, url: str) -> dict[str, Any]:
        """A page shown in the face's browser, by any tab. The face
        is not in the sandbox's network namespace, so its `localhost` is its own. A local URL
        is the asking tab's sandbox's page, reached at that sandbox's name on the machine's
        network (`naming.host`): any port its body or toolbelt listens on, focused or
        not. `instance_id` is the asking tab's sandbox, None for none."""
        from urllib.parse import urlsplit

        face_id = self.intent.selection.face
        if face_id is None or face_id not in self.catalogue.faces:
            raise SessionError("no face is selected, so there is no browser to show it in")
        parts = urlsplit(url)
        if parts.hostname in ("localhost", "127.0.0.1", "0.0.0.0"):
            if instance_id is None:
                raise SessionError("a localhost page is a sandbox's, and you have no sandbox "
                                   "open: open one with `sandbox_open` and serve it there")
            host = naming.host(instance_id)
            netloc = f"{host}:{parts.port}" if parts.port else host
            url = parts._replace(netloc=netloc).geturl()
        self.faces.show_url(self.catalogue.faces[face_id], url)
        return {"shown": url}

    def set_face_driving(self, allowed: bool) -> dict[str, Any]:
        """The user's switch in the drawer: whether an agent may drive the face on their screen."""
        with self._lock:
            self.intent.face_driving = bool(allowed)
            self.store.save(self.intent)
        if not allowed:
            # No agent drives it from here on, so none is holding it for its turn.
            with self._face_free:
                self._driver = None
                self._face_free.notify_all()
        self.events.emit("face.driving", allowed=bool(allowed))
        return {"face_driving": bool(allowed)}

    def manage(self, tab_id: str, on: bool, stop_when: str | None = None,
               until: float | None = None, why: str | None = None) -> dict[str, Any]:
        """A body tab handed to the machine tab to coordinate, with where it stops for the
        user and when their time for it runs out, or given back (`why` "time" when that is
        the reason). The first tab handed over starts a run; the last given back ends it."""
        with self._lock:
            tab = self.intent.tabs.get(tab_id)
            if tab is None:
                raise SessionError(f"no tab {tab_id}")
            if tab.body is None:
                raise SessionError(f"{tab_id} is not a body tab; only body tabs are managed")
            changed = tab.managed != bool(on)
            tab.managed = bool(on)
            if on:
                tab.stop_when = stop_when or tab.stop_when
                tab.until = until or tab.until
                if self.intent.run is None:
                    self.intent.run = Run(started=time.time())
                # A tab handed over before the machine tab reports joins the same run.
                self.intent.run.ended = self.intent.run.asked = None
                self.intent.run.tabs.setdefault(tab_id, tab.body)
            else:
                # A handover and a hold are the machine tab's, ended with its hold on the tab.
                tab.handover = tab.stop_when = tab.held = tab.until = None
            ended = self._end_run_if_over()
            self.store.save(self.intent)
        if changed:
            self.events.emit("tab.managed", tab=tab_id, body=tab.body, on=bool(on), why=why,
                             stop_when=tab.stop_when, until=tab.until)
        self._say_run_ended(ended)
        return {"tab": tab_id, "managed": bool(on)}

    def _end_run_if_over(self) -> Run | None:
        """Under the lock: the run, ended now, when no tab is managed any more."""
        run = self.intent.run
        if run is None or run.ended is not None or self.managed_tabs():
            return None
        run.ended = time.time()
        return run

    def report_asked(self) -> None:
        """The machine tab has heard the request for the run's report."""
        with self._lock:
            run = self.intent.run
            if run is None or run.ended is None or run.asked is not None:
                return
            run.asked = time.time()
            self.store.save(self.intent)

    def _say_run_ended(self, run: Run | None) -> None:
        if run is not None:
            self.events.emit("run.ended", started=run.started, ended=run.ended)

    def _file_stretch(self, run: Run, stretch: int, record: list[str]) -> dict[str, str | None]:
        """Under the lock: the current stretch's records kept under `Paths.runs` — the machine
        tab's (`documents.RUN_RECORD` in its `/work`, moved so the next stretch keeps its own)
        and the daemon's, in the history's words."""
        name = _run_name(run)
        self.paths.runs.mkdir(parents=True, exist_ok=True)
        daemon = self.paths.runs / f"{name}-daemon-{stretch:02d}.md"
        daemon.write_text(f"# The daemon's record of the run, stretch {stretch}, "
                          f"{_span(run.since or run.started, time.time())}\n\n"
                          + "".join(f"{line}\n" for line in record), encoding="utf-8")
        mine = self.paths.work / documents.RUN_RECORD
        kept = None
        if mine.is_file():
            kept = self.paths.runs / f"{name}-record-{stretch:02d}.md"
            os.replace(mine, kept)
        return {"record": run_id(kept) if kept else None, "daemon_record": run_id(daemon)}

    def checkpoint_run(self, machine_tab: str, report: str, record: list[str],
                       read_at: float) -> dict[str, Any]:
        """The outgoing machine tab's progress report on its stretch of the run, filed with
        that stretch's records; the next stretch starts at `read_at`, when the daemon's record
        was read, so an event is in one stretch or both, never neither."""
        if not report.strip():
            raise SessionError("a progress report needs words: what each tab did in this "
                               "stretch and where it stands")
        with self._lock:
            run = self.intent.run
            if run is None:
                raise SessionError("there is no run to report on: one starts when the user "
                                   "hands you a tab")
            stretch = run.checkpoints + 1
            self.paths.runs.mkdir(parents=True, exist_ok=True)
            path = self.progress_report(run, stretch)
            path.write_text(f"# The run's progress, stretch {stretch}, "
                            f"{_span(run.since or run.started, time.time())}\n\n"
                            f"{report.strip()}\n", encoding="utf-8")
            filed = self._file_stretch(run, stretch, record)
            run.checkpoints, run.since = stretch, read_at
            self.store.save(self.intent)
        self.events.emit("run.checkpoint", tab=machine_tab, started=run.started,
                         stretch=stretch, report=path.name)
        return {"report": run_id(path), **filed}

    def progress_report(self, run: Run, stretch: int) -> Path:
        """Where a stretch's progress report is filed."""
        return self.paths.runs / f"{_run_name(run)}-progress-{stretch:02d}.md"

    def report_run(self, machine_tab: str, report: str, record: list[str]) -> dict[str, Any]:
        """The machine tab's report on the run that is over, kept under `Paths.runs` beside
        the last stretch's records (`_file_stretch`) and the progress reports of the stretches
        before it. The run is over once reported."""
        if not report.strip():
            raise SessionError("a report needs words: what each tab did and where it stands")
        with self._lock:
            run = self.intent.run
            if run is None:
                raise SessionError("there is no run to report on: one starts when the user "
                                   "hands you a tab")
            if run.ended is None:
                raise SessionError(
                    f"the run is not over: you still manage {', '.join(sorted(self.managed_tabs()))}"
                    "; give each back with `manage` (`on` false) first")
            if run.asked is None:
                raise SessionError(
                    "the daemon's request for the report, with its own record of the run, "
                    "reaches you when this turn ends: end your turn and write the report then")
            self.paths.runs.mkdir(parents=True, exist_ok=True)
            path = self.paths.runs / f"{_run_name(run)}.md"
            path.write_text(f"# The run from {_span(run.started, run.ended)}\n\n"
                            f"{report.strip()}\n", encoding="utf-8")
            filed = self._file_stretch(run, run.checkpoints + 1, record)
            self.intent.run = None
            self.store.save(self.intent)
        self.events.emit("run.reported", tab=machine_tab, started=run.started, ended=run.ended,
                         report=path.name)
        return {"report": run_id(path), **filed, "status": "reported",
                "next": "The user reads it in the catalog, under Documents, Runs; any tab "
                        "reads it with `document`."}

    def _recover_run_tabs(self) -> None:
        """Every tab the event log still shows managed in the run joins `Run.tabs`: an
        intent.json written without that field carries its run on with them."""
        run = self.intent.run
        if run is None:
            return
        before = dict(run.tabs)
        for event in self.events.read():
            if event.type == "tab.managed" and event.data["on"] and event.ts >= run.started:
                run.tabs.setdefault(event.tab, event.data["body"])
        if run.tabs != before:
            self.store.save(self.intent)

    def managed_tabs(self) -> set[str]:
        return {t.tab_id for t in self.intent.tabs.values() if t.managed}

    def _machine_tab(self, tab_id: str, does: str = "tries a face off the user's screen") -> None:
        tab = self.intent.tabs.get(tab_id)
        if tab is None:
            raise SessionError(f"no tab {tab_id}")
        if not tab.machine:
            raise SessionError(f"only the machine tab {does}, as only it works on the "
                               "layers; message it (`to` \"machine\") for a change")

    def seed_face_settings(self, tab_id: str, face_id: str,
                           source_id: str) -> dict[str, Any]:
        """The machine tab starts a face's app settings from another face's,
        replacing its own. Refused for the face on the user's screen, whose apps hold them."""
        self._machine_tab(tab_id, "seeds a face's app settings")
        for fid in (face_id, source_id):
            if fid not in self.catalogue.faces:
                raise SessionError(f"no face {fid!r}: {', '.join(sorted(self.catalogue.faces))}")
        if face_id == source_id:
            raise SessionError(f"face {face_id!r} cannot be seeded from itself")
        current = self.faces.current()
        if current is not None and current.face_id == face_id:
            raise SessionError(f"face {face_id!r} is on the user's screen and its apps hold its "
                               "settings; seed it while another face is shown")
        try:
            self.faces.seed_settings(face_id, source_id)
        except FaceError as exc:
            raise SessionError(str(exc)) from exc
        return {"face": face_id, "seeded_from": source_id}

    def try_face(self, tab_id: str, face_id: str) -> dict[str, Any]:
        """The machine tab runs a face off the user's screen, as its definition is on
        disk now, and drives it with `face_input` and `screenshot` given `trial`. One trial at
        a time, replacing any before it; one that does not come up is removed, not left half
        made."""
        self._machine_tab(tab_id)
        face = self.catalogue.faces.get(face_id)
        if face is None:
            raise SessionError(f"no face {face_id!r}: {', '.join(sorted(self.catalogue.faces))}")
        with self._trial_lock:
            try:
                state = self.faces.start_trial(face)
                self.face_mounts.stock_trial(self.runtime.inspect(state.container))
                self.faces.ready_trial(face)
            except (FaceError, FaceMountError, RuntimeError_) as exc:
                self.faces.stop_trial()
                raise SessionError(f"face {face_id!r} did not come up off the user's screen: "
                                   f"{exc}") from exc
        return {"trial": state.to_dict()}

    def stop_trial(self, tab_id: str) -> dict[str, Any]:
        self._machine_tab(tab_id)
        with self._trial_lock:
            self.faces.stop_trial()
        return {"trial": None}

    def remove_ended_trial(self) -> None:
        with self._trial_lock:
            self.faces.remove_ended_trial()

    def face_input(self, tab_id: str, action: str, text: str | None = None,
                   x: int | None = None, y: int | None = None,
                   button: str = "left", trial: bool = False) -> dict[str, Any]:
        """A tab's input on the face the user is looking at. Their switch refuses it
        outright. One tab drives at a time: the first input of a turn takes the face until
        that turn ends, and another tab's waits for it. Then it waits until they have paused.
        Either wait longer than a tool call's is refused, so a turn never hangs on it.

        With `trial`, the machine tab's face off the user's screen, which they are not using and no
        other tab drives, so none of those waits apply."""
        if trial:
            self._machine_tab(tab_id)
            self.faces.input(action, text=text, x=x, y=y, button=button, trial=True)
            self.events.emit("face.driven", tab=tab_id, action=action, trial=True)
            return {"done": action}
        if tab_id not in self.intent.tabs:
            raise SessionError(f"no tab {tab_id}")
        if not self.intent.face_driving:
            raise SessionError("the user has turned off agents driving their face (the drawer's "
                               "\"don't drive my current face\"); ask them to switch it on")
        deadline = time.monotonic() + INPUT_PATIENCE
        with self._face_free:
            # A holder's tab closing or its agent stopping notifies nothing, so the wait
            # looks again each second.
            while (holder := self._driving()) not in (None, tab_id):
                left = deadline - time.monotonic()
                if left <= 0:
                    raise SessionError(
                        f"not driven: tab {holder} is driving the face for its turn. Try "
                        f"again later, or message {holder} if you need it sooner")
                self._face_free.wait(min(left, 1.0))
            self._driver = tab_id
        try:
            self.presence.wait_until_away(max(deadline - time.monotonic(), 0.0))
        except PresenceError as exc:
            raise SessionError(f"not driven: {exc}. Try again when the user has stepped away, "
                               "or ask them to") from exc
        self.faces.input(action, text=text, x=x, y=y, button=button)
        self.events.emit("face.driven", tab=tab_id, action=action)
        return {"done": action}

    def _driving(self) -> str | None:
        """The tab driving the user's face: the last to, while its turn has not ended."""
        tab = self.intent.tabs.get(self._driver) if self._driver else None
        return tab.tab_id if tab is not None and tab.busy else None

    def screenshot(self, tab_id: str, trial: bool = False) -> dict[str, Any]:
        """The face as the user sees it, written into the tab's home, which is the
        one directory of the agent's that is not their project. With `trial`, the machine
        tab's face off their screen."""
        if trial:
            self._machine_tab(tab_id)
        elif tab_id not in self.intent.tabs:
            raise SessionError(f"no tab {tab_id}")
        shot = self.faces.screenshot(self.agents.home(tab_id) / "screenshots", trial=trial)
        return {"path": str(shot), "focused_instance": self.intent.focused_instance}

    def reconcile(self) -> Report:
        with self._lock:
            # Each instance's container work runs on its queue, serialised with its swaps
            # and exits. The lock is held across those waits, which cannot deadlock: nothing
            # on a sandbox's queue takes it (`_on_sandbox_exit`).
            report = self.reconciler.run(
                self.intent, self.catalogue, recreate=self._recreate_from_intent,
                on_queue=lambda iid, fn: self.queues.run(iid, fn, "reconcile", timeout=900))
            self._archive_orphaned_homes()
            stopped = self.intent.stopped
            if stopped is not None and stopped.boot != boot.current():
                self.events.emit("machine.restarted", cause=stopped.restart)
            how = CUT if stopped is None else stopped.restart or CLOSED
            self.intent.stopped = None
            # The rest of the start goes on past a tab that does not come back.
            reopening = [*report.resumable_tabs, *report.crashed_tabs]
            mid_turn = {t for t in reopening if self._mid_turn(t)}
            for tab_id in report.resumable_tabs:
                self._restart_or_crash(tab_id, "did not resume after the machine restarted",
                                       at_start=True)
            for tab_id in report.crashed_tabs:
                self._reopen_crashed(tab_id)
            reopened = [t for t in reopening if self.intent.tabs[t].status != "crashed"]
            if reopened:
                # What the machine tab is told, so a run goes on past the restart.
                self.events.emit("tabs.reopened", rebooted=bool(report.resumable_tabs), how=how,
                                 tabs=reopened, mid_turn=[t for t in reopened if t in mid_turn])
            self._restore_face_desktop()
            try:
                self._show(self.intent.focused_instance)
            except FaceMountError:
                # Reported, not raised, for `_bring_up_face`'s reason: a daemon that
                # does not start leaves nothing to repair the face from. `status` carries it.
                pass
            self.store.save(self.intent)
            return report

    def _reopen_crashed(self, tab_id: str) -> None:
        """A crash found at the start. A container still there exited on its own while the
        daemon was down, and is judged as if seen then (`supervisor.py`): the one its restart
        started is not reopened. With none left, the tab reopens as any start would."""
        container = self.runtime.inspect(naming.agent(tab_id))
        exit = (self.supervisor.exited(Unit(labels.Role.AGENT, tab_id), container.name,
                                       container.id) if container is not None else None)
        if exit is None:
            self._restart_or_crash(tab_id, "did not reopen", at_start=True)
            return
        self.supervisor.settle(exit, lambda: self._reopen(tab_id, at_start=True))

    def _archive_orphaned_homes(self) -> None:
        """A tab the intent no longer names, lost with an intent removed or refused, is closed:
        its home is archived like any closed tab's, not left where nothing lists it."""
        homes = self.paths.agent_homes
        if not homes.is_dir():
            return
        for home in sorted(homes.iterdir()):
            if re.fullmatch(r"tab-\d+", home.name) and home.name not in self.intent.tabs:
                try:
                    self.agents.archive_home(home.name, {"tab": home.name, "orphaned": True})
                except AgentError as exc:
                    self.events.emit("agent.home_archive_failed", tab=home.name,
                                     reason=str(exc))
        self._prune_kept()

    def _recreate_from_intent(self, instance_id: str) -> Instance:
        want = self.intent.instances[instance_id]
        body = self.catalogue.bodies.get(want.body) if want.body is not None else None
        if want.body is not None and body is None:
            raise SessionError(
                f"sandbox {instance_id} refers to body '{want.body}', which is no longer "
                "defined. Its containers are left alone; remove the reference or restore "
                "the definition."
            )
        self._defined_toolbelt(instance_id, want)
        tab = self.intent.tab_for_instance(instance_id)
        # The view built next is a new one of the same instance, so its
        # generation follows the old view's rather than starting again.
        running = self.instances.get(instance_id)
        generation = running.view_generation if running is not None else 0
        self.instances.stop(instance_id)
        return self._create(instance_id, body, want, list(want.refs),
                            tab.tab_id if tab else None, view_generation=generation)

    def repair(self, instance_id: str) -> dict[str, Any]:
        """`rai repair` — tear the instance down completely and rebuild it from its
        definition: the user's, the janitor's on any sandbox, a body tab's on its own."""
        with self._lock:
            if instance_id not in self.intent.instances:
                raise SessionError(f"no sandbox {instance_id}")
            self.events.emit("instance.repair_requested", instance=instance_id)
        result = self.queues.run(instance_id,
                                 lambda: self._recreate_from_intent(instance_id), "repair",
                                 timeout=900)
        return {"instance": result.instance_id, "health": result.health}

    # --- status ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        # The intent read whole, never part-way through a mutation of it.
        with self._lock:
            selection = self.intent.selection
            instances = self.instances.all()
            # A host compositor that cannot be addressed is reported as the reason the desktop
            # half is unknown. It is not an unknown state and it is not a healthy one, and
            # `status` is the one place a user looks to tell those apart.
            try:
                desktop, desktop_error = self.faces.current(), self._face_failure
            except FaceError as exc:
                desktop, desktop_error = None, str(exc)
            return {
                "epoch": self.epoch,
                "session": {
                    "face": selection.face,
                    "toolbelt": self.active_toolbelt(),
                    "body": selection.body,
                    "instances": sorted(instances),
                    "focused_instance": self.intent.focused_instance,
                    "meaning": compatibility.describe(selection, self.catalogue),
                },
                "instances": {i: inst.to_dict() for i, inst in instances.items()},
                "builds": self.builds.state(),
                "queues": self.queues.depths(),
                # What the plan has left, which sets how widely a tab works (`limits.py`).
                "plan": plan_view(load_json(self.paths.plan, "plan"), time.time()),
                # Since when and why the API cannot be reached, or None (`reach.py`).
                "unreachable": load_json(self.paths.unreachable, "the API's outage"),
                "agents": [
                    {"tab": t.tab_id,
                     "scope": "janitor" if t.janitor else "machine" if t.machine
                     else {"body": t.body},
                     "sandbox": self._open_sandbox_of(t),
                     "status": t.status, "busy": t.busy, "managed": t.managed,
                     "hands_off": self.intent.hands_off(t.tab_id), "continues": t.continues}
                    for t in self.intent.tabs.values()
                ],
                "face_runtime": {
                    "face": selection.face,
                    # The desktop half, read from the runtime and the host compositor rather
                    # than from what was asked for: a face the daemon started and that has
                    # since died reads here as absent, which is the difference between the
                    # screen and the intent.
                    "desktop": desktop.to_dict() if desktop else None,
                    "desktop_error": desktop_error,
                    # Why the face is not showing the focused instance, until a sync succeeds.
                    "shown_error": self.face_mounts.failure,
                    # Why the active sandbox's ports do not reach the host, until a door opens.
                    "door_error": self._door_failure,
                    "driving": {"allowed": self.intent.face_driving,
                                "by": self._driving(), **self.presence.state()},
                    # The machine tab's face off the user's screen (`try_face`).
                    "trial": trial.to_dict() if (trial := self.faces.trial()) else None,
                },
                "definition_errors": self.catalogue.errors,
                "protected_git_changes": self.instances.protected_changes(),
                "credentials": credential.standing(self.paths),
            }

    def _recent_view_events(self, instance_id: str) -> str:
        """What the daemon did to this view, in its own words. A view that vanished was
        torn down by something, and every teardown path emits before it acts."""
        prefixes = ("view.", "reconcile.", "instance.", "body.")
        interesting = [e for e in self.events.tail(200)
                       if (e.instance == instance_id or e.data.get("instance") == instance_id)
                       and e.type.startswith(prefixes)]
        if not interesting:
            return ""
        lines = "\n".join(f"  {e.type} {e.data}" for e in interesting[-8:])
        return f"\nWhat the daemon did to this view:\n{lines}"

    def close(self) -> None:
        """On SIGTERM the daemon stops accepting work and **leaves running containers
        running**: views and bodies outlive the daemon by design, and
        reconciliation adopts them on the next start. It does not tear down the user's
        environment because its own process is restarting.

        The stop record is saved before the queues are waited on, so a stop cut short by
        systemd's timeout still leaves it for the next start's reconcile."""
        with self._lock:
            self.intent.stopped = StopRecord(boot=boot.current(), running_tabs=[
                tab_id for tab_id in self.intent.tabs
                if (c := self.runtime.inspect(naming.agent(tab_id))) is not None
                and c.running], restart=self.jobs.restart_cause())
            self.store.save(self.intent)
        self.jobs.stopping()
        self.debouncer.cancel_all()
        self.queues.close_all()
