"""Read a single committed snapshot. Never execute, recover or refresh from these paths."""

from collections import Counter

from .codec import decode, digest, require, verify
from .engine import Boundary
from .history import history
from .ledger import check_lineage, permissions
from .queue import terminal
from .storage import LEDGER_VERSION, job_row, meta, plan_for


def summary(db, job, now):
    row = job_row(db, job)
    control = decode(row["control"])
    signatures = decode(row["signatures"])
    manifest = decode(row["manifest"])
    sha = digest(manifest)
    stages, alerts, open_items = {}, [], []
    boundary = Boundary(db, row, control, now)
    tasks = boundary.tasks
    counts = Counter(t["state"] for t in tasks)
    blocked = boundary.blocked
    standard = manifest["policy"] == "standard"
    for name in control["workers"]:
        verified = standard
        if name in signatures:
            try:
                verify(meta(db)["public"], ["approve", sha, name], signatures[name])
                verified = True
            except (TypeError, ValueError):
                alerts.append(f"{name} invalid signature")
        local, _, reason = boundary.candidate(name)
        if local["ready"] and not verified:
            reason = "approval"
        stages[name] = dict(
            approved=verified, workers=control["workers"][name], counts=local, blocked=reason
        )
    for task in tasks:
        if task["state"] in ("failed", "uncertain", "aborted"):
            alerts.append(f"{task['stage']}/{task['item']} {task['state']} {task['reason']}")
        if task["state"] in ("running", "uncertain"):
            open_items.append(
                dict(
                    state=task["state"],
                    launched=bool(task["launched"]),
                    cancelled=bool(task["cancelled"]),
                    reason=task["reason"],
                    **decode(task["context"]),
                )
            )
    reasons = {s["blocked"] for s in stages.values() if s["counts"]["ready"]}
    if not blocked and len(reasons) == 1:
        blocked = reasons.pop()
    if not blocked and counts["ready"]:
        blocked = row["waiting"]
    if counts["done"] == len(tasks):
        state, blocked = "done", None
    elif counts["running"]:
        state = "draining" if control["drain"] else "running"
    elif counts["aborted"] and not (counts["uncertain"] or counts["ready"]):
        state, blocked = "aborted", None
    elif counts["uncertain"] or counts["failed"]:
        state = "uncertain" if counts["uncertain"] else "failed"
    elif counts["aborted"]:
        state = "aborted"
    elif blocked and blocked.startswith("dependency_failed"):
        state = "failed"
    elif (not standard and not signatures) or blocked == "approval":
        state = "pending"
    elif blocked and blocked.startswith("waiting_"):
        state = "queued"
    else:
        state = "paused" if blocked else "approved"
    last = db.execute(
        """SELECT at, event, detail FROM events WHERE job=?
           AND event IN ('failed','done','ready','aborted','uncertain','pre_dispatch')
           ORDER BY seq DESC LIMIT 1""",
        (job,),
    ).fetchone()
    end = last["at"] if last and state in {"failed", "done", "aborted"} else now
    # Only reopening the whole job begins a new generation. Task retries stay in the same one.
    generation = db.execute(
        "SELECT 1 + count(*) FROM events WHERE job=? AND event='requeue'", (job,)
    ).fetchone()[0]
    event_seq = db.execute("SELECT max(seq) FROM events WHERE job=?", (job,)).fetchone()[0]
    return dict(
        job=job,
        state=state,
        terminal=terminal(db, job, {}) is not None,
        queue_id=meta(db)["queue"],
        generation=generation,
        event_seq=event_seq,
        uncertain_count=counts["uncertain"],
        policy=manifest["policy"],
        mode=manifest["mode"],
        priority=manifest["priority"],
        strict_priority=manifest.get("strict_priority", False),
        skipped_grants=row["skips"],
        latest=decode(last["detail"]) | {"at": last["at"], "event": last["event"]} if last else None,
        sha=sha,
        head=row["head"],
        stages=stages,
        counts=counts,
        total=len(tasks),
        started=row["started"],
        elapsed=max(0, end - row["started"]) if row["started"] is not None else 0,
        cooldown=row["cooldown"],
        control=control,
        caps=decode(row["caps"]),
        blocked=blocked,
        spent=boundary.spent,
        reserved=boundary.held,
        open=open_items,
        alerts=alerts,
    )


def audit(engine, db, job, anchor):
    issues, artifacts, cache = [], {}, {}
    row = job_row(db, job)
    try:
        plan = plan_for(db, row)
        _, signed = permissions(db, row, plan)
        if plan.config["afterok"] and row["started"] is not None:
            upstream = engine.prerequisites(db, plan)
            for event in db.execute("SELECT detail FROM events WHERE job=? AND event='running'", (job,)):
                require(decode(event[0])["upstream"] == upstream, "changed upstream result")
        require(
            db.execute("SELECT count(*) FROM tasks WHERE job=?", (job,)).fetchone()[0]
            == len(plan.inputs) * len(plan.stages),
            "incomplete task set",
        )
        for task in db.execute("SELECT * FROM tasks WHERE job=? AND state='done'", (job,)):
            try:
                name, item = task["stage"], task["item"]
                require(name in signed and item in plan.inputs, "unapproved task")
                check_lineage(task, engine.parents(db, plan, item, name, cache))
                cache[name, item] = engine.artifact(task, plan)
                artifacts.setdefault(name, {})[item] = task["sha"]
            except (OSError, ValueError, TypeError, KeyError) as error:
                issues.append(f"{name}/{item} {error}")
    except (OSError, ValueError, SyntaxError, TypeError, KeyError) as error:
        issues.append(str(error))
    events = history(engine, db, row, issues, anchor)
    return dict(manifest=decode(row["manifest"]), artifacts=artifacts, events=events, issues=issues)


def inspect(engine, job=None, *, deep=False, anchor=None):
    with engine.transaction(read=True) as db:
        now = engine.clock()
        names = [job] if job else [row[0] for row in db.execute("SELECT id FROM jobs ORDER BY rowid")]
        jobs = [summary(db, name, now) for name in names]
        devices = [
            dict(r) | {"sample": decode(r["sample"])}
            for r in db.execute("SELECT * FROM devices ORDER BY device")
        ]
        alerts = []
        for row in jobs:
            alerts.extend(row["alerts"])
        version = engine._version(db)
        result = dict(
            at=now,
            jobs=jobs,
            devices=devices,
            alerts=alerts,
            ledger_version=version,
            read_only=version != LEDGER_VERSION,
        )
        for d in devices:
            if not d["seen"] <= now <= d["expires"]:
                d["alert"] = "stale sample"
            if d["alert"]:
                result["alerts"].append(f"{d['device']} {d['alert']}")
        if deep:
            result.update(audit(engine, db, job, anchor))
            result["alerts"].extend(result["issues"])
        return result
