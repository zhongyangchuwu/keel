"""Resource and dependency outcomes are checked independently of the queue's chosen order."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from keel.execution import process
from keel.views import inspect
from tests.research import duo, job, queue, submit, workload
from tests.support import COST, Lab, response, stage, write
from tests.test_cli import invoke


def finish(lab, permit):
    assert lab.engine._execute(permit) == "done"


def claim(lab, name):
    permit, why = lab.engine._claim()
    if permit and permit.context["job"] != name:
        permit.lock.close()
        pytest.fail(f"expected {name}, was granted {permit.context['job']}")
    assert permit, (why, name)
    return permit


def test_priority_fifo_across_approved_modes_and_pending_is_inert(tmp_path):
    lab = queue(tmp_path, backfill=10)
    lab.submit("not-approved", approved=False, priority=999)
    submit(lab, workload("first", "cpu"))
    submit(lab, workload("second", "pair"))
    submit(lab, workload("high", "gang", priority=10))
    lab.submit("signed", count=1, priority=1)
    submit(lab, workload("last", "share"))
    for wanted in ("high", "signed", "first", "second", "last"):
        finish(lab, claim(lab, wanted))
    assert lab.engine._claim() == (None, "idle")
    assert lab.view("not-approved")["state"] == "pending"
    assert list(lab.fake.charges.values()) == [1]


def test_bounded_backfill_reserves_a_feasible_gang_across_restart(tmp_path):
    lab = queue(tmp_path, backfill=2)
    submit(lab, workload("left", "share", devices=["a"]))
    left = claim(lab, "left")
    submit(lab, workload("big", "gang", priority=100))
    assert lab.engine._claim() == (None, "resources")
    assert "need 4 exclusive, avail 3" in lab.view("big")["blocked"]
    for name in ("s1", "s2"):
        submit(lab, workload(name, "share"))
        finish(lab, claim(lab, name))
    assert lab.view("big")["skipped_grants"] == 2
    lab.restart()
    submit(lab, workload("s3", "share", priority=500))
    submit(lab, workload("cpu", "cpu"))
    finish(lab, claim(lab, "cpu"))
    assert "reserved" in lab.view("s3")["blocked"]
    assert lab.engine._claim() == (None, "resources")
    finish(lab, left)
    big = claim(lab, "big")
    assert set(big.request["devices"]) == set("abcd")
    finish(lab, big)
    finish(lab, claim(lab, "s3"))
    print("backfill: 2 short grants, gang reservation persisted, CPU passed, higher-priority overlap held")


def test_backfill_when_a_card_is_externally_blocked_or_gang_is_impossible(tmp_path):
    lab = queue(tmp_path, backfill=1)
    lab.fake.samples["a"] = dict(free=200, pids=[dict(pid=78, start="fake", mib=8000)])
    submit(lab, workload("big", "gang", priority=5))
    submit(lab, workload("never", "gang", gpus=5))
    for i in range(4):
        name = f"small{i}"
        submit(lab, workload(name, "share"))
        item = claim(lab, name)
        assert item.request["devices"][0] != "a"
        finish(lab, item)
    lab.fake.samples["a"] = dict(free=32000, pids=[])
    finish(lab, claim(lab, "big"))


def test_new_high_priorities_cannot_starve_an_old_gang(tmp_path):
    lab = queue(tmp_path, backfill=2)
    submit(lab, workload("gang", "gang", priority=-1))
    for name in ("a", "b", "c"):
        submit(lab, workload(name, "share", priority=100))
    for name in ("a", "b", "gang", "c"):
        finish(lab, claim(lab, name))


def test_one_queue_races_four_controller_threads_without_double_grants(tmp_path):
    lab = queue(tmp_path, slots=2)
    for name in ("a", "b", "c", "d"):
        submit(lab, workload(name, "pair"))
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: lab.engine._claim(), range(4)))
    permits = [p for p, r in results if p]
    assert {p.context["job"] for p in permits} == {"a", "b"}
    assert len(set(permits[0].request["devices"] + permits[1].request["devices"])) == 4
    assert lab.view("c")["blocked"] == "waiting_slots"
    for p in permits:
        finish(lab, p)
    assert lab.engine.run() == "idle"


def test_dependencies_hold_targeted_run_and_cascade_to_afterany(tmp_path):
    lab = Lab(tmp_path, fake=process)
    submit(lab, job("parent", "raise SystemExit(17)"))
    submit(lab, job("skipped", afterok=["parent"]))
    submit(lab, job("never", afterok="skipped"))
    submit(lab, job("report", afterany=["never", "skipped", "parent"]))
    assert lab.view("report")["blocked"] == "waiting_dep: parent"
    assert lab.engine.run("never") == "waiting_dep: skipped"
    assert lab.engine.step("report") is None
    assert lab.engine.run(poll=0.05) == "idle"
    assert lab.view("parent")["state"] == "failed"
    assert lab.view("skipped")["blocked"] == "dependency_failed: parent"
    assert lab.view("never")["state"] == "failed" and not lab.view("never")["started"]
    assert lab.view("report")["state"] == "done"
    with pytest.raises(ValueError, match="consumed"):
        lab.engine.requeue("parent")
    print("afterok cascaded across two unstarted jobs, afterany ran once on terminal failure")


def test_no_afterany_for_uncertain_issued_or_partially_closed_work(tmp_path):
    lab = Lab(tmp_path)
    lab.submit("batch", count=2)
    submit(lab, job("after", afterany="batch", priority=1))
    p, _ = lab.engine._claim("batch")
    assert lab.engine.step("after") is None
    finish(lab, p)
    assert lab.engine.step("after") is None
    lab.fake.mode = "timeout"
    assert lab.engine.step("batch") == "uncertain"
    assert lab.engine.step("after") is None
    lab.fake.mode = "ok"
    (ctx,) = lab.view("batch")["open"]
    lab.engine.resolve("batch", lab.key, lab.evidence(ctx, response(ctx)), "succeeded")
    assert lab.engine.step("after") == "done"


def test_queue_contains_drift_and_recovers_an_abandoned_attempt(tmp_path):
    lab = queue(tmp_path)
    broken = submit(lab, job("drift", priority=10))
    submit(lab, job("intact"))
    lost = claim(lab, "drift")
    lost.lock.close()
    broken.write_bytes(broken.read_bytes() + b"\n")
    assert lab.engine.run() == "idle"
    assert lab.view("intact")["state"] == "done"
    assert "invalid" in lab.view("drift")["blocked"]
    broken.write_bytes(broken.read_bytes().rstrip())
    assert lab.engine.run() == "idle"
    assert lab.view("drift")["state"] == "done"


def test_pre_dispatch_retry_is_bounded_and_never_consumes_a_paid_attempt(tmp_path):
    lab = Lab(tmp_path)
    lab.submit(count=1, requires=["mounted"], pre_dispatch=[2, 3])
    assert lab.engine.step("run") == "ready"
    assert not lab.fake.calls and lab.view()["reserved"] == dict(input=0, output=0)
    assert lab.engine._claim("run") == (None, "cooldown")
    lab.clock.now += 2
    assert lab.engine.step("run") == "ready"
    (tmp_path / "mounted").touch()
    lab.clock.now += 3
    assert lab.engine.step("run") == "done"
    assert lab.tasks()[0]["attempt"] == 1 and list(lab.fake.charges.values()) == [1]
    lab.submit("exhausted", count=1, requires=["offline"], pre_dispatch=[0])
    assert lab.engine.run("exhausted") == "idle"
    assert lab.view("exhausted")["state"] == "failed"
    assert not lab.tasks("exhausted")[0]["launched"]
    assert len(lab.fake.calls) == 1
    lab.submit("paid", count=1, pre_dispatch=[0, 0])
    lab.fake.mode = "timeout"
    assert lab.engine.run("paid") == "idle"
    assert lab.view("paid")["state"] == "uncertain" and lab.view("paid")["reserved"] == COST
    assert len(lab.fake.calls) == 2
    with pytest.raises(ValueError, match="strict"):
        lab.engine.requeue("paid")


def test_standard_requeue_preserves_done_items_and_audits_local_loss(tmp_path):
    lab = Lab(tmp_path)
    lab.submit("prep", count=2, policy="standard", stages={"local": stage()}, approved=False)
    with pytest.raises(ValueError, match="already approved"):
        lab.approve("prep")
    assert lab.engine.step("prep") == "done"
    lab.fake.mode = "timeout"
    assert lab.engine.step("prep") == "uncertain"
    assert lab.engine.requeue("prep")["requeued"] == 1
    lab.fake.mode = "ok"
    assert lab.engine.step("prep") == "done"
    assert len(lab.fake.calls) == 3 and lab.tasks("prep")[0]["attempt"] == 1
    assert not inspect(lab.engine, "prep", deep=True)["issues"]
    with pytest.raises(ValueError, match="completed"):
        lab.engine.requeue("prep")


def test_pool_avoids_pids_on_claim_and_on_final_activation(tmp_path):
    lab = queue(tmp_path, pool=["c", "d"], avoid_busy=True)
    submit(lab, job("single", gpus=1, devices=["c"]))
    permit = claim(lab, "single")
    assert permit.request["devices"] == ["c"]
    lab.fake.samples["c"]["pids"] = [dict(pid=22, start="injected", mib=1)]
    assert lab.engine._execute(permit) == "ready"
    assert lab.engine.step("single") is None
    lab.fake.samples["c"]["pids"] = []
    finish(lab, claim(lab, "single"))
    submit(lab, job("excluded", gpus=1, devices=["a"]))
    assert lab.engine._claim() == (None, "resources")


def test_exclusive_rechecks_identity_even_with_ample_memory(tmp_path):
    lab = queue(tmp_path)
    submit(lab, job("owner", gpus=1, mib=1, devices=["b"]))
    item = claim(lab, "owner")
    lab.fake.samples["b"]["pids"] = [dict(pid=42, start="present", mib=1)]
    assert lab.engine._execute(item) == "ready"
    assert not lab.fake.calls and lab.engine.step("owner") is None
    submit(lab, job("shared", gpus=1, mib=32, devices=["b"], exclusive=False))
    finish(lab, claim(lab, "shared"))


@pytest.mark.parametrize(
    "edits",
    [
        {"priority": True},
        {"policy": "typo"},
        {"mode": "bogus"},
        {"afterok": "missing"},
        {"afterany": ["a", "a"]},
        {"afterok": "test"},
        {"command": "not argv"},
        {"command": ["nonexistent-executable"]},
        {"gpus": True},
        {"gpus": 1, "exclusive": False},
        {"gpus": 0, "devices": ["a"]},
        {"command": []},
        {"mode": "continuous", "command": None},
        {"pre_dispatch": [-1]},
        {"transient_exit_codes": [0]},
        {"stop_signal": "SIGKILL"},
        {"grace_seconds": -1},
        {"profile": "unknown"},
    ],
)
def test_reject_unsafe_job_declarations(tmp_path, edits):
    lab = queue(tmp_path)
    with pytest.raises(ValueError):
        submit(lab, job("test") | edits)
    assert inspect(lab.engine)["jobs"] == []


@pytest.mark.parametrize("case", ["cycle", "missing", "unprobed", "bad_path", "empty", "unneeded"])
def test_reject_malformed_role_graph(tmp_path, case):
    lab = queue(tmp_path)
    spec = duo("test")
    roles = spec["roles"]
    if case == "cycle":
        roles["server"]["depends_on"] = ["client"]
    elif case == "missing":
        roles["client"]["depends_on"] = ["other"]
    elif case == "unprobed":
        del roles["server"]["ready"]
    elif case == "bad_path":
        roles["server"]["ready"].update(type="http", path="bad")
    elif case == "empty":
        roles["server"]["ready"]["timeout"] = 0
    else:
        del roles["client"]["depends_on"]
    with pytest.raises(ValueError):
        submit(lab, spec)


def test_standard_queue_needs_no_key_and_strict_cannot_downgrade(tmp_path, capsys):
    base = ["--home", tmp_path / "q"]
    host = write(tmp_path / "h.json", {"slots": 1})
    assert invoke(capsys, *base, "init", host)["data"]["public"] is None
    path = write(tmp_path / "s.json", job("local", "print('ok')"))
    assert invoke(capsys, *base, "submit", path)["data"]["state"] == "approved"
    data = invoke(capsys, *base, "tick")["data"]
    assert data["jobs"][0]["state"] == "done" and data["boundary"] == "tick"
    assert invoke(capsys, *base, "scheduler", "--until-idle")["data"]["boundary"] == "idle"
    signed = write(tmp_path / "strict.json", job("strict", policy="strict"))
    assert "public" in invoke(capsys, *base, "submit", signed, ok=False)["error"]["message"]
    lab = Lab(tmp_path)
    wrong = lab.prepare(policy="standard")
    with pytest.raises(ValueError, match="billable"):
        lab.engine.submit(wrong)


def test_signed_native_sha_preserves_selected_profile_no_secret_or_path_leak(tmp_path, monkeypatch):
    monkeypatch.setenv("PASSED", "blue")
    monkeypatch.setenv("PRIVATE", "red")
    profile = {
        "env": {"DECLARED": "literal"},
        "inherit": ["PASSED"],
        "path": str(Path(sys.executable).parent),
    }
    lab = Lab(tmp_path, host={"slots": 2, "profiles": {"cpu": profile}}, fake=process)
    code = """import os
assert os.environ["PASSED"]=="blue" and os.environ["DECLARED"]=="literal"
assert "PRIVATE" not in os.environ and "KEEL_SIGNING_KEY" not in os.environ
print("private values withheld")"""
    target = tmp_path / "task.py"
    target.write_text(code)
    path = submit(lab, job("review", profile="cpu", policy="strict", command=["python", "-u", target.name]))
    assert lab.view("review")["state"] == "pending"
    lab.approve("review")
    permit, _ = lab.engine._claim("review")
    with pytest.raises(ValueError, match="strict"):
        lab.engine.requeue("review")
    permit.lock.close()
    lab.engine.recover("review")
    monkeypatch.setenv("PASSED", "other")
    with pytest.raises(ValueError, match="drift"):
        lab.engine.step("review")
    monkeypatch.setenv("PASSED", "blue")
    target.write_text(code + "\n")
    with pytest.raises(ValueError, match="drift"):
        lab.engine.step("review")
    target.write_text(code)
    assert lab.engine.step("review") == "done"
    report = inspect(lab.engine, "review", deep=True)
    assert not report["issues"] and "blue" not in json.dumps(report)
    assert path.exists()


@pytest.mark.parametrize(
    "bad",
    [
        {"inherit": ["MASTER_PORT"]},
        {"env": {"CUDA_VISIBLE_DEVICES": "bad"}},
        {"env": {"LD_PRELOAD": "bad"}},
        {"env": {"KEEL_SIGNING_KEY": "bad"}},
        {"path": "."},
        {"resources": {"gpus": 1, "exclusive": False}},
        {"inherit": ["PATH"]},
    ],
)
def test_forbidden_environment_and_resource_profiles(tmp_path, bad):
    with pytest.raises(ValueError):
        queue(tmp_path, profiles={"unsafe": bad})


def test_batch_profile_is_bound_to_real_stage_launch(tmp_path):
    profile = dict(resources=dict(gpus=1, mib=5), env={"THREADS": "2"})
    lab = queue(tmp_path, profiles={"small": profile})
    lab.submit(stages={"task": stage(profile="small")}, count=1)
    p = claim(lab, "run")
    assert p.host["runtime_env"] == {"THREADS": "2"} and len(p.request["devices"]) == 1
    finish(lab, p)
    bad = lab.prepare("mixed", stages={"s": stage(profile="small", roles={"a": {"mib": 1}})})
    with pytest.raises(ValueError, match="roles"):
        lab.engine.submit(bad)


def test_isolation_is_not_a_releasable_reservation(tmp_path):
    lab = queue(tmp_path, backfill=1)
    lab.submit("held", count=1, stages={"s": stage(cost=COST, roles={"a": {"mib": 1, "devices": ["a"]}})})
    lab.fake.mode = "timeout"
    assert lab.engine.step("held") == "uncertain"
    lab.fake.mode = "ok"
    submit(lab, workload("big", "gang", priority=10))
    for key in ("one", "two", "three"):
        submit(lab, workload(key, "share"))
        grant = claim(lab, key)
        assert grant.request["devices"] != ["a"]
        finish(lab, grant)
    assert lab.view("held")["reserved"] == COST


def test_afterok_requires_material_parent_evidence_not_a_done_bit(tmp_path):
    lab = queue(tmp_path)
    submit(lab, job("fit"))
    assert lab.engine.step("fit") == "done"
    submit(lab, job("eval", afterok="fit", priority=9))
    task = lab.tasks("fit")[0]
    obj = lab.home / "objects" / task["sha"]
    data = obj.read_bytes()
    obj.write_bytes(data[:-1])
    submit(lab, job("other"))
    finish(lab, claim(lab, "other"))
    assert lab.engine._claim()[0] is None
    assert "artifact" in lab.view("eval")["blocked"]
    obj.write_bytes(data)
    permit = claim(lab, "eval")
    obj.write_bytes(b"torn")
    with pytest.raises(ValueError, match="artifact"):
        lab.engine._execute(permit)
    lab.engine.recover("eval")
    assert [r["job"] for r in lab.fake.calls] == ["fit", "other"]


def test_reconciliation_cannot_be_replaced_by_self_authorization(tmp_path):
    from keel.spec import load
    from keel.storage import meta
    from keel.codec import encode

    lab = queue(tmp_path)
    path = submit(lab, job("original", policy="strict"))
    write(path, job("original", policy="standard"))
    with lab.engine.transaction() as db:
        substitute = load(path, meta(db))
        db.execute("UPDATE jobs SET manifest=? WHERE id='original'", (encode(substitute.manifest),))
    with pytest.raises(ValueError, match="submission"):
        lab.engine.step("original")
    assert not lab.fake.calls and not lab.fake.probes


def test_targeted_launch_respects_aged_gang_in_a_shared_queue(tmp_path):
    lab = queue(tmp_path, backfill=1)
    submit(lab, workload("first", "share"))
    occupied = claim(lab, "first")
    submit(lab, workload("aged", "gang", priority=2))
    submit(lab, workload("backfill", "share"))
    finish(lab, claim(lab, "backfill"))
    submit(lab, workload("manual", "share"))
    try:
        assert lab.engine.step("manual") is None
    except BaseException:
        occupied.lock.close()
        raise
    finish(lab, occupied)
    finish(lab, claim(lab, "aged"))
    assert lab.engine.step("manual") == "done"


def test_drifted_gpu_config_cannot_authorize_a_probe(tmp_path):
    lab = queue(tmp_path)
    path = submit(lab, workload("drift", "pair"))
    path.write_bytes(path.read_bytes() + b" ")
    assert lab.engine.run() == "idle"
    assert not lab.fake.probes and not lab.fake.calls
    assert "invalid" in lab.view("drift")["blocked"]


def test_missing_sensor_during_reservation_never_authorizes_a_busy_card(tmp_path):
    lab = queue(tmp_path, backfill=1)
    submit(lab, workload("first", "pair"))
    occupied = claim(lab, "first")
    submit(lab, workload("next", "gang"))
    submit(lab, workload("other", "gang"))
    submit(lab, workload("cpu", "cpu"))
    finish(lab, claim(lab, "cpu"))
    lab.fake.sensor_error = True
    assert lab.engine.step("next") is None
    assert lab.engine._claim() == (None, "resources")
    lab.fake.sensor_error = False
    submit(lab, workload("manual", "share"))
    assert lab.engine.step("manual") is None
    finish(lab, occupied)
    finish(lab, claim(lab, "next"))


def test_completed_job_prerequisites_are_rechecked_during_deep_audit(tmp_path):
    lab = queue(tmp_path)
    submit(lab, job("a"))
    submit(lab, job("b", afterok="a"))
    assert lab.engine.run() == "idle"
    report = inspect(lab.engine, "b", deep=True)
    assert not report["issues"] and report["jobs"][0]["state"] == "done"
    obj = lab.home / "objects" / lab.tasks("a")[0]["sha"]
    obj.write_bytes(b"broken")
    assert "artifact" in inspect(lab.engine, "b", deep=True)["issues"][0]


def test_batch_template_without_gpu_request(tmp_path):
    lab = queue(tmp_path, profiles={"pure": {"resources": {"gpus": 0}}})
    lab.submit(count=1, stages={"s": stage(profile="pure")})
    assert lab.engine.step("run") == "done" and lab.fake.probes == 0


def test_ready_file_must_be_new_and_role_local(tmp_path):
    lab = queue(tmp_path)
    spec = duo("pair")
    for path in ("../another", "/existing", "."):
        spec["roles"]["server"]["ready"]["path"] = path
        with pytest.raises(ValueError, match="unsafe"):
            submit(lab, spec)


def test_skip_cascade_cannot_be_reopened_after_transitive_consumption(tmp_path):
    lab = Lab(tmp_path, fake=process)
    submit(lab, job("base", "raise SystemExit(18)"))
    submit(lab, job("skip", afterok="base"))
    submit(lab, job("consumer", "raise SystemExit(19)", afterany="skip"))
    assert lab.engine.run() == "idle"
    assert lab.view("consumer")["latest"]["execution"]["failed_role"] == "main"
    lab.engine.requeue("consumer")
    with pytest.raises(ValueError, match="consumed"):
        lab.engine.requeue("base")
    assert lab.view("base")["state"] == "failed"


def test_manual_grants_also_age_a_larger_gang(tmp_path):
    lab = queue(tmp_path, backfill=2)
    submit(lab, workload("big", "gang"))
    for name in ("a1", "a2", "a3"):
        submit(lab, workload(name, "share", priority=100))
    assert lab.engine.step("a1") == lab.engine.step("a2") == "done"
    assert lab.engine.step("a3") is None
    finish(lab, claim(lab, "big"))
    assert lab.engine.step("a3") == "done"


def test_queue_drift_in_last_admission_check_isolated_from_other_jobs(tmp_path, monkeypatch):
    lab = queue(tmp_path, slots=1)
    path = submit(lab, job("changed", priority=10))
    submit(lab, job("safe"))
    original = lab.engine._activate

    def swap(permit):
        if permit.context["job"] == "changed":
            path.write_bytes(path.read_bytes() + b" ")
        return original(permit)

    monkeypatch.setattr(lab.engine, "_activate", swap)
    assert lab.engine.run() == "idle"
    assert "invalid" in lab.view("changed")["blocked"]
    assert lab.view("changed")["counts"] == {"ready": 1}
    assert lab.view("safe")["state"] == "done"
    assert [r["job"] for r in lab.fake.calls] == ["safe"]


def test_service_recovers_lost_external_reservation_while_other_work_is_running(tmp_path):
    from threading import Event
    from tests.os_support import eventually

    lab = queue(tmp_path, slots=2)
    submit(lab, job("held"))
    submit(lab, job("abandoned"))
    started, release = Event(), Event()
    lost = None

    def slow(host, code, request, *args):
        if request["job"] == "held":
            started.set()
            assert release.wait(10)
        return lab.fake(host, code, request, *args)

    lab.engine.transport = slow
    with ThreadPoolExecutor(1) as pool:
        try:
            lost, _ = lab.engine._claim("abandoned")
            run = pool.submit(lab.engine.run, poll=0.02)
            assert started.wait(5)
            lost.lock.close()
            assert eventually(lambda: lab.view("abandoned")["state"] == "done", 3)
        finally:
            release.set()
            if lost:
                lost.lock.close()
        assert run.result() == "idle"
    assert lab.view("held")["state"] == "done"


@pytest.mark.parametrize("newer", ["identical", "busy", "low", "future", "error"])
def test_interleaved_sensor_publish_before_activation(tmp_path, newer):
    from copy import deepcopy
    from keel.resources import record_sample
    from keel.storage import active

    lab = queue(tmp_path)
    submit(lab, workload("A", "gang"))
    permit, _ = lab.engine._claim("A")

    def second_publisher(host, code, request, *args):
        older = lab.fake(host, code, request, *args)
        if request["kind"] != "probe":
            return older
        latest = deepcopy(older)
        if newer == "busy":
            latest["a"]["pids"] = [dict(pid=23, start="fixture/1", mib=10)]
        if newer == "low":
            latest["b"]["free"] = 1
        stamp = lab.clock.now + 1
        if newer != "future":
            lab.clock.now = stamp
        observation = (stamp, latest, None) if newer != "error" else (stamp, {}, "failure")
        with lab.engine.transaction() as db:
            record_sample(db, host, observation, active(db), stamp)
        return older

    lab.engine.transport = second_publisher
    if newer == "identical":
        assert lab.engine._execute(permit) == "done"
        assert len(lab.fake.calls) == 1
    else:
        assert lab.engine._execute(permit) == "ready"
        assert not lab.fake.calls
    assert all(card["seen"] == 1001 for card in inspect(lab.engine)["devices"])
