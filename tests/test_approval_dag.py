import json
import os

import pytest

from keel.codec import decode, digest, encode, keygen
from keel.views import inspect
from tests.support import COST, Lab, node, read, response, stage, tree_signature, write


@pytest.mark.parametrize(
    "fault",
    [
        "unversioned",
        "empty",
        "duplicate",
        "missing_parent",
        "cycle",
        "bad_edge",
        "bad_protocol",
        "unknown_field",
        "unknown_node",
        "negative",
        "nan",
        "infinity",
        "bool",
        "extra_stage_field",
        "repeated_key",
        "bad_plugin_signature",
        "bad_role",
        "empty_nodes",
        "duplicate_node",
        "non_int_cost",
    ],
)
def test_reject_invalid_spec_before_any_queue_or_plugin_work(tmp_path, fault):
    lab = Lab(tmp_path)
    path = lab.prepare()
    cfg = read(path)
    decide = cfg["stages"]["decide"]
    if fault == "unversioned":
        decide["contract"] = "answer"
    elif fault == "empty":
        write(tmp_path / cfg["inputs"], [])
    elif fault == "duplicate":
        write(tmp_path / cfg["inputs"], [{"id": "a"}, {"id": "a"}])
    elif fault == "missing_parent":
        decide["needs"] = {"missing": "value/v1"}
    elif fault == "cycle":
        cfg["stages"]["s"] = stage(needs={"decide": "value/v1"})
        decide["needs"] = {"s": "value/v1"}
    elif fault == "bad_edge":
        cfg["stages"]["p"] = stage()
        decide["needs"] = {"p": "value/v2"}
    elif fault == "bad_protocol":
        cfg["protocol"] = "keel/v2"
    elif fault == "unknown_field":
        cfg["allow_dirty"] = True
    elif fault == "unknown_node":
        decide["nodes"] = ["typo"]
    elif fault == "negative":
        cfg["limits"]["seconds"] = -42
    elif fault in ("nan", "infinity"):
        cfg["limits"]["input"] = float(fault)
    elif fault == "bool":
        decide["workers"] = True
    elif fault == "extra_stage_field":
        decide["command"] = "should not launch"
    elif fault == "repeated_key":
        (tmp_path / cfg["inputs"]).write_text('[{"id":"a","id":"b"}]')
    elif fault == "bad_plugin_signature":
        lab.plugin.write_text("def run(a,b,c): return a")
    elif fault == "bad_role":
        decide["roles"] = {"ddp": {"count": 0, "mib": 9}}
    elif fault == "empty_nodes":
        decide["nodes"] = []
    elif fault == "duplicate_node":
        decide["nodes"] = ["local", "local"]
    elif fault == "non_int_cost":
        decide["cost"]["input"] = 1.0
    else:
        raise AssertionError(fault)
    write(path, cfg)
    with pytest.raises(ValueError):
        lab.engine.submit(path)
    assert inspect(lab.engine)["jobs"] == []
    assert not lab.fake.calls and not lab.fake.probes


@pytest.mark.parametrize("action", ["step", "run", "approve_other_sha", "approve_wrong_key", "sql_flag"])
def test_pending_has_no_execution_path(tmp_path, action):
    lab = Lab(tmp_path, nodes={"local": node()})
    lab.submit(approved=False, stages={"test": stage(roles={"sample": {"mib": 1}})})
    other = tmp_path / "not-authority"
    keygen(other)
    with pytest.raises(ValueError):
        if action == "step":
            lab.engine.step("run")
        elif action == "run":
            lab.engine.run("run")
        elif action == "approve_other_sha":
            lab.engine.approve("run", lab.key, "f" * 64)
        elif action == "approve_wrong_key":
            lab.engine.approve("run", other, lab.shas["run"])
        else:
            with lab.engine.transaction() as db:
                db.execute("UPDATE jobs SET signatures=?", (encode({"test": "00" * 64}),))
            lab.engine.step("run")
    assert not lab.fake.calls and not lab.fake.probes
    assert lab.view()["counts"] == {"ready": 8}


def test_signatures_are_bound_to_ledger_job_and_stage(tmp_path):
    lab = Lab(tmp_path)
    lab.submit("one", stages={"parse": stage(), "replay": stage()}, approved=False)
    lab.approve("one", "parse")
    lab.submit("two", approved=False)
    with lab.engine.transaction() as db:
        sig = decode(db.execute("SELECT signatures FROM jobs WHERE id='one'").fetchone()[0])["parse"]
        for job, name in [("one", "replay"), ("two", "decide")]:
            db.execute("UPDATE jobs SET signatures=? WHERE id=?", (encode({name: sig}), job))
    for job in ("one", "two"):
        with pytest.raises(ValueError, match="signature"):
            lab.engine.step(job)
    assert not lab.fake.calls


def test_activation_is_single_use_and_binds_the_actual_bytes(tmp_path):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    permit, _ = lab.engine._claim("run", None)
    permit.request["params"]["args"] = ["/other"]
    with pytest.raises(ValueError, match="launch drift"):
        lab.engine._execute(permit)
    assert not lab.fake.calls
    assert lab.engine.recover("run")["recovered"][permit.context["token"]] == "ready"
    new, _ = lab.engine._claim("run", None)
    lab.engine._activate(new)
    with pytest.raises(ValueError, match="activated"):
        lab.engine._activate(new)
    lab.engine.close(new.context, response(new.context))
    new.lock.close()
    with pytest.raises(ValueError, match="stale attempt"):
        lab.engine._settle(new.context)
    assert lab.view()["counts"] == {"done": 1}


@pytest.mark.parametrize("change", ["input", "params", "plugin", "kernel", "nodes", "probe"])
def test_last_pre_launch_binding_detects_drift(tmp_path, change, monkeypatch):
    lab = Lab(tmp_path, nodes={"local": node()})
    config = lab.submit()
    permit, _ = lab.engine._claim("run", None)
    if change == "kernel":
        monkeypatch.setattr("keel.spec.kernel_hash", lambda: "changed")
    else:
        path = {
            "input": tmp_path / "run-items.json",
            "plugin": lab.plugin,
            "params": config,
            "nodes": lab.topology,
            "probe": tmp_path / "probe.py",
        }[change]
        old = path.stat()
        source = path.read_bytes()
        if change == "plugin":
            source = source.replace(b"run(r)", b"run(x)")
        elif change == "params":
            source = source.replace(b"10000", b"20000")
        else:
            source += b"\n"
        path.write_bytes(source)
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    with pytest.raises(ValueError, match="drift"):
        lab.engine._execute(permit)
    assert not lab.fake.calls
    assert list(lab.restart().recover("run")["recovered"].values()) == ["ready"]
    assert all(t["state"] == "ready" for t in lab.tasks())


def test_diamond_dag_later_replay_without_requery(tmp_path):
    nodes = {"local": node(), "remote": node() | {"ssh": "unit.invalid"}}
    lab = Lab(tmp_path, nodes=nodes)
    stages = {
        "audit": stage(needs={"decide": "answer/v3", "replay": "score/v1"}),
        "replay": stage(
            contract="score/v1",
            needs={"decide": "answer/v3"},
            nodes=["remote"],
            roles={"ddp": {"mib": 100, "count": 3}},
        ),
        "decide": stage(contract="answer/v3", cost=COST, needs={"prepare": "value/v1"}),
        "prepare": stage(),
    }
    lab.submit(approved=False, stages=stages, count=5)
    for name in ("prepare", "decide"):
        lab.approve(name=name)
    lab.engine.run("run")
    assert lab.fake.probes == 0
    assert len(lab.fake.charges) == 5
    assert lab.view()["counts"] == {"done": 10, "ready": 10}
    with pytest.raises(ValueError, match="pending"):
        lab.engine.run("run", "replay")
    lab.approve(name="audit")
    assert lab.engine.step("run", "audit") is None
    lab.approve(name="replay")
    lab.engine.step("run", "replay")
    lab.restart().run("run")
    result = inspect(lab.engine, "run", deep=True)
    assert result["issues"] == []
    assert result["jobs"][0]["counts"] == {"done": 20}
    for row in lab.tasks():
        ctx = decode(row["context"])
        if row["stage"] == "replay":
            assert ctx["placement"]["node"] == "remote"
            assert len(set(ctx["placement"]["roles"]["ddp"])) == 3
        elif row["stage"] == "audit":
            assert len(ctx["parents"]) == 2
            for parent, sha in ctx["parents"].items():
                assert sha == result["artifacts"][parent][row["item"]]
    lab.engine.run("run")
    assert len(lab.fake.calls) == 20 and len(lab.fake.charges) == 5


@pytest.mark.parametrize("corrupt", ["torn", "edited", "missing", "symlink"])
def test_artifact_tampering_blocks_children_without_resetting_parent(tmp_path, corrupt):
    lab = Lab(tmp_path)
    lab.submit(count=1, stages={"decide": stage(cost=COST), "replay": stage(needs={"decide": "value/v1"})})
    lab.engine.step("run")
    item = lab.tasks()[0]
    path = lab.home / "objects" / item["sha"]
    raw = path.read_bytes()
    assert digest(raw) == path.name
    if corrupt == "torn":
        path.write_bytes(raw[:7])
    elif corrupt == "edited":
        value = json.loads(raw)
        value["response"]["data"] = {}
        write(path, value)
    else:
        path.unlink()
        if corrupt == "symlink":
            substitute = tmp_path / "lookalike"
            substitute.write_bytes(raw)
            path.symlink_to(substitute)
    original = tree_signature(lab.home)
    assert inspect(lab.engine, "run", deep=True)["issues"]
    assert original == tree_signature(lab.home)
    with pytest.raises(ValueError, match="artifact"):
        lab.engine.step("run")
    assert lab.tasks()[0] == item
    assert len(lab.fake.charges) == len(lab.fake.calls) == 1


def test_audit_rejects_a_child_whose_grandparent_no_longer_has_a_closed_state(tmp_path):
    lab = Lab(tmp_path)
    lab.submit(
        count=1,
        stages={
            "a": stage(),
            "b": stage(needs={"a": "value/v1"}),
            "c": stage(needs={"b": "value/v1"}),
        },
    )
    lab.engine.run("run")
    assert not inspect(lab.engine, "run", deep=True)["issues"]
    with lab.engine.transaction() as db:
        db.execute("UPDATE tasks SET state='failed' WHERE stage='a'")
    report = inspect(lab.engine, "run", deep=True)
    assert len(report["issues"]) == 2
    assert all("broken parent chain" in error for error in report["issues"])


def test_invalid_node_interpreter_cannot_be_approved(tmp_path):
    with pytest.raises(ValueError, match="interpreter"):
        Lab(tmp_path, nodes={"local": {"slots": 1, "python": ""}})
