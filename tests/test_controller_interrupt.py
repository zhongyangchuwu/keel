"""Interrupting a controller cannot give it ownership of any other grant."""

import json
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from keel import engine
from keel.views import inspect
from tests.os_support import eventually, new_session, signal_child
from tests.research import job, submit
from tests.support import Lab, rejection, response, stage


def test_waiter_with_zero_grants_has_no_cancellation_authority(tmp_path, monkeypatch):
    lab = Lab(tmp_path)
    lab.submit(count=3, policy="standard", approved=False, stages={"s": stage(workers=1)})
    first = lab.engine
    permit, _ = first._claim("run")
    second = lab.restart()

    def interrupt(_delay):
        raise KeyboardInterrupt

    with permit.lock:
        ctx, _ = first._activate(permit)
        before = lab.tasks()
        with monkeypatch.context() as patch:
            patch.setattr(engine, "time", SimpleNamespace(sleep=interrupt))
            assert second.run("run", wait_for_capacity=True) == "cancelled"
        view = lab.view()
        print("Interrupted zero-grant waiter:", dict(view["counts"]), "drain", view["control"]["drain"])
        assert not view["control"]["drain"] and lab.tasks() == before
        assert first.close(ctx, response(ctx)) == "done"
    assert second.run("run") == "idle"
    assert lab.view()["counts"] == {"done": 3}


WORKER = """
from pathlib import Path
import time
def run(r):
    root = Path(r['params']['root'])
    (root / r['stage']).touch()
    until = time.monotonic() + 25
    while not (root/'release').exists() and time.monotonic() < until:
        time.sleep(0.02)
    return dict(status='ok', key=r['key'], contract=r['contract'], data={}, usage=dict(input=0, output=0))
"""


def test_two_cli_controllers_interrupt_only_local_token_without_draining_siblings(tmp_path):
    lab = Lab(tmp_path)
    lab.clock = time.time
    lab.restart()
    lab.plugin.write_text(WORKER)
    stages = {name: stage(workers=1, timeout=30, params={"root": str(tmp_path)}) for name in ("a", "b")}
    lab.submit(policy="standard", count=2, stages=stages, approved=False)
    cli = [sys.executable, "-I", "-B", "-m", "keel", "--home", lab.home, "run", "run", "--json", "--stage"]
    with (
        new_session([*cli, "a"], stdout=subprocess.PIPE) as first,
        new_session([*cli, "b"], stdout=subprocess.PIPE) as second,
    ):
        try:
            assert eventually(lambda: (tmp_path / "a").exists() and (tmp_path / "b").exists(), 12)
            signal_child(second, signal.SIGINT)
            result = json.loads(second.communicate(timeout=12)[0])
            assert result["data"]["boundary"] == "cancelled" and second.returncode == 0
            view = lab.view()
            print(
                "Two CLI controllers, SIGINT in b:", dict(view["counts"]), "drain", view["control"]["drain"]
            )
            assert not view["control"]["drain"]
            assert first.poll() is None
            assert view["counts"] == {"ready": 2, "aborted": 1, "running": 1}
            (survivor,) = view["open"]
            assert survivor["stage"] == "a" and not survivor["cancelled"]
        finally:
            (tmp_path / "release").touch()
            first.communicate(timeout=12)
    assert first.returncode == 0 and lab.view()["counts"] == {"done": 2, "aborted": 1, "ready": 1}
    assert lab.engine.step("run", "b") == "done"
    assert not inspect(lab.engine, "run", deep=True)["issues"]


@pytest.mark.parametrize("retry", [True, False])
def test_standard_cancel_wins_race_with_proven_rejection(tmp_path, retry):
    from keel_notify.events import project

    lab = Lab(tmp_path)
    lab.submit(
        count=1, policy="standard", approved=False, stages={"s": stage()}, backoff=[3] if retry else []
    )
    submit(lab, job("observer", afterany="run"))
    permit, _ = lab.engine._claim("run")
    with permit.lock:
        ctx, _ = lab.engine._activate(permit)
        assert lab.engine.cancel("run")["requested"] == 1
        state = lab.engine.close(ctx, rejection(ctx))
    row = lab.view()
    print(
        "cancel + 429:", state, "terminal", row["terminal"], "downstream", lab.view("observer")["blocked"]
    )
    assert state == row["state"] == "aborted" and row["terminal"]
    assert row["reserved"] == row["spent"] == dict(input=0, output=0)
    assert row["cooldown"] == 0
    assert project(row)["event_kind"] == "aborted"
    assert lab.view("observer")["blocked"] is None
    lab.engine.control("run", drain=False)
    lab.clock.now += 100
    assert lab.engine.step("run") is None
    assert lab.tasks()[0]["attempt"] == 1 and not lab.fake.calls
    assert not inspect(lab.engine, "run", deep=True)["issues"]
    lab.engine.requeue("run")
    assert lab.engine.step("run") == "done" and len(lab.fake.calls) == 1
