"""The local signer, persistent invoices, concurrent settlement and immutable history."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from keel import PROTOCOL
from keel.cli import main
from keel.codec import decode, encode
from keel.views import inspect
from tests.os_support import new_session
from tests.support import ACTUAL, COST, Lab, rejection, response, tree_signature, write
from tests.test_cli import invoke
from tests.test_redteam import LOCKER


def test_one_host_key_setup_review_extension_and_reconciliation(tmp_path, capsys, monkeypatch):
    key = tmp_path / "reviewer"
    home = tmp_path / "state"
    monkeypatch.setenv("KEEL_HOME", str(home))
    monkeypatch.delenv("KEEL_PUBLIC_KEY_FILE", raising=False)
    monkeypatch.delenv("KEEL_SIGNING_KEY", raising=False)
    assert "KEEL_SIGNING_KEY" in invoke(capsys, "keygen", ok=False)["error"]["message"]
    monkeypatch.setenv("KEEL_SIGNING_KEY", str(key))
    public = invoke(capsys, "keygen")["data"]["public"]
    machine = write(tmp_path / "machine.json", dict(slots=2))
    assert invoke(capsys, "init", machine)["data"]["public"] == public
    write(tmp_path / "items.json", [dict(id="a"), dict(id="b")])
    (tmp_path / "job.py").write_text("def run(r):\n    raise TimeoutError('lost receipt')\n")
    spec = dict(plugin="job.py", contract="out/v1", workers=2, timeout=4, cost=COST)
    path = write(
        tmp_path / "job.json",
        dict(
            protocol=PROTOCOL,
            inputs="items.json",
            stages=dict(x=spec),
            id="local",
            limits=dict(input=20, output=10, seconds=40),
        ),
    )
    submitted = invoke(capsys, "submit", path)["data"]
    assert submitted["state"] == "pending"
    sha = submitted["sha"]
    assert invoke(capsys, "approve", "local", "--sha", sha)["data"]["state"] == "approved"
    change = ["control", "local", "--input", "40"]
    assert "exceeds" in invoke(capsys, *change, ok=False)["error"]["message"]
    assert invoke(capsys, *change, "--sha", sha)["data"]["control"]["limits"]["input"] == 40
    status = invoke(capsys, "run", "local")["data"]["jobs"][0]
    assert status["counts"] == {"uncertain": 2}
    assert main(["watch", "local"]) == 0
    human = capsys.readouterr().out
    assert "2 uncertain attempts" in human and "resolve" in human
    assert status["open"][0]["token"] in human
    one, two = status["open"]
    proof = tmp_path / "receipt.json"
    write(proof, dict(token=one["token"], proof="checked invoice", response=response(one)))
    assert main(["resolve", "local", str(proof), "--as", "succeeded"]) == 0
    human = capsys.readouterr().out
    assert one["token"] in human and "state  done" in human and "action  succeeded" in human
    data = dict(key=two["key"], status="aborted", usage={"input": 1, "output": 0})
    write(proof, dict(token=two["token"], proof="final bill", response=data))
    result = invoke(capsys, "resolve", "local", proof, "--as", "aborted")["data"]
    assert result["state"] == "aborted" and result["action"] == "aborted"
    before = tree_signature(home)
    report = invoke(capsys, "audit", "local", "--anchor", result["head"])["data"]
    assert not report["issues"]
    assert report["jobs"][0]["spent"] == {"input": ACTUAL["input"] + 1, "output": ACTUAL["output"]}
    assert report["jobs"][0]["state"] == "aborted"
    assert report["events"][-1]["head"] == result["head"]
    assert str(key) not in json.dumps(report)
    stale = invoke(capsys, "audit", "local", "--anchor", "f" * 64, ok=False)
    assert "trusted event digest absent" in stale["data"]["issues"]
    assert tree_signature(home) == before


def quarantine(root, *, backoff=None):
    lab = Lab(root)
    lab.submit(count=1, backoff=backoff if backoff is not None else [5])
    lab.fake.mode = "timeout"
    assert lab.engine.step("run") == "uncertain"
    return lab, lab.view()["open"][0]


@pytest.mark.parametrize(
    "fault",
    ["bad_key", "negative", "false_status", "no_backoff", "success_requeue", "denial_success", "extra"],
)
def test_evidence_must_match_disposition_and_signed_retry_policy(tmp_path, fault):
    lab, ctx = quarantine(tmp_path, backoff=[])
    action = "aborted"
    bill = dict(status="aborted", key=ctx["key"], usage=ACTUAL.copy())
    if fault == "bad_key":
        bill["key"] = "unrelated"
    elif fault == "negative":
        bill["usage"]["input"] = -1
    elif fault == "false_status":
        bill["status"] = "ok"
    elif fault == "no_backoff":
        action, bill = "requeue", rejection(ctx)
    elif fault == "success_requeue":
        action, bill = "requeue", response(ctx)
    elif fault == "denial_success":
        action, bill = "succeeded", rejection(ctx)
    else:
        bill["data"] = {}
    before = lab.view()
    with pytest.raises(ValueError):
        lab.engine.resolve("run", lab.key, lab.evidence(ctx, bill), action)
    assert lab.view() == before
    assert lab.restart().step("run") is None and lab.view()["reserved"] == COST
    assert len(lab.fake.calls) == 1


def test_different_processes_can_settle_only_once(tmp_path):
    lab, ctx = quarantine(tmp_path)
    proof = lab.evidence(ctx, response(ctx))
    path = lab.home / "receipts" / ctx["token"]
    original = path.read_bytes()
    cmd = [
        sys.executable,
        "-I",
        "-B",
        "-m",
        "keel",
        "--home",
        str(lab.home),
        "resolve",
        "run",
        str(proof),
        "--as",
        "succeeded",
        "--key",
        str(lab.key),
        "--json",
    ]
    with (
        new_session(cmd, stdout=subprocess.PIPE) as left,
        new_session(cmd, stdout=subprocess.PIPE) as right,
    ):
        results = [json.loads(p.communicate(timeout=10)[0]) for p in (left, right)]
        assert sorted([left.returncode, right.returncode]) == [0, 1]
    failure, success = sorted(results, key=lambda r: r["ok"])
    assert "no such uncertain attempt" in failure["error"]["message"]
    assert lab.view()["spent"] == ACTUAL and path.read_bytes() == original
    report = inspect(lab.engine, "run", deep=True, anchor=success["data"]["head"])
    assert not report["issues"]
    assert sum("resolution" in e["detail"] for e in report["events"]) == 1
    assert lab.restart().step("run") is None and len(lab.fake.calls) == 1
    print("concurrent resolve: one signed success, one refused, original receipt preserved")


def test_append_only_history_and_separately_sealed_proof(tmp_path):
    lab, ctx = quarantine(tmp_path)
    result = lab.engine.resolve("run", lab.key, lab.evidence(ctx, response(ctx)), "succeeded")
    with lab.engine.transaction() as db:
        for sql in (
            "UPDATE resolutions SET seal='x'",
            "DELETE FROM resolutions",
            "INSERT OR REPLACE INTO resolutions SELECT * FROM resolutions",
            "INSERT OR REPLACE INTO events SELECT * FROM events WHERE event='done'",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                db.execute(sql)
    assert lab.engine.object(result["seal"])["previous"] != result["head"]
    assert not inspect(lab.engine, "run", deep=True)["issues"]
    (lab.home / "objects" / result["seal"]).write_bytes(b"damaged")
    assert inspect(lab.engine, "run", deep=True)["issues"]


@pytest.mark.parametrize("damage", ["history", "context", "receipt"])
def test_signer_refuses_to_endorse_damaged_evidence(tmp_path, damage):
    lab, ctx = quarantine(tmp_path)
    if damage == "receipt":
        (lab.home / "receipts" / ctx["token"]).write_bytes(b"[")
    elif damage == "context":
        with lab.engine.transaction() as db:
            context = decode(db.execute("SELECT context FROM tasks").fetchone()[0])
            context["attempt"] += 1
            db.execute("UPDATE tasks SET context=?", (encode(context),))
    else:
        with lab.engine.transaction() as db:
            db.execute("DROP TRIGGER no_edit")
            db.execute("UPDATE events SET at=0 WHERE event='activated'")
    with pytest.raises(ValueError, match="history|attempt"):
        lab.engine.resolve("run", lab.key, lab.evidence(ctx, response(ctx)), "succeeded")
    assert lab.view()["reserved"] == COST and not any((lab.home / "objects").iterdir())


def test_audit_cross_checks_signed_aborted_usage_against_current_task(tmp_path):
    lab, ctx = quarantine(tmp_path)
    bill = dict(status="aborted", key=ctx["key"], usage=ACTUAL)
    lab.engine.resolve("run", lab.key, lab.evidence(ctx, bill), "aborted")
    assert not inspect(lab.engine, "run", deep=True)["issues"]
    with lab.engine.transaction() as db:
        db.execute("UPDATE tasks SET used_in=0")
    assert "reconciled bill mismatch" in inspect(lab.engine, "run", deep=True)["issues"][0]


def test_receipt_outlives_real_sqlite_busy_after_activation(tmp_path):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    permit, _ = lab.engine._claim("run", None)
    assert lab.engine._activate(permit)
    ctx = permit.context
    with (
        permit.lock,
        new_session(
            [sys.executable, "-I", "-B", "-c", LOCKER, lab.engine.path],
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        ) as writer,
    ):
        try:
            assert writer.stdout.readline().strip() == "locked"
            result = lab.fake(permit.host, permit.code, permit.request, [], permit.timeout)
            with pytest.raises(sqlite3.OperationalError) as info:
                lab.engine.close(ctx, result)
            assert info.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
            assert lab.engine.receipt(ctx["token"])["response"] == result
            assert lab.view()["reserved"] == COST
        finally:
            writer.communicate(input="release\n", timeout=5)
    assert lab.restart().recover("run")["recovered"] == {ctx["token"]: "done"}
    assert lab.engine.step("run") is None
    assert lab.view()["spent"] == ACTUAL and len(lab.fake.calls) == 1
    assert not inspect(lab.engine, "run", deep=True)["issues"]
    print("SQLITE_BUSY after activation: replayed durable invoice once, one provider call")


def test_rollback_does_not_erase_a_non_admission_backoff(tmp_path):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    permit, _ = lab.engine._claim("run", None)
    with permit.lock:
        lab.engine._activate(permit)
        lab.clock.now -= 40
        assert lab.engine.close(permit.context, rejection(permit.context)) == "ready"
    lab.clock.now += 40
    assert lab.engine._claim("run", None) == (None, "cooldown")
    lab.clock.now += 3
    assert lab.engine.step("run") == "done"


def test_unspecified_ledger_version_cannot_be_migrated_implicitly(tmp_path):
    lab = Lab(tmp_path)
    with closing(sqlite3.connect(lab.engine.path)) as db:
        db.execute("PRAGMA user_version=0")
    before = tree_signature(lab.home)
    with pytest.raises(ValueError, match="unsupported ledger"):
        inspect(lab.engine)
    with pytest.raises(ValueError, match="unsupported ledger"):
        lab.submit(count=1)
    assert tree_signature(lab.home) == before


def test_hot_unsupported_ledger_is_rejected_without_touching_wal_or_shm(tmp_path):
    lab = Lab(tmp_path)
    path = lab.prepare()
    with closing(sqlite3.connect(lab.engine.path)) as db:
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("PRAGMA user_version=7")
        db.commit()
        assert lab.engine.path.with_suffix(".db-wal").stat().st_size
        before = tree_signature(lab.home)
        with pytest.raises(ValueError, match="unsupported ledger"):
            lab.engine.submit(path)
        assert tree_signature(lab.home) == before


def test_a_lost_overrun_reference_cannot_be_signed_as_non_admission(tmp_path):
    """A single damaged column must never hide an existing provider invoice from the signer."""
    lab = Lab(tmp_path)
    lab.submit(count=2)
    excessive = COST | {"output": COST["output"] + 1}

    def overrun(*args):
        return lab.fake(*args) | {"usage": excessive}

    lab.engine.transport = overrun
    assert lab.engine.step("run") == "uncertain"
    ctx = lab.view()["open"][0]
    with lab.engine.transaction() as db:
        assert db.execute("UPDATE tasks SET sha=NULL WHERE state='uncertain'").rowcount == 1
    evidence = lab.evidence(ctx, rejection(ctx))
    with pytest.raises(ValueError, match="damaged history"):
        lab.engine.resolve("run", lab.key, evidence, "requeue")
    assert lab.view()["reserved"] == excessive
    assert lab.view()["blocked"] == "billing overrun"
    assert lab.restart().step("run") is None and len(lab.fake.calls) == 1
    assert any("quarantine" in problem for problem in inspect(lab.engine, "run", deep=True)["issues"])


def test_relabelled_completed_task_has_no_authority_to_reconcile(tmp_path):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    assert lab.engine.step("run") == "done"
    with lab.engine.transaction() as db:
        db.execute("UPDATE tasks SET state='uncertain'")
    report = inspect(lab.engine, "run", deep=True)
    ctx = report["jobs"][0]["open"][0]
    assert f"missing quarantine event {ctx['token']}" in report["issues"]
    with pytest.raises(ValueError, match="damaged history"):
        lab.engine.resolve("run", lab.key, lab.evidence(ctx, response(ctx)), "succeeded")
    assert len(lab.fake.calls) == 1


@pytest.mark.parametrize("original", ["done", "uncertain", "aborted", "failed", "lost_proof"])
def test_a_ready_flag_alone_cannot_authorize_a_repeat_call(tmp_path, original):
    lab = Lab(tmp_path)
    lab.submit(count=1, backoff=[] if original == "failed" else [1])
    if original in ("failed", "lost_proof"):
        lab.fake.mode = "429"
    if original in ("uncertain", "aborted"):
        lab.fake.mode = "timeout"
    lab.engine.step("run")
    if original == "aborted":
        ctx = lab.view()["open"][0]
        bill = dict(status="aborted", key=ctx["key"], usage=ACTUAL)
        lab.engine.resolve("run", lab.key, lab.evidence(ctx, bill), "aborted")
    if original == "lost_proof":
        assert lab.tasks()[0]["state"] == "ready"
        (lab.home / "objects" / lab.tasks()[0]["sha"]).write_bytes(b"{")
    else:
        assert lab.tasks()[0]["state"] == original
        with lab.engine.transaction() as db:
            db.execute("UPDATE tasks SET state='ready'")
    lab.fake.mode = "ok"
    lab.clock.now += 5
    with pytest.raises(ValueError, match="retry|history"):
        lab.restart().step("run")
    assert len(lab.fake.calls) == 1


def test_retry_cannot_borrow_another_items_rejection(tmp_path):
    lab = Lab(tmp_path)
    lab.submit(count=2)
    a, _ = lab.engine._claim("run", None)
    b, _ = lab.engine._claim("run", None)
    assert lab.engine._execute(a) == "done"
    lab.fake.mode = "429"
    assert lab.engine._execute(b) == "ready"
    lab.clock.now += 5
    with lab.engine.transaction() as db:
        db.execute("UPDATE tasks SET state='ready' WHERE item=?", (a.context["item"],))
    with pytest.raises(ValueError, match="retry"):
        lab.engine.step("run")
    assert len(lab.fake.calls) == 2


def test_retry_still_works_after_an_interrupted_unactivated_reservation(tmp_path):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    lab.fake.mode = "429"
    assert lab.engine.step("run") == "ready"
    lab.clock.now += 5
    abandoned, _ = lab.engine._claim("run", None)
    abandoned.lock.close()
    assert lab.restart().recover("run")["recovered"] == {abandoned.context["token"]: "ready"}
    lab.fake.mode = "ok"
    assert lab.engine.step("run") == "done"
    first, second = lab.fake.calls
    assert first["key"] == second["key"] and second["token"] != first["token"]
    assert lab.tasks()[0]["attempt"] == 2 and sum(lab.fake.charges.values()) == 1
