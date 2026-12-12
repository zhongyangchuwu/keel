"""Real RuleBasedStateMachines. Each rule exercises the same ledger used by the CLI."""

import json
import signal
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import HealthCheck, settings, strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from keel.codec import decode, digest, keygen
from keel.engine import Engine
from tests.crash_worker import CUTS
from keel.storage import active
from keel.views import inspect
from tests.support import (
    ACTUAL,
    COST,
    GIB,
    PAIR,
    Lab,
    node,
    read,
    response,
    stage,
    tree_signature,
    write,
)

TOTALS = Counter()
KILLS = Counter()
MODES = st.sampled_from(["ok", "429", "timeout", "partial", "drift", "ambiguous"])


class Counted(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.scratch = TemporaryDirectory()
        self.root = Path(self.scratch.name)
        self.steps = -1  # invariants also run before the first rule

    @invariant()
    def model(self):
        self.steps += 1
        self.check()
        assert all(count == 1 for count in self.lab.fake.charges.values())

    def teardown(self):
        TOTALS[type(self).__name__] += max(self.steps, 0)
        self.scratch.cleanup()


class DispatchMachine(Counted):
    """H06–H15, H24. Independent quota and per-item admission model."""

    def __init__(self):
        super().__init__()
        self.lab = Lab(self.root)
        self.lab.submit(count=32)
        self.all_ids = {f"case-{n}" for n in range(32)}
        self.live, self.unknown, self.keys = {}, {}, {}
        self.done, self.failed = set(), set()
        self.denials = Counter()
        self.limits = dict(input=10000, output=5000, seconds=1000)
        self.workers = 4
        self.drain = False
        self.started, self.until = None, 0

    @rule()
    def admit(self):
        now = self.lab.clock()
        reserved = len(self.live) + len(self.unknown)
        pending = self.all_ids - self.live.keys() - self.unknown.keys() - self.done - self.failed
        affordable = all(
            (reserved + 1) * COST[k] + len(self.done) * ACTUAL[k] <= self.limits[k] for k in COST
        )
        allowed = (
            pending
            and not self.drain
            and now >= self.until
            and reserved < self.workers
            and affordable
            and now - (self.started or now) < self.limits["seconds"]
        )
        permit, reason = self.lab.engine._claim("run", "decide")
        assert bool(permit) == bool(allowed), reason
        if permit:
            ctx = permit.context
            item = ctx["item"]
            assert item in pending and ctx["attempt"] == self.denials[item] + 1
            assert self.keys.setdefault(item, ctx["key"]) == ctx["key"]
            self.started = self.started or now
            self.live[item] = permit

    @precondition(lambda self: bool(self.live))
    @rule(slot=st.integers(0, 3), mode=MODES)
    def finish(self, slot, mode):
        item = list(self.live)[slot % len(self.live)]
        permit = self.live.pop(item)
        self.lab.fake.mode = mode
        actual = self.lab.engine._execute(permit)
        if mode == "ok":
            assert actual == "done"
            self.done.add(item)
        elif mode == "429":
            self.denials[item] += 1
            if self.denials[item] > 2:
                assert actual == "failed"
                self.failed.add(item)
            else:
                assert actual == "ready"
                self.until = max(self.until, self.lab.clock() + [3, 7][self.denials[item] - 1])
        else:
            assert actual == "uncertain"
            self.unknown[item] = permit.context

    @precondition(lambda self: bool(self.live))
    @rule(after_issue=st.booleans())
    def interrupted(self, after_issue):
        item, permit = self.live.popitem()
        if after_issue:
            self.lab.engine._activate(permit)
            self.unknown[item] = permit.context
        permit.lock.close()
        self.lab.restart().recover("run")

    @precondition(lambda self: bool(self.unknown))
    @rule()
    def reconcile_charged(self):
        for item, ctx in list(self.unknown.items()):
            if self.lab.fake.charges[ctx["key"]]:
                evidence = self.lab.evidence(ctx, response(ctx))
                self.lab.engine.resolve("run", self.lab.key, evidence)
                self.done.add(item)
                del self.unknown[item]
                return

    @rule()
    def restart(self):
        assert not self.lab.restart().recover("run")["recovered"]

    @rule(value=st.booleans())
    def switch_drain(self, value):
        self.lab.engine.control("run", drain=value)
        self.drain = value

    @rule(
        workers=st.integers(0, 4),
        input_cap=st.integers(0, 300),
        output_cap=st.integers(0, 150),
        seconds=st.integers(0, 1000),
    )
    def hot_limits(self, workers, input_cap, output_cap, seconds):
        self.workers = workers
        self.limits = dict(input=input_cap, output=output_cap, seconds=seconds)
        self.lab.engine.control("run", stage="decide", workers=workers, limits=self.limits)

    @rule(seconds=st.integers(1, 17))
    def tick(self, seconds):
        self.lab.clock.now += seconds

    def check(self):
        row = self.lab.view()
        assert row["started"] == self.started and row["cooldown"] == self.until
        assert row["control"] == dict(
            drain=self.drain, limits=self.limits, workers={"decide": self.workers}
        )
        assert row["counts"]["done"] == len(self.done)
        assert row["counts"]["failed"] == len(self.failed)
        assert row["counts"]["uncertain"] == len(self.unknown)
        assert row["counts"]["running"] == len(self.live)
        assert sum(row["counts"].values()) == len(self.all_ids)
        for key in COST:
            assert row["spent"][key] == len(self.done) * ACTUAL[key]
            assert row["reserved"][key] == (len(self.live) + len(self.unknown)) * COST[key]

    def teardown(self):
        for permit in self.live.values():
            permit.lock.close()
        super().teardown()


class ResourceMachine(Counted):
    """H01–H06, H24. Two jobs, four heterogeneous devices, real writer contention."""

    def __init__(self):
        super().__init__()
        self.lab = Lab(self.root, nodes={"local": node(2)})
        self.live = {}
        self.closed = Counter()
        self.lows = {}
        self.identity = 0
        for job in ("left", "right"):
            self.lab.submit(job, count=48, stages={"pair": stage(roles=PAIR, workers=1)})

    def attempt(self, jobs):
        free = {name for name, sample in self.lab.fake.samples.items() if sample["free"] == 32 * GIB}
        if self.lab.fake.sensor_error:
            free.clear()
        for permit in self.live.values():
            free.difference_update(permit.request["devices"])
        room = min(len(free & set("ac")), len(free & set("bd")))
        eligible = {j for j in jobs if j not in self.live and self.closed[j] < 48}
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda j: self.lab.engine._claim(j, None)[0], jobs))
        assert sum(bool(p) for p in results) == min(room, len(eligible))
        for job, permit in zip(jobs, results):
            if permit:
                assert job in eligible and job not in self.live
                roles = permit.request["roles"]
                assert len(roles["policy"]) == len(roles["sim"]) == 1
                assert roles["policy"][0] in "ac" and roles["sim"][0] in "bd"
                devices = set(permit.request["devices"])
                assert len(devices) == 2 and devices <= free
                free.difference_update(devices)
                assert self.lab.engine._activate(permit)
                self.live[job] = permit
        if not self.lab.fake.sensor_error and any(self.closed[j] < 48 for j in jobs):
            for name, sample in self.lab.fake.samples.items():
                self.lows[name] = min(self.lows.get(name, 32 * GIB), sample["free"])

    @rule(same=st.booleans(), first=st.sampled_from(["left", "right"]))
    def contend(self, same, first):
        other = "right" if first == "left" else "left"
        self.attempt([first, first if same else other])

    @rule(device=st.sampled_from(list("abcd")), steal=st.booleans())
    def external_allocation(self, device, steal):
        self.lab.clock.now += 1
        self.identity += 1
        self.lab.fake.samples[device] = {
            "free": (12 if steal else 32) * GIB,
            "pids": [dict(pid=777, start=str(self.identity), mib=20 * GIB)] if steal else [],
        }
        self.attempt(["left", "right"])

    @rule(broken=st.booleans())
    def missing_sample(self, broken):
        self.lab.fake.sensor_error = broken
        self.attempt(["left", "right"])

    @precondition(lambda self: bool(self.live))
    @rule(last=st.booleans())
    def finish_during_pressure(self, last):
        job = list(self.live)[-1 if last else 0]
        permit = self.live.pop(job)
        with permit.lock:
            result = self.lab.fake(
                permit.node, permit.code, permit.request, permit.request["devices"], permit.timeout
            )
            assert self.lab.engine.close(permit.context, result) == "done"
        self.closed[job] += 1

    @rule()
    def restart(self):
        for job in ("left", "right"):
            assert self.lab.restart().recover(job)["recovered"] == {}

    def check(self):
        with self.lab.engine.transaction(read=True) as db:
            running = active(db)
            assert len(running) == len(self.live) <= 2
            occupied = [d for ctx in running for d in ctx["placement"]["devices"]]
            assert len(occupied) == len(set(occupied)) == 2 * len(running)
            assert {ctx["job"] for ctx in running} == set(self.live)
        view = inspect(self.lab.engine)
        for row in view["jobs"]:
            assert row["counts"]["done"] == self.closed[row["job"]]
        for row in view["devices"]:
            if row["device"] in self.lows:
                assert row["low"] == self.lows[row["device"]]
            if row["sample"]:
                assert row["sample"] == self.lab.fake.samples[row["device"]]

    def teardown(self):
        for permit in self.live.values():
            permit.lock.close()
        super().teardown()


class StackMachine(Counted):
    """H03–H06, H09, H11 and H24. Stacking, pre-launch recheck and unknown work."""

    workloads = {"share": 8, "smaller": 4, "exclusive": 10}

    def __init__(self):
        super().__init__()
        self.lab = Lab(self.root, nodes={"local": node(4)})
        stages = {
            name: stage(
                cost=COST,
                roles={
                    "r": {
                        "devices": ["a"],
                        "mib": peak * GIB,
                        "share": name != "exclusive",
                    }
                },
            )
            for name, peak in self.workloads.items()
        }
        self.lab.submit(stages=stages, count=32)
        self.free = 32
        self.tickets, self.inflight, self.unknown = [], [], []
        self.done = Counter()

    def all_work(self):
        return self.tickets + self.inflight + self.unknown

    def used(self):
        return sum(self.workloads[p.context["stage"]] for p in self.all_work())

    @rule(name=st.sampled_from(["share", "smaller", "exclusive"]))
    def reserve(self, name):
        held = [p.context["stage"] for p in self.all_work()]
        allowed = (
            len(held) < 4
            and self.done[name] + held.count(name) < 32
            and self.free >= 6 + self.used() + self.workloads[name]
            and (not held or ("exclusive" not in held and name != "exclusive"))
        )
        permit, _ = self.lab.engine._claim("run", name)
        assert bool(permit) == allowed
        if permit:
            assert permit.request["devices"] == ["a"]
            self.tickets.append(permit)

    @rule(remaining=st.sampled_from([32, 30, 29, 22, 18, 12, 10, 6]))
    def pressure(self, remaining):
        self.free = remaining
        self.lab.clock.now += 1
        self.lab.fake.samples["a"] = {
            "free": remaining * GIB,
            "pids": [dict(pid=121, start="boot/7", mib=(32 - remaining) * GIB)] if remaining < 32 else [],
        }

    @precondition(lambda self: bool(self.tickets))
    @rule()
    def activate(self):
        allowed = self.free >= 6 + self.used()
        permit = self.tickets.pop()
        assert self.lab.engine._activate(permit) == allowed
        if allowed:
            self.inflight.append(permit)
        else:
            permit.lock.close()

    @precondition(lambda self: bool(self.inflight))
    @rule(timeout=st.booleans())
    def complete(self, timeout):
        permit = self.inflight.pop()
        self.lab.fake.mode = "timeout" if timeout else "ok"
        with permit.lock:
            try:
                reply = self.lab.fake(permit.node, permit.code, permit.request, ["a"], permit.timeout)
            except TimeoutError:
                reply = {"failure": "TimeoutError"}
            state = self.lab.engine.close(permit.context, reply)
        if timeout:
            assert state == "uncertain"
            self.unknown.append(permit)
        else:
            assert state == "done"
            self.done[permit.context["stage"]] += 1

    @precondition(lambda self: bool(self.unknown))
    @rule()
    def reconcile(self):
        permit = self.unknown.pop()
        proof = self.lab.evidence(permit.context, response(permit.request))
        self.lab.engine.resolve("run", self.lab.key, proof)
        self.done[permit.context["stage"]] += 1

    @rule()
    def reopen(self):
        assert self.lab.restart().recover("run")["recovered"] == {}

    @invariant()
    def no_mixed_exclusivity(self):
        names = [p.context["stage"] for p in self.all_work()]
        assert len(names) <= 1 or "exclusive" not in names

    def check(self):
        held = self.all_work()
        row = self.lab.view()
        assert row["counts"]["done"] == sum(self.done.values())
        assert row["counts"]["uncertain"] == len(self.unknown)
        assert row["reserved"] == {key: len(held) * amount for key, amount in COST.items()}
        with self.lab.engine.transaction(read=True) as db:
            owners = active(db)
        assert {p.context["token"] for p in held} == {c["token"] for c in owners}
        assert self.used() * GIB == sum(c["placement"]["devices"]["a"]["mib"] for c in owners)

    def teardown(self):
        for permit in self.all_work():
            permit.lock.close()
        super().teardown()


class ContractMachine(Counted):
    """H02, H14–H23. Untrusted changes to signed files, graph edges and artifacts."""

    def __init__(self):
        super().__init__()
        (self.root / "remote.py").write_text("def run(request): return {}  # remote\n")
        self.lab = Lab(
            self.root,
            nodes={
                "local": node(),
                "remote": node()
                | {
                    "ssh": "lab.invalid",
                    "probe": "remote.py",
                },
            },
        )
        self.stages = {
            "prepare": stage(contract="packet/v1"),
            "decide": stage(
                contract="reader/v3",
                cost=COST,
                needs={"prepare": "packet/v1"},
                params={"argv": ["-Bu", "--note", "First. Next. Done."], "checkpoint": "ref/α"},
            ),
            "replay": stage(
                contract="result/v1",
                nodes=["remote"],
                needs={"decide": "reader/v3"},
                roles={"ddp": {"count": 2, "mib": 10 * GIB}},
            ),
            "audit": stage(needs={"decide": "reader/v3", "replay": "result/v1"}),
        }
        for name in ("decide", "replay", "audit"):
            path = self.root / (name + ".py")
            path.write_text(self.lab.plugin.read_text() + f"# {name}\n")
            self.stages[name]["plugin"] = path.name
        self.config = self.lab.prepare(stages=self.stages, count=4)
        self.notes = ["First. Next. Done.", "甲。乙。丙。", "line one\nline two", "x" * 256]
        write(self.root / "run-items.json", [dict(id=str(i), summary=t) for i, t in enumerate(self.notes)])
        submission = self.lab.engine.submit(self.config)
        self.lab.shas["run"] = submission["sha"]
        manifest = submission["manifest"]
        assert manifest["plugins"] == {
            name: digest((self.root / item["plugin"]).read_bytes()) for name, item in self.stages.items()
        }
        assert len(set(manifest["plugins"].values())) == 4
        assert len(set(manifest["probes"].values())) == 2
        self.signed, self.finished = set(), {}
        self.other_key = self.root / "other"
        keygen(self.other_key)

    @rule(name=st.sampled_from(["prepare", "decide", "replay", "audit"]))
    def sign_stage(self, name):
        self.lab.approve(name=name)
        self.signed.add(name)

    @rule(name=st.sampled_from(["prepare", "decide", "replay", "audit", None]))
    def issue(self, name):
        before = len(self.lab.fake.calls)
        if not self.signed or (name and name not in self.signed):
            probes = self.lab.fake.probes
            with pytest.raises(ValueError, match="pending"):
                self.lab.engine.step("run", name)
            assert self.lab.fake.probes == probes and len(self.lab.fake.calls) == before
            return
        outcome = self.lab.engine.step("run", name)
        if outcome is None:
            assert len(self.lab.fake.calls) == before
            return
        assert outcome == "done"
        call = self.lab.fake.calls[-1]
        current, item = call["stage"], call["item"]["id"]
        assert current in self.signed and (current, item) not in self.finished
        spec = self.stages[current]
        assert call["contract"] == spec["contract"] and call["params"] == spec.get("params", {})
        assert call["parents"].keys() == spec.get("needs", {}).keys()
        for parent, obj in call["parents"].items():
            assert obj["sha"] == self.finished[parent, item]
            assert obj["contract"] == spec["needs"][parent]
            assert obj["data"] == call["item"]
        task = next(t for t in self.lab.tasks() if t["item"] == item and t["stage"] == current)
        obj = self.lab.engine.object(task["sha"])
        assert obj["response"]["data"]["summary"] == self.notes[int(item)]
        assert obj["context"]["parents"] == {k: p["sha"] for k, p in call["parents"].items()}
        self.finished[current, item] = task["sha"]

    @rule(wrong_key=st.booleans())
    def forged_approval(self, wrong_key):
        with pytest.raises(ValueError):
            self.lab.engine.approve(
                "run",
                self.other_key if wrong_key else self.lab.key,
                self.lab.shas["run"] if wrong_key else "a" * 64,
            )

    @rule(
        fault=st.sampled_from(
            [
                "config",
                "input",
                "plugin",
                "probe",
                "nodes",
                "contract",
                "protocol",
                "signature",
                "replay_source",
                "remote_probe",
                "parameter",
            ]
        )
    )
    def tamper(self, fault):
        path = {
            "input": self.root / "run-items.json",
            "plugin": self.lab.plugin,
            "probe": self.root / "probe.py",
            "nodes": self.lab.topology,
            "replay_source": self.root / "replay.py",
            "remote_probe": self.root / "remote.py",
        }.get(fault, self.config)
        raw = path.read_bytes()
        if fault == "contract":
            changed = read(path)
            changed["stages"]["decide"]["contract"] = "reader/v2"
            changed["stages"]["replay"]["needs"]["decide"] = "reader/v2"
            changed["stages"]["audit"]["needs"]["decide"] = "reader/v2"
            write(path, changed)
        elif fault == "protocol":
            write(path, read(path) | {"protocol": "keel/v2"})
        elif fault == "signature":
            path = self.lab.plugin
            raw = path.read_bytes()
            path.write_text("def run(a, b, c, d): return {}\n")
        elif fault == "input":
            write(path, read(path)[::-1])
        elif fault == "parameter":
            cfg = read(path)
            cfg["stages"]["decide"]["params"]["checkpoint"] = "substituted"
            write(path, cfg)
        else:
            path.write_bytes(raw + b" ")
        before = (len(self.lab.fake.calls), self.lab.fake.probes)
        try:
            with pytest.raises((ValueError, SyntaxError)):
                self.lab.engine.step("run")
            assert before == (len(self.lab.fake.calls), self.lab.fake.probes)
            assert inspect(self.lab.engine, "run", deep=True)["issues"]
        finally:
            path.write_bytes(raw)

    @precondition(lambda self: bool(self.finished))
    @rule(ordinal=st.integers(0, 15))
    def torn_cas(self, ordinal):
        obj = list(self.finished.values())[ordinal % len(self.finished)]
        path = self.lab.home / "objects" / obj
        before = path.read_bytes()
        path.write_bytes(b'{"raw":')
        try:
            assert inspect(self.lab.engine, "run", deep=True)["issues"]
        finally:
            path.write_bytes(before)

    @rule()
    def unrelated_changes_and_readonly_restart(self):
        (self.root / "other-project.json").write_text("unrelated")
        before = tree_signature(self.lab.home)
        report = inspect(self.lab.restart(), "run", deep=True)
        assert not report["issues"]
        assert digest(report["manifest"]) == self.lab.shas["run"]
        for task in self.lab.tasks():
            if task["state"] == "done":
                assert decode(task["context"])["manifest"] == self.lab.shas["run"]
        assert tree_signature(self.lab.home) == before

    def check(self):
        view = self.lab.view()
        assert {k for k, stage_info in view["stages"].items() if stage_info["approved"]} == self.signed
        assert view["counts"]["done"] == len(self.finished)
        assert len(self.lab.fake.calls) == len(self.finished)
        assert len(self.lab.fake.charges) == sum(k[0] == "decide" for k in self.finished)


def run_child(lab, cut):
    args = [sys.executable, "-B", "-m", "tests.crash_worker", str(lab.root), cut, str(lab.clock())]
    result = subprocess.run(
        args, capture_output=True, text=True, timeout=20, cwd=Path(__file__).resolve().parents[1]
    )
    assert result.returncode == (0 if cut == "restart" else -signal.SIGKILL), (cut, result)
    if cut != "restart":
        KILLS[cut] += 1


def bills(lab):
    path = lab.root / "bills"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def concurrent_recover(lab):
    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(lambda _: Engine(lab.home, clock=lab.clock).recover("run"), range(2)))


class CrashMachine(Counted):
    """H07, H11–H15, H24. SIGKILL, surviving WAL, concurrent restart and torn receipts."""

    def __init__(self):
        super().__init__()
        self.lab = Lab(self.root, nodes={"local": {"slots": 256}})
        self.lab.submit(
            count=256,
            stages={"decide": stage(cost=COST, workers=256)},
            limits=dict(input=4000, output=2000, seconds=100000),
            backoff=[1] * 256,
        )
        self.all_done = set()
        self.isolated = set()

    @rule(cut=st.sampled_from(CUTS))
    def kill_and_race_recovery(self, cut):
        self.lab.clock.now += 2
        run_child(self.lab, cut)
        before = tree_signature(self.lab.home)
        self.lab.view()  # May include committed WAL frames not yet in the main file.
        assert tree_signature(self.lab.home) == before
        results = concurrent_recover(self.lab)
        tokens = [t for result in results for t in result["recovered"]]
        assert len(tokens) == len(set(tokens)) <= 1

    @rule()
    def concurrent_reopen(self):
        concurrent_recover(self.lab)
        self.lab.restart()

    @rule()
    def read_snapshot(self):
        before = tree_signature(self.lab.home)
        self.lab.view()
        assert tree_signature(self.lab.home) == before

    def check(self):
        invoice = bills(self.lab)
        assert len(invoice) == len({b["key"] for b in invoice}) == len({b["item"] for b in invoice})
        by_id = {task["item"]: task for task in self.lab.tasks()}
        final = {k for k, task in by_id.items() if task["state"] == "done"}
        uncertain = {k for k, task in by_id.items() if task["state"] == "uncertain"}
        assert all(t["state"] in {"ready", "done", "uncertain"} for t in by_id.values())
        assert self.all_done <= final and self.isolated <= uncertain
        self.all_done = final
        self.isolated = uncertain
        assert final <= {b["item"] for b in invoice} <= final | uncertain
        for bill in invoice:
            assert by_id[bill["item"]]["token"] == bill["token"]
        row = self.lab.view()
        assert row["spent"]["input"] == len(final) * ACTUAL["input"]
        assert row["reserved"]["output"] == len(uncertain) * COST["output"]


@pytest.mark.parametrize(
    "machine,examples,steps",
    [
        (DispatchMachine, 10, 220),
        (ResourceMachine, 6, 200),
        (StackMachine, 6, 200),
        (ContractMachine, 6, 200),
        (CrashMachine, 5, 200),
    ],
)
def test_interleavings(machine, examples, steps):
    """Report observed rules, excluding initial and final invariant checks."""
    name = machine.__name__
    TOTALS[name] = 0
    KILLS.clear()
    run_state_machine_as_test(
        machine,
        settings=settings(
            deadline=None,
            max_examples=examples,
            stateful_step_count=steps,
            database=None,
            derandomize=True,
            suppress_health_check=[HealthCheck.too_slow],
        ),
    )
    print(f"{name} rules={TOTALS[name]} sigkill={sum(KILLS.values())} cuts={dict(KILLS)}")
    assert TOTALS[name] >= 100
