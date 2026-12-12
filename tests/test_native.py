"""Real OS boundary tests. All signals target sessions created by this test invocation."""

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager

import pytest

from keel import gang
from keel.execution import process
from keel.ledger import command_failure
from keel.supervisor import supervise
from keel.views import inspect
from tests.os_support import eventually, identity, new_session, reap_recorded, signal_child
from tests.research import command, duo, job, submit
from tests.support import Lab, stage

CHECKPOINT = """
import os, signal, sys, time
from pathlib import Path
root = Path(os.environ["KEEL_CHECKPOINT_DIR"])
def checkpoint(signum, frame):
    (root / "notified").touch()
    time.sleep(0.25)
    (root / "step").write_text("37")
    print("saved on", signum)
    sys.exit(0)
signal.signal(signal.SIGUSR1, checkpoint)
if os.environ["KEEL_RESUME_DIR"]:
    assert (Path(os.environ["KEEL_RESUME_DIR"]) / "step").read_text() == "37"
    print("resuming step 37")
else:
    (root / "identity").write_text(f"{os.getpid()} {os.getppid()}")
    time.sleep(20)
"""


def wait_for_file(path):
    assert eventually(lambda: path.exists() and path.stat().st_size, 20), path
    return path.read_text()


@pytest.mark.parametrize("reason", ["cancel", "drain", "wall clock"])
def test_graceful_storage_then_resume(tmp_path, reason):
    lab = Lab(tmp_path, fake=process)
    submit(lab, job("fit", CHECKPOINT, stop_signal="SIGUSR1", grace_seconds=1))
    state = lab.home / "state" / "fit" / "main" / "main"
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(lab.engine.run, "fit", poll=0.05)
        worker, supervisor = map(int, wait_for_file(state / "identity").split())
        assert identity(worker)[:2] == (worker, worker)
        started = time.monotonic()
        if reason == "cancel":
            lab.engine.cancel("fit")
        elif reason == "drain":
            lab.engine.control("fit", drain=True)
        else:
            lab.engine.control("fit", limits={"seconds": 0})
        assert wait_for_file(state / "step") == "37"
        elapsed = time.monotonic() - started
        assert elapsed >= 0.25
        future.result(timeout=10)
    assert not identity(worker) and not identity(supervisor)
    last = lab.view("fit")["latest"]
    trace = last["execution"]
    assert trace["cause"] == reason and trace["roles"]["main"]["signals"] == ["SIGUSR1"]
    assert trace["roles"]["main"]["exit"] == 0
    if reason == "wall clock":
        assert lab.view("fit")["state"] == "failed"
        lab.engine.control("fit", limits={"seconds": 60})
    elif reason == "cancel":
        assert lab.view("fit")["state"] == "aborted" and lab.view("fit")["terminal"]
    else:
        assert lab.view("fit")["state"] == "paused" and not lab.view("fit")["terminal"]
    lab.engine.requeue("fit")
    assert lab.engine.step("fit") == "done"
    after = lab.view("fit")["latest"]["execution"]["roles"]["main"]
    assert "resuming step 37" in after["tail"]["stdout"]
    report = inspect(lab.engine, "fit", deep=True)
    assert not report["issues"]
    history = [e["detail"] for e in report["events"] if e["event"] == "running"]
    assert [ctx["attempt"] for ctx in history] == [1, 2]
    assert len({entry["run"] for entry in history}) == 2
    assert {entry["checkpoint"] for entry in history} == {str(state)}
    print(f"checkpoint {reason}: SIGUSR1, saved after {elapsed:.3f}s, resumed step 37, no survivors")


@pytest.mark.usefixtures("subreaper")
def test_training_controller_loss_resumes_once_after_supervisor_reaps(tmp_path):
    lab = Lab(tmp_path, fake=process)
    lab.clock = time.time
    lab.restart()
    submit(lab, job("fit", CHECKPOINT, stop_signal="SIGUSR1", grace_seconds=1, max_restarts=1))
    state = lab.home / "state" / "fit" / "main" / "main"
    cmd = [sys.executable, "-I", "-B", "-m", "keel", "--home", str(lab.home), "run", "fit"]
    with new_session(cmd, stdout=subprocess.DEVNULL) as controller:
        worker, guardian = map(int, wait_for_file(state / "identity").split())
        assert identity(worker)[:2] == (worker, worker) and identity(guardian)[:2] == (guardian, guardian)
        signal_child(controller, signal.SIGKILL)
        assert controller.wait(10) == -signal.SIGKILL
    assert eventually(lambda: reap_recorded([guardian, worker]), 10)
    assert (state / "step").read_text() == "37"
    assert list(lab.engine.recover("fit")["recovered"].values()) == ["ready"]
    assert lab.view("fit")["latest"]["reason"] == "transient: disconnect"
    assert lab.engine.run("fit") == "idle"
    assert lab.view("fit")["state"] == "done" and lab.tasks("fit")[0]["attempt"] == 2
    assert not inspect(lab.engine, "fit", deep=True)["issues"]


@pytest.mark.parametrize(
    "mode,attempts,final",
    [
        ("success_after_retry", 2, "done"),
        ("exhaust", 3, "failed"),
        ("oom", 1, "failed"),
        ("bug", 1, "failed"),
    ],
)
def test_transient_exits_are_bounded_and_business_failures_do_not_loop(tmp_path, mode, attempts, final):
    lab = Lab(tmp_path, fake=process)
    code = """
import os,sys
mode=sys.argv[1]
if mode=="success_after_retry" and os.environ["KEEL_ATTEMPT"]=="2":
    sys.exit(0)
print("out of memory" if mode=="oom" else "bad option",file=sys.stderr)
sys.exit(17 if mode=="bug" else 75)
"""
    submit(lab, job("fit", command=command(code) + [mode], transient_exit_codes=[75], max_restarts=2))
    lab.engine.run("fit", poll=0.1)
    view = lab.view("fit")
    assert view["state"] == final and lab.tasks("fit")[0]["attempt"] == attempts
    assert lab.engine.step("fit") is None
    if mode == "oom":
        assert "OOM" in view["latest"]["reason"]
        assert "out of memory" in view["latest"]["execution"]["roles"]["main"]["tail"]["stderr"]
    if mode == "bug":
        assert "exit 17" in view["latest"]["reason"]
    assert not inspect(lab.engine, "fit", deep=True)["issues"]


CLIENT_LEAF = """
import fcntl,os,signal,sys,time
from pathlib import Path
lock=Path(sys.argv[1])/"lock"
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with lock.open("a") as f:
    fcntl.flock(f,fcntl.LOCK_EX)
    (lock.parent/"leaf").write_text(str(os.getpid()))
    time.sleep(18)
"""
CLIENT = f"""
import os,subprocess,sys
from pathlib import Path
root=Path(os.environ["KEEL_CHECKPOINT_DIR"])
print("client connected",os.environ["KEEL_SERVER_PORT"])
subprocess.run([sys.executable,"-I","-B","-c",{CLIENT_LEAF!r},str(root)])
"""
SERVER = """
import os,sys,time
from pathlib import Path
Path(os.environ["KEEL_READY_FILE"]).touch()
root=Path(os.environ["KEEL_CHECKPOINT_DIR"])
until=time.monotonic()+10
while time.monotonic()<until and not (root/"leaf").exists():
    time.sleep(0.01)
print("service failed",file=sys.stderr)
sys.exit(41)
"""


def test_service_dies_client_and_stubborn_leaf_reclaimed(tmp_path):
    lab = Lab(tmp_path, fake=process)
    submit(lab, duo("pair", SERVER, CLIENT, grace_seconds=0.2))
    assert lab.engine.step("pair") == "failed"
    last = lab.view("pair")["latest"]
    trace = last["execution"]
    server = trace["roles"]["server"]
    client = trace["roles"]["client"]
    assert trace["failed_role"] == "server" and server["exit"] == 41
    assert "service failed" in server["tail"]["stderr"]
    assert server["ready"] <= client["started"]
    assert client["signals"] == ["SIGTERM", "SIGKILL"]
    root = lab.home / "state" / "pair" / "main" / "main"
    leaf = int((root / "leaf").read_text())
    with (root / "lock").open("r") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert all(identity(pid) is None for pid in (leaf, client["pgid"], server["pgid"]))
    print("coupled failure: server exit 41, client TERM -> KILL, descendant lock free, no survivors")


@contextmanager
def controlled_packet(lab, name, *, close=False):
    """Drive the real supervisor in this test process, with ownership of the worker sessions."""
    permit, _ = lab.engine._claim(name)
    with permit.lock:
        ctx, raw = lab.engine._activate(permit)
        host, code, request, stage_duration = json.loads(raw)
        message = dict(
            call=[code, request, request["devices"]],
            duration=stage_duration,
            log_bytes=1024,
            attempt=host["attempt"],
            reply_bytes=2048,
            environment=host["runtime_env"],
            grace=0.1,
        )
        r, w = os.pipe()
        with os.fdopen(r, "rb") as channel, os.fdopen(w, "wb") as control:
            if close:
                control.close()
            yield message, channel


HTTP = """
from http.server import BaseHTTPRequestHandler,HTTPServer
import os
class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(204 if self.path=="/ready" else 404)
        self.end_headers()
HTTPServer((os.environ["KEEL_ADDR"],int(os.environ["KEEL_PORT"])),Health).serve_forever()
"""
TCP = """
import socket,os
with socket.socket() as sock:
    sock.bind((os.environ["KEEL_ADDR"],int(os.environ["KEEL_PORT"])))
    sock.listen()
    sock.settimeout(10)
    while True:
        peer,_=sock.accept()
        peer.close()
"""


@pytest.mark.usefixtures("subreaper")
@pytest.mark.parametrize(
    "probe,script",
    [
        ("http", HTTP),
        ("tcp", TCP),
        (
            "file",
            'import time,os,pathlib;pathlib.Path(os.environ["KEEL_READY_FILE"]).touch();time.sleep(12)',
        ),
    ],
)
def test_real_probes_with_independent_processes(tmp_path, probe, script):
    lab = Lab(tmp_path)
    script_file = tmp_path / "server.py"
    script_file.write_text(script)
    client = """
import os,sys
assert os.getenv("KEEL_SERVER_PORT")==sys.argv[1]
assert sys.argv[2]==os.environ["KEEL_CHECKPOINT_DIR"]
assert sys.argv[3]==os.environ["MASTER_PORT"]
print("connected",sys.argv[1])
"""
    spec = duo("coupled", client=client, health=probe)
    spec["roles"]["server"]["command"] = [sys.executable, "-I", "-B", "server.py"]
    spec["roles"]["client"]["command"] += ["{role.server.port}", "{checkpoint_dir}", "{master_port}"]
    spec["roles"]["fast"] = {"command": command()}
    submit(lab, job("base"))
    finish = lab.engine.step("base")
    assert finish == "done"
    submit(lab, spec | dict(afterok="base"))
    with controlled_packet(lab, "coupled") as (packet, channel):
        trace, payload = supervise(packet, channel)
        assert trace["cause"] == "exited" and not payload
        roles = trace["roles"]
        assert roles["server"]["signals"] == ["SIGTERM"]
        assert roles["server"]["ready"] <= roles["client"]["started"]
        assert "connected" in roles["client"]["tail"]["stdout"]
        assert len({role["endpoint"][1] for role in roles.values()}) == 3
        assert not any(identity(role["pgid"]) for role in roles.values())


@pytest.mark.usefixtures("subreaper")
def test_command_file_changed_after_activation_is_never_started(tmp_path):
    lab = Lab(tmp_path)
    script = tmp_path / "entry.py"
    script.write_text("print('approved')")
    submit(lab, job("direct", command=[sys.executable, "-B", script.name]))
    with controlled_packet(lab, "direct") as (packet, channel):
        script.write_text("raise RuntimeError('replaced after activation')")
        trace, _ = supervise(packet, channel)
        assert "source drift" in trace["cause"] and not trace["roles"]


@pytest.mark.usefixtures("subreaper")
@pytest.mark.parametrize("reason", ["disconnect", "timeout", "readiness_timeout", "role_exit", "startup"])
def test_role_startup_cannot_leak_or_launch_a_dependent_early(tmp_path, reason):
    lab = Lab(tmp_path)
    script = "import time;time.sleep(9)" if reason != "role_exit" else "raise SystemExit(5)"
    submit(lab, duo("pair", script, period=0.2))
    with controlled_packet(lab, "pair", close=reason == "disconnect") as (packet, channel):
        if reason == "timeout":
            packet["duration"] = 0.12
        if reason == "startup":
            packet["call"][0]["commands"]["server"]["binary"] = "changed"
        trace, _ = supervise(packet, channel)
        assert trace["cause"].startswith(reason)
        assert "client" not in trace["roles"]
        assert all(identity(info["pgid"]) is None for info in trace["roles"].values())
        if reason == "readiness_timeout":
            assert trace["roles"]["server"]["signals"] == ["SIGTERM"]


@pytest.mark.usefixtures("subreaper")
def test_real_plugin_channels_and_profile_in_same_supervisor(tmp_path):
    lab = Lab(tmp_path)
    lab.plugin.write_text('import sys\ndef run(r):\n print("diagnostic", file=sys.stderr)\n return 9\n')
    lab.submit(count=1, stages={"local": stage()})
    with controlled_packet(lab, "run") as (packet, channel):
        trace, value = supervise(packet, channel)
        assert trace["tail"] == {"stdout": "", "stderr": "diagnostic\n"}
        assert value == b"9" and not trace["signals"]


def test_endpoint_contention_has_finite_retries_and_no_lock_leak(tmp_path, monkeypatch):
    def busy(*_):
        raise BlockingIOError()

    monkeypatch.setattr(gang.fcntl, "flock", busy)
    with ExitStack() as stack, pytest.raises(OSError, match="endpoint"):
        gang.lease(tmp_path, stack)


def test_session_rollback_after_partial_role_start(tmp_path, monkeypatch, subreaper):
    from keel.supervisor import Session

    lab = Lab(tmp_path)
    submit(lab, job("single", "import time;time.sleep(6)"))
    owned = []

    def launch(*args, **kwargs):
        session = Session(*args, **kwargs)
        owned.append(session)
        return session

    def error(root, child, capacity):
        child.stdout.close()
        child.stderr.close()
        raise OSError("capture unavailable")

    monkeypatch.setattr(gang, "Capture", error)
    with controlled_packet(lab, "single") as (packet, channel):
        trace, _ = gang.run_commands(packet, channel, launch)
        assert "capture unavailable" in trace["cause"]
        assert identity(owned[0].pgid) is None and owned[0].signals == ["SIGTERM"]


def test_batch_controller_loss_is_never_a_transient_failure():
    assert command_failure(dict(mode="batch"), dict(cause="disconnect", failed_role=None))[0] == "uncertain"


@pytest.mark.usefixtures("subreaper")
def test_pinned_module_dependency_drift_before_spawn_blocks_command(tmp_path):
    lab = Lab(tmp_path)
    path = tmp_path / "entry.py"
    path.write_text("print('original')\n")
    spec = job("module", command=[sys.executable, "-B", "-m", "entry"], sources=[path.name])
    submit(lab, spec)
    with controlled_packet(lab, "module") as (packet, channel):
        path.write_text("print('changed')\n")
        trace, _ = supervise(packet, channel)
        assert "source drift" in trace["cause"] and not trace["roles"]


def test_custom_role_local_readiness_path(tmp_path):
    lab = Lab(tmp_path, fake=process)
    server = """
import os,time
from pathlib import Path
marker=Path(os.environ["KEEL_READY_FILE"])
assert marker.name=="ready.json" and not marker.is_file()
marker.write_text("{}")
time.sleep(12)
"""
    spec = duo("pair", server)
    spec["roles"]["server"]["ready"]["path"] = "ready.json"
    submit(lab, spec)
    assert lab.engine.step("pair") == "done"


def rank_lab(root):
    from tests.research import queue

    lab = queue(root)
    for i, (device, reading) in enumerate(lab.fake.samples.items()):
        reading.update(index=i + 3, uuid=device, total=48000, used=6000)
    return lab


@pytest.mark.usefixtures("subreaper")
@pytest.mark.parametrize("fail", [False, True])
def test_real_local_ranks_with_shared_master_and_per_rank_cleanup(tmp_path, fail):
    lab = rank_lab(tmp_path)
    code = """
import os,sys,time
from pathlib import Path
env = os.environ
rank = int(env["RANK"])
assert env["LOCAL_RANK"] == str(rank) and env["KEEL_ROLE"] == f"rank{rank}"
assert env["WORLD_SIZE"] == env["LOCAL_WORLD_SIZE"] == "4"
assert env["CUDA_VISIBLE_DEVICES"] == "a,b,c,d" and env["KEEL_GPU_INDICES"] == "3,4,5,6"
print(rank, env["MASTER_PORT"])
if sys.argv[1] == "True":
    root = Path(env["KEEL_CHECKPOINT_DIR"])
    (root / f"rank-{rank}").touch()
    if rank == 1:
        until = time.monotonic()+8
        while len(list(root.glob("rank-*"))) < 4 and time.monotonic()<until:
            time.sleep(0.01)
        sys.exit(18)
    time.sleep(15)
"""
    spec = job("fit", command=command(code) + [str(fail)], launch="per_device", gpus=4, mib=12000)
    submit(lab, spec)
    with controlled_packet(lab, "fit") as (packet, channel):
        trace, _ = supervise(packet, channel)
    roles = trace["roles"]
    assert len(roles) == 4 and len({tuple(info["endpoint"]) for info in roles.values()}) == 1
    assert trace["cause"] == ("role_exit" if fail else "exited"), trace
    for rank in range(4):
        role = roles[f"rank{rank}"]
        assert not identity(role["pgid"])
        assert role["tail"]["stdout"].split() == [str(rank), str(role["endpoint"][1])]
        if fail:
            assert role["exit"] == (18 if rank == 1 else -signal.SIGTERM)
        else:
            assert role["exit"] == 0


def test_reordered_physical_indices_cannot_reach_activation(tmp_path):
    lab = rank_lab(tmp_path)
    submit(lab, job("fit", gpus=4, launch="per_device"))
    permit, _ = lab.engine._claim("fit")
    lab.fake.samples["a"]["index"], lab.fake.samples["b"]["index"] = 4, 3
    assert lab.engine._execute(permit) == "ready"
    assert not lab.fake.calls
    assert lab.engine.step("fit") == "done"
    assert lab.fake.calls[0]["indices"] == {"a": 4, "b": 3, "c": 5, "d": 6}


@pytest.mark.parametrize(
    "options",
    [
        dict(launch="per_device"),
        dict(launch="single-node"),
        dict(launch="per_device", gpus=8),
        dict(mode="batch", launch="per_device", gpus=2),
    ],
)
def test_bad_rank_layout_is_rejected_at_submission(tmp_path, options):
    lab = rank_lab(tmp_path)
    with pytest.raises(ValueError):
        submit(lab, job("fit", **options))


@pytest.mark.usefixtures("subreaper")
def test_ready_file_handoff_from_server_selected_dynamic_port(tmp_path):
    lab = rank_lab(tmp_path)
    server = """
import json,os,socket,sys
from pathlib import Path
path=Path(os.environ["KEEL_READY_FILE"])
assert Path(sys.argv[1]) == path.parent and not path.parent.exists()
assert sys.argv[2] == "physical=[3]"
path.parent.mkdir()
with socket.socket() as listener:
    listener.bind((os.environ["KEEL_ADDR"],0))
    listener.listen()
    listener.settimeout(10)
    marker=path.with_suffix(".tmp")
    marker.write_text(json.dumps(listener.getsockname()))
    marker.replace(path)
    while True:
        peer,_=listener.accept()
        with peer:
            peer.sendall(b"handshake")
"""
    client = """
import json,os,socket,sys
from pathlib import Path
assert sys.argv[1] == os.environ["KEEL_SERVER_READY_FILE"]
host,port = json.loads(Path(sys.argv[1]).read_bytes())
assert host==os.environ["KEEL_SERVER_ADDR"] and port>0
with socket.create_connection((host, port), 3) as peer:
    assert peer.makefile("rb").read()==b"handshake"
print("received actual endpoint",port)
"""
    spec = duo("ready", server, client)
    spec["roles"]["server"].update(gpus=1, devices=["a"])
    spec["roles"]["server"]["ready"]["path"] = "service/ready.json"
    spec["roles"]["server"]["command"] += ["{role.server.dir}/service", "physical=[{gpu_indices}]"]
    spec["roles"]["client"]["command"] += ["{role.server.ready_file}"]
    submit(lab, spec)
    with controlled_packet(lab, "ready") as (packet, channel):
        trace, _ = supervise(packet, channel)
    roles = trace["roles"]
    assert trace["cause"] == "exited", trace
    assert roles["server"]["ready"] <= roles["client"]["started"]
    assert "received actual endpoint" in roles["client"]["tail"]["stdout"]
    assert all(identity(role["pgid"]) is None for role in roles.values())
    print("coupled file readiness:", roles["client"]["tail"]["stdout"].strip())


def test_owned_command_timeout_preserves_error_and_closes_both_pipes():
    script = """
import signal,time
signal.signal(signal.SIGTERM,signal.SIG_IGN)
print("ready",flush=True)
time.sleep(25)
"""
    with pytest.raises(subprocess.TimeoutExpired) as timeout:
        with new_session(command(script), stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            assert child.stdout.readline() == b"ready\n"
            child.communicate(timeout=0.05)
    assert timeout.value.timeout == 0.05
    assert child.returncode == -signal.SIGKILL
    assert child.stdout.closed and child.stderr.closed
    assert identity(child.pid) is None
