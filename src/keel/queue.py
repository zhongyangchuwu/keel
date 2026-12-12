"""Queue order, terminal dependency edges and bounded, gang-aware backfill."""

from dataclasses import dataclass

from .codec import decode
from .ledger import authorization
from .resources import accepts, fits, place
from .spec import deployment
from .storage import job_row, meta


def dependency(db, manifest, memo=None):
    """Parents must already exist at submit time. A skipped afterok chain is terminal to afterany."""
    if memo is None:
        memo = {}
    waiting = None
    for edge in ("afterok", "afterany"):
        for parent in manifest[edge]:
            if parent not in memo:
                memo[parent] = terminal(db, parent, memo)
            state = memo[parent]
            if state == "failed" and edge == "afterok":
                return f"dependency_failed: {parent}"
            if state is None:
                waiting = f"waiting_dep: {parent}"
    return waiting


def terminal(db, job, memo):
    manifest = decode(job_row(db, job)["manifest"])
    rows = db.execute("SELECT stage,item,state FROM tasks WHERE job=?", (job,)).fetchall()
    outcomes = {r[2] for r in rows}
    if "aborted" in outcomes and not outcomes.intersection({"ready", "running", "uncertain"}):
        return "failed"
    block = dependency(db, manifest, memo)
    if block:
        return "failed" if block.startswith("dependency_failed") else None
    if outcomes == {"done"}:
        return "done"
    states = {(stage, item): state for stage, item, state in rows}
    for stage, item, state in rows:
        if state in ("running", "uncertain"):
            return None
        parents = manifest["stages"][stage]["needs"]
        if state == "ready" and all(states[parent, item] == "done" for parent in parents):
            return None
    return "failed"


@dataclass
class Entry:
    """A snapshot is sufficient to rank a job, never to launch it."""

    row: dict
    manifest: dict
    scope: list
    machine: tuple
    plan: object = None

    def verify(self, db, *, reading=False):
        if self.plan is None:
            try:
                self.plan, *_ = authorization(db, self.row["id"], machine=self.machine)
            except (OSError, ValueError, KeyError, TypeError, SyntaxError) as error:
                if not reading:
                    db.execute(
                        "UPDATE jobs SET waiting=? WHERE id=?", (f"invalid: {error}", self.row["id"])
                    )
                return False
        return True


def entries(db, job, stage, *, reading=False):
    if job is not None:
        plan, row, _, signed = authorization(db, job, stage)
        scope = [name for name in plan.stages if name in signed]
        yield Entry(row, plan.manifest, scope, (plan.host, plan.probe, plan.manifest["topology"]), plan)
        return
    # SQLite rowid is the unique FIFO ticket, including submissions at the exact same wall time.
    sql = """SELECT * FROM jobs
             WHERE EXISTS(SELECT 1 FROM tasks WHERE job=jobs.id AND state IN ('ready','running'))
             ORDER BY rowid"""
    memo = {}
    machine = None
    for source in db.execute(sql):
        row = dict(source)
        manifest = decode(row["manifest"])
        if reading and not any(stage["roles"] for stage in manifest["stages"].values()):
            continue
        scope = list(manifest["stages"])
        if manifest["policy"] == "strict":
            signed = decode(row["signatures"])
            scope = [name for name in scope if name in signed]
        if scope and not dependency(db, manifest, memo):
            machine = machine or deployment(meta(db))
            yield Entry(row, manifest, scope, machine)


def occupied(observation):
    if observation:
        return {key for key, sample in observation[1].items() if sample["pids"]}
    return set()


@dataclass
class Candidate:
    entry: Entry
    task: object
    skips: int
    upstream: dict | None = None
    parents: dict | None = None
    placement: dict | None = None

    @property
    def job(self):
        return self.task["job"]

    @property
    def stage(self):
        return self.entry.manifest["stages"][self.task["stage"]]

    @property
    def host(self):
        return self.entry.machine[0]

    @property
    def aged(self):
        return self.skips >= self.host.get("backfill", 2)

    @property
    def width(self):
        return sum(spec.get("count", 1) for spec in self.stage["roles"].values())

    @property
    def priority(self):
        return self.entry.manifest["priority"]

    def rank(self):
        if self.aged:
            return (0, -self.skips)
        return (1, -self.priority)

    def review(self, engine, db, queued):
        if not self.entry.verify(db):
            return False
        try:
            plan = self.entry.plan
            self.upstream = engine.prerequisites(db, plan)
            self.parents = engine.parents(db, plan, self.task["item"], self.task["stage"], {})
        except (OSError, ValueError, KeyError, TypeError, SyntaxError) as error:
            if not queued:
                raise
            db.execute("UPDATE jobs SET waiting=? WHERE id=?", (f"invalid: {error}", self.job))
            return False
        return True


def priority_barriers(engine, db, candidates, samples):
    """Strict priority is local to statically eligible devices. Aging cannot bypass it."""
    barriers = {}
    for item in candidates:
        if not item.width or not item.entry.manifest["strict_priority"]:
            continue
        host = item.host
        pool = host.get("pool", host.get("devices", {}))
        potential = {key: samples.get(key, {}).get("total", float("inf")) for key in pool}
        # An unsigned, invalid or structurally impossible gang may not hold the queue.
        if not place(item.stage, host, potential, []) or not item.review(engine, db, True):
            continue
        for key, amount in potential.items():
            traits = host["devices"][key]
            if any(
                accepts(spec, key, traits) and fits(spec, amount - traits["floor"])
                for spec in item.stage["roles"].values()
            ):
                if key not in barriers or item.priority > barriers[key][0]:
                    barriers[key] = (item.priority, item.job)
    return barriers


def reservation(candidate, snapshot, busy, live, samples, barred):
    """Reserve only a feasible gang that can open when our own running allocations finish."""
    host = candidate.host
    potential = snapshot.copy()
    draining, held = set(), set()
    for attempt in live:
        if attempt["state"] == "uncertain":
            held.update(attempt["placement"]["devices"])
            continue
        for key in attempt["placement"]["devices"]:
            if key in samples and key in host.get("pool", host["devices"]):
                draining.add(key)
                reading = samples[key]
                potential[key] = reading.get("total", reading["free"])
    for key in held | barred:
        potential.pop(key, None)
    target = place(candidate.stage, host, potential, [], busy - draining)
    return set(target["devices"]) if target else set()


def explain(candidate, snapshot, busy, live):
    host = candidate.host
    if len(live) >= host["slots"]:
        return "waiting_slots"
    roles = candidate.stage["roles"]
    need = candidate.width
    kinds = "shared" if any(r.get("share") for r in roles.values()) else "exclusive"
    choices = set()
    for role, spec in roles.items():
        single = {"roles": {role: {k: v for k, v in spec.items() if k != "count"}}}
        for key, free in snapshot.items():
            if place(single, host, {key: free}, live, busy):
                choices.add(key)
    return f"waiting_gpus: need {need} {kinds}, avail {len(choices)}"


def choose(engine, db, candidates, snapshot, live, observation, *, target):
    """One transaction chooses one permit. Count other grants, never empty polls, toward aging."""
    busy = occupied(observation)
    protected = set()
    samples = observation[1] if observation else {}
    barriers = priority_barriers(engine, db, candidates, samples)
    queued = target is None
    boundary = "idle"
    for candidate in sorted(candidates, key=Candidate.rank):
        barred = {key for key, (priority, _) in barriers.items() if priority > candidate.priority}
        if not queued and candidate.job != target:
            if candidate.aged and not protected and candidate.review(engine, db, True):
                protected = reservation(candidate, snapshot, busy, live, samples, barred)
            continue
        excluded = protected | barred
        remaining = {key: frame for key, frame in snapshot.items() if key not in excluded}
        allocation = place(
            candidate.stage, candidate.host, remaining, live, busy, priority=candidate.priority
        )
        protect = queued and not protected and candidate.aged and observation
        if (allocation or protect or not observation) and not candidate.review(engine, db, queued):
            continue
        if allocation:
            # A targeted small launch consumes a backfill opportunity for wider gangs too.
            others = {
                item.job
                for item in candidates
                if item.job != candidate.job and (queued or item.width > candidate.width)
            }
            db.executemany("UPDATE jobs SET skips=skips+1 WHERE id=?", ((name,) for name in others))
            candidate.placement = allocation
            return candidate, None
        boundary = "resources"
        reason = explain(candidate, remaining, busy, live)
        if protected and candidate.stage.get("roles"):
            reason += " (reserved for earlier gang)"
        if barred and candidate.width:
            blockers = set()
            for key in barred:
                traits = candidate.host["devices"][key]
                if any(accepts(spec, key, traits) for spec in candidate.stage["roles"].values()):
                    blockers.add(barriers[key][1])
            if blockers:
                reason += " (strict_priority: " + ", ".join(sorted(blockers)) + ")"
        db.execute("UPDATE jobs SET waiting=? WHERE id=?", (reason, candidate.job))
        if protect:
            protected = reservation(candidate, snapshot, busy, live, samples, barred)
    return None, boundary
