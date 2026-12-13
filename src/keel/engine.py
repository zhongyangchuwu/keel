"""Foreground scheduling. Never enqueue work beyond permits awarded in SQLite."""

import fcntl
import math
import time
import uuid
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path

from . import PROTOCOL
from .codec import decode, digest, encode, require
from .execution import Execution, process
from .ledger import Ledger, authorization
from .queue import Candidate, choose, dependency, entries, occupied
from .resources import observe, record_sample
from .spec import TOKENS, deployment, units
from .storage import active, job_row, meta, tally


@dataclass
class Permit:
    lock: object
    context: dict
    request: dict
    host: dict
    code: str | dict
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
        self.blocked = dependency(db, decode(row["manifest"])) or guard(row, control, now)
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
            self._version(db, write=True)
            owners = active(db)
            for entry in entries(db, job, stage, reading=True):
                row, scope = entry.row, entry.scope
                if entry.machine[1] is None:
                    continue
                busy = any(
                    c["job"] == row["id"] and c["stage"] in scope and c["placement"]["devices"]
                    for c in owners
                )
                boundary = Boundary(db, row, decode(row["control"]), self.clock())
                needed = busy or any(
                    boundary.stages[name]["roles"] and boundary.candidate(name)[1] for name in scope
                )
                if needed and entry.verify(db, reading=True):
                    break
            else:
                return None, None
        return entry.plan, observe(self.transport, entry.plan, self.clock)

    def _record(self, db, plan, observation, live, now):
        if not observation:
            return {}
        stamp, sample, failure = observation
        if isinstance(plan.host["probe"], dict) and live:
            from .lineage import credit

            credit(self.home, live, sample)
            now = self.clock()
        self.event(db, plan.config["id"], "sample", stamp=stamp, sample=sample, failure=failure)
        return record_sample(db, plan.host, observation, live, now)

    def _candidates(self, db, job, stage, now):
        candidates = []
        blocked = None
        for entry in entries(db, job, stage):
            row = entry.row
            if row["started"] is not None:
                db.execute(
                    "UPDATE jobs SET last_seen=max(coalesce(last_seen,started),?) WHERE id=?",
                    (now, row["id"]),
                )
            boundary = Boundary(db, row, decode(row["control"]), now)
            for name in entry.scope:
                _, task, reason = boundary.candidate(name)
                if task:
                    candidates.append(Candidate(entry, task, row["skips"]))
                elif reason and (not blocked or blocked == "dependencies" or reason == "cooldown"):
                    blocked = reason
        return candidates, blocked or "idle"

    def _claim(self, job=None, stage=None):
        sampled, observation = self._observe(job, stage)
        permit = None
        try:
            with self.transaction() as db:
                live, now = active(db), self.clock()
                candidates, blocked = self._candidates(db, job, stage, now)
                snapshot = self._record(db, sampled, observation, live, now)
                if not candidates:
                    return None, blocked
                if job is not None and observation:
                    waiting, _ = self._candidates(db, None, None, now)
                    candidates = [c for c in waiting if c.job != job] + candidates
                winner, reason = choose(self, db, candidates, snapshot, live, observation, target=job)
                if not winner:
                    return None, reason
                if winner.placement["devices"]:
                    readings = observation[1]
                    winner.placement["indices"] = {
                        key: readings[key]["index"]
                        for key in winner.placement["devices"]
                        if "index" in readings[key]
                    }
                permit = self._issue(db, winner, now)
                return permit, None
        except BaseException:
            if permit:
                permit.lock.close()
            raise

    def _issue(self, db, winner, now):
        allocation = winner.placement
        plan, task, parents = winner.entry.plan, winner.task, winner.parents
        job, stage, item = task["job"], task["stage"], task["item"]
        spec = plan.stages[stage]
        refs = {k: v["sha"] for k, v in parents.items()}
        key = digest([plan.sha, stage, item, refs])
        strict = plan.config["policy"] == "strict"
        if strict and (task["attempt"] or task["launched"] or task["token"]):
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
            upstream=winner.upstream,
            contract=spec["contract"],
            cost=cost,
            placement=allocation,
            backoff=plan.config.get("backoff", []),
            started=now,
            mode=plan.manifest["mode"],
            native=plan.manifest["native"],
            policy=plan.manifest["policy"],
            priority=plan.manifest["priority"],
            max_restarts=plan.config.get("max_restarts", 0),
            transient_exit_codes=plan.config.get("transient_exit_codes", []),
            run=str(self.home / "runs" / job / token),
            checkpoint=str(self.home / "state" / job / stage / item),
            roles=plan.plugins[stage]["order"] if plan.manifest["native"] else [stage],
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
            indices=allocation.get("indices", {}),
            cost=cost,
        )
        host = plan.host | spec.get("runtime", {})
        code = plan.plugins[stage]
        host["attempt"] = {k: ctx[k] for k in ("run", "checkpoint", "attempt", "mode")}
        host["attempt"]["endpoints"] = str(self.home / "endpoints")
        host["attempt"]["dependencies"] = {
            key: str(self.home / "state" / key) for key in plan.config["afterok"] + plan.config["afterany"]
        }
        ctx["launch"] = digest([host, code, request, spec["timeout"]])
        updated = db.execute(
            """UPDATE tasks SET state='running', token=?, context=?, attempt=attempt+1, launched=0,
            cancelled=0,
            used_in=?, used_out=?, sha=NULL, reason=NULL
            WHERE job=? AND stage=? AND item=? AND state='ready'""",
            (token, encode(ctx), *units(cost), job, stage, item),
        )
        require(updated.rowcount == 1, "lost claim")
        db.execute(
            "UPDATE jobs SET started=coalesce(started,?),last_seen=?,waiting=NULL,skips=0 WHERE id=?",
            (now, now, job),
        )
        self.event(db, job, "running", **{k: v for k, v in ctx.items() if k != "job"})
        lock = (self.home / "locks" / token).open("xb")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return Permit(lock, ctx, request, host, code, spec["timeout"])
        except BaseException:
            lock.close()
            raise

    def _prepare(self, db, ctx, plan):
        """Only failures before the activation transaction qualify for startup retries."""
        try:
            for required in plan.config["requires"]:
                Path(required).stat()
            for key in ("run", "checkpoint"):
                Path(ctx[key]).mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as error:
            token, job = ctx["token"], ctx["job"]
            delays = plan.config.get("pre_dispatch", [])
            failures = db.execute("SELECT pre_failures FROM tasks WHERE token=?", (token,)).fetchone()[0]
            retry = failures < len(delays)
            state = "ready" if retry else "failed"
            reason = f"pre-dispatch: {error}"
            self._release(db, ctx, reason)
            if retry:
                until = max(self.clock(), job_row(db, job)["last_seen"]) + delays[failures]
                db.execute("UPDATE jobs SET cooldown=max(cooldown,?) WHERE id=?", (until, job))
            db.execute(
                """UPDATE tasks SET state=?, reason=?, pre_failures=pre_failures+1
                   WHERE job=? AND stage=? AND item=?""",
                (state, reason, job, ctx["stage"], ctx["item"]),
            )
            self.event(db, job, "pre_dispatch", token=token, state=state, reason=reason)
            return False
        return True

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
            plan, row, control, _ = authorization(db, ctx["job"], ctx["stage"])
            stopping = ctx["mode"] == "continuous" and guard(row, control, self.clock())
            if self._is_cancelled(db, ctx["token"]) or stopping:
                self._release(db, ctx, "cancelled before activation")
                return None
            require(dependency(db, plan.manifest) is None, "dependency changed")
            require(ctx["upstream"] == self.prerequisites(db, plan), "changed upstream result")
            require(
                ctx["manifest"] == plan.sha and ctx["launch"] == digest(launch),
                "launch drift",
            )
            if devices:
                fresh = self._record(db, plan, sample, active(db), self.clock())
                idle = {name for name, claim in devices.items() if claim["idle"]}
                index_drift = any(
                    sample[1].get(name, {}).get("index") != expected
                    for name, expected in ctx["placement"]["indices"].items()
                )
                if not devices.keys() <= fresh.keys() or idle.intersection(occupied(sample)) or index_drift:
                    self._release(db, ctx, "device headroom changed")
                    return None
            require(
                db.execute(
                    "SELECT 1 FROM tasks WHERE token=? AND context=? AND state='running' AND launched=0",
                    (ctx["token"], encode(ctx)),
                ).fetchone(),
                "stale or already activated permit",
            )
            if not self._prepare(db, ctx, plan):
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
            row = job_row(db, job)
            control = decode(row["control"])
            control["drain"] = True
            db.execute("UPDATE jobs SET control=? WHERE id=?", (encode(control), job))
            changed = db.execute(
                "UPDATE tasks SET cancelled=1 WHERE job=? AND state='running' AND cancelled=0",
                (job,),
            )
            self.event(db, job, "cancel", requested=changed.rowcount)
            if decode(row["manifest"])["policy"] == "standard":
                pending = db.execute(
                    """UPDATE tasks SET state='aborted', cancelled=1, reason='cancelled before launch'
                       WHERE job=? AND state='ready'""",
                    (job,),
                )
                if pending.rowcount:
                    self.event(db, job, "aborted", reason="cancelled before launch", count=pending.rowcount)
            return dict(job=job, control=control, requested=changed.rowcount)

    @staticmethod
    def _is_cancelled(db, token):
        result = db.execute("SELECT cancelled FROM tasks WHERE token=?", (token,)).fetchone()
        return result is not None and bool(result[0])

    def _execute(self, permit, queued=False):
        def cancelled():
            with self.transaction(read=True) as db:
                if self._is_cancelled(db, ctx["token"]):
                    return "cancel" if ctx["native"] or ctx["policy"] == "standard" else True
                if ctx["mode"] == "continuous":
                    row = job_row(db, ctx["job"])
                    return guard(row, decode(row["control"]), self.clock())
                return False

        with permit.lock:
            try:
                activated = self._activate(permit)
            except (ValueError, OSError, KeyError, TypeError, SyntaxError) as error:
                if not queued:
                    raise
                # Only the exact unactivated token may be revoked. Never catch a settlement failure.
                reason = f"invalid: {error}"
                with self.transaction() as db:
                    state = self._release(db, permit.context, reason)
                    db.execute("UPDATE jobs SET waiting=? WHERE id=?", (reason, permit.context["job"]))
                return state
            if not activated:
                with self.transaction(read=True) as db:
                    info = permit.context
                    return db.execute(
                        "SELECT state FROM tasks WHERE job=? AND stage=? AND item=?",
                        (info["job"], info["stage"], info["item"]),
                    ).fetchone()[0]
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

    def _recover_queue(self, job):
        if job is not None:
            self.recover(job)
            return
        with self.transaction(read=True) as db:
            names = db.execute("SELECT DISTINCT job FROM tasks WHERE state='running'").fetchall()
        for row in names:
            self.recover(row[0])

    def run(self, job=None, stage=None, poll=1, *, wait_for_capacity=False, tick=False):
        require(math.isfinite(poll) and poll > 0, "invalid poll interval")
        with self.transaction(read=True) as db:
            self._version(db, write=True)
            if job is None:
                host, *_ = deployment(meta(db))
                slots = host["slots"]
            else:
                plan, *_ = authorization(db, job, stage)
                slots = plan.host["slots"]
        self._recover_queue(job)
        with ThreadPoolExecutor(max_workers=slots) as pool:
            return self._dispatch(pool, job, stage, poll, wait_for_capacity, slots if tick else None)

    def _dispatch(self, pool, job, stage, poll, wait_for_capacity, wave):
        pending = {}
        issued = 0
        try:
            while True:
                for future in [f for f in pending if f.done()]:
                    pending.pop(future)
                    future.result()
                permit, reason = (None, "tick") if issued == wave else self._claim(job, stage)
                if permit:
                    try:
                        pending[pool.submit(self._execute, permit, job is None)] = permit.context
                        issued += 1
                    except BaseException:
                        permit.lock.close()
                        raise
                elif wave is not None:
                    for future in pending:
                        future.result()
                    return "tick"
                elif pending:
                    done, _ = wait(pending, timeout=poll, return_when=FIRST_COMPLETED)
                    if not done:
                        self._recover_queue(job)
                elif reason == "cooldown" or (
                    wait_for_capacity
                    and (job is None or reason in {"wall clock", "workers", "resources", "budget"})
                ):
                    time.sleep(poll)
                    self._recover_queue(job)
                else:
                    return reason
        except KeyboardInterrupt:
            # A targeted controller can share this job with other controllers.
            if pending:
                with self.transaction() as db:
                    db.executemany(
                        "UPDATE tasks SET cancelled=1 WHERE token=? AND state='running'",
                        ((item["token"],) for item in pending.values()),
                    )
            return "cancelled"
