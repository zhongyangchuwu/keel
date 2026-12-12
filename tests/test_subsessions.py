"""Nested sessions must be reaped without using a job-supplied PID as a signal target."""

import fcntl
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from keel.execution import process
from tests.os_support import eventually, identity, new_session, reap_recorded, signal_child
from tests.research import job, submit
from tests.support import Lab, stage

LEAF = """
import fcntl,os,signal,time
from pathlib import Path
root=Path(os.environ['KEEL_CHECKPOINT_DIR'])
held=(root/'lock').open('w')
fcntl.flock(held, fcntl.LOCK_EX)
def checkpoint(*_):
    (root/'leaf-notified').touch()
signal.signal(signal.SIGTERM, checkpoint)
signal.signal(signal.SIGUSR1, checkpoint)
(root/'leaf').write_text(str(os.getpid()))
time.sleep(15)
"""
BRANCH = f"""
import os,signal,sys,time,subprocess
from pathlib import Path
root=Path(os.environ['KEEL_CHECKPOINT_DIR'])
def saved(*_):
    (root/'branch-notified').touch()
    raise SystemExit(0)
signal.signal(signal.SIGTERM,saved)
signal.signal(signal.SIGUSR1,saved)
(root/'branch').write_text(str(os.getpid()))
subprocess.Popen([sys.executable,'-I','-B','-c',{LEAF!r}],start_new_session=True)
time.sleep(16)
"""
SPAWN = f"""
import os,sys,subprocess,time
from pathlib import Path
root=Path(os.environ['KEEL_CHECKPOINT_DIR'])
(root/'leader').write_text(str(os.getpid()))
(root/'supervisor').write_text(str(os.getppid()))
subprocess.Popen([sys.executable,'-I','-B','-c',{BRANCH!r}],start_new_session=True)
until=time.monotonic()+8
while not (root/'leaf').exists() and time.monotonic()<until:
    time.sleep(.01)
"""


def spawned(root):
    assert eventually(lambda: (root / "leaf").is_file() and (root / "leaf").stat().st_size, 10)
    return [int((root / name).read_text()) for name in ("leader", "branch", "leaf")]


def closed(root, ids, trace):
    assert not any(identity(pid) for pid in ids)
    assert (root / "branch-notified").exists() and (root / "leaf-notified").exists()
    with (root / "lock").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    records = trace["detached"]
    assert {entry["pid"] for entry in records} == set(ids[1:])
    assert any(e["pid"] == ids[2] and e["signal"] == "SIGKILL" for e in records)
    assert all(e["pid"] == e["pgid"] for e in records)


@pytest.mark.usefixtures("subreaper")
@pytest.mark.parametrize("reason", ["cancel", "early", "timeout", "controller_lost"])
def test_nested_sessions_graceful_signal_forced_reap_and_unrelated_sibling(tmp_path, reason):
    lab = Lab(tmp_path, fake=process)
    lab.clock = time.time
    lab.restart()
    seconds = 2 if reason == "timeout" else 30
    spec = job(
        "tree",
        SPAWN + ("" if reason == "early" else "time.sleep(17)"),
        grace_seconds=0.35,
        seconds=seconds,
        stop_signal="SIGUSR1",
    )
    submit(lab, spec)
    root = lab.home / "state" / "tree" / "main" / "main"
    command = [sys.executable, "-I", "-B", "-m", "keel", "--home", lab.home, "run", "tree", "--json"]
    with new_session([sys.executable, "-I", "-B", "-c", "import time;time.sleep(40)"]) as other:
        prior = identity(other.pid)
        with new_session(command, stdout=subprocess.DEVNULL) as controller:
            ids = spawned(root)
            if reason != "early":
                assert all(identity(pid)[:2] == (pid, pid) for pid in ids)
            if reason == "cancel":
                lab.engine.cancel("tree")
            if reason == "controller_lost":
                signal_child(controller, signal.SIGKILL)
                assert controller.wait(5) == -signal.SIGKILL
                assert eventually(lambda: lab.engine.recover("tree")["recovered"], 10)
            else:
                assert controller.wait(10) == 0
        view = lab.view("tree")
        assert view["state"] == {"early": "done", "cancel": "aborted"}.get(reason, "failed")
        trace = view["latest"]["execution"]
        closed(root, ids, trace)
        assert all(e["signal"] in {"SIGUSR1", "SIGKILL"} for e in trace["detached"])
        assert other.poll() is None and identity(other.pid) == prior
        if reason == "controller_lost":
            assert eventually(lambda: reap_recorded([int((root / "supervisor").read_text())]))
    print(
        f"nested setsid: {reason}, 2 private sessions, checkpoint observed, lock released, sibling untouched"
    )


def test_plugin_subsessions_reaped_before_response_is_returned(tmp_path):
    lab = Lab(tmp_path, fake=process, host={"slots": 1, "grace": 0.3})
    lab.plugin.write_text(
        "def run(r):\n"
        + "".join(f"    {line}\n" for line in SPAWN.splitlines())
        + "    return dict(key=r['key'], status='ok', data={}, contract=r['contract'], usage=dict(input=0, output=0))\n"
    )
    lab.submit(count=1, stages={"stage": stage()})
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(lab.engine.step, "run")
        root = lab.home / "state" / "run" / "stage" / "case-0"
        ids = spawned(root)
        assert future.result(timeout=10) == "done"
    closed(root, ids, lab.view()["latest"]["execution"])


@pytest.mark.usefixtures("subreaper")
def test_nested_shutdown_in_the_subreaper_and_stored_signal_details(tmp_path):
    from keel.supervisor import supervise
    from tests.test_native import controlled_packet

    lab = Lab(tmp_path)
    submit(lab, job("nested", SPAWN + "time.sleep(10)", grace_seconds=0.3))
    with controlled_packet(lab, "nested") as (packet, channel):
        packet["duration"] = 1.8
        trace, _ = supervise(packet, channel)
    root = lab.home / "state" / "nested" / "main" / "main"
    assert trace["cause"] == "timeout"
    closed(root, spawned(root), trace)
    assert trace["roles"]["main"]["signals"] == ["SIGTERM"]


def test_only_the_current_verified_lineage_may_be_signalled(monkeypatch):
    import os
    from keel import reaper
    from keel.lineage import task

    guard = reaper.Custody()
    with new_session([sys.executable, "-I", "-B", "-c", "import time;time.sleep(15)"]) as child:
        victim = task(child.pid)
        assert victim.group == victim.pid == victim.session
        with pytest.raises(ValueError, match="no children"):
            reaper.Custody()
        with monkeypatch.context() as patch:
            patch.setattr(signal, "pidfd_send_signal", lambda *_: pytest.fail("unproved signal"))
            assert not reaper.notify(victim._replace(start=victim.start + 1), {}, signal.SIGTERM)
            patch.setattr(os, "getpgid", lambda _: os.getpgrp())
            assert not reaper.notify(victim, {}, signal.SIGTERM)
        with monkeypatch.context() as patch:

            def gone(*_args):
                raise ProcessLookupError("exited during shutdown")

            patch.setattr(reaper, "notify", gone)
            guard.sweep(set(), signal.SIGTERM)
        assert not guard.history and child.poll() is None


def test_pidfd_abi_and_errors_never_fall_back_to_kill(monkeypatch):
    import os
    import ctypes
    import errno
    from types import SimpleNamespace
    from keel import reaper

    # A handle to the test interpreter is read-only here. No signal is issued.
    with monkeypatch.context() as patch:
        fd = reaper.open_pid(os.getpid())
        patch.setattr(os, "pidfd_open", lambda pid: fd, raising=False)
        assert reaper.open_pid(os.getpid()) == fd
        os.close(fd)
    with monkeypatch.context() as patch:
        patch.delattr(os, "pidfd_open", raising=False)
        patch.setattr(os, "uname", lambda: SimpleNamespace(machine="x86_64"))
        handle = os.dup(sys.stderr.fileno())

        def system_call(_number, pid, flags):
            assert pid == os.getpid() and not flags
            return handle

        patch.setattr(ctypes, "CDLL", lambda *a, **k: SimpleNamespace(syscall=system_call))
        assert reaper.open_pid(os.getpid()) == handle
        os.close(handle)
        handle = -1
        ctypes.set_errno(errno.ENOSYS)
        with pytest.raises(OSError, match="not implemented"):
            reaper.open_pid(os.getpid())
