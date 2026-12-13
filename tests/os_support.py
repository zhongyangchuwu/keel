"""Linux test isolation. Operate exclusively on fresh children of the current test."""

import ctypes
import os
import signal
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import pytest


def eventually(check, seconds=8):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if check():
            return True
        time.sleep(0.02)
    return check()


def identity(pid):
    """PID reuse guard, restricted to PIDs recorded by the test itself."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return None
    return (int(stat[2]), int(stat[3]), int(stat[19]))  # group, session, start time


def signal_child(child, sig):
    """An unreaped direct child, its own session leader. Never signal a stored integer."""
    assert isinstance(child, subprocess.Popen) and child.poll() is None
    assert child.pid > 1 and child.pid != os.getpgrp()
    # The fixture is the sole waiter. Even if it exits between these operations,
    # an unreaped child pins its PID until our waitpid, including on builds without pidfd_open.
    assert os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None
    assert os.getpgid(child.pid) == os.getsid(child.pid) == child.pid
    os.kill(child.pid, sig)


@contextmanager
def new_session(*args, **kwargs):
    # Popen owns the pipes even when communicate times out. After a verified kill,
    # keep the sole waiter's responsibility until Linux releases the child.
    with subprocess.Popen(*args, start_new_session=True, **kwargs) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                signal_child(child, signal.SIGTERM)
                try:
                    child.wait(5)
                except subprocess.TimeoutExpired:
                    signal_child(child, signal.SIGKILL)
                    child.wait()


def run_isolated(argv, *, timeout, check=False, **kwargs):
    """Use the same ownership check on a hung test as on deliberate fault injection."""
    with new_session(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kwargs) as child:
        stdout, stderr = child.communicate(timeout=timeout)
        result = subprocess.CompletedProcess(argv, child.returncode, stdout, stderr)
    if check:
        result.check_returncode()
    return result


@pytest.fixture
def subreaper():
    """Reap our own orphaned test processes even in containers without a working init."""
    libc = ctypes.CDLL(None, use_errno=True)
    previous = ctypes.c_int()
    assert libc.prctl(37, ctypes.byref(previous), 0, 0, 0) == 0
    assert libc.prctl(36, 1, 0, 0, 0) == 0
    try:
        yield
    finally:
        assert libc.prctl(36, previous.value, 0, 0, 0) == 0


def reap_recorded(pids):
    for pid in pids:
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
    return all(identity(pid) is None for pid in pids)
