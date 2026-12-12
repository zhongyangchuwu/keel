"""Read a single committed snapshot. Never execute, recover or refresh from these paths."""

from collections import Counter

from .codec import decode, digest, require, verify
from .engine import Boundary
from .ledger import check_lineage, permissions
from .storage import job_row, meta, plan_for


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
    for name in control["workers"]:
        verified = False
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
        if task["state"] in ("failed", "uncertain"):
            alerts.append(f"{task['stage']}/{task['item']} {task['state']} {task['reason']}")
        if task["state"] in ("running", "uncertain"):
            open_items.append(
                dict(state=task["state"], launched=bool(task["launched"]), **decode(task["context"]))
            )
    reasons = {s["blocked"] for s in stages.values() if s["counts"]["ready"]}
    if not blocked and len(reasons) == 1:
        blocked = reasons.pop()
    if counts["done"] == len(tasks):
        state, blocked = "done", None
    elif counts["running"]:
        state = "draining" if control["drain"] else "running"
    elif counts["uncertain"] or counts["failed"]:
        state = "uncertain" if counts["uncertain"] else "failed"
    elif not signatures or blocked == "approval":
        state = "pending"
    else:
        state = "paused" if blocked else "approved"
    return dict(
        job=job,
        state=state,
        sha=sha,
        stages=stages,
        counts=counts,
        total=len(tasks),
        started=row["started"],
        elapsed=now - row["started"] if row["started"] is not None else 0,
        cooldown=row["cooldown"],
        control=control,
        caps=decode(row["caps"]),
        blocked=blocked,
        spent=boundary.spent,
        reserved=boundary.held,
        open=open_items,
        alerts=alerts,
    )


def audit(engine, db, job):
    issues, artifacts, cache = [], {}, {}
    row = job_row(db, job)
    try:
        plan = plan_for(db, row)
        _, signed = permissions(db, row, plan)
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
    events = [
        dict(e) | {"detail": decode(e["detail"])}
        for e in db.execute("SELECT * FROM events WHERE job=? ORDER BY seq", (job,))
    ]
    public = meta(db)["public"]
    for event in events:
        detail = event["detail"]
        if "token" not in detail or not detail.get("sha"):
            continue
        try:
            token, sha = detail["token"], detail["sha"]
            resolution = detail.get("resolution")
            if resolution:
                obj = resolution["object"]
                verify(public, ["resolve", obj, resolution["proof"]], resolution["signature"])
            else:
                obj = engine.receipt(token)
            require(
                digest(obj) == sha and obj["context"]["token"] == token and engine.object(sha) == obj,
                "receipt does not match content address",
            )
        except (OSError, ValueError, TypeError, KeyError) as error:
            issues.append(f"receipt {token} {error}")
    return dict(manifest=decode(row["manifest"]), artifacts=artifacts, events=events, issues=issues)


def inspect(engine, job=None, *, deep=False):
    with engine.transaction(read=True) as db:
        now = engine.clock()
        names = [job] if job else [row[0] for row in db.execute("SELECT id FROM jobs ORDER BY rowid")]
        jobs = [summary(db, name, now) for name in names]
        devices = [
            dict(r) | {"sample": decode(r["sample"])}
            for r in db.execute("SELECT * FROM devices ORDER BY node,device")
        ]
        result = dict(at=now, jobs=jobs, devices=devices, alerts=[a for j in jobs for a in j["alerts"]])
        for d in devices:
            if not d["seen"] <= now <= d["expires"]:
                d["alert"] = "stale sample"
            if d["alert"]:
                result["alerts"].append(f"{d['node']}/{d['device']} {d['alert']}")
        if deep:
            result.update(audit(engine, db, job))
            result["alerts"].extend(result["issues"])
        return result
