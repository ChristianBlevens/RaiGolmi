"""A RaiGolmi bug the machine tab meets goes to the keeper outside the VM (`faults.py`): it is
filed with `report_fault`, the keeper sees it at its next look, takes it and answers it, and the
answer reaches the machine tab, or the one that took its work over, naming the tabs to resume."""
from __future__ import annotations

import contextlib
import io
import json
import time

import pytest

import rai.__main__ as rai_main
from keeper import keeper as k
from raigolmid import faults
from raigolmid.api import build_methods
from raigolmid.history import History
from raigolmid.session import SessionError
from raigolmid.viewing import Viewing
from tests.test_the_machine_tab_coordinates import BODY, MACHINE, Machine, h  # noqa: F401


def keeper(h, m: Machine) -> dict:
    """The host API's table, which `rai keeper` calls over ssh."""
    return build_methods(h.session, h.events, m.questions, m.channels,
                         Viewing(h.events, h.paths.viewing), History(h.events, h.paths))


def told_of(m: Machine, tab: str, fault: str) -> list[str]:
    return [q["content"] for q in m.queued(tab) if fault in q["content"]]


def test_a_fault_is_filed_and_says_whether_a_keeper_is_reachable(h):
    m = Machine(h)
    with pytest.raises(SessionError, match="only the machine tab"):
        m.tab(BODY)["report_fault"](title="x", body="y")
    with pytest.raises(SessionError, match="not a tab you manage"):
        m.tab(MACHINE)["report_fault"](title="x", body="y", affects=[BODY])
    m.tab(MACHINE)["manage"](tab=BODY)
    first = m.tab(MACHINE)["report_fault"](title="jobs leak", body="job_stop: no such job",
                                           affects=[BODY])
    assert first["keeper"] == "unreachable" and "work around it" in first["next"]
    assert "ever looked" in first["next"]
    api = keeper(h, m)
    [listed] = api["keeper_seen"]()["faults"]
    assert (listed["id"], listed["status"], listed["affects"]) == (first["fault"], "open", [BODY])
    second = m.tab(MACHINE)["report_fault"](title="notices replayed", body="twice")
    assert second["keeper"] == "reachable"
    assert [e.data["id"] for e in h.events_of("fault.reported")] == [first["fault"],
                                                                     second["fault"]]


def test_a_keeper_gone_longer_than_its_looks_is_unreachable_unless_in_a_session(h):
    store = faults.Faults(h.paths, h.events)
    store.seen()
    now = time.time()
    assert store.keeper_reachable(now)[0]
    assert not store.keeper_reachable(now + faults.SEEN_SECONDS + 1)[0]
    store.seen(busy_seconds=4 * 3600)
    assert store.keeper_reachable(now + 3 * 3600)[0]


def test_the_keepers_answer_reaches_the_machine_tab_naming_the_tabs_to_resume(h):
    m = Machine(h)
    m.tab(MACHINE)["manage"](tab=BODY)
    m.tab(MACHINE)["pause"](tab=BODY)
    id = m.tab(MACHINE)["report_fault"](title="jobs leak", body="job_stop: no such job",
                                        affects=[BODY])["fault"]
    api = keeper(h, m)
    assert api["keeper_take"](id=id, busy_seconds=3600)["status"] == "taken"
    assert [f["id"] for f in api["keeper_seen"]()["faults"]] == [id], "taken is still the keeper's"
    [taken] = told_of(m, MACHINE, id)
    assert "took fault" in taken and "`resume`" not in taken
    with pytest.raises(SessionError, match="says in words"):
        api["keeper_answer"](id=id, verdict="not_fixed")
    api["keeper_answer"](id=id, verdict="fixed")
    [_, told] = told_of(m, MACHINE, id)
    assert "fix is in" in told and "`resume`" in told and BODY in told
    assert api["keeper_seen"]()["faults"] == []
    assert api["keeper_answer"](id=id, verdict="fixed")["status"] == "fixed", \
        "an answer resent is the fault as answered"
    with pytest.raises(SessionError, match="answered already"):
        api["keeper_answer"](id=id, verdict="not_fixed", words="no")
    m.pump()
    assert len(told_of(m, MACHINE, id)) == 2


def test_a_deferred_fault_stays_the_keepers_and_its_later_answer_is_told_too(h):
    m = Machine(h)
    m.tab(MACHINE)["manage"](tab=BODY)
    id = m.tab(MACHINE)["report_fault"](title="no swapchain", body="create_swapchain_khr",
                                        affects=[BODY])["fault"]
    api = keeper(h, m)
    assert "plan" in api["keeper_seen"](), "the keeper paces faults by the plan"
    with pytest.raises(SessionError, match="says in words"):
        api["keeper_answer"](id=id, verdict="deferred")
    api["keeper_answer"](id=id, verdict="deferred", words="the 5h window is on course for 1.4")
    [told] = told_of(m, MACHINE, id)
    assert "deferred" in told and "do not file it again" in told
    assert [f["status"] for f in api["keeper_seen"]()["faults"]] == ["deferred"]
    assert api["keeper_take"](id=id)["status"] == "taken"
    api["keeper_answer"](id=id, verdict="fixed")
    assert "fix is in" in told_of(m, MACHINE, id)[-1]


def test_an_answer_after_a_machine_tab_handover_reaches_its_successor(h):
    m = Machine(h)
    m.tab(MACHINE)["manage"](tab=BODY)
    id = m.tab(MACHINE)["report_fault"](title="idle notices", body="replayed",
                                        affects=[BODY])["fault"]
    m.tab(MACHINE)["agent_activity"](busy=True)
    m.tab(MACHINE)["end_conversation"](report="stretch one")
    m.tab(MACHINE)["agent_activity"](busy=False)
    m.pump()
    successor = h.session.intent.machine_tab().tab_id
    assert successor != MACHINE
    keeper(h, m)["keeper_answer"](id=id, verdict="not_fixed", words="the channel loses seq")
    [told] = told_of(m, successor, id)
    assert "could not fix" in told and "the channel loses seq" in told and "Work around it" in told
    assert faults.Faults(h.paths, h.events).get(id)["told"] == successor


def test_a_fault_left_waiting_by_a_keeper_gone_is_said_once_with_the_fallback(h):
    m = Machine(h)
    m.tab(MACHINE)["manage"](tab=BODY)
    m.tab(MACHINE)["pause"](tab=BODY)
    faults.Faults(h.paths, h.events).seen()
    id = m.tab(MACHINE)["report_fault"](title="jobs leak", body="job_stop: no such job",
                                        affects=[BODY])["fault"]
    m.coordinator.tick(time.time())
    assert told_of(m, MACHINE, id) == [], "a reachable keeper has it"
    gone = time.time() + faults.SEEN_SECONDS + 1
    m.coordinator.tick(gone)
    [told] = told_of(m, MACHINE, id)
    assert "no keeper is reachable" in told and "Work around it" in told and BODY in told
    m.coordinator.tick(gone + 60)
    assert len(told_of(m, MACHINE, id)) == 1, "said once"


def test_a_feature_is_filed_pausing_nothing_and_its_answer_is_told(h):
    m = Machine(h)
    with pytest.raises(SessionError, match="only the machine tab"):
        m.tab(BODY)["request_feature"](title="x", body="y")
    faults.Faults(h.paths, h.events).seen()
    filed = m.tab(MACHINE)["request_feature"](title="pause all", body="one key pauses every tab")
    assert filed["keeper"] == "reachable"
    api = keeper(h, m)
    [listed] = api["keeper_seen"]()["faults"]
    assert (listed["id"], listed["kind"], listed["affects"]) == (filed["feature"], "feature", [])
    api["keeper_take"](id=filed["feature"])
    api["keeper_answer"](id=filed["feature"], verdict="fixed")
    [_, told] = told_of(m, MACHINE, filed["feature"])
    assert "built" in told and "`resume`" not in told


def test_a_record_filed_with_no_kind_is_a_fault(h):
    store = faults.Faults(h.paths, h.events)
    id = store.report(MACHINE, "jobs leak", "job_stop: no such job", [])["id"]
    record = store.get(id)
    del record["kind"]
    store._save(record)
    assert store.get(id)["kind"] == "fault"


def test_the_keepers_notes_reach_the_machine_tab_once_and_even_mid_turn(h):
    m = Machine(h)
    id = m.tab(MACHINE)["request_feature"](title="pause all", body="one key")["feature"]
    api = keeper(h, m)
    api["keeper_take"](id=id, busy_seconds=3600)
    api["keeper_note"](id=id, text="found the cause: the lock")
    taken, found = told_of(m, MACHINE, id)
    assert "took feature" in taken and "found the cause: the lock" in found
    m.coordinator.announce()
    assert len(told_of(m, MACHINE, id)) == 2, "a note told is not told again"
    m.tab(MACHINE)["agent_activity"](busy=True)
    assert len([t for t in m.channels.take_midturn(MACHINE) if id in t]) == 2


def test_a_note_with_no_machine_tab_open_waits_for_one(h, monkeypatch):
    m = Machine(h)
    id = m.tab(MACHINE)["report_fault"](title="jobs leak", body="no such job")["fault"]
    with monkeypatch.context() as closed:
        closed.setattr(type(h.session.intent), "machine_tab", lambda self: None)
        keeper(h, m)["keeper_note"](id=id, text="found it")
        m.pump()
        keeper(h, m)["keeper_answer"](id=id, verdict="fixed")
        m.pump()
    m.coordinator.announce()
    found, answered = told_of(m, MACHINE, id)
    assert "found it" in found and "fix is in" in answered, "in the order they were said"


def test_the_machine_tabs_note_stays_unread_until_the_keeper_says_it_has_it(h):
    m = Machine(h)
    id = m.tab(MACHINE)["report_fault"](title="jobs leak", body="no such job")["fault"]
    with pytest.raises(SessionError, match="only the machine tab"):
        m.tab(BODY)["fault_note"](id=id, text="x")
    with pytest.raises(SessionError, match="at most"):
        m.tab(MACHINE)["fault_note"](id=id, text="x" * (faults.NOTE_CHARS + 1))
    m.tab(MACHINE)["fault_note"](id=id, text="hold the upgrade, a build is running")
    api = keeper(h, m)
    for _ in range(2):
        [listed] = api["keeper_seen"]()["faults"]
        assert [n["text"] for n in listed["notes"]] == ["hold the upgrade, a build is running"]
    assert api["keeper_notes"](id=id)["notes"][0]["read_at"] is None, "fetching is not reading"
    api["keeper_notes"](id=id, read=1)
    assert api["keeper_seen"]()["faults"][0]["notes"] == []
    assert m.tab(MACHINE)["keeper"](id=id)["filed"]["notes"][0]["read_at"] is not None
    api["keeper_answer"](id=id, verdict="fixed")
    with pytest.raises(SessionError, match="answered already"):
        m.tab(MACHINE)["fault_note"](id=id, text="late")


def test_the_view_shows_the_keeper_and_what_was_filed_and_is_no_look(h):
    m = Machine(h)
    view = m.tab(MACHINE)["keeper"]
    assert view()["keeper"]["reachable"] is False and view()["keeper"]["last_seen"] is None
    id = m.tab(MACHINE)["report_fault"](title="jobs leak", body="no such job")["fault"]
    assert not h.paths.keeper.exists(), "reading it is not the keeper looking"
    api = keeper(h, m)
    api["keeper_take"](id=id, busy_seconds=3600)
    api["keeper_report"](report=json.dumps({"state": "repairing", "why": None, "source": "abc",
                                            "release": "94bbe95", "session": {
                                                "id": "s1", "on": id, "said": ["reading jobs.py"]}}))
    seen = view()
    assert seen["keeper"]["reachable"] and seen["keeper"]["report"]["release"] == "94bbe95"
    assert [(f["id"], f["status"]) for f in seen["filed"]] == [(id, "taken")]
    assert view(id=id)["session"]["said"] == ["reading jobs.py"]
    assert id in m.tab(MACHINE)["status"]()["keeper"]
    api["keeper_answer"](id=id, verdict="not_fixed", words="needs a sign-in")
    assert view()["filed"][0]["answer"] == "needs a sign-in"
    with pytest.raises(SessionError, match="one JSON object"):
        api["keeper_report"](report="[]")


def test_a_keeper_that_stops_reporting_from_its_session_is_unreachable(h):
    store = faults.Faults(h.paths, h.events)
    store.seen(busy_seconds=4 * 3600)
    store.report_state(json.dumps({"state": "repairing", "session": {"id": "s1", "on": None}}))
    now = time.time()
    assert store.keeper_reachable(now)[0]
    assert not store.keeper_reachable(now + faults.SEEN_SECONDS + 1)[0]


def test_a_keeper_gone_and_back_is_each_said_once(h):
    def said() -> list[str]:
        return [q["content"] for q in m.queued(MACHINE) if "keeper is reach" in q["content"]]
    m = Machine(h)
    started = m.coordinator._started
    m.coordinator.tick(started + faults.SEEN_SECONDS - 1)
    assert said() == [], "a daemon just started gives it time to look"
    for after in (1, 60):
        m.coordinator.tick(started + faults.SEEN_SECONDS + after)
    [gone] = said()
    assert "no keeper is reachable" in gone and "ever looked" in gone
    keeper(h, m)["keeper_seen"]()
    for _ in range(2):
        m.coordinator.tick(time.time())
    assert len(said()) == 2 and "reachable again" in said()[-1]


def test_a_look_an_older_daemon_wrote_is_read(h):
    faults.save_json(h.paths.keeper, {"seen": time.time(), "busy_until": time.time()})
    assert faults.Faults(h.paths, h.events).view(time.time())["keeper"]["reachable"]


def test_rai_keeper_speaks_to_the_daemon(h, monkeypatch, capsys):
    m = Machine(h)
    id = m.tab(MACHINE)["report_fault"](title="jobs leak", body="no such job")["fault"]
    client = h.served(keeper(h, m))
    monkeypatch.setattr(rai_main, "_client", lambda: client)

    def rai(*args: str) -> dict:
        assert rai_main.main(["keeper", *args]) == 0
        return json.loads(capsys.readouterr().out)
    assert rai("status")["keeper"]["last_seen"] is None
    rai("take", id)
    assert rai("note", id, "found it")["n"] == 1
    m.tab(MACHINE)["fault_note"](id=id, text="safe now")
    assert [n["text"] for n in rai("notes", id, "--read", "2")["notes"]] == ["found it", "safe now"]
    assert rai("report", '{"state": "healthy"}') == {"ok": True}
    assert rai("status", id)["filed"]["notes"][1]["read_at"] is not None


def test_keeper_py_and_the_daemon_understand_each_other(h, monkeypatch, tmp_path):
    """The keeper's own commands, through `rai`'s parser, on the daemon's real answers."""
    m = Machine(h)
    client = h.served(keeper(h, m))
    monkeypatch.setattr(rai_main, "_client", lambda: client)

    def rai(paths, args: list[str]) -> dict:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = rai_main.main(["keeper", *args])
        return ({"ok": True, "result": json.loads(out.getvalue())} if status == 0
                else {"ok": False, "error": err.getvalue()})
    monkeypatch.setattr(k, "rai_keeper", rai)
    paths = k.Paths(work=tmp_path / "RaiGolmi", launcher_home=tmp_path / "launcher")
    monkeypatch.setattr(k, "Paths", lambda: paths)
    id = m.tab(MACHINE)["request_feature"](title="pause all", body="one key")["feature"]

    asked: list[int] = []

    def session(prompt, session_id, log, beat):
        beat()
        assert m.tab(MACHINE)["keeper"](id=id)["session"]["id"] == session_id
        assert k.main(["note", id, "built; releasing"]) == 0
        m.tab(MACHINE)["fault_note"](id=id, text="hold the upgrade: a build is running")
        asked.append(k.main(["request", "upgrade", "the feature is released"]))
        assert k.pending_requests(paths) == []
        asked.append(k.main(["request", "upgrade", "the feature is released"]))
        return {"verdict": k.FIXED, "reached": True, "signed_out": False, "unreached": None,
                "token": "t"}

    def probe() -> dict:
        return {"reachable": True, "daemon": "active", "restarts": 0, "line_out": None,
                "held": False, "run_working": False, "last_event": None, "faults_error": None,
                "unreachable": None,
                **rai(paths, ["seen"])["result"]}
    loop = k.Keeper(paths, time.time, time.monotonic, probe, session, lambda refused: ("ready", ""),
                    lambda *push: None, lambda args: rai(paths, args), lambda: "", lambda: True)
    k.write_json(paths.launcher_json, {"state": "running", "at": "now", "why": None})
    loop.check()
    assert asked == [k.HELD_FOR_NOTES, 0], "held once for the note, then asked"
    assert [q["request"] for q in k.pending_requests(paths)] == ["upgrade"]
    said = told_of(m, MACHINE, id)
    assert ["took" in said[0], "built; releasing" in said[1], "will restart" in said[2],
            "it is in" in said[3]] == [True] * 4
    view = m.tab(MACHINE)["keeper"]()
    assert view["keeper"]["report"]["source"] == k.SOURCE
    assert view["filed"][0]["status"] == "fixed" and view["filed"][0]["unread_by_keeper"] == 0
