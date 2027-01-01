"""A body tab's session has a grant of working time (`sessiontime.py`): it is reminded of it,
asks for more when it runs out, and leaves a lesson every later tab starts with when it ran past
the first grant."""
from __future__ import annotations

import pytest

from raigolmid.janitor import TAKEN
from raigolmid.permissions import Permissions
from raigolmid.session import SessionError
from raigolmid.sessiontime import SessionTime, SessionTimeError

from tests.harness import Harness
from tests.test_the_machine_tab_coordinates import BODY, MACHINE, Machine


@pytest.fixture()
def h(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch)
    harness.session.select("body", "myapi")
    assert (harness.tab(None), harness.tab("myapi")) == (MACHINE, BODY)
    harness.session.intent.tabs[BODY].busy = True
    return harness


def _work(h, minutes: int) -> None:
    for _ in range(minutes):
        h.session.session_time.tick(60.0)


def _worked(h, tab: str = BODY) -> int:
    return h.session.session_time.view(tab)["worked_minutes"]


def test_the_tab_is_reminded_at_each_quarter_and_told_when_its_time_is_up(h):
    m = Machine(h)
    h.session.intent.tabs[BODY].busy = True
    _work(h, 59)
    assert [e.data["worked"] for e in h.events_of("session.reminded")] == [15, 30, 45]
    m.channels._catch_up()
    [told] = m.channels.take_midturn(BODY)
    assert "45 min, with 15 of its 60 min left" in told, "only the newest, at its next tool call"
    _work(h, 1)
    [over] = h.events_of("session.over")
    assert "time_request" in over.data["deliver"]["content"]
    assert "session_lesson" in over.data["deliver"]["content"]


def test_only_work_counts_and_it_outlives_the_daemon(h):
    _work(h, 5)
    h.session.intent.tabs[BODY].busy = False
    _work(h, 30)
    assert _worked(h) == 5, "at its prompt it waits on the user"
    h.open_sandbox("myapi")
    h.session.jobs.start(BODY, h.session.intent.sandbox_of(BODY), "suite", ["pytest"], 900, "x")
    _work(h, 2)
    assert _worked(h) == 7, "a job of its runs"
    assert SessionTime(h.session, h.events).view(BODY)["worked_minutes"] == 7
    assert h.session.session_time.view(MACHINE) is None


def test_more_time_is_the_machine_tabs_to_give_and_adds_to_the_grant(h):
    m = Machine(h)
    h.session.manage(BODY, True)
    h.session.intent.tabs[BODY].busy = True
    _work(h, 60)
    with pytest.raises(SessionTimeError, match="a cause"):
        m.tab(BODY)["time_request"](minutes=30, reason="still working")
    m.tab(BODY)["time_request"](minutes=30, reason="the merge moved two files")
    _work(h, 20)
    assert h.events_of("session.unexplained") == [], "it asked"
    m.coordinator._offer_asks()
    [asked] = [q for q in m.queued(MACHINE) if q["cause"] == "coordinator.time_asked"]
    assert "30 min more" in asked["content"] and "moved two files" in asked["content"]
    m.tab(MACHINE)["approve_time"](BODY, True, "it is real work")
    seen = h.session.session_time.view(BODY)
    assert (seen["granted_minutes"], seen["over"]) == (110, False), "30 from the answer"
    assert any("30 min left" in q["content"] for q in m.queued(BODY))
    _work(h, 30)
    assert len(h.events_of("session.over")) == 2
    with pytest.raises(SessionTimeError, match="given before"):
        m.tab(BODY)["time_request"](minutes=30, reason="The merge moved two files!")


def test_one_that_neither_asks_nor_closes_or_works_on_past_a_no_is_reported(h):
    m = Machine(h)
    _work(h, 75)
    [told] = h.events_of("session.unattended")
    assert "neither closed it nor asked" in told.data["message"]
    h.session.manage(BODY, True)
    h.session.intent.tabs[BODY].busy = True
    m.tab(BODY)["time_request"](minutes=30, reason="a big test")
    m.tab(MACHINE)["approve_time"](BODY, False, "run the small one")
    assert any("is refused. Wrap up" in q["content"] for q in m.queued(BODY))
    assert h.events_of("session.unexplained") == []
    _work(h, 11)
    assert len(h.events_of("session.unexplained")) == 1
    assert any(q["cause"] == "coordinator.session_over" for q in m.queued(MACHINE))


def test_the_user_answers_for_a_tab_nobody_manages(h):
    m, permissions = Machine(h), Permissions(h.session, h.events)
    for answer, granted in (("yes", 80), ("no", 80)):
        m.tab(BODY)["time_request"](minutes=20, reason=f"a cause, {answer}")
        m.coordinator._offer_asks()
        [item] = m.questions.pending()
        assert "20 min more" in item["message"]
        m.questions.answer(item["id"], answer)
        for event in permissions._sub.drain(timeout=0.05):
            permissions.on_event(event)
        assert h.session.session_time.view(BODY)["granted_minutes"] == granted
        assert h.session.session_time.requests() == []


def test_a_session_that_ran_over_is_not_ended_without_its_lesson(h):
    m = Machine(h)
    h.session.manage(BODY, True)
    h.session.intent.tabs[BODY].busy = True
    _work(h, 61)
    with pytest.raises(SessionTimeError, match="session_lesson"):
        m.tab(BODY)["end_conversation"]()
    with pytest.raises(SessionTimeError, match="session_lesson"):
        m.tab(BODY)["session_close"](did="the merge")
    h.session.intent.tabs[BODY].busy = False
    with pytest.raises(SessionTimeError, match="session_lesson"):
        m.tab(MACHINE)["restart_fresh"](BODY, documents_ready=True)
    m.tab(BODY)["session_lesson"](cause="a 50-year run to find a year-1 bug",
                                  change="run one year first")
    assert h.events_of("session.overran_again") == [], "the first lesson has none before it"

    started = m.tab(MACHINE)["restart_fresh"](BODY, documents_ready=True)["tab"]
    [opening] = [q for q in m.queued(started) if q["cause"] == "coordinator.restarted"]
    assert "granted 60 min" in opening["content"] and "run one year first" in opening["content"]
    assert _worked(h, started) == 0
    h.session.session_time.tick(0)
    lesson, ended = m.tab(MACHINE)["session_ledger"]("myapi")["rows"]
    assert (lesson["kind"], ended["kind"], ended["worked_minutes"]) == ("lesson", "session", 61)
    with pytest.raises(SessionError, match="only the machine tab"):
        m.tab(started)["session_ledger"]("myapi")


def test_running_over_again_sends_the_janitor_to_judge_the_lessons(h):
    m = Machine(h)
    for cause in ("a rerun", "a wait"):
        h.session.intent.tabs[BODY].busy = True
        _work(h, 61)
        m.tab(BODY)["session_lesson"](cause=cause, change="read the last run's trace")
        assert m.tab(BODY)["session_close"](did="a step")["worked_minutes"] == 0
    [again] = h.events_of("session.overran_again")
    assert again.type in TAKEN and again.data["earlier"][0]["cause"] == "a rerun"


def test_a_session_within_its_time_closes_without_one(h):
    m = Machine(h)
    h.session.intent.tabs[BODY].busy = True
    _work(h, 20)
    assert m.tab(BODY)["session_close"](did="the parser")["closed_after_minutes"] == 20
    assert m.tab(BODY)["status"]()["session_time"]["worked_minutes"] == 0


def test_a_general_lesson_is_asked_of_the_keeper_and_a_projects_own_is_not(h):
    m = Machine(h)
    for cause in ("the sim's year-1 bug", "a long run to find a bug"):
        m.tab(BODY)["session_lesson"](cause=cause, change="a pointed test first")
    own, general = [r["id"] for r in m.tab(MACHINE)["session_ledger"]("myapi")["rows"]]
    mark = m.tab(MACHINE)["lesson_mark"]
    assert mark("myapi", own, "project") == {"lesson": own, "scope": "project"}
    with pytest.raises(SessionTimeError, match="guidance"):
        mark("myapi", general, "general")
    filed = mark("myapi", general, "general", "Find a bug with a pointed test.")["feature"]
    asked = m.coordinator.faults.get(filed)
    assert "Find a bug with a pointed test." in asked["body"] and general in asked["body"]
    with pytest.raises(SessionTimeError, match="already"):
        mark("myapi", general, "project")
    with pytest.raises(SessionError, match="only the machine tab"):
        m.tab(BODY)["lesson_mark"]("myapi", own, "project")
