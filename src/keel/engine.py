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
from .resources import observe, place, record_sample
from .spec import TOKENS, units
from .storage import active, job_row, tally
from .execution import Execution, process


@dataclass
class Permit:
    lock: object
    context: dict
    request: dict
    host: dict
    code: str
    timeout: int


def guard(row, control, now):
    if control["drain"]:
        return "drain"
    if row.get("last_seen") is not None and now < row["last_seen"]:
        return "clock rollback"
    if row["started"] is not None:
        elapsed = now - row["started"]
        if elapsed < 0 or elapsed >= control["limits"]["seconds"]:
            return "wall clock"
    if not control["limits"]["seconds"]:
        return "wall clock"
    if now < row["cooldown"]:
        return "cooldown"
    return None


def inconsistent_hold(task):
    if task["state"] != "uncertain":
        return False
    original = units(decode(task["context"])["cost"])
    return task["sha"] is not None or (task["used_in"], task["used_out"]) != original


class Boundary:
    """One decision snapshot for observation, admission and the read-only UI."""

    def __init__(self, db, row, control, now):
        self.tasks = db.execute("SELECT * FROM tasks WHERE job=? ORDER BY rowid", (row["id"],)).fetchall()
        self.control = control
        self.spent = tally(self.tasks, {"done", "failed", "aborted"})
        self.held = tally(self.tasks, {"running", "uncertain"})
        self.blocked = guard(row, control, now)
        if any(inconsistent_hold(task) for task in self.tasks):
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
        for task in rows:
            if task["state"] != "ready":
                continue
            if all((parent, task["item"]) in self.completed for parent in spec["needs"]):
                break
        else:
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
            if plan.probe is None:
                return None
            busy = any(
                c["job"] == job and c["stage"] in scope and c["placement"]["devices"] for c in active(db)
            )
            boundary = Boundary(db, row, control, self.clock())
            needs_sample = any(
                plan.stages[name].get("roles") and boundary.candidate(name)[1] for name in scope
            )
        if busy or needs_sample:
            return observe(self.transport, plan, self.clock)
        return None

    def _record(self, db, plan, observation, live, now):
        if not observation:
            return {}
        stamp, sample, failure = observation
        self.event(db, plan.config["id"], "sample", stamp=stamp, sample=sample, failure=failure)
        return record_sample(db, plan.host, observation, live, now)

    def _claim(self, job, stage):
        observation = self._observe(job, stage)
        permit = None
        try:
            with self.transaction() as db:
                plan, row, control, scope = authorization(db, job, stage)
                live = active(db)
                now = self.clock()
                if row["started"] is not None:
                    db.execute(
                        "UPDATE jobs SET last_seen=max(coalesce(last_seen,started),?) WHERE id=?",
                        (now, job),
                    )
                snapshot = self._record(db, plan, observation, live, now)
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
                    allocation = place(spec, plan.host, snapshot, live)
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
        if task["attempt"] or task["launched"] or task["token"]:
            self.check_retry(db, task, key)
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
        host, code = plan.host, plan.plugins[stage]
        ctx["launch"] = digest([host, code, request, spec["timeout"]])
        updated = db.execute(
            """UPDATE tasks SET state='running', token=?, context=?, attempt=attempt+1, launched=0,
            cancelled=0,
            used_in=?, used_out=?, sha=NULL, reason=NULL
            WHERE job=? AND stage=? AND item=? AND state='ready'""",
            (token, encode(ctx), *units(cost), job, stage, item),
        )
        require(updated.rowcount == 1, "lost claim")
        db.execute("UPDATE jobs SET started=coalesce(started,?),last_seen=? WHERE id=?", (now, now, job))
        self.event(db, job, "running", **{k: v for k, v in ctx.items() if k != "job"})
        lock = (self.home / "locks" / token).open("xb")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return Permit(lock, ctx, request, host, code, spec["timeout"])
        except BaseException:
            lock.close()
            raise

    def _activate(self, permit):
        # No references to the caller's mutable request may cross this boundary.
        ctx = decode(encode(permit.context))
        launch = encode([permit.host, permit.code, permit.request, permit.timeout]).encode()
        devices = ctx["placement"]["devices"]
        if devices:
            with self.transaction(read=True) as db:
                plan, *_ = authorization(db, ctx["job"], ctx["stage"])
            sample = observe(self.transport, plan, self.clock)
        with self.transaction() as db:
            plan, *_ = authorization(db, ctx["job"], ctx["stage"])
            if self._is_cancelled(db, ctx["token"]):
                self._release(db, ctx, "cancelled before activation")
                return None
            require(
                ctx["manifest"] == plan.sha and ctx["launch"] == digest(launch),
                "launch drift",
            )
            if devices:
                fresh = self._record(db, plan, sample, active(db), self.clock())
                if not devices.keys() <= fresh.keys():
                    self._release(db, ctx, "device headroom changed")
                    return None
            activated = db.execute(
                """UPDATE tasks SET launched=1 WHERE token=? AND context=?
                AND state='running' AND launched=0""",
                (ctx["token"], encode(ctx)),
            )
            require(activated.rowcount == 1, "stale or already activated permit")
            self.event(db, ctx["job"], "activated", token=ctx["token"])
            return ctx, launch

    def cancel(self, job):
        """Request shutdown through the controller. Never target a PID from the ledger."""
        with self.transaction() as db:
            control = decode(job_row(db, job)["control"])
            control["drain"] = True
            db.execute("UPDATE jobs SET control=? WHERE id=?", (encode(control), job))
            changed = db.execute(
                "UPDATE tasks SET cancelled=1 WHERE job=? AND state='running' AND cancelled=0",
                (job,),
            )
            self.event(db, job, "cancel", requested=changed.rowcount)
            return dict(job=job, control=control, requested=changed.rowcount)

    @staticmethod
    def _is_cancelled(db, token):
        result = db.execute("SELECT cancelled FROM tasks WHERE token=?", (token,)).fetchone()
        return result is not None and bool(result[0])

    def _execute(self, permit):
        def cancelled():
            with self.transaction(read=True) as db:
                return self._is_cancelled(db, ctx["token"])

        with permit.lock:
            activated = self._activate(permit)
            if not activated:
                return "ready"
            ctx, launch = activated
            host, code, request, timeout = decode(launch)
            trace = None
            try:
                options = {"cancelled": cancelled} if self.transport is process else {}
                response = self.transport(
                    host, code, request, request["devices"], timeout, permit.lock, **options
                )
                if isinstance(response, Execution):
                    trace, response = response.trace, response.response
                encode(response).encode()
            except (OSError, ValueError, TypeError, RuntimeError, RecursionError) as error:
                # An execution error after activation cannot demonstrate non-admission.
                response = {"failure": type(error).__name__}
            return self.close(ctx, response, trace)

    def step(self, job, stage=None):
        permit, _ = self._claim(job, stage)
        return self._execute(permit) if permit else None

    def run(self, job, stage=None, poll=1, *, wait_for_capacity=False):
        require(math.isfinite(poll) and poll > 0, "invalid poll interval")
        with self.transaction(read=True) as db:
            plan, *_ = authorization(db, job, stage)
            slots = plan.host["slots"]
        self.recover(job)
        with ThreadPoolExecutor(max_workers=slots) as pool:
            try:
                return self._dispatch(pool, job, stage, poll, wait_for_capacity)
            except KeyboardInterrupt:
                # Request stop before the pool waits for already active workers.
                self.cancel(job)
                return "cancelled"

    def _dispatch(self, pool, job, stage, poll, wait_for_capacity):
        pending = set()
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
