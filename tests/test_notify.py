"""Notification contracts, ownership, accounting and isolation at the public CLI."""

import runpy
import sys
import uuid

import pytest

from keel_notify.book import journal
from keel_notify.cli import main
from tests.notify_support import NotificationLab, invoke
from tests.research import job, submit
from tests.support import response, tree_signature, write


@pytest.fixture
def lab(tmp_path, monkeypatch):
    return NotificationLab(tmp_path, monkeypatch)


def test_submit_offline_warning_then_queued_and_handled(lab, capsys, monkeypatch):
    jobfile = lab.prepare(count=1)
    monkeypatch.setenv("KEEL_SIGNING_KEY", str(lab.key))
    monkeypatch.setenv("OPENAI_API_KEY", "never-export")
    first = invoke(capsys, "submit", jobfile, "--wake")
    assert not first["service_active"] and "serve" in first["warning"]
    assert first["state"] == "pending" and first["thread"] == lab.owner
    assert lab.once(capsys) == [] and lab.calls() == []
    assert lab.view()["state"] == "pending"
    assert main(["attach", "run", "--wake"]) == 0
    assert "WARNING" in capsys.readouterr().out
    lab.engine.approve("run", lab.key, first["sha"])
    assert lab.engine.step("run") == "done"
    baseline = tree_signature(lab.home)
    (event,) = lab.once(capsys)
    assert event["state"] == "queued" and event["message_id"] == "1234-abcd"
    assert event["charged"] == event["attempts"] == 1
    event_id = event["event_id"]
    (call,) = lab.calls()
    assert call["thread"] == lab.owner
    assert set(call["env"]).isdisjoint({"CODEX_THREAD_ID", "OPENAI_API_KEY", "KEEL_SIGNING_KEY"})
    assert f"keel-notify ack {event_id} --json" in call["message"]
    assert "不授予新权限" in call["message"] and "event_kind=done" in call["message"]
    assert main(["ps"]) == 0
    screen = capsys.readouterr().out
    assert event_id in screen and "1/1" in screen and "queued" in screen
    with monkeypatch.context() as patch:
        patch.setenv("CODEX_THREAD_ID", str(uuid.uuid4()))
        assert "owner" in invoke(capsys, "attach", "run", "--wake", ok=False)["message"]
        assert "owned" in invoke(capsys, "ack", event_id, ok=False)["message"]
    assert invoke(capsys, "ack", event_id) == dict(event_id=event_id, state="handled")
    handled = invoke(capsys, "ps")["events"][0]
    assert handled["state"] == "handled" and handled["delivery"] == "queued"
    assert main(["ack", event_id]) == 0 and "handled" in capsys.readouterr().out
    assert lab.once(capsys) == [handled] and len(lab.calls()) == 1
    assert baseline == tree_signature(lab.home)
    print("submit → pending → signed → queued → owner ack. One fake CLI, unchanged ledger tree")


def test_observe_existing_and_manual_detach(lab, capsys, monkeypatch):
    lab.submit(count=1)
    monkeypatch.delenv("CODEX_THREAD_ID")
    monkeypatch.delenv("KEEL_NOTIFY_CONFIG")
    args = ("attach", "run", "--wake")
    assert "CONFIG" in invoke(capsys, *args, ok=False)["message"]
    args += ("--config", lab.file)
    assert "owner" in invoke(capsys, *args, ok=False)["message"]
    for bad in ("--last", "not-uuid", lab.owner + "\n", "ABCDEFAB-0011-4011-8811-ABCDEFABCDEF"):
        assert not main([*map(str, args), "--thread", bad]) == 0
        assert "keel-notify" in capsys.readouterr().err
    result = invoke(capsys, *args, "--thread", lab.owner)
    assert result["watching"] and not result["service_active"]
    monkeypatch.setenv("KEEL_NOTIFY_CONFIG", str(lab.file))
    assert main(["detach", "run"]) == 0
    assert "detached" in capsys.readouterr().out
    assert lab.engine.step("run") == "done"
    assert lab.once(capsys) == [] and lab.calls() == []
    invoke(capsys, *args, "--thread", lab.owner)
    assert lab.once(capsys)[0]["state"] == "queued"
    invoke(capsys, "detach", "run")
    invoke(capsys, *args, "--thread", lab.owner)
    assert len(lab.once(capsys)) == len(lab.calls()) == 1


def test_uncertain_mid_batch_not_repeated_or_confused_with_job_completion(lab, capsys):
    lab.submit(count=3)
    invoke(capsys, "attach", "run", "--wake")
    permits = [lab.engine._claim("run")[0] for _ in range(3)]
    lab.fake.mode = "timeout"
    assert lab.engine._execute(permits[0]) == "uncertain"
    assert lab.view()["state"] == "running"
    before = tree_signature(lab.home)
    (event,) = lab.once(capsys)
    assert event["event_kind"] == "uncertain" and event["uncertain_count"] == 1
    assert before == tree_signature(lab.home)
    assert lab.engine._execute(permits[1]) == "uncertain"
    assert lab.view()["uncertain_count"] == 2
    assert lab.once(capsys) == [event]
    assert lab.engine._execute(permits[2]) == "uncertain"
    for ctx in lab.view()["open"]:
        lab.engine.resolve("run", lab.key, lab.evidence(ctx, response(ctx)), "succeeded")
    first, second = lab.once(capsys)
    assert event == first and second["event_kind"] == "done"
    assert second["reason"] == "wake_limit" and second["charged"] == 0
    assert len(lab.calls()) == 1
    assert "uncertain_count=1" in lab.calls()[0]["message"]
    assert sum(lab.fake.charges.values()) == 3
    print("1 → 2 → 3 held attempts, 1 early alert. Resolution did not spend a second wake")


def test_same_chain_budget_survives_failure_requeue_and_explicit_workflow(lab, capsys):
    for name in ("root", "next"):
        submit(lab, job(name))
        invoke(capsys, "attach", name, "--wake", "--workflow", "study")
    lab.fake.mode = "timeout"
    for name in ("root", "next"):
        assert lab.engine.step(name) == "uncertain"
    lab.once(capsys)
    lab.engine.requeue("root")
    lab.fake.mode = "ok"
    assert lab.engine.step("root") == "done"
    events = lab.once(capsys)
    assert [(e["job"], e["generation"], e["reason"]) for e in events] == [
        ("root", 1, None),
        ("next", 1, "wake_limit"),
        ("root", 2, "wake_limit"),
    ]
    assert len(lab.calls()) == 1


def test_diamond_roots_and_siblings_share_ceiling(lab, capsys):
    for spec in [
        job("r"),
        job("a", afterok="r"),
        job("b", afterok="r"),
        job("q"),
        job("joined", afterany=["a", "b", "q"]),
    ]:
        submit(lab, spec)
    for name in ("joined", "r", "a", "b", "q"):
        invoke(capsys, "attach", name, "--wake")
    assert lab.engine.run() == "idle"
    events = lab.once(capsys)
    assert len(events) == 5 and events[0]["job"] == "joined"
    assert all(e["reason"] == "wake_limit" for e in events[1:])
    assert len(lab.calls()) == 1


def test_configurable_ceiling_and_immutable_owner(lab, capsys):
    lab.configure(max_auto_wake=2)
    lab.submit(count=1)
    invoke(capsys, "attach", "run", "--wake")
    lab.fake.mode = "timeout"
    assert lab.engine.step("run") == "uncertain"
    (first,) = lab.once(capsys)
    (ctx,) = lab.view()["open"]
    final = dict(key=ctx["key"], status="aborted", usage=dict(input=0, output=0))
    lab.engine.resolve("run", lab.key, lab.evidence(ctx, final), "aborted")
    events = lab.once(capsys)
    assert events[0] == first and events[1]["event_kind"] == "aborted"
    assert len(lab.calls()) == 2
    assert (
        "differs" in invoke(capsys, "attach", "run", "--wake", "--workflow", "fresh", ok=False)["message"]
    )


def test_version_help_errors_and_registration_preconditions(lab, capsys, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["keel-notify", "--version"])
    with pytest.raises(SystemExit, match="0"):
        runpy.run_module("keel_notify", run_name="__main__")
    assert "keel-notify 0.4.1" in capsys.readouterr().out
    assert main(["--help"]) == 0 and "attach" in capsys.readouterr().out
    assert "usage" in invoke(capsys, "serve", "--help")["help"]
    assert invoke(capsys, "--version")["version"] == "0.4.1"
    assert "unknown job" in invoke(capsys, "attach", "missing", "--wake", ok=False)["message"]
    assert "unknown watch" in invoke(capsys, "detach", "missing", ok=False)["message"]
    assert "choose" in invoke(capsys, ok=False)["message"]
    assert "wake" in invoke(capsys, "attach", "missing", ok=False)["message"]
    cfg = lab.prepare()
    monkeypatch.delenv("CODEX_THREAD_ID")
    invoke(capsys, "submit", cfg, "--wake", ok=False)
    assert lab.engine.run() == "idle"
    assert not invoke(capsys, "ps")["watches"] and not lab.calls()


@pytest.mark.parametrize(
    "key,value",
    [
        ("codex_binary", ""),
        ("poll_seconds", -1),
        ("delivery_timeout_seconds", 0),
        ("max_auto_wake", True),
        ("max_start_retries", 2.5),
        ("state_dir", "queue"),
        ("codex_home", "queue/data"),
        ("hook", "touch me"),
    ],
)
def test_settings_fail_closed(lab, capsys, key, value):
    write(lab.file, lab.options | {key: value})
    assert invoke(capsys, "serve", "--once", ok=False)
    assert not lab.calls()


def test_permission_preflight_never_invokes_the_client(lab, capsys):
    lab.submit(count=1)
    lab.engine.step("run")
    invoke(capsys, "attach", "run", "--wake")
    baseline = tree_signature(lab.home)
    lab.binary.chmod(0o600)
    assert "executable" in invoke(capsys, "serve", "--once", ok=False)["message"]
    lab.binary.chmod(0o700)
    lab.data.chmod(0o500)
    try:
        assert "read-only" in invoke(capsys, "serve", "--once", ok=False)["message"]
    finally:
        lab.data.chmod(0o700)
    assert not invoke(capsys, "ps")["events"]
    assert not lab.calls() and baseline == tree_signature(lab.home)
    assert lab.once(capsys)[0]["state"] == "queued"


def test_unsafe_journal_and_changed_queue_identity(lab, capsys, tmp_path):
    lab.state.mkdir(mode=0o700)
    (lab.state / "notify.db").symlink_to(lab.engine.path)
    before = tree_signature(lab.home)
    assert "unsafe" in invoke(capsys, "ps", ok=False)["message"]
    assert tree_signature(lab.home) == before
    (lab.state / "notify.db").unlink()
    with journal(lab.config) as book:
        book.bind("different")
    assert "identity" in invoke(capsys, "serve", "--once", ok=False)["message"]


def test_cancel_and_drain_have_distinct_delivery_contracts(lab, capsys):
    submit(lab, job("local"))
    invoke(capsys, "attach", "local", "--wake")
    lab.engine.control("local", drain=True)
    assert lab.once(capsys) == []
    lab.engine.cancel("local")
    (first,) = lab.once(capsys)
    assert first["event_kind"] == "aborted" and first["generation"] == 1
    assert invoke(capsys, "ack", first["event_id"])["state"] == "handled"
    lab.engine.requeue("local")
    assert lab.engine.step("local") == "done"
    acked, next_event = lab.once(capsys)
    assert acked["state"] == "handled"
    assert next_event["generation"] == 2 and next_event["reason"] == "wake_limit" and len(lab.calls()) == 1
