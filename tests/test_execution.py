"""Small, real process sessions isolate the dangerous lifecycle branches."""

import io
import json
import os
import runpy
import signal
import sys
import time
from types import SimpleNamespace

import pytest

from keel import supervisor
from keel.cli import main
from keel.execution import process, recorded_trace, wait_for_exit
from keel.supervisor import Session
from keel.views import inspect
from tests.os_support import eventually, identity
from tests.support import COST, Lab


def test_bad_controller_identity_cannot_signal_even_a_test_group(monkeypatch):
    session = Session([sys.executable, "-I", "-B", "-c", "import time; time.sleep(10)"])
    group = session.pgid
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "killpg", lambda *_: pytest.fail("unverified signal"))
            session.pgid = 0
            with pytest.raises(RuntimeError, match="invalid managed"):
                session.send(signal.SIGTERM)
            with pytest.raises(RuntimeError, match="invalid managed"):
                session.verify_leader()
            session.pgid = group
            patch.setattr(os, "getpgid", lambda _: 0)
            with pytest.raises(RuntimeError, match="session identity"):
                session.stop(0)
    finally:
        session.pgid = group
        session.stop(1)
    assert session.signals == ["SIGTERM"]
    assert identity(group) is None


def test_no_subreaper_no_launch(monkeypatch):
    stub = SimpleNamespace(prctl=lambda *_: -1)
    monkeypatch.setattr(supervisor.ctypes, "CDLL", lambda *args, **kwargs: stub)
    with pytest.raises(OSError, match="adopt"):
        supervisor.adopt_descendants()


def test_resistant_group_gets_a_real_grace_period(tmp_path):
    marker = tmp_path / "started"
    script = """
import signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(sys.argv[1]).touch()
time.sleep(12)
"""
    session = Session([sys.executable, "-I", "-B", "-c", script, marker])
    try:
        assert eventually(marker.exists)
        start = time.monotonic()
        session.stop(0.15)
        assert time.monotonic() - start >= 0.14
    finally:
        session.stop(0)
    assert session.child.returncode == -signal.SIGKILL
    assert session.signals == ["SIGTERM", "SIGKILL"]


@pytest.mark.usefixtures("subreaper")
@pytest.mark.parametrize("cause", ["exited", "timeout", "disconnect"])
def test_supervisor_frame_and_lock_evidence(tmp_path, monkeypatch, cause):
    code = """import os, time
def run(request):
    if request['event'] != 'exited':
        time.sleep(5)
    return os.getpid()
"""
    packet = dict(
        call=[code, {"event": cause}, ["synthetic"] if cause == "disconnect" else []],
        duration=0.2 if cause == "timeout" else 3,
        reply_bytes=1024,
        grace=0.2,
        environment={},
    )
    source = tmp_path / "frame"
    source.write_text(json.dumps(packet))
    tracefile = tmp_path / "evidence"
    argv = ["supervisor", str(os.open(source, os.O_RDONLY))]
    if cause != "exited":
        argv.append(str(os.open(tracefile, os.O_WRONLY | os.O_CREAT, 0o600)))
    received = io.BytesIO()
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as channel, os.fdopen(write_fd, "wb") as controller:
        if cause == "disconnect":
            controller.close()
        with monkeypatch.context() as patch:
            patch.setattr(sys, "stdin", SimpleNamespace(buffer=channel))
            patch.setattr(sys, "stdout", SimpleNamespace(buffer=received))
            patch.setattr(sys, "argv", argv)
            runpy.run_path(supervisor.__file__, run_name="__main__")
    header, _, payload = received.getvalue().partition(b"\n")
    trace = json.loads(header)
    assert trace["pgid"] == trace["sid"] and identity(trace["pgid"]) is None
    assert trace["cause"] == cause
    if cause == "exited":
        assert not trace["signals"] and json.loads(payload) == trace["pgid"]
    else:
        assert json.loads(tracefile.read_text()) == trace and not payload
        assert trace["signals"] == ["SIGTERM"]


def test_controller_enforces_outer_deadline_on_unresponsive_supervisor():
    import subprocess

    session = Session(
        [sys.executable, "-I", "-B", "-c", "import time; time.sleep(10)"],
        stdin=subprocess.PIPE,
    )
    with pytest.raises(TimeoutError, match="deadline"):
        wait_for_exit(session, 0.05, 0.1, None)
    assert session.child.returncode == -signal.SIGTERM
    assert identity(session.pgid) is None


def test_worker_descriptor_separates_reply_from_diagnostics(tmp_path, monkeypatch, capsys):
    from keel import runner

    path = tmp_path / "reply"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    code = """import os
def run(r):
    print('unframed')
    return [r, os.getenv('CUDA_VISIBLE_DEVICES'), os.getenv('NVIDIA_VISIBLE_DEVICES')]
"""
    payload = [code, {"test": True}, ["synthetic"], fd, 500]
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    monkeypatch.setenv("NVIDIA_VISIBLE_DEVICES", "none")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    runpy.run_path(runner.__file__, run_name="__main__")
    assert "unframed" in capsys.readouterr().out
    assert json.loads(path.read_bytes()) == [{"test": True}, "synthetic", "synthetic"]


def test_pre_activation_cancel_is_unissued_and_uncharged(tmp_path, capsys):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    permit, _ = lab.engine._claim("run", None)
    args = ["--home", str(lab.home), "cancel", "run", "--json"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["data"]["requested"] == 1
    assert lab.engine._execute(permit) == "ready"
    assert not lab.fake.calls
    assert lab.tasks()[0]["attempt"] == 0
    assert lab.engine.run("run") == "drain"
    lab.engine.control("run", drain=False)
    assert lab.engine.step("run") == "done"


@pytest.mark.parametrize("mode", ["large", "nonzero", "malformed"])
def test_unverified_local_exits_never_retry_and_keep_forensics(tmp_path, mode):
    lab = Lab(tmp_path, host={"slots": 1, "reply_bytes": 128}, fake=process)
    statement = {
        "large": "return 'wide' * 1000000",
        "nonzero": "raise SystemExit(17)",
        "malformed": "return float('nan')",
    }[mode]
    lab.plugin.write_text(f"def run(request):\n    {statement}\n")
    lab.submit(count=1)
    assert lab.engine.step("run") == "uncertain"
    (opened,) = lab.view()["open"]
    assert lab.view()["reserved"] == COST
    assert lab.engine.step("run") is None
    original = lab.engine.receipt(opened["token"])
    assert original["execution"]["signals"] == []
    if mode == "large":
        assert "size exceeded" in opened["reason"]
    if mode == "nonzero":
        assert "17" in opened["reason"]
    assert not inspect(lab.engine, "run", deep=True)["issues"]


def test_damaged_worker_metadata_never_authorizes_settlement(tmp_path):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    permit, _ = lab.engine._claim("run", None)
    assert lab.engine._activate(permit)
    token = permit.context["token"]
    permit.lock.write(b'{"exit":')
    permit.lock.close()
    assert recorded_trace(lab.home, token) is None
    assert lab.engine.recover("run")["recovered"] == {token: "uncertain"}
    assert not lab.fake.calls


def test_unknown_reaper_refuses_to_start_any_child(monkeypatch):
    monkeypatch.setattr(signal, "getsignal", lambda *_: signal.SIG_IGN)
    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda *_a, **_k: pytest.fail("unsafe launch"))
    with pytest.raises(RuntimeError, match="exclusive child"):
        Session([sys.executable, "-I", "-B", "-c", "pass"])


@pytest.mark.usefixtures("subreaper")
def test_reaped_leader_with_a_zombie_and_a_live_grandchild(tmp_path):
    marker = tmp_path / "ready"
    leaf = """
import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(sys.argv[1]).write_text(str(os.getpid()))
time.sleep(10)
"""
    script = f"""
import os, subprocess, sys
zombie = subprocess.Popen([sys.executable, '-I', '-B', '-c', 'pass'])
live = subprocess.Popen([sys.executable, '-I', '-B', '-c', {leaf!r}, sys.argv[1]])
os.waitid(os.P_PID, zombie.pid, os.WEXITED | os.WNOWAIT)
os._exit(0)
"""
    session = Session([sys.executable, "-I", "-B", "-c", script, marker])
    try:
        assert session.child.wait(3) == 0
        assert eventually(lambda: marker.exists() and marker.stat().st_size)
        pid = int(marker.read_text())
        assert identity(pid)[:2] == (session.pgid, session.pgid)
        assert session.live()
    finally:
        session.stop(0.1)
    assert not session.live() and identity(pid) is None
    assert session.signals == ["SIGTERM", "SIGKILL"]


def test_interrupt_while_waiting_for_a_live_call_cancels_it(tmp_path, monkeypatch):
    from tests.support import stage

    marker = tmp_path / "running"
    lab = Lab(tmp_path, fake=process)
    lab.plugin.write_text(
        "from pathlib import Path\nimport time\n"
        "def run(r):\n    Path(r['params']['marker']).touch()\n    time.sleep(9)\n"
    )
    lab.submit(count=1, stages={"a": stage(cost=COST, params={"marker": str(marker)})})

    def interrupt(*args, **kwargs):
        assert eventually(marker.exists)
        raise KeyboardInterrupt

    monkeypatch.setattr("keel.engine.wait", interrupt)
    assert lab.engine.run("run") == "cancelled"
    state = lab.view()
    assert not state["control"]["drain"] and state["reserved"] == COST
    assert state["state"] == "uncertain" and state["open"][0]["cancelled"]
    trace = lab.engine.receipt(state["open"][0]["token"])["execution"]
    assert trace["cause"] == "disconnect" and trace["signals"] == ["SIGTERM"]
    assert identity(trace["pgid"]) is None


def test_post_activation_changes_cannot_change_the_frozen_execution(tmp_path, monkeypatch):
    from tests.support import stage

    monkeypatch.setenv("OPTION", "reviewed")
    lab = Lab(tmp_path, host={"slots": 1, "environment": ["OPTION"]}, fake=process)
    lab.plugin.write_text(
        "import os\n"
        "def run(r):\n"
        "    data = [os.getenv('OPTION'), r['params'], r['item']['value']]\n"
        "    return dict(key=r['key'], status='ok', contract=r['contract'],\n"
        "                usage=dict(input=0, output=0), data=data)\n"
    )
    lab.submit(count=2, stages={"a": stage(params={"flag": True})})
    activate = lab.engine._activate

    def intervene(permit):
        issued = activate(permit)
        lab.plugin.write_text("def run(r):\n    raise SystemExit(123)\n")
        (tmp_path / "run-items.json").write_text('[{"id":"case-0","value":8}]')
        monkeypatch.setenv("OPTION", "unreviewed")
        permit.host["runtime_env"]["OPTION"] = "unreviewed"
        permit.request["params"]["flag"] = False
        permit.request["item"]["value"] = 8
        return issued

    monkeypatch.setattr(lab.engine, "_activate", intervene)
    assert lab.engine.step("run") == "done"
    artifact = lab.engine.object(lab.tasks()[0]["sha"])
    assert artifact["response"]["data"] == ["reviewed", {"flag": True}, 0]
    with pytest.raises(ValueError, match="drift"):
        lab.engine.step("run")
    assert lab.view()["counts"] == {"ready": 1, "done": 1}
