"""Whether this machine reaches the API, watched all the time.

Every tab works through one address, so a machine that cannot reach it stops whole: a PC that
loses its network cuts every turn off at once, and a turn resumed before it is back only fails
again. This asks the API itself, which costs no turn (`probe`: a request for `/`, which any
answer but a 5xx shows to be served), every `WATCH_SECONDS`, and every `PROBE_SECONDS` from the
first call that fails until one is answered. Not at a failed call alone: a network that drops
packets rather than refusing them leaves each call waiting minutes before it fails.

- **out for `CONFIRM_SECONDS`**, it is said once (`api.unreachable`) with why (`diagnose`), and
  kept in `Paths.unreachable`. Until it is over the channels push nothing (`channel.py`), no cut
  tab is resumed (`limits.py`), and no silence is read as a stall (`stalls.py`,
  `coordinator.py`). After `lineout.UNREACHABLE_FOR` the phone line says it.
- **answered again**, that is said once (`api.reached`) with how long it was out and why, and
  every tab it cut off is resumed at once.

**What is in this machine is repaired** (`REPAIRS`), each `REPAIR_SECONDS` while it lasts: the
name service when the DNS servers answer and it does not, and the network connection when even
the PC's end of it, which is QEMU's own and answers without any network, does not. What is
beyond them is the PC's network, which the Windows launcher sees to (`windows/Network.cs`), or
a stuck QEMU, which only the keeper can tell apart: its own way out does not cross this machine
(`keeper.py`, `Keeper.observe`).
"""
from __future__ import annotations

import http.client
import logging
import queue
import secrets
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlsplit

from .credproxy import INTERCEPTED, UPSTREAM
from .events import Event, EventLog
from .intent import load_json, save_json

if TYPE_CHECKING:
    from .paths import Paths

logger = logging.getLogger(__name__)

# Out for this long before it is said: a drop of seconds is Claude Code's own to retry.
CONFIRM_SECONDS = 60.0
WATCH_SECONDS = 60.0
PROBE_SECONDS = 10.0
REPAIR_SECONDS = 300.0
ANSWER_SECONDS = 10.0
REPAIR_MOST = 60.0
# The DNS servers the name service asks, rather than its own address (systemd-resolved.service(8)).
UPLINK = Path("/run/systemd/resolve/resolv.conf")
ROUTES = Path("/proc/net/route")

NAMES, LINK, DNS, NETWORK, API = "names", "link", "dns", "network", "api"
CAUSES = {
    NAMES: "this machine's name service does not answer, though the DNS servers it asks do",
    LINK: "this machine's own network connection is down",
    DNS: "the PC's DNS finds no names, though the API's address answers",
    NETWORK: "nothing outside answers through the PC's network",
    API: "the network works and the API does not answer as it should",
}
REPAIRS = {
    NAMES: ("sudo", "-n", "systemctl", "restart", "systemd-resolved.service"),
    LINK: ("sudo", "-n", "systemctl", "restart", "NetworkManager.service"),
}


def bounded(ask: Callable[[], Any], seconds: float) -> Any:
    """`ask`'s answer, or `TimeoutError` past `seconds`. A lookup takes no timeout and waits
    minutes on a name service that hangs, which is one of the faults looked for; the thread left
    behind ends when it does."""
    done: queue.SimpleQueue[tuple[Any, OSError | None]] = queue.SimpleQueue()

    def run() -> None:
        try:
            done.put((ask(), None))
        except OSError as exc:
            done.put((None, exc))

    threading.Thread(target=run, name="reach-ask", daemon=True).start()
    try:
        answer, failed = done.get(timeout=seconds)
    except queue.Empty:
        raise TimeoutError(f"no answer in {seconds:.0f} seconds") from None
    if failed is not None:
        raise failed
    return answer


def probe(upstream: str = UPSTREAM) -> str | None:
    """Why the API does not answer, or None when it does."""
    url = urlsplit(upstream)
    try:
        bounded(lambda: socket.getaddrinfo(url.hostname, url.port), ANSWER_SECONDS)
    except OSError as exc:
        return str(exc)
    connect = (http.client.HTTPSConnection if url.scheme == "https"
               else http.client.HTTPConnection)
    conn = connect(url.hostname, url.port, timeout=ANSWER_SECONDS)
    try:
        conn.request("HEAD", "/")
        status = conn.getresponse().status
    except (OSError, http.client.HTTPException) as exc:
        return str(exc) or type(exc).__name__
    finally:
        conn.close()
    return f"it answered {status}" if status >= 500 else None


def addresses(host: str) -> tuple[str, ...]:
    """Raises `OSError` when the name service finds none."""
    return tuple(dict.fromkeys(
        info[4][0] for info in bounded(
            lambda: socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM), ANSWER_SECONDS)))


def connects(address: str) -> bool:
    try:
        socket.create_connection((address, 443), timeout=ANSWER_SECONDS).close()
    except OSError:
        return False
    return True


def dns_servers() -> list[str]:
    return [line.split()[1] for line in UPLINK.read_text(encoding="utf-8").splitlines()
            if line.startswith("nameserver ")]


def dns_answers(server: str, host: str) -> bool:
    """Whether a DNS server, asked past the name service, gives `host` an address (RFC 1035 §4.1)."""
    asked = secrets.token_bytes(2)
    name = b"".join(bytes([len(part)]) + part.encode() for part in host.split("."))
    query = (asked + struct.pack(">5H", 0x0100, 1, 0, 0, 0) + name + b"\0"
             + struct.pack(">2H", 1, 1))
    family = socket.AF_INET6 if ":" in server else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.settimeout(ANSWER_SECONDS / 2)
        try:
            sock.connect((server, 53))
            sock.send(query)
            answer = sock.recv(4096)
        except OSError:
            return False
    return (len(answer) >= 12 and answer[:2] == asked and answer[3] & 0x0F == 0
            and struct.unpack(">H", answer[6:8])[0] > 0)


def gateway() -> str | None:
    """The default route's next hop, or None with no default route."""
    for line in ROUTES.read_text(encoding="ascii").splitlines()[1:]:
        fields = line.split()
        if fields[1] == "00000000" and int(fields[3], 16) & 0x2:
            return socket.inet_ntoa(struct.pack("<I", int(fields[2], 16)))
    return None


def pings(address: str) -> bool:
    return subprocess.run(["ping", "-c", "2", "-W", "2", address], capture_output=True,
                          timeout=REPAIR_MOST).returncode == 0


def diagnose(known: tuple[str, ...], host: str = INTERCEPTED) -> str:
    """Which of `CAUSES` it is. `known` is the API's addresses as last found, asked when its
    name is not."""
    router = gateway()
    if router is None or not pings(router):
        return LINK
    try:
        found = addresses(host)
    except OSError:
        if any(dns_answers(server, host) for server in dns_servers()):
            return NAMES
        return DNS if any(map(connects, known)) else NETWORK
    return API if any(map(connects, found)) else NETWORK


def repair(cause: str) -> str:
    """Runs the cause's repair; what came of it, in words."""
    command = REPAIRS[cause]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=REPAIR_MOST)
    except subprocess.TimeoutExpired:
        return f"`{' '.join(command[2:])}` did not finish"
    said = (done.stdout + done.stderr).strip()
    return f"`{' '.join(command[2:])}` exited {done.returncode}" + (f": {said}" if said else "")


def outage(data: dict[str, Any]) -> str:
    """An `api.reached` in words, for whoever it cut off."""
    clock = lambda t: time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(t))  # noqa: E731
    minutes = round((data["until"] - data["since"]) / 60)
    return (f"the API could not be reached from {clock(data['since'])} to "
            f"{clock(data['until'])} ({minutes} minute{'' if minutes == 1 else 's'}): "
            f"{CAUSES[data['cause']]}"
            + (f". The daemon ran {'; '.join(data['repairs'])}" if data["repairs"] else ""))


class Reach:
    """Subscribed at construction, so a call that fails while the daemon starts is heard."""

    def __init__(self, paths: "Paths", events: EventLog,
                 probe: Callable[[], str | None] = probe,
                 find: Callable[[], tuple[str, ...]] = lambda: addresses(INTERCEPTED),
                 diagnose: Callable[[tuple[str, ...]], str] = diagnose,
                 repair: Callable[[str], str] = repair) -> None:
        self.paths = paths
        self.events = events
        self._probe, self._find, self._diagnose, self._repair = probe, find, diagnose, repair
        self._sub = events.subscribe()
        self._known: tuple[str, ...] = ()
        # The outage said and not over, as in `Paths.unreachable`: a restart goes on with it.
        self._out: dict[str, Any] | None = load_json(paths.unreachable, "the API's outage")
        # When the calls failing now began to, before that is an outage.
        self._suspect: float | None = None
        self._asked = self._next = 0.0
        self._repair_at = 0.0

    def run(self, stop: threading.Event) -> None:
        if self._out is not None:
            self.events.emit("api.unreachable", **self._out)
        while not stop.is_set():
            for event in self._sub.drain(timeout=1.0):
                self.on_event(event)
            self.tick(time.time())

    def on_event(self, event: Event) -> None:
        if event.type == "credproxy.upstream_failed" and event.data["host"] == INTERCEPTED:
            self._next = min(self._next, self._asked + PROBE_SECONDS)

    def tick(self, now: float) -> None:
        if now < self._next:
            return
        self._asked, self._next = now, now + PROBE_SECONDS
        error = self._probe()
        if error is None:
            self._suspect, self._next = None, now + WATCH_SECONDS
            try:
                self._known = self._find()
            except OSError as exc:
                logger.warning("the API answered and its name was not found after: %s", exc)
            if self._out is not None:
                out, self._out = self._out, None
                self.paths.unreachable.unlink(missing_ok=True)
                self.events.emit("api.reached", **out, until=now)
            return
        if self._suspect is None:
            self._suspect = now
        if self._out is None and now - self._suspect < CONFIRM_SECONDS:
            return
        if self._out is None:
            self._out = {"since": self._suspect, "cause": self._diagnose(self._known),
                         "error": error, "repairs": []}
            self._keep()
            self.events.emit("api.unreachable", **self._out)
        elif now < self._repair_at:
            return
        elif (cause := self._diagnose(self._known)) != self._out["cause"]:
            self._out["cause"] = cause
            self.events.emit("api.cause", cause=cause, error=error)
        self._repair_at = now + REPAIR_SECONDS
        cause = self._out["cause"]
        if cause in REPAIRS:
            did = self._repair(cause)
            self._out["repairs"].append(did)
            self.events.emit("api.repaired", cause=cause, did=did)
            self._next = now        # asked again at once
        self._keep()

    def _keep(self) -> None:
        save_json(self.paths.unreachable, self._out)
