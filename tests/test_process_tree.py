"""A real controller, worker, intermediate process and a stubborn lock holder."""

import fcntl
import json
import os
import signal
import subprocess
import sys

import pytest

from tests.os_support import eventually, identity, new_session, reap_recorded, signal_child
from tests.support import COST, Lab, stage

# Stubborn descendants have a private stop sentinel and a finite lifetime even on the red build.
LEAF = """
import fcntl, os, signal, sys, time
from pathlib import Path
root = Path(sys.argv[1])
signal.signal(signal.SIGTERM, lambda *_: (root / 'term').touch())
lock = (root / 'lock').open('a')
fcntl.flock(lock, fcntl.LOCK_EX)
(root / 'leaf').write_text(str(os.getpid()))
until = time.monotonic() + 24
while time.monotonic() < until and not (root / 'stop').exists():
    time.sleep(0.02)
"""
MIDDLE = f"""
import os, subprocess, sys
from pathlib import Path
root = Path(sys.argv[1])
(root / 'middle').write_text(str(os.getpid()))
subprocess.run([sys.executable, '-I', '-B', '-c', {LEAF!r}, str(root)])
"""
TREE_PLUGIN = f"""
import os, subprocess, sys, time
from pathlib import Path

def run(request):
    root = Path(request['params']['root'])
    (root / 'worker').write_text(str(os.getpid()))
    (root / 'supervisor').write_text(str(os.getppid()))
    with (root / 'bills').open('a') as stream:
        stream.write(request['key'] + '\\n')
        stream.flush()
        os.fsync(stream.fileno())
    child = subprocess.Popen([sys.executable, '-I', '-B', '-c', {MIDDLE!r}, str(root)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while not (root / 'leaf').exists() and child.poll() is None:
        time.sleep(0.01)
    if request['params']['finish'] == 'early':
        return dict(status='ok', key=request['key'], contract=request['contract'],
                    usage=dict(input=2, output=1), data='finished')
    child.wait()
    return dict(status='ok', key=request['key'], contract=request['contract'],
                usage=dict(input=2, output=1), data='finished')
"""


def unlocked(root):
    with (root / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def pid_map(root):
    return {k: int((root / k).read_text()) for k in ("supervisor", "worker", "middle", "leaf")}


def recorded(root):
    return all((root / k).exists() and (root / k).stat().st_size for k in ("leaf", "middle", "worker"))


@pytest.mark.usefixtures("subreaper")
@pytest.mark.parametrize("event", ["timeout", "cancel", "parent_killed", "drain", "early"])
def test_real_tree_reclaimed_without_external_signals(tmp_path, event):
    lab = Lab(tmp_path)
    lab.plugin.write_text(TREE_PLUGIN)
    params = dict(root=str(tmp_path), finish=event)
    spec = stage(cost=COST, timeout=2 if event == "timeout" else 16, workers=1, params=params)
    lab.submit(count=2 if event == "drain" else 1, stages={"test": spec})
    # Workload state and notifications go to files to avoid inheriting our test pipes.
    command = [sys.executable, "-B", "-m", "keel", "--home", str(lab.home)]
    ids = {}
    with (
        (tmp_path / "controller.log").open("wb") as log,
        new_session(
            [*command, "run", "run", "--poll", "0.1", "--json"], stdout=log, stderr=log
        ) as controller,
    ):
        try:
            assert eventually(lambda: recorded(tmp_path)), (tmp_path / "controller.log").read_text()
            ids = pid_map(tmp_path)
            owned = [pid for pid in ids.values() if pid != controller.pid]
            if event != "early":
                assert not unlocked(tmp_path)
                group, session, _ = identity(ids["leaf"])
                assert group == os.getpgid(ids["worker"]) and session == os.getsid(ids["middle"])
            if event == "parent_killed":
                signal_child(controller, signal.SIGKILL)
            if event == "cancel":
                signal_child(controller, signal.SIGTERM)
            if event == "drain":
                drain = subprocess.check_output([*command, "drain", "run", "--json"], text=True)
                assert json.loads(drain)["data"]["control"]["drain"]
                assert not unlocked(tmp_path)  # drain must never cancel admitted work
                (tmp_path / "stop").touch()
            controller.wait(8)
            assert eventually(lambda: unlocked(tmp_path) and reap_recorded(owned), 3), (
                event,
                "lock held or test processes remain",
                {k: identity(pid) for k, pid in ids.items()},
            )
            if event != "drain":
                assert (tmp_path / "term").exists()
            if event not in ("early", "drain"):
                assert group == session == ids["worker"]
            lab.engine.recover("run")
            if event in ("drain", "early"):
                assert lab.view()["counts"]["done"] == 1
                assert lab.view()["counts"]["ready"] == int(event == "drain")
            else:
                assert lab.view()["state"] == "uncertain"
                assert lab.view()["reserved"] == COST
                assert lab.engine.step("run") is None
            assert len((tmp_path / "bills").read_text().splitlines()) == 1
            print(f"tree {event}: released, no surviving processes, one bill")
        finally:
            (tmp_path / "stop").touch()
            if ids:
                assert eventually(lambda: reap_recorded([p for p in ids.values() if p != controller.pid]))
