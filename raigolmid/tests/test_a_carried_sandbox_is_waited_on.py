"""A tab may hand its work on while its sandbox still opens (`Session.succeed_tab`): the open
goes on for the tab that took it over, whose calls wait for it rather than answer from a
sandbox held in the intent with no containers."""
from __future__ import annotations

import threading

from raigolmid.session import SessionError
from tests.harness import Harness


def test_a_successors_command_waits_for_the_sandbox_it_was_handed_opening(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch)
    h.session.select("body", "myapi")
    tab = h.tab("myapi")
    h.launchers.exec_results["true"] = (0, "")
    entered, release = threading.Event(), threading.Event()
    create = h.session.instances.create

    def slow_create(*args, **kwargs):
        entered.set()
        release.wait(20)
        return create(*args, **kwargs)

    monkeypatch.setattr(h.session.instances, "create", slow_create)
    opener = threading.Thread(target=h.session.sandbox_open, args=(tab, "python-dev"))
    opener.start()
    assert entered.wait(10), "the sandbox's create never started"
    successor = h.session.succeed_tab(tab, by="self").tab_id
    carried = h.session.intent.sandbox_of(successor)
    assert h.session.opening(carried)

    answers: list[object] = []

    def run() -> None:
        try:
            answers.append(h.session.exec(carried, ["true"]))
        except SessionError as exc:
            answers.append(exc)

    caller = threading.Thread(target=run)
    caller.start()
    caller.join(0.5)
    assert caller.is_alive(), f"exec answered while the sandbox opened: {answers}"
    release.set()
    caller.join(20)
    opener.join(20)
    assert not h.session.opening(carried)
    [answer] = answers
    assert isinstance(answer, dict) and answer["exit_code"] == 0, answer
    [opened] = h.events_of("sandbox.opened")
    assert opened.tab == successor
