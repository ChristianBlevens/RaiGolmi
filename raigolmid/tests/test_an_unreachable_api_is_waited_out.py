"""A machine that cannot reach the API says so once, holds its tabs, repairs what is its own, and
resumes them when it answers (`reach.py`)."""
from __future__ import annotations

import socket
import threading

import pytest

from raigolmid import reach
from raigolmid.limits import RETRY_CAP_SECONDS
from raigolmid.reach import CONFIRM_SECONDS, REPAIR_SECONDS, Reach
from tests.test_a_cut_off_turn_is_resumed import Resumer
from tests.test_the_machine_tab_coordinates import BODY, MACHINE, h  # noqa: F401

T0 = 1_800_000_000.0


class World:
    def __init__(self, h) -> None:
        self.error: str | None = None
        self.cause = reach.NETWORK
        self.repaired: list[str] = []
        self.h = h
        self.reach = Reach(h.paths, h.events, lambda: self.error, lambda: ("192.0.2.1",),
                           lambda known: self.cause,
                           lambda cause: self.repaired.append(cause) or "`a repair` exited 0")
        self.reach.tick(T0 - 100)

    def fail(self, error: str | None) -> None:
        self.error = error
        self.h.events.emit("credproxy.upstream_failed", owner=BODY, path="/v1/messages",
                           host=reach.INTERCEPTED, error=str(error))
        for event in self.reach._sub.drain(timeout=0.05):
            self.reach.on_event(event)


@pytest.fixture()
def m(h):  # noqa: F811
    m = Resumer(h)
    m.tab(MACHINE)["manage"](tab=BODY)
    return m


def test_an_outage_holds_every_tab_and_its_end_resumes_the_cut_ones_and_says_why(m):
    w = World(m.h)
    w.fail("[Errno -2] Name or service not known")
    w.reach.tick(T0)
    m.pump()
    assert m.h.events_of("api.unreachable") == [], "a drop of seconds is not an outage"
    w.reach.tick(T0 + CONFIRM_SECONDS)
    w.reach.tick(T0 + CONFIRM_SECONDS + 20)
    m.cut(BODY, "server_error")
    assert len(m.h.events_of("api.unreachable")) == 1
    assert m.h.session.status()["unreachable"]["cause"] == reach.NETWORK
    m.limits.tick(T0 + 10**9 + RETRY_CAP_SECONDS)
    m.h.events.emit("coordinator.directed", tab=BODY,
                    deliver={"content": "go on", "meta": {"from": "machine"}})
    assert m.h.events_of("limits.continued") == [] and m.channels.take(BODY) is None
    w.error = None
    w.reach.tick(T0 + 3600)
    m.pump()
    assert "(60 minutes): nothing outside answers" in m.contents(BODY)[-1]
    assert "nothing outside answers" in m.contents(MACHINE)[-1], "one it did not cut is told"
    assert m.channels.take(BODY) is not None
    assert m.h.session.status()["unreachable"] is None
    assert w.repaired == [], "the PC's network is not this machine's to repair"


def test_a_network_that_drops_calls_silently_is_found_with_none_failing(m):
    w = World(m.h)
    w.error = "timed out"
    w.reach.tick(T0)
    w.reach.tick(T0 + CONFIRM_SECONDS)
    assert len(m.h.events_of("api.unreachable")) == 1


def test_a_failed_call_is_followed_up_before_the_next_look(m):
    w = World(m.h)
    w.reach.tick(T0)
    w.fail("timed out")
    w.reach.tick(T0 + reach.PROBE_SECONDS)
    assert w.reach._suspect == T0 + reach.PROBE_SECONDS


def test_the_name_service_is_restarted_until_it_answers(m):
    w = World(m.h)
    w.cause = reach.NAMES
    w.fail("[Errno -3] Temporary failure in name resolution")
    for seconds in (0, CONFIRM_SECONDS, CONFIRM_SECONDS + 30, CONFIRM_SECONDS + REPAIR_SECONDS):
        w.reach.tick(T0 + seconds)
    assert w.repaired == [reach.NAMES, reach.NAMES]


def test_an_outage_outlives_a_daemon_restart(m):
    w = World(m.h)
    w.fail("timed out")
    w.reach.tick(T0)
    w.reach.tick(T0 + CONFIRM_SECONDS)
    again = Reach(m.h.paths, m.h.events, lambda: None, lambda: (), lambda known: reach.NETWORK,
                  lambda cause: "")
    again.tick(T0 + 600)
    [over] = m.h.events_of("api.reached")
    assert over.data["since"] == T0


def test_what_is_out_is_told_by_what_still_answers(monkeypatch):
    answers = {"ping": True, "names": False, "dns": False, "address": False}

    def found(host):
        if not answers["names"]:
            raise OSError(-2, "Name or service not known")
        return ("192.0.2.1",)

    monkeypatch.setattr(reach, "gateway", lambda: "10.0.2.2")
    monkeypatch.setattr(reach, "pings", lambda address: answers["ping"])
    monkeypatch.setattr(reach, "addresses", found)
    monkeypatch.setattr(reach, "dns_servers", lambda: ["10.0.2.3"])
    monkeypatch.setattr(reach, "dns_answers", lambda server, host: answers["dns"])
    monkeypatch.setattr(reach, "connects", lambda address: answers["address"])
    seen = []
    for change in ({}, {"address": True}, {"dns": True}, {"names": True}, {"address": False},
                   {"ping": False}):
        answers.update(change)
        seen.append(reach.diagnose(("192.0.2.1",)))
    assert seen == [reach.NETWORK, reach.DNS, reach.NAMES, reach.API, reach.NETWORK, reach.LINK]


def test_a_lookup_that_hangs_is_given_up(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(reach.socket, "getaddrinfo", lambda *args, **kwargs: release.wait(30))
    monkeypatch.setattr(reach, "ANSWER_SECONDS", 0.2)
    try:
        assert "no answer" in reach.probe()
        with pytest.raises(TimeoutError):
            reach.addresses("api.example")
    finally:
        release.set()


def test_a_dns_answer_is_read_as_one_only_with_an_address(monkeypatch):
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", 0))
    port, counts = server.getsockname()[1], iter((1, 0))

    def serve():
        for count in counts:
            query, sender = server.recvfrom(512)
            server.sendto(query[:2] + b"\x81\x80" + query[4:6] + bytes([0, count]) + query[8:],
                          sender)

    threading.Thread(target=serve, daemon=True).start()
    real = socket.socket.connect
    monkeypatch.setattr(socket.socket, "connect",
                        lambda self, address: real(self, (address[0], port)))
    assert reach.dns_answers("127.0.0.1", "api.example")
    assert not reach.dns_answers("127.0.0.1", "api.example")
    server.close()


def test_an_outage_of_one_minute_is_said_so():
    said = reach.outage({"since": 0.0, "until": 60.0, "cause": reach.NETWORK, "repairs": []})
    assert "(1 minute): " in said
