"""A real controller, worker, intermediate process and a stubborn lock holder."""

import fcntl
import json
import os
import signal
import subprocess
import sys

import pytest

from tests.os_support import eventually, identity, new_session, reap_recorded, signal_child
from keel.views import inspect
from tests.support import COST, Lab, response, stage

# Stubborn descendants have a private stop sentinel and a finite lifetime even on the red build.
LEAF = """
import fcntl, os, signal, sys, time
from pathlib import Path
root = Path(sys.argv[1])
signal.signal(signal.SIGTERM, lambda *_: (root / 'term').touch())
lock = (root / 'lock').open('a')
fcntl.flock(lock, fcntl.LOCK_EX)
(root / 'starting').write_text(str(os.getpid()))
(root / 'starting').rename(root / 'leaf')
until = time.monotonic() + 90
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
import os, signal, subprocess, sys, time
from pathlib import Path

def run(request):
    root = Path(request['params']['root'])
    (root / 'worker').write_text(str(os.getpid()))
    (root / 'supervisor').write_text(str(os.getppid()))
    child = subprocess.Popen([sys.executable, '-I', '-B', '-c', {MIDDLE!r}, str(root)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with (root / 'bills').open('a') as stream:
        stream.write(request['key'] + '\\n')
        stream.flush()
        os.fsync(stream.fileno())
    if request['params']['finish'] in ('early', 'worker_killed'):
        while not (root / 'verified').exists() and child.poll() is None:
            time.sleep(0.01)
    if request['params']['finish'] == 'early':
        return dict(status='ok', key=request['key'], contract=request['contract'],
                    usage=dict(input=2, output=1), data='finished')
    if request['params']['finish'] == 'worker_killed':
        assert os.getpid() == os.getpgid(0) == os.getsid(0)
        os.kill(os.getpid(), signal.SIGKILL)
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
    bill = root / "bills"
    return (root / "leaf").exists() and bill.exists() and bill.read_bytes().endswith(b"\n")


@pytest.fixture
def owned_tree(tmp_path, subreaper):
    """Reap even a partial startup after the controller's context manager has exited."""
    yield
    names = ("supervisor", "worker", "middle", "leaf", "starting")
    recorded_ids = []
    for name in names:
        path = tmp_path / name
        if path.is_file() and (value := path.read_text()).isdigit():
            recorded_ids.append(int(value))
    assert eventually(lambda: reap_recorded(recorded_ids), 45)


@pytest.mark.usefixtures("owned_tree")
@pytest.mark.parametrize(
    "event",
    ["timeout", "cancel", "interrupt", "cli_cancel", "parent_killed", "worker_killed", "drain", "early"],
)
def test_real_tree_reclaimed_without_external_signals(tmp_path, event):
    lab = Lab(tmp_path, host={"slots": 1, "grace": 0.25})
    lab.plugin.write_text(TREE_PLUGIN)
    params = dict(root=str(tmp_path), finish=event)
    spec = stage(cost=COST, timeout=2 if event == "timeout" else 60, workers=1, params=params)
    lab.submit(count=2 if event == "drain" else 1, stages={"test": spec})
    # Workload state and notifications go to files to avoid inheriting our test pipes.
    command = [sys.executable, "-B", "-m", "keel", "--home", str(lab.home)]
    with (
        (tmp_path / "controller.log").open("wb") as log,
        new_session(
            [*command, "run", "run", "--poll", "0.1", "--json"], stdout=log, stderr=log
        ) as controller,
    ):
        try:
            assert eventually(lambda: recorded(tmp_path) or controller.poll() is not None, 45)
            assert recorded(tmp_path), (tmp_path / "controller.log").read_text()
            ids = pid_map(tmp_path)
            owned = [pid for pid in ids.values() if pid != controller.pid]
            assert not unlocked(tmp_path)
            group, session, _ = identity(ids["leaf"])
            assert group == session == ids["worker"]
            assert group == os.getpgid(ids["worker"]) and session == os.getsid(ids["middle"])
            if event in ("early", "worker_killed"):
                (tmp_path / "verified").touch()
            if event == "parent_killed":
                signal_child(controller, signal.SIGKILL)
            if event == "cancel":
                signal_child(controller, signal.SIGTERM)
            if event == "interrupt":
                signal_child(controller, signal.SIGINT)
            if event == "cli_cancel":
                cancel = subprocess.check_output([*command, "cancel", "run", "--json"], text=True)
                assert json.loads(cancel)["data"]["requested"] == 1
            if event == "drain":
                drain = subprocess.check_output([*command, "drain", "run", "--json"], text=True)
                assert json.loads(drain)["data"]["control"]["drain"]
                assert not unlocked(tmp_path)  # drain must never cancel admitted work
                (tmp_path / "stop").touch()
            controller.wait(45)
            assert eventually(lambda: unlocked(tmp_path) and reap_recorded(owned), 3), (
                event,
                "lock held or test processes remain",
                {k: identity(pid) for k, pid in ids.items()},
            )
            if event != "drain":
                assert (tmp_path / "term").exists()
            if event == "interrupt":
                output = json.loads((tmp_path / "controller.log").read_text())
                assert output["data"]["boundary"] == "cancelled" and not lab.view()["control"]["drain"]
            lab.engine.recover("run")
            report = inspect(lab.engine, "run", deep=True)
            assert not report["issues"]
            traces = [e["detail"]["execution"] for e in report["events"] if "execution" in e["detail"]]
            (trace,) = traces
            if event == "timeout":
                assert trace["cause"] == "timeout"
            assert trace["pgid"] == trace["sid"] == ids["worker"]
            assert trace["signals"] == ([] if event == "drain" else ["SIGTERM", "SIGKILL"])
            if event == "worker_killed":
                assert trace["cause"] == "exited" and trace["exit"] == -signal.SIGKILL
            if event in ("drain", "early"):
                assert lab.view()["counts"]["done"] == 1
                assert lab.view()["counts"]["ready"] == int(event == "drain")
            else:
                assert lab.view()["state"] == "uncertain"
                assert lab.view()["reserved"] == COST
                assert lab.engine.step("run") is None
                ctx = lab.view()["open"][0]
                assert (tmp_path / "bills").read_text().splitlines() == [ctx["key"]]
                evidence = lab.evidence(ctx, response(ctx))
                args = [*command, "resolve", "run", evidence, "--as", "succeeded", "--key", lab.key]
                data = json.loads(subprocess.check_output([*args, "--json"]))["data"]
                assert data["state"] == "done"
                assert not inspect(lab.engine, "run", deep=True, anchor=data["head"])["issues"]
                assert lab.engine.step("run") is None
            assert len((tmp_path / "bills").read_text().splitlines()) == 1
            print(f"tree {event}: {trace}, released, no surviving processes, one bill")
        finally:
            (tmp_path / "stop").touch()


@pytest.mark.usefixtures("owned_tree")
def test_controller_loss_before_the_workload_tree_is_ready(tmp_path):
    """Exercise cleanup when only the supervisor and worker have registered."""
    lab = Lab(tmp_path, host={"slots": 1, "grace": 0.25})
    lab.plugin.write_text("""
import os, time
from pathlib import Path

def run(request):
    root = Path(request["params"]["root"])
    (root / 'supervisor').write_text(str(os.getppid()))
    (root / 'worker').write_text(str(os.getpid()))
    time.sleep(60)
""")
    spec = stage(params={"root": str(tmp_path)}, cost=COST, timeout=75)
    lab.submit(count=1, stages={"test": spec})
    command = [sys.executable, "-I", "-B", "-m", "keel", "--home", str(lab.home), "run", "run"]
    with new_session(command, stdout=subprocess.DEVNULL) as controller:
        marker = tmp_path / "worker"
        assert eventually(lambda: marker.is_file() and marker.stat().st_size, 45)
        worker = int(marker.read_text())
        assert identity(worker)[:2] == (worker, worker)
        signal_child(controller, signal.SIGKILL)
        assert controller.wait(10) == -signal.SIGKILL
    assert eventually(lambda: identity(worker) is None)
    assert eventually(lambda: lab.engine.recover("run")["recovered"], 45)
    assert lab.view()["reserved"] == COST and lab.view()["state"] == "uncertain"
    assert lab.engine.step("run") is None and not lab.fake.calls
    assert not (tmp_path / "leaf").exists()
    report = inspect(lab.engine, "run", deep=True)
    assert not report["issues"]
    trace = report["events"][-1]["detail"]["execution"]
    assert trace["cause"] == "disconnect" and trace["signals"] == ["SIGTERM"]
    # The owned_tree teardown must collect the adopted supervisor with no middle/leaf markers.
    print(f"partial startup: {trace}, no automatic reissue")
