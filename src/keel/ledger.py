"""Only a per-attempt receipt or a signed reconciliation can close an issued permit."""

import fcntl
from pathlib import Path

from .codec import decode, digest, encode, publish, require, sign, verify
from .spec import LIMITS, TOKENS, fields, integer, units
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
    public = meta(db)["public"]
    for name, signature in signed.items():
        require(name in plan.stages, "invalid approval scope")
        verify(public, ["approve", plan.sha, name], signature)
    return control, signed


def authorization(db, job, stage=None):
    row = job_row(db, job)
    plan = plan_for(db, row)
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


class Ledger(Store):
    def approve(self, job, key, sha, stage=None):
        with self.transaction() as db:
            row = job_row(db, job)
            plan = plan_for(db, row)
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
        path = self.home / "receipts" / token
        require(not path.is_symlink(), "invalid receipt link")
        wrapper = decode(path.read_bytes())
        fields(wrapper, ["sha", "object"])
        require(wrapper["sha"] == digest(wrapper["object"]), "corrupt receipt")
        return wrapper["object"]

    def object(self, sha):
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

    def close(self, ctx, response):
        obj = {"context": ctx, "response": response}
        path = self.home / "receipts" / ctx["token"]
        publish(path, encode({"sha": digest(obj), "object": obj}).encode())
        return self._settle(ctx)

    def _settle(self, ctx, resolution=None):
        token = ctx["token"]
        job = ctx["job"]
        reason = sha = None
        try:
            if resolution:
                obj = resolution["object"]
            else:
                obj = self.receipt(token)
            require(encode(obj["context"]) == encode(ctx), "stale receipt")
            response = obj["response"]
            state = outcome(ctx, response)
            sha = digest(obj)
        except (OSError, ValueError, KeyError, TypeError) as error:
            if resolution:
                raise
            state, reason, sha = "uncertain", str(error), None
        else:
            # A valid invoice remains recoverable if the content store is temporarily full.
            publish(self.home / "objects" / sha, encode(obj).encode())
        with self.transaction() as db:
            task = db.execute("SELECT * FROM tasks WHERE token=?", (token,)).fetchone()
            expected = "uncertain" if resolution else "running"
            require(
                task and task["launched"] and task["state"] == expected and task["context"] == encode(ctx),
                "stale attempt",
            )
            if resolution:
                verify(meta(db)["public"], ["resolve", obj, resolution["proof"]], resolution["signature"])
                if task["sha"]:
                    require(task["sha"] == sha, "cannot contradict a completed provider receipt")
            amounts = ctx["cost"]
            if state == "overrun":
                if resolution:
                    state = "done"
                else:
                    state, reason = "uncertain", "usage exceeds reservation"
                    amounts = {k: max(response["usage"][k], amounts.get(k, 0)) for k in TOKENS}
            if state == "done":
                amounts = response["usage"]
            if state == "rejected":
                delays = ctx["backoff"]
                amounts = {}
                if ctx["attempt"] <= len(delays):
                    until = self.clock() + delays[ctx["attempt"] - 1]
                    db.execute("UPDATE jobs SET cooldown=max(cooldown,?) WHERE id=?", (until, job))
                    state, reason = "ready", "unadmitted 429"
                else:
                    state, reason = "failed", "429 retries exhausted"
            db.execute(
                "UPDATE tasks SET state=?,sha=?,reason=?,used_in=?,used_out=? WHERE token=?",
                (state, sha, reason, *units(amounts), token),
            )
            self.event(db, job, state, token=token, sha=sha, reason=reason, resolution=resolution)
        return state

    def _release(self, db, ctx, reason):
        reset = db.execute(
            """UPDATE tasks SET state='ready', attempt=attempt-1, used_in=0, used_out=0,
            context=NULL, token=NULL WHERE token=? AND state='running' AND launched=0 AND context=?""",
            (ctx["token"], encode(ctx)),
        )
        require(reset.rowcount == 1, "cannot revoke an activated permit")
        self.event(db, ctx["job"], "unissued", token=ctx["token"], reason=reason)

    def recover(self, job):
        with self.transaction(read=True) as db:
            job_row(db, job)
            rows = db.execute(
                "SELECT context FROM tasks WHERE job=? AND state='running'", (job,)
            ).fetchall()
        result = {}
        for row in rows:
            ctx = decode(row[0])
            token = ctx["token"]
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
                        self._release(db, ctx, "abandoned reservation")
                        result[token] = "ready"
                        continue
                result[token] = self._settle(ctx)
        return dict(job=job, recovered=result)

    def resolve(self, job, key, evidence):
        evidence = decode(Path(evidence).read_bytes())
        fields(evidence, ["token", "proof", "response"])
        require(isinstance(evidence["proof"], str) and evidence["proof"].strip(), "missing evidence")
        with self.transaction(read=True) as db:
            row = db.execute(
                "SELECT context,sha FROM tasks WHERE token=? AND job=? AND state='uncertain'",
                (evidence["token"], job),
            ).fetchone()
            require(row, "no such uncertain attempt")
            ctx = decode(row[0])
            obj = dict(context=ctx, response=evidence["response"])
            if row["sha"]:
                require(row["sha"] == digest(obj), "cannot contradict a completed provider receipt")
            proof = evidence["proof"]
            signature = sign(key, meta(db)["public"], ["resolve", obj, proof])
        state = self._settle(ctx, dict(object=obj, proof=proof, signature=signature))
        return dict(job=job, state=state, token=ctx["token"])


def check_lineage(task, parents):
    require(
        parents is not None
        and decode(task["context"])["parents"] == {name: obj["sha"] for name, obj in parents.items()},
        "broken parent chain",
    )
