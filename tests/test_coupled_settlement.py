"""Control actual child exit ordering around the last client poll and the cleanup boundary."""

import os
from pathlib import Path

import pytest

from keel import gang
from keel.codec import decode, encode
from keel.execution import local_reply, process
from keel.supervisor import Session
from keel.views import inspect
from tests.os_support import eventually, identity
from tests.research import duo, job, submit
from tests.support import Lab, response
from tests.test_native import controlled_packet


SERVER = """
import os,signal,subprocess,sys,time
from pathlib import Path
def stopped(*args):
    raise SystemExit(stop_status)
signal.signal(signal.SIGTERM, stopped)
if with_leaf:
    subprocess.Popen([sys.executable,'-I','-B','-c','import time;time.sleep(12)'])
Path(os.environ["KEEL_READY_FILE"]).touch()
go = Path(os.environ["KEEL_CHECKPOINT_DIR"]) / "exit"
until=time.monotonic()+12
while not go.exists() and time.monotonic()<until:
    time.sleep(0.01)
sys.exit(code)
"""


def server(exit_code, *, stopped=0, leaf=False):
    return f"code={exit_code};stop_status={stopped};with_leaf={leaf}\n" + SERVER


@pytest.mark.usefixtures("subreaper")
@pytest.mark.parametrize("phase,status", [("poll", 41), ("poll", 0), ("cleanup", 41), ("with_leaf", 0)])
def test_service_exit_in_last_poll_or_cleanup_cannot_unlock_afterok(tmp_path, monkeypatch, phase, status):
    lab = Lab(tmp_path)
    submit(lab, duo("pair", server(status, leaf=phase == "with_leaf")))
    submit(lab, job("next", afterok="pair"))
    submit(lab, job("report", afterany="pair"))
    children = {}

    def end_service():
        if marker.exists():
            return
        marker.touch()
        leader = children["server"]
        # Leave the original leader waitable. The supervisor must observe its status itself.
        flags = os.WEXITED | os.WNOWAIT | os.WNOHANG
        assert eventually(lambda: os.waitid(os.P_PID, leader.pid, flags) is not None, 4)

    def launch(*args, **kwargs):
        group = Session(*args, **kwargs)
        name = kwargs["env"]["KEEL_ROLE"]
        children[name] = group.child
        if phase == "poll" and name == "client":
            first_poll = group.child.poll

            def poll_client():
                result = first_poll()
                if result == 0:
                    end_service()
                return result

            group.child.poll = poll_client
        return group

    stop = gang.Gang.stop

    def during_teardown(self, name, group):
        if phase != "poll" and name == "server":
            end_service()
        stop(self, name, group)

    monkeypatch.setattr(gang.Gang, "stop", during_teardown)
    with controlled_packet(lab, "pair") as (packet, channel):
        marker = Path(packet["attempt"]["checkpoint"]) / "exit"
        trace, _ = gang.run_commands(packet, channel, launch)
        ctx = decode(lab.tasks("pair")[0]["context"])
        (lab.home / "locks" / ctx["token"]).write_text(encode(trace))
        reply = local_reply(trace, packet["call"][1], packet["attempt"])
        result = lab.engine.close(ctx, reply, trace)
    assert trace["roles"]["server"]["exit"] == status and trace["roles"]["client"]["exit"] == 0
    assert all(identity(child.pid) is None for child in children.values())
    following, _ = lab.engine._claim("next")
    if following:
        following.lock.close()
    print(
        f"Service {phase} exit={status}, cause={trace['cause']}, settlement={result}, afterok={bool(following)}"
    )
    assert result == "failed" and not following
    assert trace["cause"] == "role_exit" and trace["failed_role"] == "server"
    assert "failure" in reply and not lab.tasks("pair")[0]["sha"]
    assert lab.view("next")["blocked"] == "dependency_failed: pair"
    assert lab.engine.step("report") == "done"
    assert not inspect(lab.engine, "pair", deep=True)["issues"]


@pytest.mark.parametrize("code,expected", [(0, "done"), (41, "failed")])
def test_service_shutdown_only_accepts_expected_exit_codes(tmp_path, code, expected):
    lab = Lab(tmp_path, fake=process)
    submit(lab, duo("pair", server(0, stopped=code), grace_seconds=1))
    result = lab.engine.step("pair")
    detail = lab.view("pair")["latest"]["execution"]["roles"]["server"]
    assert detail["exit"] == code and detail["signals"] == ["SIGTERM"]
    assert result == expected


def contradictory_trace():
    return dict(
        cause="exited",
        failed_role=None,
        roles={
            "server": dict(ready=1, exit=41, signals=[], tail={}),
            "client": dict(exit=0, signals=[], tail={}),
        },
    )


@pytest.mark.parametrize("fault", ["server", "client"])
def test_receipt_creation_rejects_contradictory_success(fault):
    trace = contradictory_trace()
    if fault == "client":
        trace["roles"]["server"].update(exit=0, leader_signalled=True, signals=["SIGTERM"])
        trace["roles"]["client"]["exit"] = 41
    reply = local_reply(trace, dict(key="k", contract="v"), dict(checkpoint="c", run="r"))
    assert "failure" in reply


def test_recovery_never_publishes_a_success_contradicted_by_role_status(tmp_path):
    lab = Lab(tmp_path)
    submit(lab, duo("pair"))
    submit(lab, job("next", afterok="pair"))
    permit, _ = lab.engine._claim("pair")
    with permit.lock:
        ctx, _ = lab.engine._activate(permit)
        trace = contradictory_trace()
        permit.lock.write(encode(trace).encode())
        permit.lock.flush()
        from keel.codec import digest

        obj = dict(context=ctx, response=response(ctx), execution=trace)
        path = lab.home / "receipts" / ctx["token"]
        path.write_text(encode(dict(sha=digest(obj), object=obj)))
    (state,) = lab.engine.recover("pair")["recovered"].values()
    assert state != "done" and not lab.tasks("pair")[0]["sha"]
    assert lab.engine._claim("next")[0] is None and not list((lab.home / "objects").iterdir())
