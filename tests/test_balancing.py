"""Check the allocation objective on synthetic frames without launching compute."""

import pytest

from keel.cli import board
from keel.resources import place
from keel.views import inspect
from tests.research import job, queue, submit, workload
from tests.support import GIB, hardware


def test_shared_pick_uses_headroom_instead_of_inventory_order():
    host = hardware()
    stage = {"roles": {"x": {"mib": 30 * GIB, "share": True}}}
    free = {key: amount * GIB for key, amount in zip("abcd", [35, 70, 78, 53])}
    for traits in host["devices"].values():
        traits["floor"] = 4 * GIB
    assert place(stage, host, free, [])["roles"]["x"] == ["c"]


def reading(key, free, utilization, index):
    return dict(
        uuid=key,
        index=index,
        total=80 * GIB,
        used=(80 - free) * GIB,
        free=free * GIB,
        utilization=utilization,
        pids=[],
    )


def test_aggregate_pressure_then_utilization_and_physical_index(tmp_path):
    lab = queue(tmp_path)
    submit(lab, job("both", gpus=2, mib=30 * GIB))
    lab.fake.samples = {
        "a": reading("a", 78, 90, 0),
        "b": reading("b", 70, 15, 7),
        "c": reading("c", 55, 5, 3),
        "d": reading("d", 70, 15, 1),
    }
    permit, _ = lab.engine._claim()
    assert permit is not None
    with permit.lock:
        assert permit.request["roles"]["main"] == ["a", "d"]
        assert lab.engine._execute(permit) == "done"


@pytest.mark.parametrize("free", [[78, 78, 78, 10], [50, 50, 50, 50]])
def test_strict_priority_resists_targeted_run_and_backfill_but_cpu_can_pass(tmp_path, free):
    lab = queue(tmp_path, backfill=1)
    for key, amount in zip("abcd", free):
        lab.fake.samples[key]["free"] = amount * GIB
    submit(lab, workload("big", "gang", priority=100, strict_priority=True, mib=56 * GIB))
    submit(lab, job("small", gpus=1, priority=10, mib=30 * GIB))
    submit(lab, workload("cpu", "cpu"))
    assert lab.engine._claim("small") == (None, "resources")
    assert "strict_priority" in lab.view("small")["blocked"]
    line = next(line for line in board(inspect(lab.engine)).splitlines() if line.startswith("small "))
    assert "strict_priority: big" in line and not line.endswith("…")
    cpu, _ = lab.engine._claim()
    assert cpu.context["job"] == "cpu"
    assert lab.engine._execute(cpu) == "done"
    assert lab.restart()._claim() == (None, "resources")
    lab.fake.samples = {d: dict(free=78 * GIB, pids=[]) for d in "abcd"}
    big, _ = lab.engine._claim()
    assert big.context["job"] == "big"
    assert lab.engine._execute(big) == "done"
    assert lab.engine.step("small") == "done"


def test_strict_priority_is_local_to_eligible_overlapping_devices(tmp_path):
    lab = queue(tmp_path, backfill=1)
    lab.fake.samples["a"]["free"] = 0
    submit(lab, job("wait", devices=["a", "b"], gpus=2, strict_priority=True, priority=20))
    submit(lab, job("side", gpus=1, devices=["b", "c"]))
    grant, _ = lab.engine._claim()
    assert grant.request["devices"] == ["c"]
    assert lab.engine._execute(grant) == "done"
    submit(lab, job("peer", gpus=1, devices=["b"], priority=20))
    assert lab.engine.step("peer") == "done"
    lab.engine.control("wait", drain=True)
    submit(lab, job("low", gpus=1, devices=["b"]))
    assert lab.engine.step("low") == "done"


def test_existing_priority_and_peak_pressure_precede_utilization():
    host = hardware()
    board = {key: reading(key, 70, level, rank) for rank, (key, level) in enumerate(zip("abc", (0, 2, 95)))}
    demand = {"roles": {"run": {"share": True, "mib": GIB}}}
    claims = [
        dict(token=key, priority=priority, placement=dict(devices={key: dict(share=True, mib=peak * GIB)}))
        for key, priority, peak in (("a", 100, 1), ("b", 1, 25), ("c", 1, 10))
    ]
    assert place(demand, host, board, claims, priority=5)["roles"]["run"] == ["c"]
    assert place(demand, host, board, claims, priority=200)["roles"]["run"] == ["a"]


def test_structurally_impossible_or_drifted_barriers_and_awaiting_approval_do_not_block(tmp_path):
    lab = queue(tmp_path, backfill=1)
    submit(lab, job("impossible", gpus=5, strict_priority=True, priority=200))
    path = submit(lab, job("changed", gpus=3, strict_priority=True, priority=100))
    path.write_text("{}")
    submit(lab, job("pending", gpus=1, strict_priority=True, priority=110, policy="strict"))
    submit(lab, workload("normal", "share"))
    grant, _ = lab.engine._claim()
    assert grant.context["job"] == "normal"
    assert lab.engine._execute(grant) == "done"
    assert lab.view("changed")["strict_priority"]


def test_competing_barriers_cannot_take_disjoint_capacity_or_block_higher_priority(tmp_path):
    lab = queue(tmp_path, backfill=1)
    lab.fake.samples["a"]["free"] = 0
    lab.fake.samples["c"]["free"] = 0
    submit(lab, job("older", gpus=2, devices=["a", "b"], strict_priority=True, priority=40))
    submit(lab, job("lower", gpus=2, devices=["a", "b"], strict_priority=True, priority=30))
    submit(lab, job("off", gpus=1, devices=["c"], priority=10))
    submit(lab, job("high", gpus=1, devices=["b"], priority=70))
    assert lab.engine.step("high") == "done"
    assert lab.engine._claim() == (None, "resources")
    assert "strict_priority" not in lab.view("off")["blocked"]
    assert "older" in lab.view("lower")["blocked"]
    submit(lab, job("other", gpus=1, devices=["d"]))
    assert lab.engine.step("other") == "done"


def test_priority_barrier_requires_a_boolean(tmp_path):
    lab = queue(tmp_path)
    with pytest.raises(ValueError, match="strict priority"):
        submit(lab, job("bad", strict_priority="false"))


def test_global_bottleneck_is_not_greedy_or_total_only():
    frame = {"a": 45 * GIB, "b": 70 * GIB}
    demands = {"roles": {"narrow": {"mib": 10 * GIB}, "wide": {"mib": 30 * GIB}}}
    best = place(demands, hardware(), frame, [])
    assert best["roles"] == {"narrow": ["a"], "wide": ["b"]}


def test_optimal_gangs_against_exhaustive_oracle():
    from itertools import permutations
    from hypothesis import given, settings, strategies as st

    keys = tuple("abcd")
    host = hardware()

    @settings(max_examples=250, deadline=None, derandomize=True)
    @given(
        st.lists(st.integers(7, 79), min_size=4, max_size=4),
        st.lists(st.sampled_from([None, 0, 7, 13, 100]), min_size=4, max_size=4),
        st.lists(
            st.tuples(st.integers(1, 40), st.sets(st.sampled_from(keys), min_size=1)),
            min_size=1,
            max_size=4,
        ),
        st.permutations([0, 1, 2, 3]),
    )
    def check(free, busy, specs, order):
        frames = {k: reading(k, f, u, i) for k, f, u, i in zip(keys, free, busy, order)}
        roles = {str(i): dict(mib=m * GIB, devices=sorted(mask)) for i, (m, mask) in enumerate(specs)}
        actual = place(dict(roles=roles), host, frames, [])
        options = []
        for assignment in permutations(keys, len(specs)):
            remaining = []
            for (need, mask), key in zip(specs, assignment):
                room = frames[key]["free"] - (6 + need) * GIB
                if key not in mask or room < 0:
                    break
                remaining.append(room)
            else:
                rates = [frames[k]["utilization"] for k in assignment]
                score = (
                    sum(frames[k]["used"] for k in assignment),
                    rates.count(None),
                    sum(r or 0 for r in rates),
                    tuple(-r for r in sorted(remaining)),
                    tuple(frames[k]["index"] for k in assignment),
                )
                options.append((score, assignment))
        if not options:
            assert actual is None
        else:
            expected = min(options)[1]
            assert tuple(actual["roles"][name][0] for name in roles) == expected

    check()
    print("250 synthetic role graphs: optimum agrees with exhaustive permutation oracle")


def test_direct_match_checks_pool_and_idle_even_with_raw_frames():
    host = hardware() | dict(pool=["b", "c"])
    stage = {"roles": {"r": {"mib": 1, "idle": True}}}
    frames = {key: reading(key, 60, rate, index) for index, (key, rate) in enumerate(zip("abc", (0, 2, 4)))}
    frames["b"]["pids"] = [dict(pid=7, start="synthetic", mib=1)]
    placement = place(stage, host, frames, [])
    assert placement["roles"]["r"] == ["c"]


def test_pressure_includes_graphics_or_driver_memory_without_visible_compute_pids():
    host = hardware()
    for device in host["devices"].values():
        device["floor"] = 4 * GIB
    stage = {"roles": {"task": dict(mib=30 * GIB, share=True)}}
    cards = {"a": reading("a", 35, 0, 0), "b": reading("b", 78, 0, 1)}
    cards["b"]["pids"].append(dict(pid=1, start="synthetic", mib=2 * GIB))
    selected = place(stage, host, cards, [])["roles"]["task"]
    print("Unattributed usage: 45 GiB without a visible PID vs 2 GiB attributed, selected", selected)
    assert selected == ["b"]
