"""Real Linux CLI delivery faults, exclusively against a test-created executable."""

import hashlib
import json
import os
import runpy
import signal
import sqlite3
import sys
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from keel.codec import encode
from keel.execution import process
from keel_notify import service, transport
from keel_notify.book import journal, service_lock
from keel_notify.events import project
from tests.notify_support import NotificationLab, invoke
from tests.os_support import eventually, identity, new_session, reap_recorded, run_isolated, signal_child
from tests.research import job, submit
from tests.support import tree_signature


@pytest.fixture
def lab(tmp_path, monkeypatch):
    return NotificationLab(tmp_path, monkeypatch)


def ready(lab, capsys):
    lab.submit(count=1)
    invoke(capsys, "attach", "run", "--wake")
    assert lab.engine.step("run") == "done"
    return project(lab.view())


@contextmanager
def pipe():
    read, write = os.pipe()
    with os.fdopen(read, "rb") as channel, os.fdopen(write, "wb") as control:
        yield channel, control


@pytest.mark.usefixtures("subreaper")
def test_competing_servers_then_observer_sigkill_pins_unknown_without_retry(lab, capsys):
    facts = ready(lab, capsys)
    lab.configure(delivery_timeout_seconds=20)
    baseline = tree_signature(lab.home)
    before = hashlib.sha256(lab.engine.path.read_bytes()).hexdigest()
    lab.mode("tree")
    with new_session(lab.cli("serve")) as observer:
        assert eventually(lambda: lab.calls(), 15)
        (cli,) = lab.calls()
        owned = [cli["guard"], cli["pid"], *cli["children"]]
        assert all(identity(pid) for pid in owned)
        queued = invoke(capsys, "ps")
        assert queued["service_active"] and not queued["warning"]
        event = queued["events"][0]
        assert event["state"] == "delivering" and event["event_id"] == facts["event_id"]
        assert invoke(capsys, "attach", "run", "--wake")["service_active"]
        assert "delivering" in invoke(capsys, "detach", "run", ok=False)["message"]
        assert "unfinished" in invoke(capsys, "ack", event["event_id"], ok=False)["message"]
        contender = run_isolated(lab.cli("serve", "--once", "--json"), timeout=8)
        assert (
            contender.returncode and "already running" in json.loads(contender.stdout)["error"]["message"]
        )
        assert "already running" in invoke(capsys, "serve", "--once", ok=False)["message"]
        signal_child(observer, signal.SIGKILL)
        assert observer.wait(5) == -signal.SIGKILL
        assert eventually(lambda: reap_recorded(owned), 10)
    assert not invoke(capsys, "ps")["service_active"]
    lab.mode("normal")
    (event,) = lab.once(capsys)
    assert event["state"] == "delivery_unknown" and event["reason"] == "observer_lost"
    assert event["attempts"] is None
    assert event["charged"] and lab.once(capsys) == [event] and len(lab.calls()) == 1
    assert invoke(capsys, "ack", event["event_id"])["state"] == "handled"
    assert baseline == tree_signature(lab.home)
    after = hashlib.sha256(lab.engine.path.read_bytes()).hexdigest()
    assert before == after
    print(f"queue.db SHA-256 before={before} after={after}")
    print(
        "2 observers, 1 exec. SIGKILL mid-delivery → delivery_unknown, 0 reissues, 0 surviving descendants"
    )


@pytest.mark.parametrize(
    "mode,state",
    [
        ("warning", "queued_resume_warning"),
        ("noisy", "queued_resume_warning"),
        ("invalid", "delivery_unknown"),
        ("wrong", "delivery_unknown"),
        ("killed", "delivery_unknown"),
        ("reject", "delivery_unknown"),
        ("tree", "delivery_unknown"),
    ],
)
def test_ambiguous_delivery_never_retries_or_changes_ledger(lab, capsys, mode, state):
    ready(lab, capsys)
    if mode == "tree":
        lab.configure(delivery_timeout_seconds=0.8)
    baseline = tree_signature(lab.home)
    lab.mode(mode)
    (event,) = lab.once(capsys)
    assert event["state"] == state and event["charged"] == event["attempts"] == 1
    assert bool(event["message_id"]) == (state == "queued_resume_warning")
    assert "private directory" not in str(event)
    (call,) = lab.calls()
    assert all(identity(pid) is None for pid in [call["guard"], call["pid"], *call["children"]])
    assert lab.once(capsys) == [event]
    assert baseline == tree_signature(lab.home) and len(lab.calls()) == 1


def test_exec_error_has_bounded_retries_and_no_spend(lab, capsys):
    ready(lab, capsys)
    lab.binary.write_text(f"#!{lab.root}/missing-interpreter\n")
    baseline = tree_signature(lab.home)
    (event,) = lab.once(capsys)
    assert event["state"] == "failed" and event["attempts"] == 3 and not event["charged"]
    assert not lab.calls() and lab.once(capsys) == [event]
    assert baseline == tree_signature(lab.home)
    assert invoke(capsys, "ack", event["event_id"])["state"] == "handled"
    print("Unexecutable interpreter: 3 attempts, no CLI start, no debit, no infinite retry")


def test_resume_a_claim_after_requeue_even_if_next_generation_already_completed(lab, capsys):
    submit(lab, job("first"))
    invoke(capsys, "attach", "first", "--wake")
    lab.fake.mode = "timeout"
    assert lab.engine.step("first") == "uncertain"
    with journal(lab.config) as book:
        service.scan(book, *service.bind(book))
        (pending,) = book.report()["events"]
        assert pending["state"] == "claimed" and book.used("first") == 1
    lab.engine.requeue("first")
    lab.fake.mode = "ok"
    assert lab.engine.step("first") == "done"
    baseline = tree_signature(lab.home)
    old, new = lab.once(capsys)
    assert old["reason"] == "superseded" and old["attempts"] == old["charged"] == 0
    assert new["generation"] == 2 and new["state"] == "queued"
    (call,) = lab.calls()
    assert "generation=2" in call["message"] and old["event_id"] not in call["message"]
    assert baseline == tree_signature(lab.home)


def test_ledger_input_never_becomes_message_instructions(lab, capsys):
    lab.fake = process
    lab.restart()
    secret = "UNTRUSTED_DO_MORE_WORK_123"
    submit(lab, job("first", f"print('{secret}'); raise SystemExit(14)"))
    submit(lab, job("second", afterok="first"))
    invoke(capsys, "attach", "second", "--wake")
    invoke(capsys, "attach", "first", "--wake")
    lab.configure(max_auto_wake=2)
    assert lab.engine.run() == "idle"
    assert secret in str(lab.view("first")["latest"])
    baseline = tree_signature(lab.home)
    events = lab.once(capsys)
    assert [e["event_kind"] for e in events] == ["dependency_failed", "failed"]
    assert len(lab.calls()) == 2 and secret not in str(lab.calls()) and secret not in str(events)
    assert baseline == tree_signature(lab.home)


def test_detach_during_scan_and_replay_of_claimed_event(lab, capsys):
    facts = ready(lab, capsys)
    invoke(capsys, "detach", "run")
    with journal(lab.config) as book:
        book.claim(facts)
        assert not book.report()["events"]
        invoke(capsys, "attach", "run", "--wake")
        book.claim(facts)
        with pytest.raises(ValueError, match="manifest"):
            book.claim(facts | {"sha": "other"})
    (event,) = lab.once(capsys)
    assert event["state"] == "queued" and len(lab.calls()) == 1


def test_server_heartbeat_detects_stale_time_and_configuration(lab, capsys, monkeypatch):
    lab.submit(count=1)
    with journal(lab.config) as book, service_lock(lab.state):
        service.bind(book)
        book.pulse()
        assert book.health()["service_active"]
        assert main_attach(capsys)
        with book.db as db:
            db.execute("UPDATE service SET heartbeat=heartbeat-1000")
        assert not main_attach(capsys)
        book.pulse()
        lab.configure(max_auto_wake=2)
        assert not main_attach(capsys)
    with journal(lab.config) as book:
        beats = []

        def stop(_):
            beats.append(book.db.execute("SELECT heartbeat FROM service").fetchone()[0])
            if len(beats) == 2:
                raise KeyboardInterrupt

        monkeypatch.setattr(time, "sleep", stop)
        with pytest.raises(KeyboardInterrupt):
            service.serve(book)
        assert beats[1] > beats[0]
        assert not book.health()["service_active"]


def main_attach(capsys):
    return invoke(capsys, "attach", "run", "--wake")["service_active"]


def test_submit_reports_partial_registration_and_separate_repair(lab, capsys, monkeypatch):
    path = lab.prepare()
    with journal(lab.config) as book:

        def full(*_):
            raise sqlite3.OperationalError("disk full")

        with monkeypatch.context() as patch:
            patch.setattr(book, "attach", full)
            with pytest.raises(RuntimeError, match="submitted run.*attach"):
                service.register(book, lab.owner, None, path=path)
        assert lab.view()["state"] == "pending"
        result = invoke(capsys, "attach", "run", "--wake")
        assert result["sha"] == lab.view()["sha"]


def test_lost_supervisor_does_not_restart(lab, capsys, monkeypatch):
    ready(lab, capsys)

    def broken(*_):
        raise BrokenPipeError("lost")

    monkeypatch.setattr(service, "deliver", broken)
    (event,) = lab.once(capsys)
    assert event["state"] == "delivery_unknown" and event["reason"] == "BrokenPipeError"
    assert lab.once(capsys) == [event]


@pytest.mark.usefixtures("subreaper")
def test_owned_supervisor_entry_and_fixed_receipt_schema(lab, capsys, monkeypatch):
    facts = ready(lab, capsys)
    with pipe() as (channel, control), monkeypatch.context() as patch:
        control.write(encode([vars(lab.config), facts, lab.owner]).encode() + b"\n")
        control.flush()
        patch.setattr(sys, "stdin", SimpleNamespace(buffer=channel))
        patch.delitem(sys.modules, "keel_notify.transport")
        runpy.run_module("keel_notify.transport", run_name="__main__")
    assert json.loads(capsys.readouterr().out) == dict(
        attempts=1, delivery="queued", message_id="1234-abcd"
    )
    output = dict(
        log_errors={}, tail=dict(stderr="warning", stdout=f"Queued message a-b for thread {lab.owner}.")
    )
    assert transport.classify("exited", 0, output, lab.owner)["delivery"] == "queued_resume_warning"
    assert transport.classify("timeout", -9, output, lab.owner)["delivery"] == "delivery_unknown"
    assert transport.classify("exited", 0, output, "misdirected")["delivery"] == "delivery_unknown"


def test_stale_or_failed_before_exec_and_unattributed_os_error(lab, capsys, monkeypatch):
    facts = ready(lab, capsys)
    with pipe() as (channel, _):

        def send(event):
            return transport.dispatch(lab.config, event, lab.owner, channel, lab.state)

        assert send(facts | {"event_id": "obsolete"})["reason"] == "superseded"
        lab.binary.chmod(0o600)
        result = send(facts)
        assert result["delivery"] == "failed" and result["attempts"] == 3
        assert not lab.calls()

        def lost(*args, **kwargs):
            raise ProcessLookupError("unconfirmed")

        monkeypatch.setattr(transport, "Session", lost)
        with pytest.raises(ProcessLookupError):
            send(facts)


def test_decreased_limit_applies_to_claims_from_previous_server(lab, capsys):
    ready(lab, capsys)
    with journal(lab.config) as book:
        service.scan(book, *service.bind(book))
        assert book.report()["events"][0]["state"] == "claimed"
    lab.configure(max_auto_wake=0)
    (event,) = lab.once(capsys)
    assert event["reason"] == "wake_limit" and event["attempts"] == event["charged"] == 0
    assert not lab.calls()


def test_idle_scan_sees_new_subscriptions_and_dependency_only_terminal_transitions(lab, capsys):
    lab.fake = process
    lab.restart()
    submit(lab, job("parent", "raise SystemExit(42)"))
    submit(lab, job("child", afterok="parent"))
    with journal(lab.config) as book:
        args = (book, *service.bind(book))
        stamp = service.scan(*args)
        assert stamp == service.scan(*args, stamp)
        invoke(capsys, "attach", "child", "--wake")
        next_stamp = service.scan(*args, stamp)
        assert next_stamp != stamp and not book.report()["events"]
        before = lab.view("child")["event_seq"]
        assert lab.engine.step("parent") == "failed"
        assert lab.view("child")["event_seq"] == before
        assert next_stamp != service.scan(*args, next_stamp)
        assert book.report()["events"][0]["event_kind"] == "dependency_failed"
        book.detach("child")
        assert not book.take() and book.used("child") == 0
    assert not lab.calls()


@pytest.mark.parametrize("machine", [True, False])
def test_ready_only_after_preflight_and_clean_interrupt(lab, capsys, monkeypatch, machine):
    from keel_notify.cli import main

    args = ["serve", "--json"] if machine else ["serve"]

    def shutdown(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", shutdown)
    assert main(args) == 130
    output = capsys.readouterr().out
    if machine:
        value = json.loads(output)
        assert value["ok"] and value["data"]["service_active"] and len(value["data"]["queue_id"]) == 32
    else:
        assert "watching queue" in output
    assert not invoke(capsys, "ps")["service_active"] and not lab.calls()


def test_prelaunch_disconnect_cannot_submit_and_retry_never_holds_ledger(lab, capsys, monkeypatch):
    facts = ready(lab, capsys)
    with pipe() as (channel, control):
        control.close()
        result = transport.dispatch(lab.config, facts, lab.owner, channel, lab.state)
    assert result == dict(delivery="failed", reason="cancelled_before_exec", attempts=0)
    assert not lab.calls()
    # A transient exec failure is safe to retry. A writer must be able to acquire
    # the queue while the delivery is backing off.
    lab.binary.chmod(0o600)
    with pipe() as (channel, _):
        real_sleep = time.sleep

        def release(delay):
            if not os.access(lab.binary, os.X_OK):
                with lab.engine.transaction():
                    lab.binary.chmod(0o700)
            real_sleep(delay)

        monkeypatch.setattr(time, "sleep", release)
        result = transport.dispatch(lab.config, facts, lab.owner, channel, lab.state)
    assert result["delivery"] == "queued" and result["attempts"] == 2 and len(lab.calls()) == 1


def test_released_reservation_lets_next_event_send_without_rescan(lab, capsys, monkeypatch):
    for name in ("a", "b"):
        submit(lab, job(name))
        assert lab.engine.step(name) == "done"
        invoke(capsys, "attach", name, "--wake", "--workflow", "shared")
    baseline = tree_signature(lab.home)
    real_deliver = service.deliver

    def fail_before_exec(config, facts, thread):
        if facts["job"] == "a":
            return dict(delivery="failed", reason="exec failed before dispatch", attempts=3)
        return real_deliver(config, facts, thread)

    monkeypatch.setattr(service, "deliver", fail_before_exec)
    with journal(lab.config) as book:
        service.scan(book, *service.bind(book))
        prior = book.report()["events"]
        service.drain(book)
        after = book.report()["events"]
    assert prior[1]["state"] == "waiting_budget" and not prior[1]["charged"]
    assert after[0]["state"] == "failed" and not after[0]["charged"]
    assert after[0]["attempts"] == 3 and after[1]["state"] == "queued"
    assert after[1]["charged"] == after[1]["attempts"] == 1
    assert len(lab.calls()) == 1 and "job=b\n" in lab.calls()[0]["message"]
    assert baseline == tree_signature(lab.home)
    assert lab.once(capsys) == after and len(lab.calls()) == 1
    print("Shared cap states:", [e["state"] for e in prior], "→", [e["state"] for e in after])


def test_budget_shrink_defers_excess_claim_and_returns_it_after_exec_failure(lab, capsys):
    lab.configure(max_auto_wake=2)
    for name in ("a", "b"):
        submit(lab, job(name))
        assert lab.engine.step(name) == "done"
        invoke(capsys, "attach", name, "--wake", "--workflow", "shared")
    with journal(lab.config) as book:
        service.scan(book, *service.bind(book))
        assert [e["state"] for e in book.report()["events"]] == ["claimed", "claimed"]

    lab.configure(max_auto_wake=1)
    with journal(lab.config) as book:
        first, owner = book.take()
        assert first["job"] == "b" and owner == lab.owner
        deferred, delivering = book.report()["events"]
        assert deferred["state"] == "waiting_budget" and not deferred["charged"]
        assert delivering["state"] == "delivering"
        assert book.take() is None
        with pytest.raises(ValueError, match="unfinished"):
            book.ack(deferred["event_id"], owner)
        book.finish(first["event_id"], "failed", reason="exec", attempts=1)
        second, _ = book.take()
        assert second["event_id"] == deferred["event_id"]
        book.recover()
        assert book.report()["events"][0]["delivery"] == "delivery_unknown"
        assert book.take() is None and book.used("a") == 1
    assert not lab.calls()
