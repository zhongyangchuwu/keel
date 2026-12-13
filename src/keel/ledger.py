"""Only a per-attempt receipt or a signed reconciliation can close an issued permit."""

import fcntl
import re
from pathlib import Path

from .codec import decode, digest, encode, publish, require, sign, verify
from .execution import recorded_trace
from .gang import failed_role
from .history import history
from .schema import fields, integer
from .spec import LIMITS, TOKENS, units
from .storage import Store, job_row, meta, plan_for


def ceilings(db, plan, row):
    caps = decode(row["caps"])
    signature = caps.pop("signature", None)
    if signature is None:
        original = dict(
            limits=plan.config["limits"], workers={n: s["workers"] for n, s in plan.stages.items()}
        )
        require(encode(caps) == encode(original), "unsigned control ceiling")
    else:
        verify(meta(db)["public"], ["extend", plan.sha, caps], signature)
    return caps


def check_control(control, caps):
    fields(control, ["limits", "workers", "drain"])
    fields(control["limits"], LIMITS)
    fields(control["workers"], caps["workers"])
    require(type(control["drain"]) is bool, "expected drain flag")
    for name, limit in control["limits"].items():
        require(integer(limit) <= caps["limits"][name], "exceeds approved limit")
    for name, limit in control["workers"].items():
        require(integer(limit) <= caps["workers"][name], "exceeds approved worker count")


def permissions(db, row, plan):
    control, signed = decode(row["control"]), decode(row["signatures"])
    check_control(control, ceilings(db, plan, row))
    if plan.config["policy"] == "standard":
        require(not signed, "unexpected signatures on a standard job")
        return control, dict.fromkeys(plan.stages)
    public = meta(db)["public"]
    for name, signature in signed.items():
        require(name in plan.stages, "invalid approval scope")
        verify(public, ["approve", plan.sha, name], signature)
    return control, signed


def authorization(db, job, stage=None, machine=None):
    row = job_row(db, job)
    plan = plan_for(db, row, machine)
    control, signed = permissions(db, row, plan)
    require(signed and (stage is None or stage in signed), "pending approval")
    return plan, row, control, [stage] if stage else list(signed)


def outcome(ctx, response):
    if isinstance(response, dict) and set(response) == {"failure"}:
        raise ValueError(f"transport failure {response['failure']}")
    require(isinstance(response, dict) and response.get("key") == ctx["key"], "wrong response key")
    if response.get("status") == 429:
        fields(response, ["key", "status", "admitted", "proof"])
        require(
            type(response["status"]) is int
            and response["admitted"] is False
            and isinstance(response["proof"], str)
            and response["proof"].strip(),
            "ambiguous 429",
        )
        return "rejected"
    fields(response, ["key", "status", "contract", "data", "usage"])
    require(response["status"] == "ok" and response["contract"] == ctx["contract"], "wrong contract")
    fields(response["usage"], TOKENS)
    actual = {name: integer(response["usage"][name]) for name in TOKENS}
    return "overrun" if any(actual[k] > ctx["cost"].get(k, 0) for k in TOKENS) else "done"


def command_failure(ctx, trace):
    """Only a standard, unmetered command can take this path. Never guess about a paid request."""
    cause = trace["cause"]
    role = trace["failed_role"]
    if cause == "cancel":
        return "aborted", "cancelled locally"
    if cause == "drain":
        return "ready", "interrupted: drain"
    if cause in ("wall clock", "timeout"):
        return "failed", "wall clock expired"
    if cause == "disconnect" and ctx["mode"] == "batch":
        return "uncertain", "controller lost after activation"
    transient = cause == "disconnect"
    if role:
        detail = trace["roles"][role]
        code = detail["exit"]
        suffix = f"{role} exit {code}"
        logs = " ".join(detail["tail"].values())
        if re.search(r"\boom\b|out of memory", logs, re.I):
            return "failed", f"possible OOM: {suffix}"
        transient = cause == "role_exit" and code in ctx["transient_exit_codes"]
        cause = f"{cause}: {suffix}"
    if transient and ctx["attempt"] <= ctx["max_restarts"]:
        return "ready", f"transient: {cause}"
    return "failed", cause


class Ledger(Store):
    def approve(self, job, key, sha, stage=None):
        with self.transaction() as db:
            row = job_row(db, job)
            plan = plan_for(db, row)
            require(plan.config["policy"] == "strict", "standard jobs are already approved")
            require(sha == plan.sha, "review digest mismatch")
            signatures = decode(row["signatures"])
            for name in [stage] if stage else plan.stages:
                require(name in plan.stages, "unknown stage")
                signatures[name] = sign(key, meta(db)["public"], ["approve", sha, name])
            db.execute("UPDATE jobs SET signatures=? WHERE id=?", (encode(signatures), job))
            self.event(db, job, "approved", signatures=signatures, sha=sha)
            return dict(job=job, state="approved", stages=sorted(signatures), sha=sha)

    def control(self, job, *, limits=None, workers=None, stage=None, drain=None, key=None, sha=None):
        with self.transaction() as db:
            row = job_row(db, job)
            control = decode(row["control"])
            if limits is not None:
                control["limits"].update(limits)
            if workers is not None:
                require(stage in control["workers"], "worker change requires a valid stage")
                control["workers"][stage] = workers
            if drain is not None:
                control["drain"] = drain
            if key is not None or sha is not None:
                plan, *_ = authorization(db, job, stage)
                require(key and sha == plan.sha, "signed extension needs reviewed digest and key")
                caps = ceilings(db, plan, row)
                for group in ("limits", "workers"):
                    for name, value in control[group].items():
                        caps[group][name] = max(caps[group][name], integer(value))
                check_control(control, caps)
                signature = sign(key, meta(db)["public"], ["extend", sha, caps])
                db.execute(
                    "UPDATE jobs SET caps=? WHERE id=?", (encode(dict(caps, signature=signature)), job)
                )
                self.event(db, job, "extended", caps=caps, signature=signature, sha=sha)
            elif drain is not True or workers is not None or limits is not None:
                check_control(control, ceilings(db, plan_for(db, row), row))
            db.execute("UPDATE jobs SET control=? WHERE id=?", (encode(control), job))
            self.event(db, job, "control", **control)
            return dict(job=job, control=control)

    def receipt(self, token):
        require(re.fullmatch("[a-f0-9]{32}", token), "invalid receipt identity")
        path = self.home / "receipts" / token
        require(not path.is_symlink(), "invalid receipt link")
        wrapper = decode(path.read_bytes())
        fields(wrapper, ["sha", "object"])
        require(wrapper["sha"] == digest(wrapper["object"]), "corrupt receipt")
        return wrapper["object"]

    def object(self, sha):
        require(re.fullmatch("[a-f0-9]{64}", sha), "invalid artifact identity")
        path = self.home / "objects" / sha
        require(not path.is_symlink() and path.is_file(), "missing artifact")
        raw = path.read_bytes()
        require(digest(raw) == sha, "artifact hash mismatch")
        return decode(raw)

    def artifact(self, task, plan):
        ctx = decode(task["context"])
        sha = task["sha"]
        obj = self.object(sha)
        require(
            obj["context"] == ctx
            and ctx["manifest"] == plan.sha
            and ctx["token"] == task["token"]
            and ctx["stage"] == task["stage"]
            and ctx["item"] == task["item"]
            and ctx["job"] == task["job"]
            and ctx["contract"] == plan.stages[task["stage"]]["contract"]
            and ctx["key"] == digest([plan.sha, task["stage"], task["item"], ctx["parents"]])
            and outcome(ctx, obj["response"]) in ("done", "overrun"),
            "artifact provenance mismatch",
        )
        usage = obj["response"]["usage"]
        require((task["used_in"], task["used_out"]) == (usage["input"], usage["output"]), "usage mismatch")
        return dict(sha=sha, contract=ctx["contract"], data=obj["response"]["data"])

    def parents(self, db, plan, item, stage, cache):
        result = {}
        for name in plan.stages[stage].get("needs", {}):
            if (name, item) not in cache:
                parent = db.execute(
                    "SELECT * FROM tasks WHERE job=? AND stage=? AND item=?",
                    (plan.config["id"], name, item),
                ).fetchone()
                if parent["state"] != "done":
                    return None
                previous = self.parents(db, plan, item, name, cache)
                check_lineage(parent, previous)
                cache[name, item] = self.artifact(parent, plan)
            result[name] = cache[name, item]
        return result

    def prerequisites(self, db, plan):
        """Bind every afterok output to this grant. Never infer success from a mutable status bit."""
        upstream = {}
        for job in plan.config["afterok"]:
            row = job_row(db, job)
            parent = plan_for(db, row)
            _, approved = permissions(db, row, parent)
            tasks = db.execute("SELECT * FROM tasks WHERE job=? ORDER BY stage,item", (job,)).fetchall()
            require(len(tasks) == len(parent.stages) * len(parent.inputs), "missing upstream tasks")
            cache = {}
            for task in tasks:
                name, item = task["stage"], task["item"]
                require(
                    name in approved and item in parent.inputs and task["state"] == "done",
                    "upstream not closed",
                )
                check_lineage(task, self.parents(db, parent, item, name, cache))
                cache[name, item] = self.artifact(task, parent)
            upstream[job] = digest([parent.sha, [task["sha"] for task in tasks]])
        return upstream

    def close(self, ctx, response, trace=None):
        # Publishing the receipt already mutates the queue, before SQLite settlement.
        with self.transaction(read=True) as db:
            self._version(db, write=True)
        obj = {"context": ctx, "response": response}
        if trace:
            obj["execution"] = trace
        path = self.home / "receipts" / ctx["token"]
        publish(path, encode({"sha": digest(obj), "object": obj}).encode())
        return self._settle(ctx)

    def _settle(self, ctx):
        """Replay a complete receipt, or quarantine precisely this attempt."""
        token = ctx["token"]
        reason = sha = receipt = None
        trace = recorded_trace(self.home, token)
        try:
            obj = self.receipt(token)
            receipt = digest(obj)
            require(encode(obj["context"]) == encode(ctx), "stale receipt")
            response = obj["response"]
            state = outcome(ctx, response)
            if ctx["native"] and state == "done":
                execution = obj.get("execution") or trace
                if execution is not None:
                    require(
                        (trace is None or trace == execution)
                        and execution["cause"] == "exited"
                        and execution["failed_role"] is None
                        and execution["roles"].keys() == set(ctx["roles"])
                        and not failed_role(execution["roles"]),
                        "receipt contradicts command exit",
                    )
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
            state, reason = "uncertain", str(error)
            response = None
            if ctx["native"] and ctx["policy"] == "standard" and trace and trace["cause"] != "exited":
                state, reason = command_failure(ctx, trace)
        else:
            # Keep the receipt recoverable on ENOSPC or SQLITE_BUSY. No plugin retry.
            sha = receipt
            publish(self.home / "objects" / sha, encode(obj).encode())
        with self.transaction() as db:
            task = db.execute("SELECT * FROM tasks WHERE token=?", (token,)).fetchone()
            require(
                task and task["launched"] and task["state"] == "running" and task["context"] == encode(ctx),
                "stale attempt",
            )
            # Honor cancellation for confirmed local stops and non-admissions,
            # including a 429 that would otherwise reopen the item.
            cancelled = state in ("ready", "rejected") or (
                state == "uncertain" and trace and trace["cause"] == "cancel"
            )
            if task["cancelled"] and ctx["policy"] == "standard" and cancelled:
                state, reason, response = "aborted", "cancelled locally", None
            state, reason = self._account(db, ctx, response, state, sha, reason)
            detail = dict(token=token, sha=sha, reason=reason, receipt=receipt, execution=trace)
            if state == "uncertain":
                # A missing invoice pointer must not turn an overrun into a retryable hold.
                held = db.execute("SELECT * FROM tasks WHERE token=?", (token,)).fetchone()
                detail["quarantine"] = digest(dict(held))
            self.event(db, ctx["job"], state, **detail)
        return state

    def requeue(self, job):
        """A deliberate new local window. Completed rows and the full attempt chain remain intact."""
        with self.transaction() as db:
            row = job_row(db, job)
            plan = plan_for(db, row)
            require(plan.config["policy"] == "standard", "strict jobs require signed reconciliation")
            self._checked_history(db, row)
            tasks = db.execute("SELECT * FROM tasks WHERE job=?", (job,)).fetchall()
            require(not any(t["state"] == "running" for t in tasks), "job still running")
            # Submission order is topological. A skipped node can have a live afterany child.
            # A later manual requeue clears started, but never the evidence of consumption.
            descendants = {job}
            for manifest, claimed in db.execute(
                """SELECT manifest, EXISTS(SELECT 1 FROM events
                   WHERE job=jobs.id AND event='running') FROM jobs ORDER BY rowid"""
            ):
                graph = decode(manifest)
                if descendants.intersection(graph["afterok"] + graph["afterany"]):
                    require(not claimed, "dependency already consumed")
                    descendants.add(graph["job"])
            retry = [t for t in tasks if t["state"] != "done"]
            require(retry, "all items already completed")
            require(
                not any(t["state"] == "uncertain" and t["sha"] for t in retry),
                "unexpected billed result requires reconciliation",
            )
            releases = {t["token"]: digest(dict(t)) for t in retry if t["state"] == "uncertain"}
            control = decode(row["control"])
            control["drain"] = False
            db.execute(
                """UPDATE tasks SET state='ready',reason=NULL,used_in=0,used_out=0,pre_failures=0,
                cancelled=0,launched=0,token=NULL,context=NULL,sha=NULL WHERE job=? AND state!='done'""",
                (job,),
            )
            db.execute(
                "UPDATE jobs SET started=NULL,cooldown=0,control=?,waiting=NULL WHERE id=?",
                (encode(control), job),
            )
            self.event(db, job, "requeue", released=releases, count=len(retry), prior_start=row["started"])
            return dict(job=job, state="ready", requeued=len(retry))

    def _account(self, db, ctx, response, state, sha, reason=None):
        amounts = ctx["cost"]
        if state == "overrun":
            state, reason = "uncertain", "usage exceeds reservation"
            amounts = {k: max(response["usage"][k], amounts.get(k, 0)) for k in TOKENS}
        elif state == "aborted" and ctx["policy"] == "standard" and response is None:
            amounts = {}
        elif state in ("done", "aborted"):
            amounts = response["usage"]
            if state == "aborted":
                reason = "signed final bill"
        elif state == "rejected":
            delays = ctx["backoff"]
            amounts = {}
            if ctx["attempt"] <= len(delays):
                now = max(self.clock(), job_row(db, ctx["job"])["last_seen"])
                until = now + delays[ctx["attempt"] - 1]
                db.execute("UPDATE jobs SET cooldown=max(cooldown,?) WHERE id=?", (until, ctx["job"]))
                state, reason = "ready", "unadmitted 429"
            else:
                state, reason = "failed", "429 retries exhausted"
        db.execute(
            "UPDATE tasks SET state=?,sha=?,reason=?,used_in=?,used_out=? WHERE token=?",
            (state, sha, reason, *units(amounts), ctx["token"]),
        )
        return state, reason

    def _release(self, db, ctx, reason):
        reset = db.execute(
            """UPDATE tasks SET state='ready', attempt=attempt-1, used_in=0, used_out=0,
            context=NULL, token=NULL WHERE token=? AND state='running' AND launched=0 AND context=?""",
            (ctx["token"], encode(ctx)),
        )
        require(reset.rowcount == 1, "cannot revoke an activated permit")
        self.event(db, ctx["job"], "unissued", token=ctx["token"], reason=reason)
        if ctx["policy"] == "standard":
            revoked = db.execute(
                """UPDATE tasks SET state='aborted', reason='cancelled before activation'
                   WHERE job=? AND stage=? AND item=? AND cancelled=1""",
                (ctx["job"], ctx["stage"], ctx["item"]),
            )
            if revoked.rowcount:
                self.event(
                    db, ctx["job"], "aborted", token=ctx["token"], reason="cancelled before activation"
                )
                return "aborted"
        return "ready"

    def recover(self, job):
        with self.transaction(read=True) as db:
            self._version(db, write=True)
            job_row(db, job)
            rows = db.execute(
                "SELECT context FROM tasks WHERE job=? AND state='running'", (job,)
            ).fetchall()
        result = {}
        for row in rows:
            ctx = decode(row[0])
            token = ctx["token"]
            require(re.fullmatch("[a-f0-9]{32}", token), "invalid lock identity")
            with (self.home / "locks" / token).open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                with self.transaction() as db:
                    task = db.execute(
                        "SELECT launched FROM tasks WHERE token=? AND state='running'", (token,)
                    ).fetchone()
                    if not task:
                        continue
                    if not task["launched"]:
                        result[token] = self._release(db, ctx, "abandoned reservation")
                        continue
                result[token] = self._settle(ctx)
        return dict(job=job, recovered=result)

    def _checked_history(self, db, row):
        issues = []
        events = history(self, db, row, issues, None)
        require(not issues, "damaged history, audit and restore the ledger before continuing")
        return events

    def check_retry(self, db, task, key):
        """A released, unactivated claim may have cleared the token. Check the prior logical attempt."""
        events = self._checked_history(db, job_row(db, task["job"]))
        for event in reversed(events):
            if event["event"] != "ready":
                continue
            obj = self.object(event["detail"]["sha"])
            ctx = obj["context"]
            if ctx["key"] == key and ctx["attempt"] == task["attempt"]:
                disposition(ctx, obj["response"], "requeue")
                return
        raise ValueError("retry lacks confirmed non-admission")

    def resolve(self, job, key, evidence, action):
        """Bind the reviewed outcome and the preceding event chain in one write transaction."""
        evidence = decode(Path(evidence).read_bytes())
        fields(evidence, ["token", "proof", "response"])
        proof, token, response = evidence["proof"], evidence["token"], evidence["response"]
        require(isinstance(proof, str) and proof.strip(), "missing evidence")
        with self.transaction() as db:
            task = db.execute(
                "SELECT * FROM tasks WHERE token=? AND job=? AND state='uncertain' AND launched=1",
                (token, job),
            ).fetchone()
            require(task, "no such uncertain attempt")
            ctx = decode(task["context"])
            require(ctx["job"] == job and ctx["token"] == token, "stale evidence")
            row = job_row(db, job)
            events = self._checked_history(db, row)
            issued = [
                e["detail"] for e in events if e["event"] == "running" and e["detail"]["token"] == token
            ]
            require(
                len(issued) == 1 and encode(issued[0] | {"job": job}) == task["context"], "changed attempt"
            )
            obj = dict(context=ctx, response=response)
            if task["sha"]:
                # Overrun: the provider invoice may also include execution diagnostics.
                obj = self.object(task["sha"])
                require(
                    encode(obj["context"]) == encode(ctx) and encode(obj["response"]) == encode(response),
                    "cannot contradict a completed provider receipt",
                )
            state = disposition(ctx, response, action)
            sha = digest(obj)
            state, reason = self._account(db, ctx, response, state, sha)
            record = dict(
                object=obj,
                proof=proof,
                action=action,
                state=state,
                at=float(self.clock()),
                previous=row["head"],
            )
            record["signature"] = sign(key, meta(db)["public"], ["resolve", record])
            seal = digest(record)
            publish(self.home / "objects" / sha, encode(obj).encode())
            publish(self.home / "objects" / seal, encode(record).encode())
            head = self.event(
                db, job, state, at=record["at"], token=token, sha=sha, reason=reason, resolution=record
            )
            db.execute("INSERT INTO resolutions VALUES(?,?,?,?)", (token, job, seal, head))
        return dict(job=job, token=token, action=action, state=state, sha=sha, seal=seal, head=head)


def disposition(ctx, response, action):
    if action == "aborted":
        fields(response, ["key", "status", "usage"])
        require(response["status"] == "aborted" and response["key"] == ctx["key"], "invalid final bill")
        fields(response["usage"], TOKENS)
        for amount in response["usage"].values():
            integer(amount)
        return "aborted"
    result = outcome(ctx, response)
    if action == "requeue":
        require(result == "rejected", "requeue requires confirmed non-admission")
        require(ctx["attempt"] <= len(ctx["backoff"]), "no approved retries remaining")
        return result
    require(action == "succeeded" and result in ("done", "overrun"), "expected a success receipt")
    return "done"


def check_lineage(task, parents):
    require(
        parents is not None
        and decode(task["context"])["parents"] == {name: obj["sha"] for name, obj in parents.items()},
        "broken parent chain",
    )
