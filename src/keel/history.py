"""Validate a job's event sequence and retained evidence before audit or reconciliation."""

from .codec import decode, digest, encode, require, verify
from .spec import units
from .storage import advance, meta


def verify_resolution(engine, db, public, event, previous, checkpoint):
    record = event["detail"]["resolution"]
    seal = digest(record)
    require(
        checkpoint["head"] == event["head"] and checkpoint["seal"] == seal, "resolution checkpoint mismatch"
    )
    require(engine.object(seal) == record, "missing signed record")
    unsigned = record.copy()
    signature = unsigned.pop("signature")
    verify(public, ["resolve", unsigned], signature)
    require(
        record["previous"] == previous
        and record["state"] == event["event"]
        and record["at"] == event["at"],
        "wrong reconciliation history",
    )
    obj = record["object"]
    if record["state"] in ("done", "aborted"):
        task = db.execute("SELECT * FROM tasks WHERE token=?", (checkpoint["token"],)).fetchone()
        require(
            task
            and task["state"] == record["state"]
            and task["sha"] == digest(obj)
            and task["context"] == encode(obj["context"])
            and (task["used_in"], task["used_out"]) == units(obj["response"]["usage"]),
            "reconciled bill mismatch",
        )
    return obj


def history(engine, db, row, issues, anchor):
    job, public = row["id"], meta(db)["public"]
    checkpoints = {r["token"]: r for r in db.execute("SELECT * FROM resolutions WHERE job=?", (job,))}
    held = db.execute("SELECT * FROM tasks WHERE job=? AND state='uncertain'", (job,))
    quarantines = {task["token"]: digest(dict(task)) for task in held}
    if decode(row["manifest"])["policy"] == "standard":
        for entry in db.execute("SELECT detail FROM events WHERE job=? AND event='requeue'", (job,)):
            quarantines.update(decode(entry[0])["released"])
    events, head = [], None
    for source in db.execute("SELECT * FROM events WHERE job=? ORDER BY seq", (job,)):
        event = dict(source)
        previous = head
        token = None
        try:
            detail = event["detail"] = decode(event["detail"])
            require(isinstance(detail, dict), "invalid event")
            head = advance(previous, event["seq"], event["at"], job, event["event"], detail)
            event["head"] = head
            events.append(event)
            token = detail.get("token")
            if event["event"] == "uncertain" and token not in checkpoints:
                require(quarantines.pop(token, None) == detail["quarantine"], "changed quarantine")
            if detail.get("resolution"):
                obj = verify_resolution(engine, db, public, event, previous, checkpoints.pop(token))
            elif detail.get("receipt"):
                obj = engine.receipt(token)
                require(digest(obj) == detail["receipt"], "changed receipt")
            else:
                continue
            ctx = obj["context"]
            require(ctx["token"] == token and ctx["job"] == job, "wrong attempt")
            if sha := detail.get("sha"):
                require(digest(obj) == sha and engine.object(sha) == obj, "content address mismatch")
        except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
            issues.append(f"event {event['seq']} receipt {token} {error}")
    for token in checkpoints:
        issues.append(f"missing resolution event {token}")
    for token in quarantines:
        issues.append(f"missing quarantine event {token}")
    if head != row["head"]:
        issues.append("event chain mismatch")
    if anchor is not None and not any(e["head"] == anchor for e in events):
        issues.append("trusted event digest absent")
    return events
