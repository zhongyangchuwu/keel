"""Linux process identity. Only walk down from a verified, dedicated supervisor."""

import os
import re
import stat
from pathlib import Path
from typing import NamedTuple

import psutil

from .codec import decode, encode, require

PROC = Path(psutil.PROCFS_PATH)
OWNER_BYTES = 4096


class Task(NamedTuple):
    pid: int
    parent: int
    group: int
    session: int
    start: int


def task(pid):
    # comm can itself contain whitespace, parentheses and invalid UTF-8.
    raw = (PROC / str(pid) / "stat").read_bytes()
    fields = raw.rpartition(b")")[2].split()
    require(raw.startswith(f"{pid} (".encode()) and len(fields) > 19, "invalid kernel identity")
    return Task(pid, *(int(fields[i]) for i in (1, 2, 3, 19)))


def children(leader):
    # No system-wide PID iteration. Each thread has its own list of children.
    try:
        for thread in psutil.Process(leader.pid).threads():
            path = PROC / str(leader.pid) / "task" / str(thread.id) / "children"
            try:
                raw = path.read_bytes()
            except (FileNotFoundError, ProcessLookupError):
                continue
            for pid in raw.split():
                try:
                    member = task(int(pid))
                except (FileNotFoundError, ProcessLookupError):
                    continue
                if member.parent == leader.pid and member.start >= leader.start:
                    yield member
    except psutil.NoSuchProcess:
        return


def family(leader):
    result = {}
    pending = [leader]
    while pending:
        for member in children(pending.pop()):
            if member.pid not in result:
                result[member.pid] = member
                pending.append(member)
    return result


def boot():
    return (PROC / "sys" / "kernel" / "random" / "boot_id").read_text().strip()


def announce(fd):
    """Only the disposable supervisor inherits this token's exclusive lock across exec."""
    pid = os.getpid()
    owner = dict(pid=pid, start=task(pid).start, boot=boot(), fd=fd)
    os.write(fd, encode(dict(owner=owner)).encode())


def identities(home, token):
    """An unreadable, completed or unprovable owner receives no memory credit."""
    try:
        require(re.fullmatch("[0-9a-f]{32}", token), "invalid token")
        lock = home / "locks" / token
        # This check runs during admission. A substituted FIFO or oversized final
        # trace must never block the writer or become an ownership credential.
        with os.fdopen(os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
            info = os.fstat(source.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "invalid lock")
            require(info.st_size <= OWNER_BYTES, "not a live owner")
            owner = decode(source.read(OWNER_BYTES))["owner"]
        pid, fd = owner["pid"], owner["fd"]
        require(type(pid) is int and pid > 1 and type(fd) is int and fd >= 0, "invalid leader")
        root = task(pid)
        reference = PROC / str(pid) / "fd" / str(fd)
        require(
            root.group == root.session == pid
            and root.start == owner["start"]
            and owner["boot"] == boot()
            and os.path.samestat(reference.stat(), info),
            "unverified owner",
        )
        tree = family(root)
        require(task(pid) == root and reference.samefile(lock), "leader exited")
        return {(p.pid, f"{owner['boot']}/{p.start}") for p in tree.values()}
    except (OSError, ValueError, TypeError, KeyError, psutil.Error):
        return set()


def credit(home, live, samples):
    """Credit only stable, per-card usage of active, launched allocations."""
    for ctx in live:
        if ctx["state"] != "running" or not ctx["launched"]:
            continue
        identities_for_attempt = None
        for device in ctx["placement"]["devices"]:
            frame = samples.get(device)
            if not frame or not frame["pids"] or "used" not in frame:
                continue
            peers = frame["pids"]
            if sum(row["mib"] for row in peers) > frame["used"]:
                continue
            if identities_for_attempt is None:
                identities_for_attempt = identities(home, ctx["token"])
            for peer in peers:
                if (peer["pid"], peer["start"]) in identities_for_attempt and "owner" not in peer:
                    peer["owner"] = ctx["token"]
                    if "stable_mib" in peer:
                        amounts = frame.setdefault("credits", {})
                        amounts[ctx["token"]] = amounts.get(ctx["token"], 0) + peer["stable_mib"]
