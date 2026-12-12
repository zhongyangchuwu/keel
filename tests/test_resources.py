import json
import shlex
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from hypothesis import given, settings, strategies as st

from keel.resources import place, process
from keel.storage import active
from keel.views import inspect
from tests.support import GIB, PAIR, Lab, node, stage


def test_two_pairs_take_two_slots_not_four_and_never_overlap(tmp_path):
    lab = Lab(tmp_path, nodes={"local": node(2)})
    for job in ("alpha", "beta", "gamma"):
        lab.submit(job, count=1, stages={"pair": stage(roles=PAIR)})
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda name: lab.engine._claim(name, None), ("alpha", "beta", "gamma")))
    granted = [permit for permit, _ in results if permit]
    assert len(granted) == 2
    with lab.engine.transaction(read=True) as db:
        assert len(active(db)) == 2
    assert set(granted[0].request["devices"]).isdisjoint(granted[1].request["devices"])
    for permit in granted:
        lab.engine._execute(permit)
    assert len(lab.fake.calls) == 2


@pytest.mark.parametrize("other_share", [False, True])
def test_safe_stacking_requires_mutual_consent_and_keeps_entire_reservation(tmp_path, other_share):
    lab = Lab(tmp_path, nodes={"local": node()})
    a = {"devices": ["a"], "share": True, "mib": 12 * GIB}
    lab.submit("first", stages={"s": stage(roles={"r": a})})
    lab.submit("second", stages={"s": stage(roles={"r": a | {"share": other_share}})})
    first, _ = lab.engine._claim("first", None)
    lab.fake.samples["a"]["free"] = 29 * GIB
    assert lab.engine._claim("second", None)[0] is None
    lab.fake.samples["a"]["free"] = 30 * GIB
    second, _ = lab.engine._claim("second", None)
    assert bool(second) == other_share
    lab.engine._execute(first)
    if second:
        lab.engine._execute(second)


def test_external_identity_per_card_and_low_watermark_persist(tmp_path):
    lab = Lab(tmp_path, nodes={"local": node()})
    lab.submit(stages={"pair": stage(roles=PAIR)})
    peers = [{"pid": 312, "start": "boot-a/1012", "mib": 20 * GIB}]
    for device in ("a", "c"):
        lab.fake.samples[device] = {"free": 5 * GIB, "pids": peers}
    assert lab.engine.step("run") is None
    before = inspect(lab.engine, "run")
    assert len(before["alerts"]) == 2
    assert [d["device"] for d in before["devices"] if d["sample"]["pids"]] == ["a", "c"]
    lab.fake.samples["a"] = {"free": 32 * GIB, "pids": []}
    lab.fake.samples["c"] = {"free": 25 * GIB, "pids": [dict(peers[0], start="boot-b/2")]}
    lab.clock.now += 1
    assert lab.restart().step("run") == "done"
    report = inspect(lab.engine, "run", deep=True)
    assert not report["alerts"]
    assert {d["low"] for d in report["devices"]} == {5 * GIB, 32 * GIB}
    history = [e["detail"]["sample"]["c"] for e in report["events"] if e["event"] == "sample"]
    assert [v["pids"][0]["start"] for v in history] == ["boot-a/1012", "boot-b/2", "boot-b/2"]


@pytest.mark.parametrize(
    "bad",
    [
        {"free": -5, "pids": []},
        {"free": None, "pids": []},
        {"free": 999999},
        {"free": True, "pids": []},
        {"free": 10**8, "pids": None},
        {"free": 10**8, "pids": [{"pid": 7, "start": "", "mib": 20480}]},
        {"free": 10**8, "pids": [{"pid": 7, "start": "boot/1", "mib": 20480}] * 2},
        {"free": 10**8, "pids": [{"pid": -1, "start": "boot/2", "mib": 20480}]},
    ],
)
def test_bad_samples_fail_closed_for_the_node(tmp_path, bad):
    lab = Lab(tmp_path, nodes={"local": node()})
    lab.submit(stages={"pair": stage(roles=PAIR)})
    lab.fake.samples["a"] = bad
    assert lab.engine.step("run") is None
    assert not lab.fake.calls
    assert inspect(lab.engine)["alerts"]


def test_stale_sample_and_drain_during_probe_block_the_launch(tmp_path):
    lab = Lab(tmp_path, nodes={"local": node()})
    lab.submit(stages={"pair": stage(roles=PAIR)})

    def delayed(*args):
        sample = lab.fake(*args)
        lab.clock.now += 11
        return sample

    lab.engine.transport = delayed
    assert lab.engine.step("run") is None
    assert any("stale" in msg for msg in inspect(lab.engine)["alerts"])

    def stop(*args):
        sample = lab.fake(*args)
        lab.engine.control("run", drain=True)
        return sample

    lab.engine.transport = stop
    assert lab.engine.step("run") is None
    assert not lab.fake.calls


def test_same_slot_on_two_hosts_is_not_the_same_device(tmp_path):
    lab = Lab(tmp_path, nodes={"one": node(1), "two": node(1) | {"ssh": "unit.invalid"}})
    spec = stage(nodes=["one", "two"], roles={"ddp": {"mib": 10 * GIB, "count": 4}})
    lab.submit(count=3, stages={"s": spec})
    a, _ = lab.engine._claim("run", None)
    b, _ = lab.engine._claim("run", None)
    assert a.context["placement"]["node"] != b.context["placement"]["node"]
    assert set(a.request["devices"]) == set(b.request["devices"]) == set("abcd")
    assert not lab.engine.step("run")
    lab.engine._execute(a)
    lab.engine._execute(b)
    assert lab.engine.step("run") == "done"


def test_unknown_remote_work_is_not_evicted_or_reused(tmp_path):
    lab = Lab(tmp_path, nodes={"remote": node(1) | {"ssh": "unit.invalid"}})
    for job in ("a", "b"):
        lab.submit(job, stages={"s": stage(nodes=["remote"], roles=PAIR)})
    lab.fake.mode = "timeout"
    assert lab.engine.step("a") == "uncertain"
    lab.fake.mode = "ok"
    assert lab.restart().step("b") is None
    assert len(lab.fake.calls) == 1
    assert len(lab.view("a")["open"][0]["placement"]["devices"]) == 2


@given(allowed=st.lists(st.sets(st.sampled_from(tuple("abcd")), min_size=1), min_size=1, max_size=5))
@settings(max_examples=160, deadline=None)
def test_augmenting_paths_agree_with_exhaustive_permutation_oracle(allowed):
    from itertools import permutations

    roles = {str(i): dict(mib=1, devices=sorted(devices)) for i, devices in enumerate(allowed)}
    spec = stage(roles=roles)
    oracle = any(
        all(d in valid for d, valid in zip(chosen, allowed)) for chosen in permutations("abcd", len(roles))
    )
    placed = place(spec, {"local": node()}, {"local": {d: 10000 for d in "abcd"}}, [])
    assert bool(placed) == oracle
    if placed:
        assert len(placed["devices"]) == len(roles)
        assert all(placed["roles"][str(i)][0] in valid for i, valid in enumerate(allowed))


def test_cpu_run_does_not_sample_even_an_equipped_node(tmp_path):
    lab = Lab(tmp_path, nodes={"local": node()})
    lab.fake.sensor_error = True
    lab.submit()
    lab.engine.run("run")
    assert lab.fake.probes == 0 and lab.view()["state"] == "done"
    assert not any(call["devices"] for call in lab.fake.calls)


@pytest.mark.parametrize("alias", ["-oProxyCommand=x", "x;echo", "host\nname", "host name", ""])
def test_ssh_alias_is_data_not_options(tmp_path, alias):
    with pytest.raises(ValueError):
        Lab(tmp_path, nodes={"n": {"slots": 1, "ssh": alias}})


def test_ssh_transport_round_trip_without_a_network_connection(monkeypatch):
    original = subprocess.run
    intercepted = []

    def loopback(argv, **kwargs):
        assert argv[:6] == [
            "ssh",
            "-T",
            "-oBatchMode=yes",
            "-oStrictHostKeyChecking=yes",
            "--",
            "unit.invalid",
        ]
        assert len(argv) == 7 and not kwargs.get("shell")
        assert "untrusted text" not in argv[-1]
        command = shlex.split(argv[-1])
        assert command[:4] == ["a path/with a quote'", "-I", "-B", "-c"]
        intercepted.append(json.loads(kwargs["input"]))
        return original([sys.executable, *command[1:]], **kwargs)

    monkeypatch.setattr(subprocess, "run", loopback)
    payload = {"field": "untrusted text '$x && echo || \n", "language": "中文"}
    code = """import os
def run(r):
    print("a log must not spoil the response")
    return [r, os.environ["CUDA_VISIBLE_DEVICES"], os.environ["NVIDIA_VISIBLE_DEVICES"]]
"""
    result = process({"ssh": "unit.invalid", "python": "a path/with a quote'"}, code, payload, [], 10)
    assert intercepted == [[code, payload, []]]
    assert result == [payload, "", "none"]


@pytest.mark.parametrize("fault", ["external", "sensor", "expired"])
def test_last_device_check_cancels_only_the_unlaunched_reservation(tmp_path, fault):
    from tests.support import COST, tree_signature

    lab = Lab(tmp_path, nodes={"local": node()})
    lab.submit(stages={"s": stage(roles=PAIR, cost=COST)}, count=1)
    permit, _ = lab.engine._claim("run", None)
    assert lab.view()["open"][0]["launched"] is False
    first = permit.request["roles"]["policy"][0]
    old = lab.fake.samples[first]
    if fault == "sensor":
        lab.fake.sensor_error = True
    if fault == "external":
        lab.fake.samples[first] = {
            "free": 12 * GIB,
            "pids": [dict(pid=777, start="other-boot/9", mib=20 * GIB)],
        }
    if fault == "expired":

        def slow(*args):
            result = lab.fake(*args)
            lab.clock.now += 20
            return result

        lab.engine.transport = slow
    assert lab.engine._execute(permit) == "ready"
    task = lab.tasks()[0]
    assert task["attempt"] == 0 and task["token"] is None and not task["launched"]
    assert not lab.fake.calls and not lab.fake.charges and lab.fake.probes == 2
    assert lab.view()["reserved"] == {"input": 0, "output": 0}
    lab.clock.now += 11
    before = tree_signature(lab.home)
    report = inspect(lab.engine, "run", deep=True)
    assert all(device["alert"] == "stale sample" for device in report["devices"])
    assert lab.fake.probes == 2 and tree_signature(lab.home) == before
    lab.fake.sensor_error = False
    lab.fake.samples[first] = old
    assert lab.restart().step("run") == "done"
    assert lab.fake.calls[0]["key"] == permit.context["key"]
    assert lab.tasks()[0]["attempt"] == 1 and len(lab.fake.charges) == 1
