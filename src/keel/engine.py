"""Foreground scheduling. Never enqueue work beyond permits awarded in SQLite."""

import fcntl
import math
import time
import uuid
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass

from . import PROTOCOL
from .codec import decode, digest, encode, require
from .ledger import Ledger, authorization
from .resources import observe, place, process, record_samples
from .spec import TOKENS, units
from .storage import active, tally


@dataclass
class Permit:
    lock: object
    context: dict
    request: dict
    node: dict
    code: str
    timeout: int


def guard(row, control, now):
    if control["drain"]:
        return "drain"
    if row["started"] is not None:
        elapsed = now - row["started"]
        if elapsed < 0 or elapsed >= control["limits"]["seconds"]:
            return "wall clock"
    if not control["limits"]["seconds"]:
        return "wall clock"
    if now < row["cooldown"]:
        return "cooldown"
    return None


class Boundary:
    """One decision snapshot for observation, admission and the read-only UI."""

    def __init__(self, db, row, control, now):
        self.tasks = db.execute("SELECT * FROM tasks WHERE job=? ORDER BY rowid", (row["id"],)).fetchall()
        self.control = control
        self.spent = tally(self.tasks, {"done"})
        self.held = tally(self.tasks, {"running", "uncertain"})
        self.blocked = guard(row, control, now)
        if any(t["state"] == "uncertain" and t["sha"] for t in self.tasks):
            self.blocked = "billing overrun"
        self.completed = {(t["stage"], t["item"]) for t in self.tasks if t["state"] == "done"}
        self.stages = decode(row["manifest"])["stages"]

    def candidate(self, name):
        spec = self.stages[name]
        rows = [t for t in self.tasks if t["stage"] == name]
        counts = Counter(t["state"] for t in rows)
        if not counts["ready"]:
            return counts, None, None
        if self.blocked:
            return counts, None, self.blocked
        task = next(
            (
                t
                for t in rows
                if t["state"] == "ready"
                and all((parent, t["item"]) in self.completed for parent in spec["needs"])
            ),
            None,
        )
        if task is None:
            return counts, None, "dependencies"
        if counts["running"] + counts["uncertain"] >= self.control["workers"][name]:
            return counts, None, "workers"
        if any(
            self.spent[k] + self.held[k] + spec["cost"].get(k, 0) > self.control["limits"][k]
            for k in TOKENS
        ):
            return counts, None, "budget"
        return counts, task, None


class Engine(Ledger):
    def __init__(self, home, *, clock=time.time, transport=process):
        super().__init__(home, clock)
        self.transport = transport

    def _observe(self, job, stage):
        with self.transaction(read=True) as db:
            plan, row, control, scope = authorization(db, job, stage)
            busy = {
                c["placement"]["node"]
                for c in active(db)
                if c["job"] == job and c["stage"] in scope and c["placement"]["devices"]
            }
            boundary = Boundary(db, row, control, self.clock())
            for name in scope:
                if plan.stages[name].get("roles") and boundary.candidate(name)[1]:
                    busy.update(plan.stages[name]["nodes"])
        return {
            n: observe(self.transport, plan.nodes[n], plan.probes[n], self.clock)
            for n in sorted(busy & plan.probes.keys())
        }

    def _record(self, db, plan, observations, live, now):
        for node, (stamp, sample, failure) in observations.items():
            self.event(
                db, plan.config["id"], "sample", node=node, stamp=stamp, sample=sample, failure=failure
            )
        return record_samples(db, plan, observations, live, now)

    def _claim(self, job, stage):
        observations = self._observe(job, stage)
        permit = None
        try:
            with self.transaction() as db:
                plan, row, control, scope = authorization(db, job, stage)
                live = active(db)
                now = self.clock()
                snapshots = self._record(db, plan, observations, live, now)
                boundary = Boundary(db, row, control, now)
                if not any(t["state"] == "ready" and t["stage"] in scope for t in boundary.tasks):
                    return None, "idle"
                blocked = boundary.blocked
                if blocked:
                    return None, blocked
                for name, spec in plan.stages.items():
                    if name not in scope:
                        continue
                    _, task, reason = boundary.candidate(name)
                    if task is None:
                        if reason and (not blocked or blocked == "dependencies"):
                            blocked = reason
                        continue
                    allocation = place(spec, plan.nodes, snapshots, live)
                    if allocation is None:
                        blocked = "resources"
                        continue
                    parents = self.parents(db, plan, task["item"], name, {})
                    permit = self._issue(db, plan, task, parents, allocation, now)
                    return permit, None
                return None, blocked or "idle"
        except BaseException:
            if permit:
                permit.lock.close()
            raise

    def _issue(self, db, plan, task, parents, allocation, now):
        job, stage, item = task["job"], task["stage"], task["item"]
        spec = plan.stages[stage]
        refs = {k: v["sha"] for k, v in parents.items()}
        key = digest([plan.sha, stage, item, refs])
        token = uuid.uuid4().hex
        cost = spec.get("cost", {})
        ctx = dict(
            protocol=PROTOCOL,
            manifest=plan.sha,
            job=job,
            stage=stage,
            item=item,
            token=token,
            key=key,
            attempt=task["attempt"] + 1,
            parents=refs,
            contract=spec["contract"],
            cost=cost,
            placement=allocation,
            backoff=plan.config.get("backoff", []),
        )
        request = dict(
            protocol=PROTOCOL,
            kind="stage",
            job=job,
            stage=stage,
            key=key,
            token=token,
            item=plan.inputs[item],
            params=spec.get("params", {}),
            contract=spec["contract"],
            parents=parents,
            roles=allocation["roles"],
            devices=list(allocation["devices"]),
            cost=cost,
        )
        node, code = plan.nodes[allocation["node"]], plan.plugins[stage]
        ctx["launch"] = digest([node, code, request, spec["timeout"]])
        updated = db.execute(
            """UPDATE tasks SET state='running', token=?, context=?, attempt=attempt+1, launched=0,
            used_in=?, used_out=?, sha=NULL, reason=NULL
            WHERE job=? AND stage=? AND item=? AND state='ready'""",
            (token, encode(ctx), *units(cost), job, stage, item),
        )
        require(updated.rowcount == 1, "lost claim")
        db.execute("UPDATE jobs SET started=coalesce(started,?) WHERE id=?", (now, job))
        self.event(db, job, "running", **{k: v for k, v in ctx.items() if k != "job"})
        lock = (self.home / "locks" / token).open("xb")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return Permit(lock, ctx, request, node, code, spec["timeout"])
        except BaseException:
            lock.close()
            raise

    def _activate(self, permit):
        ctx = permit.context
        node = ctx["placement"]["node"]
        devices = ctx["placement"]["devices"]
        if devices:
            with self.transaction(read=True) as db:
                plan, *_ = authorization(db, ctx["job"], ctx["stage"])
            sample = observe(self.transport, plan.nodes[node], plan.probes[node], self.clock)
        with self.transaction() as db:
            plan, *_ = authorization(db, ctx["job"], ctx["stage"])
            require(
                ctx["manifest"] == plan.sha
                and ctx["launch"] == digest([permit.node, permit.code, permit.request, permit.timeout]),
                "launch drift",
            )
            if devices:
                fresh = self._record(db, plan, {node: sample}, active(db), self.clock())
                if not devices.keys() <= fresh[node].keys():
                    self._release(db, ctx, "device headroom changed")
                    return False
            activated = db.execute(
                """UPDATE tasks SET launched=1 WHERE token=? AND context=?
                AND state='running' AND launched=0""",
                (ctx["token"], encode(ctx)),
            )
            require(activated.rowcount == 1, "stale or already activated permit")
            self.event(db, ctx["job"], "activated", token=ctx["token"])
            return True

    def _execute(self, permit):
        with permit.lock:
            if not self._activate(permit):
                return "ready"
            try:
                response = self.transport(
                    permit.node,
                    permit.code,
                    permit.request,
                    permit.request["devices"],
                    permit.timeout,
                    permit.lock,
                )
                encode(response).encode()
            except Exception as error:
                response = {"failure": type(error).__name__}
            return self.close(permit.context, response)

    def step(self, job, stage=None):
        permit, _ = self._claim(job, stage)
        return self._execute(permit) if permit else None

    def run(self, job, stage=None, poll=1, *, wait_for_capacity=False):
        require(math.isfinite(poll) and poll > 0, "invalid poll interval")
        with self.transaction(read=True) as db:
            plan, *_ = authorization(db, job, stage)
            slots = sum(node["slots"] for node in plan.nodes.values())
        self.recover(job)
        pending = set()
        with ThreadPoolExecutor(max_workers=slots) as pool:
            while True:
                for future in [f for f in pending if f.done()]:
                    pending.remove(future)
                    future.result()
                permit, reason = self._claim(job, stage)
                if permit:
                    try:
                        pending.add(pool.submit(self._execute, permit))
                    except BaseException:
                        permit.lock.close()
                        raise
                elif pending:
                    wait(pending, timeout=poll, return_when=FIRST_COMPLETED)
                elif reason == "cooldown" or (
                    wait_for_capacity and reason in {"wall clock", "workers", "resources", "budget"}
                ):
                    time.sleep(poll)
                    self.recover(job)
                else:
                    return reason
