"""Deterministic coverage of every crash window, independent of Hypothesis exploration."""

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from keel.codec import decode
from keel.views import inspect
from tests.crash_worker import CUTS
from tests.os_support import new_session
from tests.support import Lab, tree_signature
from tests.test_stateful import bills, concurrent_recover, run_child


@pytest.mark.parametrize("cut", CUTS)
def test_crash_at_every_boundary_then_two_process_restarts(tmp_path, cut):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    run_child(lab, cut)
    before = tree_signature(lab.home)
    view = lab.view()
    assert tree_signature(lab.home) == before
    if cut in {"transaction", "committed"}:
        assert not view["open"]
    else:
        assert len(view["open"]) == 1
    if cut == "closing":
        assert lab.engine.path.with_suffix(".db-wal").exists()
    results = concurrent_recover(lab)
    recovered = [status for r in results for status in r["recovered"].values()]
    task = lab.tasks()[0]
    if cut in {"transaction", "reserved", "arming", "rejected"}:
        assert task["state"] == "ready"
        assert bills(lab) == []
        if cut == "rejected":
            assert lab.view()["cooldown"] == lab.clock.now + 3
            assert lab.engine.step("run") is None
            lab.clock.now += 3
    elif cut in {"activated", "billed", "partial", "temporary"}:
        assert task["state"] == "uncertain"
        assert len(bills(lab)) == int(cut != "activated")
    else:
        assert task["state"] == "done"
        assert len(bills(lab)) == 1
    assert len(recovered) == int(cut not in {"transaction", "committed"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: run_child(lab, "restart"), range(2)))
    assert len(bills(lab)) == int(cut != "activated")
    final = lab.tasks()[0]
    assert final["state"] == ("uncertain" if task["state"] == "uncertain" else "done")
    assert inspect(lab.engine, "run", deep=True)["issues"] == []
    if cut in {"transaction", "reserved", "arming"}:
        assert final["attempt"] == 1
    if cut == "rejected":
        assert final["attempt"] == 2
        assert decode(task["context"])["key"] == decode(final["context"])["key"]
        assert task["token"] != final["token"]


def test_surviving_local_worker_keeps_flock(tmp_path):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    permit, _ = lab.engine._claim("run", None)
    lab.engine._activate(permit)
    fd = permit.lock.fileno()
    script = "import sys; print('held', flush=True); sys.stdin.readline()"
    with new_session(
        [sys.executable, "-I", "-B", "-c", script],
        pass_fds=(fd,),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        permit.lock.close()
        try:
            assert child.stdout.readline().strip() == "held"
            assert lab.restart().recover("run")["recovered"] == {}
            assert lab.engine.step("run") is None
        finally:
            child.communicate(input="exit\n", timeout=10)
    assert list(lab.engine.recover("run")["recovered"].values()) == ["uncertain"]


def test_no_signal_or_live_process_introspection_in_normal_paths(tmp_path, monkeypatch):
    lab = Lab(tmp_path)
    lab.submit(count=2)

    def forbidden(*args):
        pytest.fail(f"unexpected signal {args}")

    for name in ("kill", "killpg", "pidfd_open"):
        monkeypatch.setattr(os, name, forbidden, raising=False)
    lab.engine.step("run")
    lab.engine.control("run", drain=True)
    lab.engine.recover("run")
    inspect(lab.engine, "run", deep=True)
    assert lab.view()["counts"]["done"] == 1


def test_init_can_resume_after_failure_before_publication(tmp_path, monkeypatch):
    from keel import storage
    from keel.codec import keygen
    from keel.engine import Engine
    from tests.support import write

    home = tmp_path / "home"
    nodes = write(tmp_path / "topology.json", {"slots": 1})
    public = keygen(tmp_path / "owner")["public"]
    with monkeypatch.context() as patch:

        def no_space(*_):
            raise OSError("simulated crash before publication")

        patch.setattr(storage, "publish", no_space)
        with pytest.raises(OSError):
            Engine(home).init(nodes, public)
    assert not (home / "queue.db").exists()
    engine = Engine(home)
    assert engine.init(nodes, public)["public"] == public
    with pytest.raises(ValueError, match="exists"):
        engine.init(nodes, public)
    assert inspect(engine)["jobs"] == []


def test_recoverable_invoice_survives_full_object_store(tmp_path, monkeypatch):
    from keel import ledger

    lab = Lab(tmp_path)
    lab.submit(count=1)
    original = ledger.publish
    with monkeypatch.context() as patch:

        def no_space(path, raw):
            if path.parent.name == "objects":
                raise OSError("storage full")
            original(path, raw)

        patch.setattr(ledger, "publish", no_space)
        with pytest.raises(OSError, match="full"):
            lab.engine.step("run")
        assert lab.view()["counts"] == {"running": 1}
        with pytest.raises(OSError, match="full"):
            lab.restart().recover("run")
        assert lab.engine.step("run") is None
    assert list(lab.restart().recover("run")["recovered"].values()) == ["done"]
    assert len(lab.fake.charges) == len(lab.fake.calls) == 1
    assert not inspect(lab.engine, "run", deep=True)["issues"]


def test_waiting_scheduler_recovers_abandoned_unarmed_permit(tmp_path, monkeypatch):
    from tests.support import stage

    lab = Lab(tmp_path)
    lab.submit(count=2, stages={"s": stage(workers=1)})
    peer, _ = lab.engine._claim("run", None)
    foreground = lab.restart()

    def after_timeout(_):
        assert not peer.lock.closed
        peer.lock.close()

    monkeypatch.setattr("keel.engine.time.sleep", after_timeout)
    assert foreground.run("run", "s", wait_for_capacity=True) == "idle"
    assert lab.view()["counts"] == {"done": 2}
    assert all(t["attempt"] == 1 for t in lab.tasks())


def test_concurrent_immutable_file_publication_is_atomic(tmp_path):
    from keel.codec import publish

    target = tmp_path / "immutable"
    blobs = [b"a" * 32000, b"b" * 16000] * 4

    def attempt(value):
        try:
            publish(target, value)
            return value
        except ValueError as error:
            assert "conflicting" in str(error)
            return None

    with ThreadPoolExecutor(max_workers=len(blobs)) as pool:
        values = list(pool.map(attempt, blobs))
    assert target.read_bytes() in blobs
    assert values.count(target.read_bytes()) == 4 and values.count(None) == 4
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize(
    "cut,expected",
    [
        ("transaction", "done"),
        ("reserved", "done"),
        ("arming", "done"),
        ("activated", "uncertain"),
        ("billed", "uncertain"),
        ("temporary", "uncertain"),
        ("receipt", "done"),
        ("closing", "done"),
    ],
)
def test_independent_processes_open_the_crashed_ledger_first(tmp_path, cut, expected):
    """No parent recovery or DB access between a SIGKILL and the two new controllers."""
    lab = Lab(tmp_path)
    lab.submit(count=1)
    run_child(lab, cut)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: run_child(lab, "restart"), range(2)))
    assert lab.tasks()[0]["state"] == expected
    assert len(bills(lab)) == int(cut != "activated")
    audit = inspect(lab.engine, "run", deep=True)
    assert not audit["issues"]
    assert sum(e["event"] == "activated" for e in audit["events"]) == 1
    assert sum(e["event"] == expected for e in audit["events"]) == 1


def test_worker_submission_failure_never_allows_an_extra_charge(tmp_path, monkeypatch):
    lab = Lab(tmp_path)
    lab.submit(count=1)

    def failed_executor(*_):
        raise RuntimeError("no worker threads")

    with monkeypatch.context() as patch:
        patch.setattr(ThreadPoolExecutor, "submit", failed_executor)
        with pytest.raises(RuntimeError, match="worker threads"):
            lab.engine.run("run")
    assert not lab.fake.calls and not lab.view()["open"][0]["launched"]
    assert lab.restart().run("run") == "idle"
    assert len(lab.fake.calls) == 1 and lab.tasks()[0]["attempt"] == 1


def test_failed_attempt_lock_rolls_back_before_the_first_grant(tmp_path, monkeypatch):
    import fcntl

    lab = Lab(tmp_path)
    lab.submit(count=1)
    real = fcntl.flock

    def unavailable(fd, flags):
        if flags & fcntl.LOCK_NB:
            raise BlockingIOError
        return real(fd, flags)

    monkeypatch.setattr(fcntl, "flock", unavailable)
    with pytest.raises(BlockingIOError):
        lab.engine.step("run")
    assert lab.view()["started"] is None
    assert lab.tasks()[0]["state"] == "ready" and not lab.fake.calls


def test_sqlite_abort_between_grant_and_commit_releases_the_attempt_lock(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import contextmanager

    lab = Lab(tmp_path)
    lab.submit(count=1)
    original = lab.engine.transaction
    granted = []
    issue = lab.engine._issue

    def capture(*args):
        granted.append(issue(*args))
        return granted[-1]

    @contextmanager
    def abort(**kwargs):
        with original(**kwargs) as db:
            yield db
            if not kwargs.get("read"):
                assert db.execute("SELECT state FROM tasks").fetchone()[0] == "running"
                raise sqlite3.OperationalError("injected commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(lab.engine, "_issue", capture)
        patch.setattr(lab.engine, "transaction", abort)
        with pytest.raises(sqlite3.OperationalError, match="commit failure"):
            lab.engine.step("run")
    assert len(granted) == 1 and granted[0].lock.closed
    assert lab.view()["counts"] == {"ready": 1}
    assert lab.view()["started"] is None
    assert not lab.fake.calls and not lab.restart().recover("run")["recovered"]
    assert lab.engine.step("run") == "done"
    assert list(lab.fake.charges.values()) == [1]


def test_recover_revalidates_token_after_the_worker_finishes_in_the_snapshot_gap(tmp_path, monkeypatch):
    from contextlib import contextmanager

    lab = Lab(tmp_path)
    lab.submit(count=1)
    owner = lab.engine
    permit, _ = owner._claim("run", None)
    observer = lab.restart()
    original = observer.transaction

    @contextmanager
    def finish_after_snapshot(**kwargs):
        with original(**kwargs) as db:
            yield db
        if kwargs.get("read"):
            assert owner._execute(permit) == "done"

    with monkeypatch.context() as patch:
        patch.setattr(observer, "transaction", finish_after_snapshot)
        assert observer.recover("run")["recovered"] == {}
    assert lab.view()["counts"] == {"done": 1}
    assert list(lab.fake.charges.values()) == [1]
