import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock

import pytest

from keel.codec import decode, keygen
from keel.views import inspect
from tests.support import ACTUAL, COST, Fake, Lab, rejection, response


class BlockingProvider(Fake):
    """Per-operation release events let the controller change under real load."""

    def __init__(self):
        super().__init__()
        self.arrival_lock = Lock()
        self.started = [Event() for _ in range(8)]
        self.release = [Event() for _ in range(8)]
        self.finished = [Event() for _ in range(8)]
        self.arrivals = 0

    def __call__(self, *args, **kwargs):
        with self.arrival_lock:
            index = self.arrivals
            self.arrivals += 1
            self.started[index].set()
        assert self.release[index].wait(15)
        result = super().__call__(*args, **kwargs)
        self.finished[index].set()
        return result


def test_live_scale_up_down_and_drain_without_losing_the_batch(tmp_path):
    fake = BlockingProvider()
    lab = Lab(tmp_path, fake=fake)
    lab.submit()
    controller = lab.restart()
    controller.control("run", workers=1, stage="decide")
    with ThreadPoolExecutor(max_workers=1) as pool:
        run = pool.submit(lab.restart().run, "run", poll=0.01)
        try:
            assert fake.started[0].wait(8)
            assert fake.arrivals == 1
            controller.control("run", workers=4, stage="decide")
            assert fake.started[3].wait(8)
            assert lab.view()["reserved"] == {"input": 40, "output": 20}
            controller.control("run", workers=1, stage="decide")
            for index in (1, 3, 2):
                fake.release[index].set()
                assert fake.finished[index].wait(8)
            assert not fake.started[4].wait(0.15)
            controller.control("run", drain=True)
            fake.release[0].set()
            assert run.result(timeout=8) == "drain"
        finally:
            for release in fake.release:
                release.set()
    assert fake.arrivals == 4
    paused = lab.view()
    assert paused["counts"] == {"done": 4, "ready": 4}
    assert paused["state"] == "paused"
    lab.clock.now += 15
    controller.control("run", drain=False)
    assert controller.run("run") == "idle"
    assert lab.view()["started"] == paused["started"]
    assert lab.view()["counts"] == {"done": 8}
    assert list(fake.charges.values()) == [1] * 8


@pytest.mark.parametrize("field,value", [("input", 9), ("output", 4), ("seconds", 0)])
def test_reservation_and_approved_headroom_are_distinct(tmp_path, field, value):
    lab = Lab(tmp_path)
    lab.submit()
    lab.engine.control("run", limits={field: value})
    assert lab.engine.step("run") is None
    assert lab.view()["started"] is None
    assert not lab.fake.calls
    lab.engine.control("run", limits={field: value + 1})
    assert lab.engine.step("run") == "done"
    lab.clock.now += 1
    assert lab.engine.step("run") is None
    assert len(lab.fake.calls) == 1


@pytest.mark.parametrize("field", ["input", "output", "seconds"])
def test_change_while_issued_applies_at_next_boundary_and_keeps_epoch(tmp_path, field):
    lab = Lab(tmp_path)
    lab.submit()
    granted, _ = lab.engine._claim("run", None)
    epoch = lab.clock.now
    lab.clock.now += 1
    lab.engine.control("run", limits={field: 1})
    assert lab.restart().step("run") is None
    assert lab.engine._execute(granted) == "done"
    assert lab.view()["spent"] == ACTUAL
    assert lab.view()["started"] == epoch
    assert lab.engine.step("run") is None
    lab.engine.control("run", limits={field: 100})
    assert lab.engine.step("run") == "done"
    assert lab.view()["started"] == epoch


def test_unknown_budget_is_held_against_other_workers(tmp_path):
    lab = Lab(tmp_path)
    lab.submit()
    lab.engine.control("run", limits=COST)
    lab.fake.mode = "timeout"
    assert lab.engine.step("run") == "uncertain"
    assert lab.view()["reserved"] == COST
    assert lab.restart().step("run") is None
    assert len(lab.fake.charges) == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(limits={"input": 10001}),
        dict(limits={"seconds": 1001}),
        dict(workers=5, stage="decide"),
        dict(limits={"output": -1}),
        dict(limits={"model": 123}),
        dict(limits={"input": True}),
        dict(workers=1, stage="bad"),
        dict(workers=1),
        dict(drain="false"),
    ],
)
def test_illegal_control_rolls_back_as_a_unit(tmp_path, kwargs):
    lab = Lab(tmp_path)
    lab.submit()
    old = lab.view()["control"]
    with pytest.raises(ValueError):
        lab.engine.control("run", **kwargs)
    assert lab.view()["control"] == old


def test_two_operators_update_disjoint_settings_without_lost_update(tmp_path):
    lab = Lab(tmp_path)
    lab.submit()
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [
            pool.submit(lab.engine.control, "run", **change)
            for change in (
                {"limits": {"input": 79}},
                {"limits": {"seconds": 99}},
                {"stage": "decide", "workers": 2},
            )
        ]
        for future in futures:
            future.result()
    control = lab.view()["control"]
    assert control["limits"] == {"input": 79, "output": 5000, "seconds": 99}
    assert control["workers"]["decide"] == 2


def test_429_is_global_persistent_and_exhaustible(tmp_path):
    lab = Lab(tmp_path)
    lab.submit()
    lab.fake.mode = "429"
    for index, wait in enumerate([3, 7]):
        assert lab.restart().step("run") == "ready"
        assert lab.view()["cooldown"] == lab.clock.now + wait
        lab.clock.now += wait - 1
        assert lab.restart().step("run") is None
        assert len(lab.fake.calls) == index + 1
        lab.clock.now += 1
    assert lab.engine.step("run") == "failed"
    assert len({call["key"] for call in lab.fake.calls}) == 1
    assert len({call["token"] for call in lab.fake.calls}) == 3
    assert not lab.fake.charges
    lab.fake.mode = "ok"
    lab.restart().run("run")
    assert lab.view()["counts"] == {"done": 7, "failed": 1}
    assert len(lab.fake.charges) == 7
    assert not lab.fake.charges[lab.fake.calls[0]["key"]]


@pytest.mark.parametrize(
    "bad",
    [
        {"admitted": 0},
        {"admitted": True},
        {"proof": ""},
        {"proof": None},
        {"key": "other"},
        {"status": 429.0},
        {"status": "429"},
        {"usage": ACTUAL},
        {"message": "quota exceeded"},
        {"tool": {}},
        {"data": "partial"},
        {"response": "truncated"},
        {"proof": []},
    ],
)
def test_ambiguous_rejections_are_quarantined(tmp_path, bad):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    calls = []

    def maybe_billed(node, code, request, *args):
        calls.append(request["key"])
        return rejection(request) | bad

    lab.engine.transport = maybe_billed
    assert lab.engine.step("run") == "uncertain"
    assert lab.view()["cooldown"] == 0
    assert lab.view()["reserved"] == COST
    assert lab.restart().step("run") is None
    assert len(calls) == 1


@pytest.mark.parametrize("mode", ["timeout", "partial", "ambiguous", "drift"])
def test_resolution_requires_key_token_and_matching_receipt(tmp_path, mode):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    lab.fake.mode = mode
    assert lab.engine.step("run") == "uncertain"
    ctx = lab.view()["open"][0]
    badkey = tmp_path / "other"
    keygen(badkey)
    proof = lab.evidence(ctx, response(ctx))
    with pytest.raises(ValueError):
        lab.engine.resolve("run", badkey, proof, "succeeded")
    for bad in [dict(key="unknown"), dict(contract="other/v1"), dict(usage={"input": -2, "output": 0})]:
        with pytest.raises(ValueError):
            lab.engine.resolve("run", lab.key, lab.evidence(ctx, response(ctx, **bad)), "succeeded")
    proof = lab.evidence(ctx, response(ctx))
    lab.engine.resolve("run", lab.key, proof, "succeeded")
    with pytest.raises(ValueError):
        lab.engine.resolve("run", lab.key, proof, "succeeded")
    assert lab.restart().step("run") is None
    assert list(lab.fake.charges.values()) == [1]
    assert lab.view()["spent"] == ACTUAL
    assert lab.view()["reserved"] == {"input": 0, "output": 0}
    assert not inspect(lab.engine, "run", deep=True)["issues"]


def test_unconfirmed_absence_is_not_a_retry(tmp_path):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    permit, _ = lab.engine._claim("run", None)
    lab.engine._activate(permit)
    permit.lock.close()
    lab.engine.recover("run")
    assert lab.view()["state"] == "uncertain"
    ctx = permit.context
    empty = lab.evidence(ctx, rejection(ctx))
    empty.write_text(json.dumps({"token": ctx["token"], "proof": "", "response": rejection(ctx)}))
    with pytest.raises(ValueError):
        lab.engine.resolve("run", lab.key, empty, "requeue")
    assert lab.engine.step("run") is None
    lab.engine.resolve("run", lab.key, lab.evidence(ctx, rejection(ctx)), "requeue")
    lab.clock.now += 3
    assert lab.engine.step("run") == "done"
    assert len(lab.fake.charges) == 1
    new = decode(lab.tasks()[0]["context"])
    assert new["key"] == ctx["key"] and new["token"] != ctx["token"]


def test_signed_online_extension_does_not_fork_the_ledger_or_unlock_unapproved_stages(tmp_path):
    from tests.support import stage

    lab = Lab(tmp_path)
    lab.submit(
        count=3,
        approved=False,
        limits=dict(input=10, output=5, seconds=2),
        stages={"decide": stage(cost=COST, workers=1), "later": stage(needs={"decide": "value/v1"})},
    )
    lab.approve(name="decide")
    assert lab.engine.step("run") == "done"
    first = lab.tasks()[0]
    epoch = lab.view()["started"]
    lab.clock.now += 3
    assert lab.engine.run("run") == "wall clock"
    changes = dict(limits=dict(input=50, output=25, seconds=100), stage="decide", workers=4)
    bad_key = tmp_path / "wrong-key"
    keygen(bad_key)
    for auth in [
        {},
        {"sha": lab.shas["run"]},
        {"key": lab.key},
        {"key": bad_key, "sha": lab.shas["run"]},
        {"key": lab.key, "sha": "0" * 64},
    ]:
        with pytest.raises(ValueError):
            lab.engine.control("run", **changes, **auth)
    lab.engine.control("run", **changes, key=lab.key, sha=lab.shas["run"])
    lab.restart().run("run")
    status = lab.view()
    assert status["started"] == epoch and status["sha"] == lab.shas["run"]
    assert status["counts"] == {"done": 3, "ready": 3}
    assert lab.tasks()[0] == first and len(lab.fake.charges) == 3
    assert status["caps"]["limits"] == changes["limits"]
    assert status["caps"]["workers"] == {"decide": 4, "later": 4}
    assert not status["stages"]["later"]["approved"]
    with pytest.raises(ValueError, match="pending"):
        lab.engine.run("run", "later")
    with lab.engine.transaction() as db:
        caps = status["caps"]
        caps["limits"]["input"] += 1
        db.execute("UPDATE jobs SET caps=?", (json.dumps(caps),))
    with pytest.raises(ValueError, match="signature"):
        lab.engine.run("run")


def test_foreground_wait_rechecks_after_limit_change(tmp_path, monkeypatch):
    lab = Lab(tmp_path)
    lab.submit(count=2)
    lab.engine.control("run", limits={"input": 0})
    polls = []

    def on_boundary(_interval):
        assert not polls
        polls.append(lab.view()["counts"])
        lab.engine.control("run", limits={"input": 30})

    monkeypatch.setattr("keel.engine.time.sleep", on_boundary)
    assert lab.engine.run("run", wait_for_capacity=True) == "idle"
    assert polls == [{"ready": 2}]
    assert lab.view()["counts"] == {"done": 2}


def test_foreground_wait_respects_drain_at_next_boundary(tmp_path, monkeypatch):
    lab = Lab(tmp_path)
    lab.submit(count=2)
    lab.engine.control("run", workers=0, stage="decide")
    monkeypatch.setattr("keel.engine.time.sleep", lambda _: lab.engine.control("run", drain=True))
    assert lab.engine.run("run", wait_for_capacity=True) == "drain"
    assert not lab.fake.calls


def test_automatic_retry_uses_same_logical_key_after_global_cooldown(tmp_path, monkeypatch):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    lab.fake.mode = "429"

    def advance(interval):
        lab.clock.now += interval
        lab.fake.mode = "ok"

    monkeypatch.setattr("keel.engine.time.sleep", advance)
    assert lab.engine.run("run") == "idle"
    assert lab.clock.now == 1003
    assert lab.view()["counts"] == {"done": 1}
    a, b = lab.fake.calls
    assert a["key"] == b["key"] and a["token"] != b["token"]


@pytest.mark.parametrize("field", ["input", "output"])
def test_unexpected_invoice_freezes_dispatch_until_the_same_receipt_is_reconciled(tmp_path, field):
    lab = Lab(tmp_path)
    lab.submit(count=2)
    actual = ACTUAL | {field: COST[field] + 11}

    def excess(*args):
        return lab.fake(*args) | {"usage": actual}

    lab.engine.transport = excess
    assert lab.engine.step("run") == "uncertain"
    status = lab.view()
    assert status["blocked"] == status["stages"]["decide"]["blocked"] == "billing overrun"
    assert status["reserved"] == COST | {field: actual[field]}
    assert "exceeds reservation" in status["alerts"][0]
    assert lab.restart().run("run") == "billing overrun"
    assert len(lab.fake.charges) == len(lab.fake.calls) == 1
    ctx = status["open"][0]
    assert ctx["launched"]
    receipt = lab.engine.receipt(ctx["token"])["response"]
    for false_reply in (rejection(ctx), response(ctx), receipt | {"data": {"changed": True}}):
        with pytest.raises(ValueError, match="cannot contradict"):
            lab.engine.resolve("run", lab.key, lab.evidence(ctx, false_reply), "succeeded")
    assert lab.view()["state"] == "uncertain"
    lab.engine.resolve("run", lab.key, lab.evidence(ctx, receipt), "succeeded")
    assert lab.view()["spent"] == actual
    assert lab.restart().step("run") == "done"
    assert list(lab.fake.charges.values()) == [1, 1]
    assert not inspect(lab.engine, "run", deep=True)["issues"]


@pytest.mark.parametrize("mode", ["ok", "429", "timeout"])
def test_audit_covers_both_original_provider_receipts_and_signed_reconciliation(tmp_path, mode):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    lab.fake.mode = mode
    lab.engine.step("run")
    token = lab.tasks()[0]["token"]
    if mode == "timeout":
        ctx = lab.view()["open"][0]
        lab.engine.resolve("run", lab.key, lab.evidence(ctx, response(ctx)), "succeeded")
    assert not inspect(lab.engine, "run", deep=True)["issues"]
    if mode != "timeout":
        (lab.home / "receipts" / token).write_bytes(b'{"sha":')
    else:
        with lab.engine.transaction() as db:
            details = decode(db.execute("SELECT detail FROM events WHERE event='done'").fetchone()[0])
            details["resolution"]["proof"] = "forged"
            db.execute("DROP TRIGGER no_edit")  # simulate damage outside the normal append-only writer
            db.execute("UPDATE events SET detail=? WHERE event='done'", (json.dumps(details),))
    issues = inspect(lab.engine, "run", deep=True)["issues"]
    assert any(token in text for text in issues)
    assert not lab.engine.recover("run")["recovered"]
    assert len(lab.fake.calls) == 1


def test_wait_does_not_require_an_extension_once_the_signed_work_is_complete(tmp_path, monkeypatch):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    assert lab.engine.step("run") == "done"
    lab.clock.now += 2000
    monkeypatch.setattr("keel.engine.time.sleep", lambda _: pytest.fail("waited on completed work"))
    assert lab.restart().run("run", wait_for_capacity=True) == "idle"
    assert lab.view()["blocked"] is None
    assert len(lab.fake.calls) == 1


@pytest.mark.parametrize("field", ["input", "output"])
def test_controllers_racing_for_the_last_billable_slot(tmp_path, field):
    from keel.engine import Engine

    lab = Lab(tmp_path)
    lab.submit()
    lab.engine.control("run", limits={field: 2 * COST[field] - 1})

    def contender(_):
        other = Engine(lab.home, clock=lab.clock, transport=lab.fake)
        return other._claim("run", None)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(contender, range(4)))
    winners = [permit for permit, _ in results if permit]
    assert len(winners) == 1 and [reason for _, reason in results if reason] == ["budget"] * 3
    assert lab.view()["reserved"] == COST and not lab.fake.calls
    assert lab.engine._execute(winners[0]) == "done"
    assert lab.view()["spent"] == ACTUAL
    assert list(lab.fake.charges.values()) == [1]
