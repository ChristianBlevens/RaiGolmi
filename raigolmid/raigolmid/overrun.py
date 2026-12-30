"""What the machine was doing when a job ran past its prediction (`jobs.py`), read before the
job is paused: a pause makes every process of it stopped, and what each was waiting on is gone.

A build that hangs looks the same whatever hung it, and by the time anybody looks the machine
may have restarted. So the reading is taken at once and kept on the event (`job.overrun`): each
process of the toolbelt with its state and the kernel function it waits in, the memory and swap
left and how long work has stalled for want of memory, disk or CPU (`/proc/pressure`), and the
kernel's warnings since the job started, which name an OOM kill or a hung task.

A part that cannot be read says why in its own place, since the rest still counts and a job past
its prediction is paused whatever could be read about it.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from .memory import MEMINFO
from .runtime import ContainerRuntime, RuntimeError_

PRESSURE = Path("/proc/pressure")
MEMORY_LINES = frozenset({"MemTotal", "MemFree", "MemAvailable", "SwapTotal", "SwapFree",
                          "Dirty", "Writeback"})
# How much of each part an event carries. Neither decides anything.
PROCESSES_CHARS = 8000
KERNEL_LINES = 30
KERNEL_READ = 2000


def _memory() -> str:
    return "\n".join(" ".join(line.split()) for line in MEMINFO.read_text().splitlines()
                     if line.partition(":")[0] in MEMORY_LINES)


def _pressure() -> dict[str, str]:
    said = {}
    for part in ("cpu", "io", "memory"):
        try:
            said[part] = (PRESSURE / part).read_text().strip()
        except OSError as exc:
            said[part] = f"(not read: {exc})"
    return said


def _kernel(since: float) -> str:
    """The kernel's warnings and worse since `since`, but its count of the audit lines it left
    out, which comes every minute and would crowd out the rest."""
    try:
        read = subprocess.run(
            ["journalctl", "--dmesg", f"--since=@{int(since)}", "--priority=warning",
             f"--lines={KERNEL_READ}", "--no-pager", "--output=short-iso"],
            capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"(not read: {exc})"
    if read.returncode != 0:
        return f"(not read: journalctl exited {read.returncode}: {read.stderr.strip()})"
    lines = [line for line in read.stdout.splitlines() if "kauditd_printk_skb" not in line]
    return "\n".join(lines[-KERNEL_LINES:])


def evidence(runtime: ContainerRuntime, container: str, since: float) -> dict[str, object]:
    try:
        processes = runtime.processes(container)[:PROCESSES_CHARS]
    except RuntimeError_ as exc:
        processes = f"(not listed: {exc})"
    return {"processes": processes, "memory": _memory(), "pressure": _pressure(),
            "kernel_warnings": _kernel(since)}
