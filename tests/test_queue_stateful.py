"""Compare adversarial queue interleavings with an independent, finite single-item model."""

import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from hypothesis import HealthCheck, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule, run_state_machine_as_test

from keel.codec import encode
from keel.storage import active
from tests.research import queue, submit, workload
from tests.support import GIB

KINDS = ("gang", "pair", "share", "cpu")
DRAWS = st.integers(0, 10000)
EVENTS = Counter()


class QueueScheduler(RuleBasedStateMachine):
    """Every job has a single item, including the CPU batch, with independent dependency edges."""

    def __init__(self):
        super().__init__()
        self.folder = tempfile.TemporaryDirectory()
        self.lab = queue(Path(self.folder.name), backfill=2)
        self.status = {}
        self.kinds = {}
        self.edges = {}
        self.live = {}
        self.paused = set()
        self.done_at = {}
        self.sequence = 0
        self.overlap = Counter()
        for kind in KINDS:
            self.add(kind, 0, None, None)

    def add(self, kind, priority, edge, parent):
        name = f"job-{len(self.status)}"
        spec = workload(name, kind, priority=priority)
        if edge:
            spec[edge] = parent
            self.edges[name] = (edge, parent)
        submit(self.lab, spec)
        self.status[name] = "ready"
        self.kinds[name] = kind
        EVENTS[kind] += 1
        return name

    def final(self, name):
        if self.status[name] in {"failed", "done"}:
            return self.status[name]
        if name in self.edges:
            edge, parent = self.edges[name]
            if edge == "afterok" and self.final(parent) == "failed":
                return "failed"
        return None

    def eligible(self, name):
        if name in self.paused or self.status[name] != "ready":
            return False
        if name not in self.edges:
            return True
        edge, parent = self.edges[name]
        return self.final(parent) is not None and (edge == "afterany" or self.final(parent) == "done")

    def validate(self, permit):
        ctx = permit.context
        name = ctx["job"]
        assert self.eligible(name), (name, self.edges, self.status)
        self.sequence += 1
        if name in self.edges:
            edge, parent = self.edges[name]
            if edge == "afterok":
                assert self.done_at[parent] < self.sequence
            EVENTS[edge] += 1
        assert name not in self.live
        cards = ctx["placement"]["devices"]
        size = {"gang": 4, "pair": 2, "share": 1, "cpu": 0}[self.kinds[name]]
        assert len(cards) == size
        if self.kinds[name] == "pair":
            assert ctx["placement"]["roles"]["server"][0] in "ac"
            assert ctx["placement"]["roles"]["client"][0] in "bd"
        for key, demand in cards.items():
            used = 0
            for held in self.live.values():
                assigned = held.context["placement"]["devices"]
                if key in assigned:
                    assert demand["share"] and assigned[key]["share"]
                    used += assigned[key]["mib"]
                    self.overlap[key] += 1
            available = self.lab.fake.samples[key]["free"]
            assert used + demand["mib"] + 6 * GIB <= available
        self.live[name] = permit
        self.status[name] = "running"
        assert self.lab.engine._activate(permit)
        EVENTS["grants"] += 1

    def release(self, name, failed):
        permit = self.live.pop(name)
        ctx = permit.context
        if failed:
            trace = dict(cause="role_exit", failed_role="test", roles={"test": dict(exit=3, tail={})})
            permit.lock.write(encode(trace).encode())
            permit.lock.flush()
            result = self.lab.engine.close(ctx, {"failure": "injected exit"}, trace)
            assert result == "failed"
        else:
            from tests.support import response

            result = self.lab.engine.close(ctx, response(ctx))
            self.done_at[name] = self.sequence
            assert result == "done"
        permit.lock.close()
        self.status[name] = result
        EVENTS[result] += 1

    @rule(
        kind=st.sampled_from(KINDS),
        priority=st.integers(-3, 3),
        edge=st.sampled_from(["afterok", "afterany", None]),
        source=DRAWS,
    )
    def submit_job(self, kind, priority, edge, source):
        EVENTS["steps"] += 1
        parent = list(self.status)[source % len(self.status)]
        self.add(kind, priority, edge, parent)

    @rule(kind=st.sampled_from(KINDS))
    def race(self, kind):
        EVENTS["steps"] += 1
        with ThreadPoolExecutor(3) as pool:
            adding = pool.submit(self.add, kind, 1, None, None)
            calls = [pool.submit(self.lab.engine._claim) for _ in range(2)]
            adding.result()
            # The DB establishes one admission order. Our constraints are symmetric under a swap.
            for result in calls:
                permit, _ = result.result()
                if permit:
                    self.validate(permit)

    @rule()
    def dispatch(self):
        EVENTS["steps"] += 1
        permit, _ = self.lab.engine._claim()
        if permit:
            self.validate(permit)

    @rule(source=DRAWS, fail=st.booleans())
    def finish(self, source, fail):
        EVENTS["steps"] += 1
        if self.live:
            self.release(list(self.live)[source % len(self.live)], fail)

    @rule(source=DRAWS)
    def toggle_drain(self, source):
        EVENTS["steps"] += 1
        name = list(self.status)[source % len(self.status)]
        self.paused.symmetric_difference_update({name})
        self.lab.engine.control(name, drain=name in self.paused)
        EVENTS["drain"] += 1

    @rule(device=st.sampled_from(tuple("abcd")), pressure=st.booleans())
    def external(self, device, pressure):
        EVENTS["steps"] += 1
        self.lab.clock.now += 1
        peer = dict(pid=991, start=f"sim/{self.lab.clock.now}", mib=29 * GIB)
        self.lab.fake.samples[device] = dict(
            free=(3 if pressure else 32) * GIB, pids=[peer] if pressure else []
        )
        EVENTS["pressure"] += int(pressure)

    @invariant()
    def safety(self):
        with self.lab.engine.transaction(read=True) as db:
            held = active(db)
            assert len(held) == len(self.live) <= 6
            assert {ctx["token"] for ctx in held} == {p.context["token"] for p in self.live.values()}
            states = dict(db.execute("SELECT job,state FROM tasks"))
            assert states == self.status
        for device in "abcd":
            claims = [
                p.context["placement"]["devices"][device]
                for p in self.live.values()
                if device in p.context["placement"]["devices"]
            ]
            assert len(claims) <= 1 or all(claim["share"] for claim in claims)
            # External pressure can invalidate current headroom, but never a prior permit.
            assert sum(claim["mib"] for claim in claims) <= 26 * GIB

    def check_backfill_bound(self):
        """Keep introducing higher priorities after the random history has drained."""

        def expect(name):
            permit, reason = self.lab.engine._claim()
            assert permit, (name, reason)
            self.validate(permit)
            assert permit.context["job"] == name

        held = self.add("share", 0, None, None)
        expect(held)
        gang = self.add("gang", -4, None, None)
        for priority in (5, 6):
            overtaker = self.add("share", priority, None, None)
            expect(overtaker)
            self.release(overtaker, False)
        waiting = self.add("share", 7, None, None)
        cpu = self.add("cpu", 0, None, None)
        expect(cpu)
        self.release(cpu, False)
        self.release(held, False)
        later = self.add("pair", 8, None, None)
        expect(gang)
        self.release(gang, False)
        expect(waiting)
        self.release(waiting, False)
        expect(later)
        self.release(later, False)
        EVENTS["bounded_progress"] += 1

    def teardown(self):
        try:
            # Under eventual release of external pressure, all runnable work must close.
            for name in self.paused:
                self.lab.engine.control(name, drain=False)
            self.paused.clear()
            self.lab.fake.samples = {k: dict(free=32 * GIB, pids=[]) for k in "abcd"}
            for name in list(self.live):
                self.release(name, False)
            for _ in range(len(self.status) + 1):
                permit, _ = self.lab.engine._claim()
                if permit is None:
                    break
                self.validate(permit)
                self.release(permit.context["job"], False)
            self.safety()
            assert all(self.final(name) is not None for name in self.status)
            self.check_backfill_bound()
            self.safety()
            EVENTS["quiescent"] += 1
            EVENTS["shared"] += sum(self.overlap.values())
        finally:
            for permit in self.live.values():
                permit.lock.close()
            self.folder.cleanup()


def test_queue_scheduler_interleavings():
    EVENTS.clear()
    run_state_machine_as_test(
        QueueScheduler,
        settings=settings(
            max_examples=8,
            stateful_step_count=100,
            deadline=None,
            database=None,
            derandomize=True,
            suppress_health_check=[HealthCheck.too_slow],
        ),
    )
    print("QueueScheduler", dict(EVENTS))
    assert EVENTS["steps"] == 800
    assert EVENTS["bounded_progress"] == EVENTS["quiescent"] == 8
    assert all(
        EVENTS[k] for k in (*KINDS, "failed", "pressure", "drain", "quiescent", "afterok", "afterany")
    )
