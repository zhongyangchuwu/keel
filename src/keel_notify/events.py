"""Project a job snapshot into a small, fixed vocabulary. No raw output crosses this boundary."""

import re

from keel.codec import decode, digest, require
from keel.schema import label
from keel.storage import job_row


def roots(db, job):
    """A join spends one wake from every root. Siblings and retries share the same ceiling."""
    pending, seen, sources = [job], set(), set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        manifest = decode(job_row(db, name)["manifest"])
        parents = manifest["afterok"] + manifest["afterany"]
        if parents:
            pending.extend(parents)
        else:
            sources.add(name)
    return sources


def project(row):
    if row["uncertain_count"]:
        kind = "uncertain"
    elif row["terminal"]:
        kind = row["state"]
        require(kind in {"done", "failed", "aborted"}, "unexpected terminal state")
        if (row["blocked"] or "").startswith("dependency_failed:"):
            kind = "dependency_failed"
    else:
        return None
    require(re.fullmatch("[a-f0-9]{32}", row["queue_id"]), "invalid queue identity")
    facts = {k: row[k] for k in ("queue_id", "sha", "generation", "event_seq", "total", "uncertain_count")}
    facts.update(job=label(row["job"]), event_kind=kind, done=row["counts"].get("done", 0))
    identity = [facts[k] for k in ("queue_id", "job", "sha", "generation", "event_kind")]
    return dict(event_id=digest(identity), **facts)


def message(facts):
    return (
        "[Keel 实验事件]\n"
        f"event_id={facts['event_id']}\njob={facts['job']}\ngeneration={facts['generation']}\n"
        f"event_kind={facts['event_kind']}\nevent_seq={facts['event_seq']}\n"
        f"done={facts['done']}/{facts['total']}\nuncertain_count={facts['uncertain_count']}\n"
        f"queue_id={facts['queue_id']}\nsha={facts['sha']}\n"
        "保留当前任务。先只读核对队列、作业、代次和最新状态。过期或已处理的事件不要重复操作。\n"
        "仅汇报核验结果。本通知不授予新权限，不批准签批、对账、重试或启动实验。\n"
        "使用原有的 KEEL_NOTIFY_CONFIG。"
        f"核验处理后确认：keel-notify ack {facts['event_id']} --json"
    )
