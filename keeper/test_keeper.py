"""The keeper's decisions (keeper.py's module docstring), against doubles for the clock, the
VM, Claude Code and ntfy."""
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import keeper as k  # noqa: E402

T0 = 1_800_000_000.0
HEALTHY = {"reachable": True, "daemon": "active", "restarts": 0, "line_out": None,
           "held": False, "hold": None,
           "run_working": True, "last_event": {"type": "agent.busy", "age_s": 30},
           "faults": [], "faults_error": None, "plan": None, "unreachable": None}
FAULT = {"id": "fault-1", "title": "jobs of an earlier tab no tab can stop",
         "body": "job_stop: no such job", "affects": ["tab-2"], "status": "open"}


class World:
    def __init__(self, tmp: Path) -> None:
        self.paths = k.Paths(work=tmp / "RaiGolmi", launcher_home=tmp / "launcher",
                             key=tmp / "root" / "keeper_ed25519",
                             credential=tmp / "root" / ".keeper-credential")
        self.paths.launcher_home.mkdir(parents=True)
        (self.paths.launcher_home / "settings.ini").write_text("memory=8\nntfy-topic=raigolmi-test\n")
        self.now = T0
        self.vm = dict(HEALTHY)
        self.sessions: list[str] = []
        self.verdict = "KEEPER: not fixed: still down"
        # What read_outcome says beyond the verdict.
        self.outcome = {"reached": True, "signed_out": False, "unreached": None, "others": {}}
        self.signed_in = True
        self.refused: list[str | None] = []
        self.pushes: list[tuple[str, str, str]] = []
        self.told: list[list[str]] = []
        self.reports: list[dict] = []
        # The session's log as it stands at each beat, and what each beat told the session.
        self.log: list[dict] = []
        self.said: list[str] = []
        self.during = lambda: None
        self.vm_answers = True
        self.reaches = True
        self.keeper = self.make()

    def make(self) -> k.Keeper:
        return k.Keeper(self.paths, lambda: self.now, lambda: self.now, lambda: self.vm, self.run,
                        self.ready,
                        lambda topic, title, message: self.pushes.append((topic, title, message)),
                        self.tell, lambda: "Push nowhere.\n\n", lambda: self.reaches)

    def ready(self, refused: str | None) -> tuple[str, str]:
        self.refused.append(refused)
        if refused == "token-1":
            return "signed_out", "Claude refused its sign-in"
        return ("ready", "") if self.signed_in else ("signed_out", "it has no sign-in")

    def tell(self, args: list[str], stdin: str | None = None) -> dict:
        """raigolmid's faults.py as `rai keeper` reaches it: a taken or deferred fault is still
        listed, one answered otherwise is not."""
        if args[0] == "report":
            self.reports.append(json.loads(stdin))
            sent = self.reports[-1].get("transcript")
            return {"ok": True, "result": {
                "held": sent and sent["after"] + len(sent["entries"]),
                "faults": [{"taken_at": None, "notes": [], **f} for f in self.vm["faults"]]}}
        self.told.append(args)
        if not self.vm_answers:
            return {"ok": False, "error": "TimeoutError: timed out"}
        if args[0] == "take":
            self.vm["faults"] = [{**f, "status": "taken"} if f["id"] == args[1] else f
                                 for f in self.vm["faults"]]
        if args[0] == "answer" and args[2] == "deferred":
            self.vm["faults"] = [{**f, "status": "deferred"} if f["id"] == args[1] else f
                                 for f in self.vm["faults"]]
        elif args[0] == "answer":
            self.vm["faults"] = [f for f in self.vm["faults"] if f["id"] != args[1]]
        return {"ok": True, "result": {}}

    def run(self, prompt: str, session_id: str, log: k.Log, beat) -> dict:
        self.sessions.append(prompt)
        log.path.parent.mkdir(parents=True, exist_ok=True)
        log.path.write_text("".join(json.dumps(row) + "\n" for row in self.log))
        self.said += beat()
        self.during()
        self.said += beat()
        return {"verdict": self.verdict, **self.outcome, "token": "token-1"}

    def launcher(self, state: str, written: float | None = None) -> None:
        """The launcher in `state`, writing launcher.json at every check as a live one does,
        or, given `written`, last writing it then."""
        self.state, self.written = state, written
        self._write()

    def _write(self) -> None:
        k.write_json(self.paths.launcher_json, {
            "state": self.state, "pid": 4242,
            "at": k.iso(self.now if self.written is None else self.written),
            "why": None, "recoveries": 0, "last_request": None})

    def check(self, after: float = 0) -> dict:
        self.now += after
        self._write()
        self.keeper.check()
        return json.loads(self.paths.keeper_json.read_text())

    def inbox(self) -> list[dict]:
        return k.pending_requests(self.paths)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_healthy_does_nothing(world: World) -> None:
    world.launcher("running")
    assert world.check()["state"] == "healthy"
    assert world.sessions == [] and world.pushes == [] and world.inbox() == []


def test_keeper_json_names_the_keeper_py_it_runs(world: World) -> None:
    world.launcher("running")
    source = hashlib.sha256(Path(k.__file__).read_bytes()).hexdigest()
    assert world.check()["source"] == source


def test_closed_is_respected_even_when_stale(world: World) -> None:
    world.launcher("closed", written=T0 - 3 * 86400)
    world.vm = {"reachable": False, "error": "refused"}
    for _ in range(30):
        assert world.check(after=k.CHECK_SECONDS)["state"] == "closed"
    assert world.sessions == [] and world.pushes == [] and world.inbox() == []


def test_a_vm_alone_without_the_api_is_failing_and_a_pc_without_it_is_waited_out(world: World) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "unreachable": {"since": T0, "cause": "network"}}
    world.reaches = False
    for _ in range(30):
        assert world.check(after=k.CHECK_SECONDS)["state"] == "held"
    assert world.sessions == [] and world.pushes == []
    world.reaches = True
    assert world.check(after=k.CHECK_SECONDS)["state"] == "failing"
    assert len(world.sessions) == 1


def test_usage_hold_does_nothing(world: World) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "held": True, "last_event": {"type": "account.probed", "age_s": 9000}}
    for _ in range(30):
        assert world.check(after=k.CHECK_SECONDS)["state"] == "held"
    assert world.sessions == [] and world.pushes == []


def test_stale_launcher_is_asked_to_start_then_a_session(world: World) -> None:
    world.launcher("running", written=T0 - 10 * k.LAUNCHER_STALE_SECONDS)
    world.check()
    assert world.inbox() == [], "unchanged is measured from when the keeper first read it"
    world.check(after=k.LAUNCHER_STALE_SECONDS + 1)
    assert [r["request"] for r in world.inbox()] == ["start"]
    world.check(after=k.CHECK_SECONDS)
    assert len(world.inbox()) == 1, "one start request, not one per check"
    assert world.sessions == []
    world.check(after=k.START_GRACE_SECONDS)
    assert len(world.sessions) == 1


def test_a_launcher_closed_for_an_upgrade_is_gone_only_once_setup_is_overdue(world: World) -> None:
    world.launcher("upgrading", written=T0)
    world.check()
    for _ in range(k.TRANSITION_SECONDS // k.CHECK_SECONDS):
        assert world.check(after=k.CHECK_SECONDS)["state"] == "waiting"
    assert world.inbox() == [] and world.sessions == []
    world.check(after=k.CHECK_SECONDS)
    assert [r["request"] for r in world.inbox()] == ["start"]


def test_gave_up_starts_a_session_at_once(world: World) -> None:
    world.launcher("gave_up")
    report = world.check()
    assert len(world.sessions) == 1
    assert "gave up" in world.sessions[0]
    assert report["incident"]["sessions"][0]["resume"].endswith(report["incident"]["sessions"][0]["id"])
    world.check(after=k.CHECK_SECONDS)
    assert len(world.sessions) == 1, "the second session waits for the first's work to take"


def test_failure_waits_its_grace_before_a_session(world: World) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "daemon": "failed"}
    world.check()
    assert world.sessions == []
    world.check(after=k.FAILING_SECONDS)
    assert len(world.sessions) == 1


def test_silent_events_during_a_run_fail_but_not_outside_one(world: World) -> None:
    world.launcher("running")
    quiet = {"type": "agent.idle", "age_s": k.EVENTS_SILENT_SECONDS + 60}
    world.vm = {**HEALTHY, "run_working": False, "last_event": quiet}
    assert world.check()["state"] == "healthy"
    world.vm = {**HEALTHY, "run_working": True, "last_event": quiet}
    assert world.check()["state"] == "failing"


def test_a_run_whose_every_tab_waits_on_the_user_is_not_working() -> None:
    def intent(*tabs: dict, ended: float | None = None) -> dict:
        return {"run": {"ended": ended},
                "tabs": {"tab-1": {"managed": False, "status": "running", "held": None},
                         **{f"tab-{n}": t for n, t in enumerate(tabs, 2)}}}
    running = {"managed": True, "status": "running", "held": None}
    paused = {"managed": True, "status": "paused", "held": None}
    held = {"managed": True, "status": "running", "held": {"until": None}}
    assert k.run_working(intent(running, paused))
    assert not k.run_working(intent(paused))
    assert not k.run_working(intent(paused, held))
    assert not k.run_working(intent())
    assert not k.run_working(intent(running, ended=T0))
    assert not k.run_working({"run": None, "tabs": {}})
    assert not k.run_working(None)


def test_the_probe_script_compiles() -> None:
    compile(k.PROBE_SCRIPT, "probe", "exec")


def test_repeated_failure_alerts_once_then_daily_then_recovers(world: World) -> None:
    world.launcher("gave_up")
    world.check()
    for _ in range(3):
        world.check(after=k.FAILING_SECONDS)
    assert len(world.sessions) == k.SESSIONS_PER_INCIDENT
    assert "Earlier keeper sessions" in world.sessions[1]
    assert len(world.pushes) == 1
    assert world.pushes[0][:2] == ("raigolmi-test", k.ALERT_NOT_FIXED[0])
    for _ in range(10):
        world.check(after=k.CHECK_SECONDS)
    assert len(world.pushes) == 1
    world.check(after=k.REALERT_SECONDS)
    assert len(world.pushes) == 2
    world.launcher("running")
    report = world.check(after=k.CHECK_SECONDS)
    assert report["state"] == "healthy" and report["incident"] is None
    assert world.pushes[-1][1] == k.ALERT_RECOVERED[0]
    assert len(world.sessions) == k.SESSIONS_PER_INCIDENT


def test_not_signed_in_alerts_without_a_session(world: World) -> None:
    world.signed_in = False
    world.launcher("gave_up")
    world.check()
    world.check(after=k.CHECK_SECONDS)
    assert world.sessions == []
    assert [p[1:] for p in world.pushes] == [k.ALERT_SIGNED_OUT]
    assert "restart" not in world.pushes[0][2].lower()


def test_incident_survives_a_keeper_restart(world: World) -> None:
    world.launcher("gave_up")
    world.check()
    world.check(after=k.FAILING_SECONDS)
    world.keeper = world.make()
    world.check(after=k.FAILING_SECONDS)
    assert len(world.sessions) == k.SESSIONS_PER_INCIDENT and len(world.pushes) == 1


def test_an_incident_ends_while_the_keeper_is_away(world: World) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "daemon": "inactive"}
    world.check()
    world.now += 16 * 3600
    world.keeper = world.make()
    report = world.check()
    assert report["state"] == "failing" and report["last_incident"]["ended_as"] == "unwatched"
    assert world.sessions == [], "a VM booting after the PC was off is given a failure's time"
    world.check(after=k.FAILING_SECONDS)
    assert len(world.sessions) == 1


def test_verdict_read_from_stream_json(tmp_path: Path) -> None:
    log = tmp_path / "s.log"
    log.write_text("\n".join([
        json.dumps({"type": "system", "subtype": "init"}),
        "not json",
        json.dumps({"type": "result", "is_error": False,
                    "result": "Restarted the daemon.\nKEEPER: fixed"})]))
    assert k.read_outcome(log) == {"verdict": "KEEPER: not fixed: Claude never answered: "
                                              "Restarted the daemon.\nKEEPER: fixed",
                                   "ended": True, "reached": False, "signed_out": False,
                                   "unreached": "Claude never answered: Restarted the daemon.\nKEEPER: fixed",
                                   "others": {}}
    log.write_text("\n".join([
        json.dumps({"type": "assistant", "message": {"content": []}}),
        json.dumps({"type": "result", "is_error": False,
                    "result": "Restarted the daemon.\nKEEPER: fixed"})]))
    assert k.read_outcome(log) == {"verdict": "KEEPER: fixed", "ended": True, "reached": True,
                                   "signed_out": False, "unreached": None, "others": {}}
    log.write_text("\n".join([
        json.dumps({"type": "assistant", "message": {"content": []}}),
        json.dumps({"type": "result", "result": "KEEPER fault-2: fixed\nKEEPER fault-3: fixed"}),
        json.dumps({"type": "result", "result": "KEEPER fault-3: not fixed: half\nKEEPER: fixed"})]))
    assert k.read_outcome(log)["others"] == {"fault-2": "fixed", "fault-3": "not fixed: half"}
    log.write_text(json.dumps({"type": "result", "is_error": True, "api_error_status": 529,
                               "result": "overloaded"}))
    assert k.read_outcome(log)["unreached"].startswith("the API answered 529")
    log.write_text(json.dumps({"type": "result", "is_error": True, "api_error_status": 401,
                               "result": "OAuth token has expired"}))
    outcome = k.read_outcome(log)
    assert outcome["signed_out"] and outcome["unreached"] is None
    # The network gone, as Claude Code 2.1 ends on it: its own words as an assistant message, and a
    # result with no status. A session cut off after Claude had answered is no more finished.
    gone = [json.dumps({"type": "assistant", "is_api_error_message": True, "message": {"content": [
                {"type": "text", "text": "API Error: Can't reach the API server"}]}}),
            json.dumps({"type": "result", "subtype": "success", "is_error": True,
                        "api_error_status": None, "api_error": "connection_failed",
                        "result": "API Error: Can't reach the API server"})]
    log.write_text("\n".join(gone))
    outcome = k.read_outcome(log)
    assert not outcome["reached"]
    assert outcome["unreached"].startswith("the API was not reached (connection_failed)")
    log.write_text("\n".join([json.dumps({"type": "assistant"}), *gone]))
    outcome = k.read_outcome(log)
    assert outcome["reached"] and outcome["unreached"] is not None


def test_key_is_appended_once(world: World, tmp_path: Path) -> None:
    world.paths.authorized_keys.parent.mkdir(parents=True)
    world.paths.authorized_keys.write_text("ssh-ed25519 AAAAother dev")
    k.ensure_key(world.paths)
    k.ensure_key(world.paths)
    lines = world.paths.authorized_keys.read_text().splitlines()
    assert lines[0] == "ssh-ed25519 AAAAother dev" and len(lines) == 2
    assert lines[1].endswith("raigolmi-keeper")


def test_a_fault_from_the_machine_tab_is_taken_worked_and_answered_fixed(world: World) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "faults": [FAULT]}
    world.verdict = k.FIXED
    report = world.check()
    assert len(world.sessions) == 1, "a fault is acted on at once"
    assert "job_stop: no such job" in world.sessions[0] and "tab-2" in world.sessions[0]
    assert world.told[0][:2] == ["take", "fault-1"], "taken before the session"
    assert world.told[-1] == ["answer", "fault-1", "fixed"]
    assert report["incident"] is None and report["last_incident"]["ended_as"] == "answered fixed"
    assert world.check(after=k.CHECK_SECONDS)["state"] == "healthy"
    assert world.pushes == []


def test_a_fault_not_fixed_by_its_sessions_is_answered_with_words_and_never_alerted(world: World) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "faults": [FAULT]}
    world.check()
    assert len(world.sessions) == 1 and not any(t[0] == "answer" for t in world.told), \
        "a session is left: the fault stays the keeper's"
    world.check(after=k.CHECK_SECONDS)
    assert len(world.sessions) == k.SESSIONS_PER_INCIDENT, "the next check's, with no wait"
    assert "Earlier keeper sessions" in world.sessions[1]
    assert world.told[-1] == ["answer", "fault-1", "not_fixed", "still down"]
    for _ in range(3):
        assert world.check(after=k.CHECK_SECONDS)["state"] == "healthy"
    assert world.pushes == [], "a fault is the machine tab's alone: the run goes on around it"


FEATURE = {"id": "feature-1", "kind": "feature", "title": "a pause button for the run",
           "body": "the owner wants to pause every tab at once", "affects": [], "status": "open"}


def test_a_feature_waits_behind_a_fault_and_is_built_without_an_alert(world: World) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "faults": [FAULT, FEATURE]}
    world.verdict = k.FIXED
    world.check()
    assert world.told[0][:2] == ["take", "fault-1"], "the fault first"
    world.told.clear()
    world.verdict = "KEEPER: not fixed: needs a design call"
    report = world.check(after=k.CHECK_SECONDS)
    assert report["incident"]["reason"].startswith("the owner asked for a feature")
    assert world.told[0][:2] == ["take", "feature-1"]
    assert "pause every tab at once" in world.sessions[-1]
    world.check(after=k.CHECK_SECONDS)
    assert world.told[-1] == ["answer", "feature-1", "not_fixed", "needs a design call"]
    assert world.pushes == [], "a feature not built is the owner's news, not the PC's"
    assert world.check(after=k.CHECK_SECONDS)["state"] == "healthy"


def test_an_answer_the_vm_did_not_take_is_sent_again_and_its_fault_not_reworked(world: World) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "faults": [FAULT]}
    world.verdict = k.FIXED
    world.check()
    world.vm_answers = False
    world.told.clear()
    world.keeper.unanswered = {"fault-1": {"verdict": "fixed", "words": ""}}
    world.vm["faults"] = [FAULT]
    assert world.check(after=k.CHECK_SECONDS)["unanswered"] == {
        "fault-1": {"verdict": "fixed", "words": ""}}
    assert len(world.sessions) == 1, "a fault answered is not worked again"
    world.vm_answers = True
    world.keeper = world.make()
    report = world.check(after=k.CHECK_SECONDS)
    assert report["unanswered"] == {} and world.told[-1] == ["answer", "fault-1", "fixed"]
    assert len(world.sessions) == 1


def test_a_fault_while_claude_code_cannot_run_is_answered_not_fixed(world: World) -> None:
    world.signed_in = False
    world.launcher("running")
    world.vm = {**HEALTHY, "faults": [FAULT]}
    world.check()
    assert world.sessions == []
    assert world.told[-1][:3] == ["answer", "fault-1", "not_fixed"]
    assert "no sign-in" in world.told[-1][3] and world.pushes == []


def spend_sessions(world: World) -> None:
    """A gave_up incident through both its sessions."""
    world.check()
    world.check(after=k.FAILING_SECONDS)
    assert len(world.sessions) == k.SESSIONS_PER_INCIDENT


def test_gave_up_with_sessions_spent_keeps_asking_to_start(world: World) -> None:
    world.launcher("gave_up")
    spend_sessions(world)
    world.check(after=k.FAILING_SECONDS)
    assert [r["request"] for r in world.inbox()] == ["start"]
    for p in world.paths.inbox.glob("*.json"):
        p.unlink()                      # the door took it, and the launcher gave up again
    world.check(after=k.CHECK_SECONDS)
    assert world.inbox() == [], "spaced, not one per check"
    world.check(after=k.START_RETRY_SECONDS)
    assert [r["request"] for r in world.inbox()] == ["start"]
    assert len(world.sessions) == k.SESSIONS_PER_INCIDENT


def plan(course: float) -> dict:
    return {"status": "allowed", "read_at": T0, "windows": {
        "7d": {"used": 0.3, "resets_at": T0 + 86400, "passed": 0.5, "on_course_for": 0.6},
        "5h": {"used": 0.5, "resets_at": T0 + 3600, "passed": 0.5, "on_course_for": course}}}


def test_a_fault_past_the_plans_course_is_worked_narrower_never_held(world: World) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "faults": [FAULT], "plan": plan(1.4)}
    world.verdict = k.FIXED
    world.check()
    assert len(world.sessions) == 1, "pacing never holds a repair back"
    assert "5h window is on course for 1.4" in world.sessions[0] and "narrower" in world.sessions[0]


def test_a_fault_under_the_usage_limit_is_deferred_once_then_taken_up(world: World) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "faults": [FAULT], "held": True}
    assert world.check()["state"] == "held" and world.sessions == []
    assert world.told[-1][:3] == ["answer", "fault-1", "deferred"]
    told = len(world.told)
    world.check(after=k.CHECK_SECONDS)
    assert len(world.told) == told, "deferred once, not at every check"
    world.vm["held"] = False
    world.verdict = k.FIXED
    world.check(after=k.CHECK_SECONDS)
    assert len(world.sessions) == 1 and world.told[-1] == ["answer", "fault-1", "fixed"]
    assert "narrower" not in world.sessions[0]


def test_faults_are_not_bounded_by_a_day_count(world: World) -> None:
    world.launcher("running")
    world.verdict = k.FIXED
    for n in range(6):
        world.vm = {**HEALTHY, "faults": [{**FAULT, "id": f"fault-{n}"}]}
        world.check(after=k.CHECK_SECONDS)
    assert len(world.sessions) == 6




def test_a_daemon_crash_loop_is_failing_and_one_restart_is_not(world: World) -> None:
    world.launcher("running")
    world.check()
    world.vm = {**HEALTHY, "restarts": 1}
    assert world.check(after=k.CHECK_SECONDS)["state"] == "healthy"
    world.vm = {**HEALTHY, "restarts": 2}
    report = world.check(after=k.CHECK_SECONDS)
    assert report["state"] == "failing" and "restarted raigolmid 2 times" in report["why"]
    world.vm = {**HEALTHY, "restarts": 2}
    assert world.check(after=k.DAEMON_RESTART_WINDOW + 1)["state"] == "healthy"
    world.vm = {**HEALTHY, "restarts": 0}
    assert world.check(after=k.CHECK_SECONDS)["state"] == "healthy", "a guest booted again"


def test_sessions_claude_never_answered_do_not_count_and_a_day_of_them_is_told(world: World) -> None:
    world.outcome = {"reached": False, "signed_out": False, "unreached": "Claude never answered: offline", "others": {}}
    world.launcher("gave_up")
    world.check()
    for _ in range(4):
        world.check(after=k.FAILING_SECONDS)
    assert len(world.sessions) == 5 and world.pushes == []
    for _ in range(int(k.UNREACHED_SECONDS // k.FAILING_SECONDS)):
        world.check(after=k.FAILING_SECONDS)
    assert [p[1:] for p in world.pushes] == [k.ALERT_UNREACHED]
    world.outcome = {"reached": True, "signed_out": False, "unreached": None, "others": {}}
    before = len(world.sessions)
    world.check(after=k.FAILING_SECONDS)
    world.check(after=k.FAILING_SECONDS)
    assert len(world.sessions) == before + 2, "both of the incident's sessions are still its own"


def test_staleness_is_by_the_keepers_clock_not_the_launchers(world: World) -> None:
    world.launcher("running")
    world.check()
    for n in range(5):                  # a launcher whose clock is hours behind, still writing
        world.written = T0 - 5 * 3600 + n
        assert world.check(after=k.CHECK_SECONDS * 2)["state"] == "healthy"
    report = world.check(after=k.LAUNCHER_STALE_SECONDS + 1)
    assert report["state"] == "failing" and "has not written" in report["why"]


def test_claude_ready_answers_rather_than_raises(world: World, monkeypatch) -> None:
    assert k.claude_ready(world.paths, None)[0] == "signed_out", "no credential copied"
    world.paths.credential.parent.mkdir(parents=True, exist_ok=True)
    world.paths.credential.write_text("CLAUDE_CODE_OAUTH_TOKEN=sk-token\n")
    assert k.claude_ready(world.paths, k.fingerprint("sk-token")) == (
        "signed_out", "Claude refused the machine's agent credential")

    def hangs(*args, **kwargs):
        raise k.subprocess.TimeoutExpired(args[0], k.CLAUDE_STATUS_SECONDS)
    monkeypatch.setattr(k.subprocess, "run", hangs)
    assert k.claude_ready(world.paths, None)[0] == "cannot_run"


def test_the_loop_outlives_a_check_that_raises(world: World, monkeypatch) -> None:
    checks = []

    def check(self) -> None:
        checks.append(1)
        raise ValueError("launcher.json names state 'odd'")

    def sleep(seconds: float) -> None:
        if len(checks) == 3:
            raise KeyboardInterrupt
    monkeypatch.setattr(k.Keeper, "check", check)
    monkeypatch.setattr(k, "ensure_key", lambda paths: None)
    monkeypatch.setattr(k.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        k.loop(world.paths)
    assert len(checks) == 3


def test_the_loop_goes_on_as_the_keeper_py_a_release_wrote(world: World, monkeypatch) -> None:
    """With requests waiting a session follows the last within a minute, so the loop itself takes
    the new one up before its next check rather than wait to be restarted."""
    did: list[str] = []

    class Gone(BaseException):
        pass

    def execv(program: str, args: list[str]) -> None:
        did.append(f"as {program}")
        raise Gone

    monkeypatch.setattr(k.Keeper, "check", lambda self: did.append("check"))
    monkeypatch.setattr(k, "ensure_key", lambda paths: None)
    monkeypatch.setattr(k.os, "execv", execv)
    monkeypatch.setattr(k.time, "sleep", lambda s: monkeypatch.setattr(
        k, "source_now", lambda: "a release's"))
    with pytest.raises(Gone):
        k.loop(world.paths)
    assert did == ["check", f"as {sys.executable}"]


def test_a_session_is_said_to_the_vm_before_it_starts(world: World) -> None:
    """What the machine tab says to "the running session" finds it from its first moment."""
    world.launcher("running")
    world.vm = {**HEALTHY, "faults": [FAULT]}
    known: list[dict] = []
    world.keeper.runner = lambda prompt, sid, log, beat: known.append(
        {**world.reports[-1]["session"], "ran": sid}) or {"verdict": k.FIXED, **world.outcome, "token": "t"}
    world.check()
    [session] = known
    assert session["on"] == "fault-1" and session["id"] == session["ran"]


def test_a_session_that_ended_leaves_a_keeper_that_is_there(world: World) -> None:
    """The launcher makes the container again between sessions, for a keeper it finds there."""
    world.launcher("running")
    world.vm = {**HEALTHY, "faults": [FAULT]}

    def runner(prompt: str, sid: str, log: k.Log, beat) -> dict:
        world.now += 5400
        return {"verdict": k.FIXED, **world.outcome, "token": "t"}

    world.keeper.runner = runner
    report = world.check()
    assert report["state"] != "repairing" and report["at"] == k.iso(world.now)


def test_a_refused_sign_in_stops_sessions_and_says_so_plainly(world: World) -> None:
    world.outcome = {"reached": False, "signed_out": True, "unreached": None, "others": {}}
    world.launcher("gave_up")
    world.check()
    world.check(after=k.CHECK_SECONDS)
    assert len(world.sessions) == 1 and world.refused[-1] == "token-1"
    assert [p[1:] for p in world.pushes] == [k.ALERT_SIGNED_OUT]
    assert "Nothing to do; the owner will fix it when back." in world.pushes[0][2]


def test_one_alert_title_a_day_across_incidents_and_recovery_follows_a_superseded_one(world: World) -> None:
    world.launcher("gave_up")
    spend_sessions(world)
    world.check(after=k.FAILING_SECONDS)
    assert [p[1] for p in world.pushes] == [k.ALERT_NOT_FIXED[0]]
    world.launcher("running")
    world.vm = {**HEALTHY, "daemon": "failed"}
    world.check(after=k.CHECK_SECONDS)       # a new incident, the alerted one superseded
    world.check(after=k.FAILING_SECONDS)
    world.check(after=k.FAILING_SECONDS)
    world.check(after=k.FAILING_SECONDS)
    assert [p[1] for p in world.pushes] == [k.ALERT_NOT_FIXED[0]]
    world.vm = dict(HEALTHY)
    world.check(after=k.CHECK_SECONDS)
    assert world.pushes[-1][1] == k.ALERT_RECOVERED[0]


def test_working_again_only_when_healthy(world: World) -> None:
    world.launcher("gave_up")
    spend_sessions(world)
    world.check(after=k.FAILING_SECONDS)
    world.launcher("running")
    world.vm = {**HEALTHY, "held": True}
    assert world.check(after=k.CHECK_SECONDS)["state"] == "held"
    assert [p[1] for p in world.pushes] == [k.ALERT_NOT_FIXED[0]]
    world.vm = dict(HEALTHY)
    world.check(after=k.CHECK_SECONDS)
    assert world.pushes[-1][1] == k.ALERT_RECOVERED[0]


def test_the_line_outs_word_stands(world: World) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "daemon": "failed", "line_out": {"sent": {"disk_full": T0 - 3600}}}
    world.check()
    for _ in range(4):
        world.check(after=k.FAILING_SECONDS)
    assert len(world.sessions) == k.SESSIONS_PER_INCIDENT, "it may still run its sessions"
    assert world.pushes == []
    world.vm = dict(HEALTHY)
    world.check(after=k.CHECK_SECONDS)
    assert world.pushes == [], "nothing was said, so no working again"



def test_the_machines_credential_is_copied_and_a_bad_read_keeps_the_last(world: World, monkeypatch) -> None:
    answers = iter([(0, "CLAUDE_CODE_OAUTH_TOKEN=sk-one\n", ""), (1, "", "No such file"),
                    (0, "CLAUDE_CODE_OAUTH_TOKEN=sk-onesk-one\nANTHROPIC_API_KEY=x\n", ""),
                    (0, "ANTHROPIC_API_KEY=sk-two\n", "")])
    monkeypatch.setattr(k, "vm_run", lambda client, command, timeout: next(answers))
    world.paths.credential.parent.mkdir(parents=True, exist_ok=True)
    for expected in ("sk-one", "sk-one", "sk-one", "sk-two"):
        k.copy_credential(world.paths, None)
        env, token = k.claude_env(world.paths)
        assert token == k.fingerprint(expected)
    assert env["ANTHROPIC_API_KEY"] == "sk-two" and "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert world.paths.credential.stat().st_mode & 0o777 == 0o600


def github(login: str | None, forks: dict[str, str]):
    """GitHub as gh reaches it: `login` signed in (None: no sign-in), and `forks` its fork of
    each repository it has one of, by name, as `full_name<TAB>push`."""
    def run(args: list[str]) -> tuple[int, str, str]:
        if login is None:
            return 4, "", "To get started with GitHub CLI, please run:  gh auth login"
        if args[1] == "user":
            return 0, login + "\n", ""
        repo = args[-3].split("/")[2]
        if args[1] == "--paginate":
            return 0, forks.get(repo, ""), ""
        return 0, f"{k.UPSTREAM}/{repo}\ttrue\n", ""
    return run


def test_a_sign_in_with_no_fork_is_told_to_push_nowhere() -> None:
    words = k.push_targets(github("someone", {"RaiGolmi": "someone/RaiGolmi\ttrue\n"}))
    assert "push `machine/someone` to `someone/RaiGolmi`" in words
    assert "raigolmi-packages: `someone` has no fork" in words
    assert f"to `{k.UPSTREAM}/" not in words


def test_a_fork_the_sign_in_cannot_push_to_is_no_fork() -> None:
    words = k.push_targets(github("someone", {"RaiGolmi": "someone/RaiGolmi\tfalse\n"}))
    assert "RaiGolmi: `someone` has no fork" in words


def test_the_owner_pushes_to_their_own_repositories() -> None:
    words = k.push_targets(github(k.UPSTREAM, {}))
    assert f"to `{k.UPSTREAM}/RaiGolmi`" in words and f"to `{k.UPSTREAM}/raigolmi-packages`" in words


def test_no_sign_in_pushes_nothing() -> None:
    words = k.push_targets(github(None, {}))
    assert "no GitHub sign-in" in words and "push nothing" in words


def test_a_sessions_prompt_says_where_it_may_push(world: World) -> None:
    world.launcher("gave_up")
    world.check()
    assert world.sessions and "Push nowhere." in world.sessions[0]


def test_the_keeper_reports_itself_and_its_session_to_the_vm(world: World) -> None:
    (world.paths.launcher_home / "release.txt").write_text("94bbe95\n")
    world.launcher("running")
    world.check()
    assert (world.reports[-1]["state"], world.reports[-1]["release"]) == ("healthy", "94bbe95")
    world.vm = {**HEALTHY, "faults": [FAULT]}
    world.check(after=k.CHECK_SECONDS)
    during, after = world.reports[-4], world.reports[-2]
    assert during["state"] == "repairing" and during["session"]["on"] == "fault-1"
    assert after["session"] is None and after["transcript"]["session"]["ended"]
    assert world.told[-1][:2] == ["note", "fault-1"] and "another takes it up" in world.told[-1][2]
    count = len(world.reports)
    world.vm = {"reachable": False, "error": "refused"}
    world.check(after=k.CHECK_SECONDS)
    assert len(world.reports) == count, "a VM that does not answer is not waited on again"


def said(*parts: dict, kind: str = "assistant", parent: str | None = None, **more) -> dict:
    return {"type": kind, "parent_tool_use_id": parent, "timestamp": "2027-01-15T08:00:00Z",
            "message": {"content": list(parts)}, **more}


def text(words: str) -> dict:
    return {"type": "text", "text": words}


def call(id: str, command: str) -> dict:
    return {"type": "tool_use", "id": id, "name": "Bash", "input": {"command": command}}


def answered(id: str, words: str) -> dict:
    return said({"type": "tool_result", "tool_use_id": id, "content": words}, kind="user")


def test_a_log_is_read_as_a_transcript_with_no_secret_in_it(tmp_path: Path) -> None:
    path = tmp_path / "s.log"
    log = k.Log(path, ("the-credential",))
    assert log.read().entries == []
    rows = [said(text("reading jobs.py")), said(call("t1", "cat x")),
            answered("t1", "gho_" + "a" * 36 + " the-credential " + "x" * 9000),
            said(text("a subagent's"), parent="t1")]
    whole = "".join(json.dumps(r) + "\n" for r in rows)
    path.write_text(whole + '{"type": "assis')
    roles = [(e["role"], e["text"][:30]) for e in log.read().entries]
    assert roles == [("assistant", "reading jobs.py"), ("tool", '{"command": "cat x"}'),
                     ("result", "[secret] [secret] " + "x" * 12)]
    assert "more characters" in log.entries[-1]["text"]
    path.write_text(whole + json.dumps(said(text("found it"))) + "\n")
    assert [e["text"] for e in log.read().entries[3:]] == ["found it"], "read on from there"


def test_a_session_is_over_on_a_verdict_and_not_while_something_will_wake_it(tmp_path: Path) -> None:
    path = tmp_path / "s.log"
    log = k.Log(path)
    log.sent = 1

    def grow(*rows: dict) -> str | None:
        with path.open("a") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in rows)
        return log.read().over()
    prompt = said(text("the prompt"), kind="user", isReplay=True)
    assert grow(prompt, said(call("t1", "gh run watch 1"))) is None
    assert log.waiting_on() == {"t1": "gh run watch 1"}
    task = {"type": "system", "subtype": "background_tasks_changed"}
    assert grow({**task, "tasks": [{"task_id": "b1", "description": "the build"}]},
                {"type": "system", "subtype": "task_started", "task_id": "b1", "tool_use_id": "t1"},
                answered("t1", "in the background"),
                {"type": "result", "result": "waiting for it"}) is None
    assert log.waiting_on() == {"b1": "gh run watch 1"}
    assert grow({**task, "tasks": []}) == "silent"
    log.sent += 1
    assert log.over() is None, "a message on its way starts another turn"
    assert grow(said(text("go on"), kind="user", isReplay=True),
                {"type": "result", "result": "done\nKEEPER: fixed"}) == "done"


class Notes:
    """raigolmid's notes on one fault, as `rai keeper` reaches them."""

    def __init__(self, *texts: str) -> None:
        self.notes = [{"n": n, "from": "machine", "at": T0, "text": t, "read_at": None}
                      for n, t in enumerate(texts, 1)]
        self.answers = True

    def tell(self, args: list[str]) -> dict:
        if not self.answers:
            return {"ok": False, "error": "TimeoutError: timed out"}
        if args[0] == "note":
            self.notes.append({"n": len(self.notes) + 1, "from": "keeper", "at": T0,
                               "text": args[2], "read_at": None})
            return {"ok": True, "result": self.notes[-1]}
        if args[0] == "waiting":
            return {"ok": True, "result": {"faults": [{"id": "fault-1", "status": "taken"},
                                                      {"id": "fault-2", "status": "open"}]}}
        shown = [dict(n) for n in self.notes]
        for n in self.notes:
            if "--read" in args and n["from"] == "machine" and n["n"] <= int(args[3]):
                n["read_at"] = T0
        return {"ok": True, "result": {"notes": shown}}


def test_a_restart_is_held_for_notes_not_read_then_said_first(capsys) -> None:
    vm = Notes("hold the upgrade, a 40-min build is running")
    assert not k.before_restart(vm.tell, "upgrade", "the fix is released")
    assert "40-min build" in capsys.readouterr().out
    assert k.before_restart(vm.tell, "upgrade", "the fix is released")
    assert vm.notes[-1]["from"] == "keeper" and "will restart" in vm.notes[-1]["text"]
    vm.answers = False
    assert k.before_restart(vm.tell, "restart", "ssh is dead"), "the cure is not held"


def test_the_drill_says_the_keeper_will_be_away_before_it_is_asked_for(monkeypatch, tmp_path) -> None:
    paths = k.Paths(work=tmp_path / "RaiGolmi", launcher_home=tmp_path / "launcher")
    monkeypatch.setattr(k, "Paths", lambda: paths)
    said: list[list[str]] = []
    answers = iter([{"ok": False, "error": "timed out"}, {"ok": True, "result": {}}])
    monkeypatch.setattr(k, "rai_keeper", lambda paths, args: (said.append(args), next(answers))[1])
    assert k.main(["request", "stop-wsl", "a drill"]) == 1 and k.pending_requests(paths) == []
    assert k.main(["request", "stop-wsl", "a drill"]) == 0
    assert [r["request"] for r in k.pending_requests(paths)] == ["stop-wsl"]
    assert said[-1] == ["away", str(k.DRILL_SECONDS), "a drill"]


def test_a_session_starts_with_the_notes_left_on_its_fault(world: World, monkeypatch) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "faults": [FAULT]}
    answer = world.tell
    note = {"n": 1, "from": "machine", "at": T0, "text": "it happens on tab-3 too", "read_at": None}
    monkeypatch.setattr(world.keeper, "tell", lambda args, stdin=None: (
        {"ok": True, "result": {**FAULT, "notes": [note]}} if args[0] == "take" else answer(args, stdin)))
    during: list[bool] = []
    run = world.keeper.runner
    monkeypatch.setattr(world.keeper, "runner", lambda *a: (
        during.append(k.in_session(world.paths)), run(*a))[1])
    world.check()
    assert ["notes", "fault-1", "--read", "1"] in world.told and world.said == []
    assert "it happens on tab-3 too" in world.sessions[0] and "notes fault-1" in world.sessions[0]
    assert during == [True] and not k.in_session(world.paths)


# Claude Code as `run_claude` drives it: each message on stdin is replayed and answered.
FAKE_CLAUDE = """
import json, sys
def row(**r): print(json.dumps(r), flush=True)
for n, line in enumerate(sys.stdin):
    said = json.loads(line)["message"]["content"]
    row(type="user", isReplay=True, message={"content": said})
    row(type="assistant", message={"content": [{"type": "text", "text": "on it"}]})
    row(type="result", result="KEEPER: fixed" if "verdict line" in said else "hm")
"""


@pytest.fixture
def claude(world: World, monkeypatch):
    """`run_claude` with the program given in Claude Code's place."""
    world.paths.credential.parent.mkdir(parents=True, exist_ok=True)
    world.paths.credential.write_text("CLAUDE_CODE_OAUTH_TOKEN=sk-token\n")
    world.paths.system_prompt.parent.mkdir(parents=True, exist_ok=True)
    world.paths.system_prompt.write_text("prompt")
    popen = k.subprocess.Popen
    monkeypatch.setattr(k.subprocess, "run", lambda *a, **kw: k.subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(k, "TURN_POLL_SECONDS", 0.05)
    monkeypatch.setattr(k, "BEAT_SECONDS", 0.1)
    log = k.Log(world.paths.sessions / "s.log")

    def run(program: list[str], beat) -> dict:
        monkeypatch.setattr(k.subprocess, "Popen", lambda command, **kw: popen(program, **kw))
        return k.run_claude(world.paths, "p", "s1", log, beat)
    run.log = log
    return run


def test_a_running_session_is_reported_and_one_past_its_time_ended(claude, monkeypatch) -> None:
    monkeypatch.setattr(k, "SESSION_SECONDS", 0.5)
    beats: list[int] = []
    outcome = claude(["sleep", "30"], lambda: beats.append(1) or [])
    assert "ran past" in outcome["verdict"] and len(beats) >= 2


def test_a_session_is_told_what_the_machine_tab_says_and_asked_once_for_its_verdict(claude) -> None:
    words = [[], ["From the machine tab: test it on tab-3"]]
    outcome = claude([sys.executable, "-c", FAKE_CLAUDE], lambda: words.pop(0) if words else [])
    assert outcome["verdict"] == k.FIXED
    assert [e["text"] for e in claude.log.entries if e["role"] == "user"] == [
        "p", "From the machine tab: test it on tab-3", k.NO_VERDICT]


def test_a_direction_goes_into_the_running_session_once(world: World) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "faults": [FAULT]}
    world.verdict = k.FIXED

    def direct() -> None:
        [taken] = world.vm["faults"]
        world.vm["faults"] = [{**taken, "notes": [{"n": 3, "text": "test it on tab-3 first"}]},
                              FEATURE]
    world.during = direct
    world.check()
    direction, filed = world.said
    assert "test it on tab-3 first" in direction and "does not widen" in direction
    assert "feature-1" in filed and "take <id>" in filed
    assert world.told.count(["notes", "fault-1", "--read", "3"]) == 1


def test_a_request_taken_along_has_its_own_answer(world: World) -> None:
    world.launcher("running")
    other = {**FAULT, "id": "fault-3", "title": "a similar one"}
    world.vm = {**HEALTHY, "faults": [FAULT, other]}
    world.verdict = k.FIXED

    def take() -> None:
        world.vm["faults"] = [{**f, "status": "taken", "taken_at": 5.0} for f in world.vm["faults"]]
    world.during = take
    world.outcome["others"] = {"fault-3": "not fixed: half of it"}
    world.check()
    assert "- fault-3: a similar one" in world.sessions[0]
    assert ["answer", "fault-1", "fixed"] in world.told
    assert [t for t in world.told if t[:2] == ["note", "fault-3"] and "half of it" in t[2]]
    world.outcome["others"] = {}
    world.check(after=k.CHECK_SECONDS)
    assert len(world.sessions) == 2 and "a similar one" in world.sessions[1]
    assert "half of it" not in world.sessions[1] and "Earlier keeper sessions" in world.sessions[1]
    world.vm["faults"] = [{**FAULT, "id": "fault-4"}, {**other, "id": "fault-5"}]
    world.outcome["others"] = {"fault-5": "fixed"}
    world.check(after=k.CHECK_SECONDS)
    assert ["answer", "fault-5", "fixed"] in world.told and world.vm["faults"] == []


def test_one_sent_back_starts_from_its_evidence_and_the_session_before(world: World) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "faults": [FAULT]}
    world.verdict = k.FIXED
    world.check()
    world.vm["faults"] = [{**FAULT, "answers": [{"verdict": "fixed", "sent_back_at": T0,
                                                 "evidence": "the notice names no zone"}]}]
    world.check(after=k.CHECK_SECONDS)
    assert "the notice names no zone" in world.sessions[1]
    assert "Earlier keeper sessions" in world.sessions[1]


def test_a_sessions_time_is_counted_by_what_it_waited_on(world: World) -> None:
    world.launcher("running")
    log = k.Log(world.paths.sessions / "x.log")
    log._calls = {"t1": "gh run watch 1"}
    beaten = k.Beaten(0, {})
    assert world.keeper._phase(log, beaten) == k.WORKING, "it only just started waiting"
    assert world.keeper._phase(log, beaten) == k.CI
    k.write_request(world.paths, "upgrade", "x", T0)
    assert world.keeper._phase(log, beaten) == k.SAFE_MOMENT
    world.launcher("upgrading")
    assert world.keeper._phase(log, beaten) == k.UPGRADE
    log._calls = {"t2": "pytest"}
    assert world.keeper._phase(log, beaten) == k.WORKING


def test_a_session_cut_off_with_its_keeper_is_ended_and_sent_whole(world: World) -> None:
    world.launcher("running")
    log = world.paths.sessions / "20270115T080000Z.log"
    log.parent.mkdir(parents=True)
    log.write_text(json.dumps(said(text("reading"))) + "\n")
    k.write_json(log.with_suffix(".json"), {
        "id": "s0", "on": ["fault-1"], "log": str(log), "notes": "n", "reason": "r",
        "started": k.iso(T0), "ended": None, "verdict": None, "time": {}, "sent": False})
    world.keeper = world.make()
    world.check()
    sent = world.reports[-1]["transcript"]
    assert sent["session"]["ended"] and [e["text"] for e in sent["entries"]] == ["reading"]
    assert sent["session"]["verdict"] == k.CUT_OFF
    count = len(world.reports)
    world.check(after=k.CHECK_SECONDS)
    assert len(world.reports) == count + 1 and "transcript" not in world.reports[-1]


def test_a_session_is_whole_on_the_vm_before_the_next_queued_one_runs(world: World) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "faults": [FAULT, {**FAULT, "id": "fault-2"}]}
    world.verdict, world.log = k.FIXED, [said(text("its last words"))]
    world.check()
    first = [r["transcript"] for r in world.reports if "transcript" in r][-1]
    assert first["session"]["verdict"] == k.FIXED and first["session"]["ended"]
    assert [e["text"] for e in first["entries"]] == ["its last words"]
    assert len(world.sessions) == 1


def test_an_ended_session_still_owed_is_sent_as_the_next_one_starts(world: World) -> None:
    """With the running one named still, so what the machine tab says to it finds it."""
    world.launcher("running")
    world.vm = {**HEALTHY, "faults": [FAULT]}
    k.write_json(world.paths.sessions / "20270115T080000Z.json", {
        "id": "s0", "on": ["fault-0"], "log": str(world.paths.sessions / "20270115T080000Z.log"),
        "notes": "n", "reason": "r", "started": k.iso(T0), "ended": k.iso(T0), "verdict": k.FIXED,
        "time": {}, "sent": False})
    held: list[dict] = []
    world.during = lambda: held.extend(r for r in world.reports
                                       if r.get("transcript", {}).get("session", {}).get("id") == "s0")
    world.check()
    [owed] = held
    assert owed["session"]["on"] == "fault-1"


def test_a_verdict_on_a_waiting_request_counts_though_no_beat_saw_it_taken(world: World) -> None:
    world.launcher("running")
    world.vm = {**HEALTHY, "faults": [FAULT, {**FAULT, "id": "fault-2"}]}
    world.verdict = k.FIXED
    world.outcome["others"] = {"fault-2": "fixed", "fault-nobody-filed": "fixed"}
    world.check()
    assert ["answer", "fault-2", "fixed"] in world.told
    assert not [t for t in world.told if "fault-nobody-filed" in t]
