"""Real Linux ancestry and attempt locks. Device readings come only from a local fixture."""

import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from keel.execution import process
from keel.views import inspect
from tests.os_support import eventually, identity
from tests.research import job, submit
from tests.support import GIB, Lab, read

PROFILE = Path(__file__).resolve().parents[1] / "examples" / "machine.json"
SENSOR = """
import sys
from pathlib import Path
root = Path(__file__).parent
path = root / 'child'
active = path.is_file()
if '--query-gpu=' in sys.argv[1]:
    row = '0, GPU-test, 81920,' + ('46080, 35840' if active else '0, 81920')
    if (root/'pressure').exists():
        row = '0, GPU-test, 81920,46081, 35839'
    print(row + (', 24' if 'utilization.gpu' in sys.argv[1] else ''))
elif active:
    print(f'GPU-test, {int(path.read_text())}, worker, 46080')
"""
WORKER = """
import os,time
from pathlib import Path
p = Path('pid.tmp')
p.write_text(str(os.getpid()))
p.rename('child')
time.sleep(35)
"""
LEADER = f"""
import subprocess,sys
subprocess.run([sys.executable, '-I', '-B', '-c', {WORKER!r}])
"""


@pytest.mark.parametrize("avoid_busy", [False, True])
def test_real_managed_pid_headroom_and_two_phase_revalidation(tmp_path, avoid_busy):
    binary = tmp_path / "read counters"
    binary.write_text(f"#!{sys.executable} -I\n" + SENSOR)
    binary.chmod(0o700)
    host = read(PROFILE)
    host["probe"]["command"] = str(binary)
    host["devices"] = {"GPU-test": dict(floor=4 * GIB, kind="cpu-fixture")}
    host["avoid_busy"] = avoid_busy
    lab = Lab(tmp_path, fake=process, host=host)
    submit(lab, job("owner", LEADER, gpus=1, mib=52 * GIB, exclusive=False, priority=10))
    submit(lab, job("exact", gpus=1, mib=24 * GIB, exclusive=False))
    submit(lab, job("large", gpus=1, mib=24 * GIB + 1, exclusive=False))
    submit(lab, job("other", gpus=1, mib=24 * GIB, exclusive=False))
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(lab.engine.step, "owner")
        try:
            assert eventually((tmp_path / "child").exists, 15)
            child = int((tmp_path / "child").read_text())
            assert identity(child)
            token = lab.view("owner")["open"][0]["token"]
            assert lab.engine.step("large") is None
            other, _ = lab.engine._claim("other")
            assert other
            with other.lock:
                # An unactivated reservation has no verified usage. It must still count in full.
                assert lab.engine._claim("exact") == (None, "resources")
                (tmp_path / "pressure").touch()
                assert lab.engine._execute(other) == "ready"
                assert not lab.view("other")["open"]
                (tmp_path / "pressure").unlink()
            assert lab.engine.step("exact") == "done"
            frames = [
                event["detail"]["sample"]["GPU-test"]
                for event in inspect(lab.engine, "exact", deep=True)["events"]
                if event["event"] == "sample"
            ]
            assert len(frames) == 3
            for sample in frames:
                assert sample["credits"] == {token: 45 * GIB}
                assert sample["pids"][0]["owner"] == token
                assert sample["pids"][0]["pid"] == child
        finally:
            lab.engine.cancel("owner")
            state = future.result(timeout=12)
    assert state == "aborted" and not identity(child)
    assert not inspect(lab.engine, "owner", deep=True)["issues"]
    print(
        f"CPU child + synthetic memory, avoid_busy={avoid_busy}: 35 - 4 - (52 - 45) = 24 GiB, "
        "fit at claim and activation, +1 MiB denied"
    )


def context(token, peak, device="a"):
    return dict(
        token=token,
        state="running",
        launched=True,
        priority=0,
        placement=dict(devices={device: dict(mib=peak, share=True)}),
    )


def peer(pid, amount):
    return dict(pid=pid, start=f"boot/{pid}", mib=amount, stable_mib=amount)


def test_unknown_unlaunched_reused_overclaim_and_per_device_memory(monkeypatch, tmp_path):
    from keel import lineage
    from keel.resources import reserved

    owned = {
        "x": {(1, "boot/1"), (2, "boot/2")},
        "y": {(3, "boot/3")},
    }
    monkeypatch.setattr(lineage, "identities", lambda _home, key: owned[key])
    a, b = context("x", 52), context("y", 15)
    busy = [a, b, context("lost", 17) | dict(state="uncertain"), context("new", 3) | dict(launched=False)]
    for invalid in ({}, {"a": dict(pids=[])}, {"a": dict(used=0, pids=[peer(1, 45)])}):
        lineage.credit(tmp_path, busy, invalid)
        assert reserved(busy, "a", invalid.get("a", {})) == 87
    readings = {
        "a": dict(used=90, pids=[peer(1, 40), peer(2, 5), peer(3, 19), peer(8, 4)]),
        "b": dict(used=10, pids=[peer(1, 10)]),
    }
    lineage.credit(tmp_path, busy, readings)
    assert readings["a"]["credits"] == {"x": 45, "y": 19}
    assert "owner" not in readings["a"]["pids"][-1] and "credits" not in readings["b"]
    assert reserved(busy, "a", readings["a"]) == 27
    bad = peer(2, 25)
    del bad["stable_mib"]
    unstable = dict(used=90, pids=[peer(1, 45) | dict(start="reused/1"), bad])
    lineage.credit(tmp_path, [a], {"a": unstable})
    assert reserved([a], "a", unstable) == 52
    assert "owner" not in unstable["pids"][0]


def test_unverifiable_lock_never_grants_credit(tmp_path):
    from keel import lineage
    from keel.codec import decode, encode
    from keel.execution import recorded_trace

    (tmp_path / "locks").mkdir()
    token = "f" * 32
    path = tmp_path / "locks" / token
    for key in (token, "bad"):
        assert not lineage.identities(tmp_path, key)
    with path.open("xb") as lock:
        lineage.announce(lock.fileno())
        assert recorded_trace(tmp_path, token) is None
        owner = decode(path.read_bytes())
        owner["owner"]["start"] += 1
        path.write_text(encode(owner))
        assert not lineage.identities(tmp_path, token)
    path.write_text("not a record")
    assert not lineage.identities(tmp_path, token)
    path.write_bytes(b"x" * (lineage.OWNER_BYTES + 1))
    assert not lineage.identities(tmp_path, token)
    path.unlink()
    os.mkfifo(path)
    assert not lineage.identities(tmp_path, token)
    path.unlink()
    path.symlink_to(tmp_path)
    assert not lineage.identities(tmp_path, token)


@pytest.mark.parametrize("bad", [-1, 9, "4", False])
def test_invalid_stable_counter_blocks_admission(bad):
    from keel.resources import validate_reading

    with pytest.raises(ValueError):
        validate_reading("a", dict(free=5, pids=[peer(34, 5) | dict(stable_mib=bad)]), set())


def test_thread_exit_or_reparent_during_descent_cannot_add_a_foreign_pid(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from keel import lineage

    root = lineage.Task(20, 19, 20, 20, 150)
    leaf = lineage.Task(44, 20, 44, 44, 170)

    def process(pid):
        if pid == leaf.pid:
            raise lineage.psutil.NoSuchProcess(pid)
        assert pid == root.pid
        return SimpleNamespace(threads=lambda: [SimpleNamespace(id=x) for x in [20, 21]])

    def task(pid):
        if pid == 35:
            raise FileNotFoundError("gone")
        if pid == 41:
            return leaf._replace(pid=pid, parent=18)
        assert pid == leaf.pid
        return leaf

    folder = tmp_path / "20" / "task" / "20"
    folder.mkdir(parents=True)
    (folder / "children").write_text("35 41 44 44")
    monkeypatch.setattr(lineage, "PROC", tmp_path)
    monkeypatch.setattr(lineage.psutil, "Process", process)
    monkeypatch.setattr(lineage, "task", task)
    assert lineage.family(root) == {leaf.pid: leaf}


def test_multiple_cards_use_separate_credits_and_one_ancestry_walk(tmp_path, monkeypatch):
    from keel import lineage
    from keel.resources import reserved

    owner = context("x", 50)
    owner["placement"]["devices"]["b"] = dict(share=True, mib=20)
    checks = []

    def members(home, token):
        checks.append(token)
        return {(1, "boot/1")}

    monkeypatch.setattr(lineage, "identities", members)
    readings = {"a": dict(used=45, pids=[peer(1, 38)]), "b": dict(used=5, pids=[peer(1, 3)])}
    lineage.credit(tmp_path, [owner], readings)
    assert checks == ["x"]
    assert reserved([owner], "a", readings["a"]) == 12
    assert reserved([owner], "b", readings["b"]) == 17


def test_capacity_matches_projected_peak_under_partial_ownership(tmp_path, monkeypatch):
    from hypothesis import given, settings, strategies as st

    from keel import lineage
    from keel.resources import place

    host = {"slots": 8, "devices": {"a": {"floor": 4 * GIB, "kind": "local"}}}

    @settings(max_examples=300, deadline=None, derandomize=True)
    @given(
        st.lists(st.tuples(st.integers(1, 25), st.integers(0, 12), st.booleans()), max_size=5),
        st.integers(0, 10),
        st.integers(1, 76),
    )
    def run(claims, external, wanted):
        usage = external + sum(actual for _, actual, _ in claims)
        occupied = [context(str(i), peak * GIB) for i, (peak, _, _) in enumerate(claims, 1)]
        processes = [peer(i, actual * GIB) for i, (_, actual, _) in enumerate(claims, 1)]
        reading = dict(
            total=80 * GIB,
            free=(80 - usage) * GIB,
            used=usage * GIB,
            pids=processes + [peer(99, external * GIB)],
        )

        def owners(_home, key):
            pid = int(key)
            if claims[pid - 1][2]:
                return {(pid, f"boot/{pid}")}
            return set()

        with monkeypatch.context() as patch:
            patch.setattr(lineage, "identities", owners)
            lineage.credit(tmp_path, occupied, {"a": reading})
        # Independent physical model: unknown peers may be additional consumers.
        projected = external + 4 + wanted
        for peak, actual, proved in claims:
            projected += max(peak, actual) if proved else peak + actual
        request = dict(roles={"new": dict(mib=wanted * GIB, share=True)})
        result = place(request, host, {"a": reading}, occupied)
        assert bool(result) == (projected <= 80)

    run()
    print("300 partial-ownership scenarios agree with the physical peak model")
