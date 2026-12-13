"""Read-only hardware integration and deterministic inventory edge cases."""

import csv
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from keel import smi
from keel.cli import main
from keel.execution import process
from keel.views import inspect
from tests.support import Lab, read, stage, write

PROFILE = Path(__file__).resolve().parents[1] / "examples" / "machine.json"
CARD_ROWS = "1, GPU-b, 2 GiB, 512 MiB, 1 GiB, 42 %\n0, GPU-a, 1024, 950, 74, [N/A]\n"
APP_ROWS = (
    'GPU-a, 23, "worker, one", 1 KiB\nGPU-a, 47, [Not Found], 0\nGPU-b, 23, engine,with,commas, 1.5 MiB\n'
)


def fake_proc(root, pid, start):
    path = root / str(pid)
    path.mkdir(exist_ok=True)
    (path / "stat").write_bytes(
        f"{pid} (name with ) ".encode() + b"\xff ) S " + b"0 " * 18 + str(start).encode()
    )


@pytest.fixture
def sensor(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    boot = proc / "sys/kernel/random"
    boot.mkdir(parents=True)
    (boot / "boot_id").write_text("test-boot\n")
    fake_proc(proc, 23, 1234)
    fake_proc(proc, 47, 6789)
    options = read(PROFILE)["probe"] | {"proc_root": str(proc)}
    data = dict(options=options, gpu=CARD_ROWS, apps=APP_ROWS, calls=[])

    def query(command, args):
        assert command == "nvidia-smi"
        data["calls"].append(args)
        return data["gpu" if args == options["gpu_args"] else "apps"]

    monkeypatch.setattr(smi, "query", query)
    return data


def test_per_card_identity_names_and_units(sensor):
    request = dict(kind="inventory", options=sensor["options"])
    data = smi.run(request)
    assert data["available"] and len(data["devices"]) == 2
    a, b = data["devices"]
    assert a["index"] == 0 and b["index"] == 1
    assert a["utilization"] is None and b["utilization"] == 42
    assert (b["total"], b["used"], b["free"]) == (2048, 512, 1024)
    assert a["pids"] == [
        dict(pid=23, start="test-boot/1234", name="worker, one", mib=1, stable_mib=0),
        dict(pid=47, start="test-boot/6789", name="unknown", mib=0, stable_mib=0),
    ]
    assert b["pids"] == [
        dict(pid=23, start="test-boot/1234", name="engine,with,commas", mib=2, stable_mib=1)
    ]
    assert len(sensor["calls"]) == 3
    assert smi.run(request | dict(kind="probe", devices=["GPU-b"])) == {"GPU-b": b}
    with pytest.raises(smi.Unavailable):
        smi.run(request | dict(kind="probe", devices=["GPU-"]))
    with pytest.raises(ValueError):
        smi.run(request | {"kind": "wrong"})


def test_no_compute_processes(sensor):
    sensor["apps"] = "\n"
    assert all(not value["pids"] for value in smi.inventory(sensor["options"]).values())


@pytest.mark.parametrize(
    "raw,upper,lower",
    [
        ("1 B", 1, 0),
        ("1024 KiB", 1, 1),
        ("12 MiB", 12, 12),
        (" 23 ", 23, 23),
        ("0.001GiB", 2, 1),
        ("512.1 MiB", 513, 512),
        ("1 GB", 954, 953),
        ("0", 0, 0),
    ],
)
def test_memory_rounding_is_conservative(raw, upper, lower):
    assert smi.memory(raw) == upper and smi.memory(raw, free=True) == lower


@pytest.mark.parametrize("raw", ["", "unknown", "2e9", "N/A", "1 PB", "-1 MiB", str(2**64 - 1)])
def test_invalid_memory_counter(raw):
    with pytest.raises(ValueError):
        smi.memory(raw)


@pytest.mark.parametrize(
    "field,raw",
    [
        ("gpu", CARD_ROWS + "2, GPU-b, 1024, 1, 4, 16"),
        ("gpu", CARD_ROWS + "1, GPU-c, 1024, 1, 4, 12"),
        ("gpu", "0, GPU-a, 32, 24, 20, 10"),
        ("gpu", "0, GPU-a, 32, 1, 20, 101"),
        ("gpu", "0, GPU-a, 32, 1, 20, -9"),
        ("gpu", "-1, GPU-a, 32, 1, 20, 10"),
        ("gpu", "0, GPU-a, 32, 1"),
        ("apps", APP_ROWS + "GPU-b, 23, two, 2"),
        ("apps", "GPU-a, -1, bad, 2"),
        ("apps", "GPU-c, 23, other, 2"),
        ("apps", "GPU-a, 23, huge, 2000"),
        ("apps", "GPU-b, 47, unknown, [N/A]"),
    ],
)
def test_fail_closed_on_inconsistent_counters(sensor, field, raw):
    sensor[field] = raw
    with pytest.raises(ValueError):
        smi.inventory(sensor["options"])


def test_configurable_order_and_empty_name(sensor):
    sensor["options"]["gpu_args"] = [
        "--format=csv,noheader",
        "--query-gpu=uuid,index,memory.free,memory.used,memory.total",
    ]
    sensor["gpu"] = "GPU-a, 1, 128 MiB, 24 MiB, 256 MiB"
    sensor["apps"] = "GPU-a, 23, , 5 MiB"
    card = smi.inventory(sensor["options"])["GPU-a"]
    assert card["index"] == 1 and card["free"] == 128
    assert card["pids"][0]["name"] == "unknown"


@pytest.mark.parametrize(
    "change",
    [
        {"command": ""},
        {"proc_root": None},
        {"extra": True},
        {"gpu_args": []},
        {"process_args": ["--reset-gpu", "--format=csv,noheader"]},
        {"gpu_args": ["--query-gpu=index", "--format=csv,noheader"]},
        {"gpu_args": ["--query-gpu=index", "--format=xml"]},
    ],
)
def test_no_mutating_or_unknown_flags(sensor, change):
    with pytest.raises(ValueError):
        smi.inventory(sensor["options"] | change)
    assert sensor["calls"] == []


def test_reuse_or_disappearance_during_snapshot_is_never_merged(sensor, monkeypatch):
    root = Path(sensor["options"]["proc_root"])
    original = smi.query
    sensor["apps"] = "GPU-b, 23, unknown, 5 MiB"

    def reused(command, args):
        if args == sensor["options"]["gpu_args"]:
            fake_proc(root, 23, 500 + len(sensor["calls"]))
        return original(command, args)

    monkeypatch.setattr(smi, "query", reused)
    with pytest.raises(smi.Changed):
        smi.inventory(sensor["options"])
    sensor["apps"] = "GPU-b, 48, missing, 1"
    with pytest.raises(smi.Changed):
        smi.inventory(sensor["options"])


def test_visible_pid_has_verifiable_starttime(sensor):
    root = Path(sensor["options"]["proc_root"])
    (root / "23/stat").write_bytes(b"truncated")
    with pytest.raises(ValueError, match="start time"):
        smi.inventory(sensor["options"])
    (root / "sys/kernel/random/boot_id").write_text("")
    with pytest.raises(ValueError, match="boot identity"):
        smi.inventory(sensor["options"])


def test_missing_devices_degrade_inventory_but_not_permission_to_run(sensor):
    sensor["gpu"] = ""
    request = dict(options=sensor["options"], kind="inventory")
    assert not smi.run(request)["available"]
    with pytest.raises(smi.Unavailable):
        smi.run(request | {"kind": "probe", "devices": ["GPU-a"]})


@pytest.mark.parametrize(
    "status,error", [(0, None), (6, smi.Unavailable), (9, smi.Unavailable), (3, RuntimeError)]
)
def test_query_argv_and_errors(status, error, monkeypatch):
    def run(argv, **kwargs):
        assert argv == ["a path/with spaces", "--read"]
        assert not kwargs.get("shell") and kwargs["stdin"] == subprocess.DEVNULL
        return subprocess.CompletedProcess(argv, status, b"abc")

    monkeypatch.setattr(subprocess, "run", run)
    if error:
        with pytest.raises(error):
            smi.query("a path/with spaces", ["--read"])
    else:
        assert smi.query("a path/with spaces", ["--read"]) == "abc"


def test_missing_utility_and_signed_probe_fail_closed(tmp_path, capsys):
    profile = read(PROFILE)
    profile["probe"]["command"] = str(tmp_path / "missing")
    path = write(tmp_path / "machine.json", profile)
    with pytest.raises(smi.Unavailable):
        smi.inventory(profile["probe"])
    assert main(["probe", str(path), "--json"]) == 0
    assert not json.loads(capsys.readouterr().out)["data"]["available"]
    assert main(["probe", str(path)]) == 0
    assert "No live inventory" in capsys.readouterr().out
    lab = Lab(tmp_path, host=profile, fake=process)
    lab.submit(count=1, stages={"gpu": stage(roles={"role": {"mib": 1}})})
    assert lab.engine.step("run") is None
    assert inspect(lab.engine)["alerts"]
    assert lab.view()["counts"] == {"ready": 1}


def test_live_read_only_full_inventory_and_own_zero_mib(capsys):
    """Hardware test runs on every equipped host and reports unavailable hardware explicitly."""
    if not shutil.which("nvidia-smi"):
        pytest.skip("no nvidia-smi executable")
    assert main(["probe", str(PROFILE), "--json"]) == 0
    inventory = json.loads(capsys.readouterr().out)["data"]
    if not inventory["available"]:
        pytest.skip(inventory["reason"])
    raw = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=index,uuid", "--format=csv,noheader,nounits"],
        text=True,
    )
    expected = {int(i): u.strip() for i, u in csv.reader(raw.splitlines())}
    cards = inventory["devices"]
    assert {card["index"]: card["uuid"] for card in cards} == expected and expected
    seen = set()
    count = 0
    for card in cards:
        assert card["total"] >= card["free"] + card["used"] >= 0
        assert card["utilization"] is None or 0 <= card["utilization"] <= 100
        for peer in card["pids"]:
            count += 1
            boot, ticks = peer["start"].split("/")
            assert boot and ticks.isdecimal() and peer["name"]
            assert peer["pid"] > 0 and peer["pid"] != os.getpid() and peer["mib"] >= 0
            seen.add((peer["pid"], peer["start"]))
    assert main(["probe", str(PROFILE)]) == 0
    assert "MiB" in capsys.readouterr().out
    print(f"live GPU indices={sorted(expected)} compute_rows={count} identities={len(seen)} self_mib=0")
    for card in cards:
        print(
            "gpu",
            card["index"],
            "utilization",
            card["utilization"],
            "total/used/free",
            card["total"],
            card["used"],
            card["free"],
            "MiB processes",
            len(card["pids"]),
        )


def test_same_pid_cannot_have_multiple_birth_times_in_one_snapshot(sensor, monkeypatch):
    generation = iter(range(100))
    monkeypatch.setattr(smi, "identity", lambda *_: next(generation))
    with pytest.raises(smi.Changed):
        smi.inventory(sensor["options"])


def test_signed_live_probe_records_all_devices_without_launching_a_stage(tmp_path):
    if not shutil.which("nvidia-smi"):
        pytest.skip("no nvidia-smi executable")
    profile = read(PROFILE)
    try:
        physical = smi.inventory(profile["probe"])
    except smi.Unavailable as error:
        pytest.skip(str(error))
    # Make admission physically impossible. Only the inventory will be executed.
    profile["devices"] = {uuid: dict(kind="local", floor=card["total"]) for uuid, card in physical.items()}
    lab = Lab(tmp_path, host=profile, fake=process)
    lab.plugin.write_text("def run(r):\n    raise AssertionError('must never start')\n")
    lab.submit(count=1, stages={"test": stage(roles={"role": {"mib": 1}})})
    assert lab.engine.step("run") is None
    assert lab.view()["started"] is None and lab.tasks()[0]["attempt"] == 0
    report = inspect(lab.engine, "run", deep=True)
    assert not report["issues"]
    assert len(report["devices"]) == len(physical)
    assert all(row["sample"]["uuid"] == row["device"] for row in report["devices"])
    assert all(row["low"] == row["sample"]["free"] for row in report["devices"])
    assert not any(e["event"] == "activated" for e in report["events"])
    print(f"signed live probe: {len(physical)} cards recorded, activations=0")


def test_changing_usage_is_observed_but_never_credited(sensor, monkeypatch):
    prior = smi.query

    def query(command, args):
        if args == sensor["options"]["gpu_args"]:
            sensor["apps"] = APP_ROWS.replace("1.5 MiB", "18 MiB")
        return prior(command, args)

    monkeypatch.setattr(smi, "query", query)
    frame = smi.inventory(sensor["options"])
    peer = frame["GPU-b"]["pids"][0]
    assert peer["mib"] == 18 and "stable_mib" not in peer
    assert frame["GPU-a"]["pids"][0]["stable_mib"] == 0


def churn_only_on_b(sensor, monkeypatch):
    probe = smi.query
    sensor["gpu"] = "0, GPU-a, 81920, 2048, 79872, 3\n1, GPU-b, 81920, 4096, 77824, 6"
    sensor["apps"] = ""
    observed = []

    def query(command, args):
        if args == sensor["options"]["gpu_args"]:
            sensor["apps"] = "" if sensor["apps"] else "GPU-b, 23, transient, 128"
        return probe(command, args)

    start = smi.identity

    def seen(proc, pid):
        observed.append(pid)
        return start(proc, pid)

    monkeypatch.setattr(smi, "identity", seen)
    monkeypatch.setattr(smi, "query", query)
    return observed


def test_nonmember_churn_is_filtered_before_identity_and_consistency(sensor, monkeypatch):
    looked_up = churn_only_on_b(sensor, monkeypatch)
    request = dict(options=sensor["options"], kind="probe", devices=["GPU-a"])
    frame = smi.run(request)
    assert list(frame) == ["GPU-a"] and frame["GPU-a"]["free"] == 79872
    assert len(sensor["calls"]) == 3 and looked_up == []
    print("Unmanaged churn: 3 queries, 0 lookups for the peer, managed free=79872 MiB")
    with pytest.raises(smi.Changed):
        smi.run(dict(kind="inventory", options=sensor["options"]))
    with pytest.raises(smi.Changed):
        smi.run(request | {"devices": ["GPU-b"]})


@pytest.mark.parametrize("pool", [["GPU-a"], ["GPU-a", "GPU-b"]])
def test_pool_and_per_card_isolation_at_claim_and_activation(sensor, monkeypatch, tmp_path, pool):
    from tests.research import job, submit

    looked_up = churn_only_on_b(sensor, monkeypatch)
    host = read(PROFILE) | dict(pool=pool, probe=sensor["options"])
    host["devices"] = {key: dict(floor=4096, kind="test") for key in ("GPU-a", "GPU-b")}
    lab = Lab(tmp_path, host=host)

    def dispatch(host, code, request, devices, *args):
        if request["kind"] == "probe":
            return smi.run(request)
        return lab.fake(host, code, request, devices, *args)

    lab.engine.transport = dispatch
    submit(lab, job("one", gpus=1, mib=1024))
    assert lab.engine.step("one") == "done" and lab.fake.calls[0]["devices"] == ["GPU-a"]
    assert bool(looked_up) == ("GPU-b" in pool)
    if len(pool) == 2:
        samples = {r["device"]: r for r in inspect(lab.engine)["devices"]}
        assert not samples["GPU-a"]["alert"] and samples["GPU-b"]["alert"]
        submit(lab, job("gang", gpus=2))
        assert lab.engine.step("gang") is None and len(lab.fake.calls) == 1
    print("Pool", pool, "only the healthy assignment activated, attempts", len(lab.fake.calls))


@pytest.mark.parametrize("bad", ["invisible", "overlarge", "reused", "absent"])
def test_health_isolation_rejects_only_the_unverified_physical_assignment(sensor, monkeypatch, bad):
    root = Path(sensor["options"]["proc_root"])
    sensor["gpu"] = CARD_ROWS + "2, GPU-c, 1024, 64, 960, 12\n"
    sensor["apps"] = "GPU-b, 47, valid, 1"
    blocked = {"GPU-a"}
    if bad == "invisible":
        sensor["apps"] += "\nGPU-a, 55, cannot inspect, 1"
    elif bad == "overlarge":
        sensor["apps"] += "\nGPU-a, 55, too large, 1025"
        fake_proc(root, 55, 99)
    elif bad == "reused":
        stamp = iter([1, 2, 1, 1, 2, 1])
        sensor["gpu"] += "3, GPU-d, 1024, 64, 960, 12\n"
        sensor["apps"] += "\nGPU-a, 23, x, 1\nGPU-c, 23, y, 1\nGPU-d, 23, z, 1"
        actual = smi.identity
        monkeypatch.setattr(
            smi, "identity", lambda proc, pid: next(stamp) if pid == 23 else actual(proc, pid)
        )
        blocked.update(("GPU-c", "GPU-d"))
    else:
        sensor["gpu"] = sensor["gpu"].replace(CARD_ROWS.splitlines(keepends=True)[1], "")
    wanted = {"GPU-a", "GPU-b", "GPU-c"} | blocked
    frame = smi.run(dict(options=sensor["options"], kind="probe", devices=sorted(wanted)))
    assert frame.keys() == wanted - blocked
    assert frame["GPU-b"]["pids"][0]["pid"] == 47
    assert not any(card["pids"] for uuid, card in frame.items() if uuid != "GPU-b")


@pytest.mark.parametrize("fault", ["bad_free", "alias", "duplicate_uuid"])
def test_bad_card_row_is_quarantined_without_hiding_healthy_devices(sensor, fault):
    sensor["gpu"] = CARD_ROWS + "2, GPU-c, 1024, 64, 928, 12\n"
    sensor["apps"] = ""
    wanted = ["GPU-a", "GPU-b", "GPU-c"]
    if fault == "bad_free":
        sensor["gpu"] = sensor["gpu"].replace("950, 74", "950, [N/A]")
        expected = {"GPU-b", "GPU-c"}
    elif fault == "alias":
        sensor["gpu"] += "0, GPU-d, 1024, 64, 928, 20\n"
        wanted.append("GPU-d")
        expected = {"GPU-b", "GPU-c"}
    else:
        sensor["gpu"] += "3, GPU-a, 1024, 64, 928, 20\n"
        expected = {"GPU-b", "GPU-c"}
    result = smi.run(dict(kind="probe", options=sensor["options"], devices=wanted))
    assert result.keys() == expected
    with pytest.raises(ValueError):
        smi.inventory(sensor["options"])
