"""Supplement process groups when a job creates private sessions below the subreaper."""

import ctypes
import os
import signal
import time

from .codec import require
from .lineage import PROC, family, task

SYS_PIDFD_OPEN = 434


def open_pid(pid):
    if hasattr(os, "pidfd_open"):
        return os.pidfd_open(pid)
    # Linux UAPI __NR_pidfd_open on these ABIs. Some Python builds used older headers.
    require(os.uname().machine in ("x86_64", "aarch64"), "pidfd_open unavailable")
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.syscall(SYS_PIDFD_OPEN, pid, 0)
    if fd < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return fd


def has_children():
    try:
        os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return False
    return True


def owned(member, tree):
    while task(member.pid) == member:
        if member.parent == os.getpid():
            return True
        member = tree[member.parent]
    return False


def notify(member, tree, sig):
    # Pin this process *before* the final ancestry and group checks. A reparenting
    # race will be retried from a fresh kernel snapshot during the next sweep.
    fd = open_pid(member.pid)
    try:
        if not owned(member, tree):
            return False
        require(member.group > 1 and member.group != os.getpgrp(), "invalid descendant group")
        if os.getpgid(member.pid) != member.group or os.getsid(member.pid) != member.session:
            return False
        signal.pidfd_send_signal(fd, sig)
        return True
    finally:
        os.close(fd)


class Custody:
    """Used only inside a fresh single-attempt subreaper, never in a queue controller."""

    def __init__(self):
        require(not has_children(), "supervisor must start with no children")
        # Refuse to launch on hosts without the required kernel primitives.
        require(hasattr(signal, "pidfd_send_signal"), "pidfd signalling unavailable")
        os.close(open_pid(os.getpid()))
        (PROC / "thread-self" / "children").read_bytes()
        self.sent = set()
        self.history = []

    def begin(self, groups, first, grace):
        self.first = first
        self.until = time.monotonic() + grace
        self.sweep(groups, first)

    def sweep(self, managed, sig):
        tree = family(task(os.getpid()))
        for member in reversed(tree.values()):
            if member.group in managed:
                continue
            if member.parent == os.getpid() and os.waitpid(member.pid, os.WNOHANG)[0]:
                continue
            key = member.pid, member.start, sig
            try:
                if key not in self.sent and notify(member, tree, sig):
                    self.sent.add(key)
                    self.history.append(
                        dict(pid=member.pid, pgid=member.group, start=member.start, signal=sig.name)
                    )
            except (FileNotFoundError, ProcessLookupError):
                continue

    def finish(self):
        # All normal groups have been waited by their own Session. Re-scan to catch
        # late forks and orphan adoption. Finish before joining the log drainers.
        while has_children():
            sig = self.first if time.monotonic() < self.until else signal.SIGKILL
            self.sweep(set(), sig)
            time.sleep(0.01)
