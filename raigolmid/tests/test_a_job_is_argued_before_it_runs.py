"""A job states its question, why nothing cheaper answers it and the case against it
(`Jobs.propose`). One predicted past its body's limit waits for a yes — the machine tab's for a
tab it manages, the user's otherwise (`Coordinator._offer_asks`) — and starts by itself on one."""
from __future__ import annotations

import pytest

from raigolmid import jobs
from raigolmid.definitions import DefinitionError, load_body
from raigolmid.jobs import JobError
from raigolmid.launcher.client import LauncherError
from raigolmid.permissions import Permissions
from raigolmid.scopes import instance_of
from raigolmid.session import SessionError

from tests.harness import Harness
from tests.test_the_machine_tab_coordinates import BODY, MACHINE, Machine

BRIEF = {"question": "does year 1 balance; merge or not", "smallest": "no unit covers it",
         "against": "a 1-year run may show it"}


@pytest.fixture()
def h(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch)
    harness.session.select("body", "myapi")
    assert (harness.tab(None), harness.tab("myapi")) == (MACHINE, BODY)
    harness.open_sandbox("myapi")
    monkeypatch.setattr(jobs, "POLL_SECONDS", 0.01)
    return harness


def _start(m, name="y50", expect=3600, **brief):
    return m.tab(BODY)["job_start"](name=name, cmd=["sim", "--years", "50"], expect=expect,
                                    basis="a guess", **{**BRIEF, **brief})


def _tick(m) -> None:
    m.coordinator._offer_asks()
    m.pump()


def _ran(h) -> int:
    return len(h.events_of("job.started"))


def test_a_short_job_starts_on_its_brief_and_its_ledger_row_keeps_it(h):
    m = Machine(h)
    with pytest.raises(JobError, match="`against`"):
        _start(m, expect=60, against=" ")
    for run in range(2):
        assert _start(m, expect=60)["state"] == "running"
        h.launchers.end_job(instance_of(h.session, BODY), run + 1, 0)
        h.session.jobs.wait(BODY, "y50")
    rows = m.tab(MACHINE)["job_ledger"]("myapi")["jobs"]
    assert [(r["brief"], r["reruns"], r["approved"]) for r in rows] == [
        (BRIEF, 0, None), (BRIEF, 1, None)]
    with pytest.raises(SessionError, match="only the machine tab"):
        m.tab(BODY)["job_ledger"]("myapi")


def test_a_long_job_of_a_managed_tab_runs_on_the_machine_tabs_yes(h):
    m = Machine(h)
    h.session.manage(BODY, True)
    assert _start(m)["state"] == "awaiting approval" and _ran(h) == 0
    assert m.tab(BODY)["jobs"]()[0]["state"] == "awaiting approval"
    with pytest.raises(JobError, match="waits for a yes"):
        m.tab(BODY)["job_wait"](name="y50", timeout=0)
    _tick(m)
    _tick(m)
    [asked] = [q for q in m.queued(MACHINE) if q["cause"] == "coordinator.job_asked"]
    assert BRIEF["question"] in asked["content"] and BRIEF["against"] in asked["content"]
    assert m.questions.pending() == [], "never put to the user, who is away"

    m.tab(MACHINE)["approve_job"](BODY, "y50", True, "it gates the merge")
    assert m.tab(BODY)["jobs"]()[0]["state"] == "running"
    assert any("it gates the merge" in q["content"] for q in m.queued(BODY))
    assert h.session.jobs._jobs[BODY]["y50"]["approved"]["by"] == "the machine tab"
    with pytest.raises(SessionError, match="no job"):
        m.tab(MACHINE)["approve_job"](BODY, "y50", True, "again")


def test_a_refused_or_withdrawn_job_never_runs(h):
    m = Machine(h)
    h.session.manage(BODY, True)
    _start(m)
    m.tab(MACHINE)["approve_job"](BODY, "y50", False, "run one year first")
    assert any("run one year first" in q["content"] for q in m.queued(BODY))
    refused = {"by": "the machine tab", "reason": "run one year first"}
    for jobs_kept in (h.session.jobs, jobs.Jobs(h.session, h.events)):   # and a daemon restarted
        [listed] = jobs_kept.list(BODY)
        assert (listed["state"], listed["refused"]) == ("refused", refused)
    with pytest.raises(JobError, match="run one year first"):
        m.tab(BODY)["job_wait"](name="y50", timeout=0)
    _start(m)
    assert [j["state"] for j in m.tab(BODY)["jobs"]()] == ["awaiting approval"]
    assert m.tab(BODY)["job_stop"](name="y50", reason="a unit test does it")["state"] == "withdrawn"
    _tick(m)
    assert _ran(h) == 0 and h.session.jobs.asks() == []
    assert not [q for q in m.queued(MACHINE) if q["cause"] == "coordinator.job_asked"]


def test_a_refused_rerun_is_listed_beside_the_run_that_ended(h):
    m = Machine(h)
    h.session.manage(BODY, True)
    _start(m, expect=60)
    h.launchers.end_job(instance_of(h.session, BODY), 1, 0)
    h.session.jobs.wait(BODY, "y50")
    _start(m)
    m.tab(MACHINE)["approve_job"](BODY, "y50", False, "it ran already")
    listed = {j["state"]: j for j in m.tab(BODY)["jobs"]()}
    assert set(listed) == {"refused", "exited"} and "refused" not in listed["exited"]


def test_a_job_with_its_yes_is_listed_until_its_launcher_has_it(h, monkeypatch):
    m = Machine(h)
    h.session.manage(BODY, True)
    client = type(h.session.views.client(instance_of(h.session, BODY)))
    launch, seen = client.start_job, []

    def slow(self, cmd, **kw):
        seen.append([j["state"] for j in m.tab(BODY)["jobs"]()])
        for verb, words in (("job_wait", {"timeout": 0}), ("job_stop", {"reason": "no"})):
            with pytest.raises(JobError, match="is starting now"):
                m.tab(BODY)[verb](name="y50", **words)
        with pytest.raises(JobError, match="is starting now"):
            _start(m)
        return launch(self, cmd, **kw)

    def refused(self, cmd, **kw):
        raise LauncherError("no such file")

    monkeypatch.setattr(client, "start_job", refused)
    _start(m)
    with pytest.raises(LauncherError):
        m.tab(MACHINE)["approve_job"](BODY, "y50", True, "it gates the merge")
    [listed] = m.tab(BODY)["jobs"]()
    assert listed["state"] == "refused" and "no such file" in listed["refused"]["reason"]

    monkeypatch.setattr(client, "start_job", slow)
    _start(m)
    m.tab(MACHINE)["approve_job"](BODY, "y50", True, "it gates the merge")
    assert seen == [["starting"]]
    assert [j["state"] for j in m.tab(BODY)["jobs"]()] == ["running"]


def _answer(h, m, permissions, answer: str) -> None:
    [item] = m.questions.pending()
    m.questions.answer(item["id"], answer)
    for event in permissions._sub.drain(timeout=0.05):
        permissions.on_event(event)


def test_a_long_job_of_a_tab_nobody_manages_is_the_users_to_allow(h):
    m, permissions = Machine(h), Permissions(h.session, h.events)
    _start(m)
    _tick(m)
    _tick(m)
    assert BRIEF["smallest"] in m.questions.pending()[0]["message"]
    _answer(h, m, permissions, "no")
    assert _ran(h) == 0 and h.session.jobs.asks() == []
    _start(m)
    _tick(m)
    _answer(h, m, permissions, "yes")
    assert _ran(h) == 1


def test_an_ask_follows_its_tab_to_the_machine_tab_and_to_its_successor(h):
    m = Machine(h)
    _start(m)
    _tick(m)
    assert len(m.questions.pending()) == 1
    h.session.manage(BODY, True)
    _tick(m)
    assert m.questions.pending() == [], "the machine tab's to answer now"
    successor = h.session.succeed_tab(BODY, by="self").tab_id
    assert "waits for a yes" in h.session.jobs.handed_on_line(successor)
    # Asked of the machine tab under the closed tab's name, it is the successor's.
    m.tab(MACHINE)["approve_job"](BODY, "y50", True, "go")
    assert h.session.jobs.list(successor)[0]["state"] == "running"


def test_a_low_prediction_is_no_way_around_the_yes(h):
    m = Machine(h)
    h.session.manage(BODY, True)
    with pytest.raises(JobError, match="job_start"):
        m.tab(BODY)["exec"](cmd=["sim"], expect=3600, basis="a guess")
    _start(m, expect=60)
    h.session.jobs._jobs[BODY]["y50"]["until"] = 0.0
    h.session.jobs.tick()
    asked = m.tab(BODY)["job_defend"](name="y50", reason="a cold cache", observed="year 3",
                                      expect_more=3600)
    assert asked["state"] == "awaiting approval"
    assert h.session.jobs.list(BODY)[0]["state"] == "OVERRUN", "paused until the yes"
    m.tab(MACHINE)["approve_job"](BODY, "y50", False, "what is it reading")
    [paused] = h.session.jobs.list(BODY)
    assert (paused["state"], paused["refused"]["reason"]) == ("OVERRUN", "what is it reading")
    m.tab(BODY)["job_defend"](name="y50", reason="the disk is slow", observed="year 4",
                              expect_more=3600)
    m.tab(MACHINE)["approve_job"](BODY, "y50", True, "nearly there")
    [runs] = h.session.jobs.list(BODY)
    assert runs["state"] == "running" and "refused" not in runs


def test_a_body_sets_its_own_pace(h):
    directory = h.session.catalogue.bodies["myapi"].directory
    toml = directory / "body.toml"
    plain = toml.read_text()
    toml.write_text(plain + "\n[pace]\nunapproved_job_minutes = 120\n")
    h.session.rediscover()
    assert _start(Machine(h))["state"] == "running"
    for bad in ("0", '"5m"', "true"):
        toml.write_text(plain + f"\n[pace]\nsession_minutes = {bad}\n")
        with pytest.raises(DefinitionError, match="whole number of minutes"):
            load_body(directory, ())


def test_an_unreadable_permissions_document_holds_the_ask_and_is_said_once(h):
    m = Machine(h)
    _start(m)
    h.paths.permissions.parent.mkdir(parents=True, exist_ok=True)
    h.paths.permissions.write_text("- maybe job_start everywhere\n")
    _tick(m)
    _tick(m)
    assert len(h.events_of("coordinator.ask_failed")) == 1 and m.questions.pending() == []
    h.paths.permissions.write_text("")
    _tick(m)
    assert len(m.questions.pending()) == 1


def test_a_tab_closed_with_its_ask_open_leaves_the_coordinator_running(h):
    m = Machine(h)
    _start(m)
    _tick(m)
    h.session.close_tab(BODY)
    m.coordinator._offer_asks()     # before `questions.py` has heard the close
    _tick(m)
    assert m.questions.pending() == [] and h.session.jobs.asks() == []
