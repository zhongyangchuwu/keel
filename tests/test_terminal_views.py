"""The public terminal predicate is the same predicate that unlocks dependencies."""

import sqlite3
from contextlib import closing

from keel.storage import meta
from tests.research import job, submit
from tests.support import Lab, response, tree_signature
from tests.test_cli import invoke


def readings(lab, capsys, name):
    before = tree_signature(lab.home)
    cmd = ("--home", lab.home)
    one = invoke(capsys, *cmd, "watch", name)["data"]["jobs"][0]
    all_jobs = invoke(capsys, *cmd, "ps")["data"]["jobs"]
    snapshot = next(row for row in all_jobs if row["job"] == name)
    fields = ("terminal", "queue_id", "generation", "event_seq", "uncertain_count")
    assert {key: one[key] for key in fields} == {key: snapshot[key] for key in fields}
    with lab.engine.transaction(read=True) as db:
        assert one["queue_id"] == meta(db)["queue"]
        latest = db.execute("SELECT max(seq) FROM events WHERE job=?", (name,)).fetchone()
        assert one["event_seq"] == latest[0] and latest[0] > 0
    assert before == tree_signature(lab.home)
    return one


def test_held_rows_are_visible_during_other_running_work_and_hot_wal_is_read_only(tmp_path, capsys):
    lab = Lab(tmp_path)
    lab.submit(count=2)
    first, _ = lab.engine._claim("run")
    second, _ = lab.engine._claim("run")
    lab.fake.mode = "timeout"
    assert lab.engine._execute(first) == "uncertain"
    with closing(sqlite3.connect(lab.engine.path)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM tasks").fetchall()
        lab.engine.control("run", drain=False)
        assert (lab.home / "queue.db-wal").stat().st_size
        view = readings(lab, capsys, "run")
        assert view["generation"] == 1
        assert view["state"] == "running" and view["uncertain_count"] == 1 and not view["terminal"]
    lab.fake.mode = "ok"
    assert lab.engine._execute(second) == "done"
    view = readings(lab, capsys, "run")
    assert view["state"] == "uncertain" and not view["terminal"] and view["uncertain_count"] == 1
    (ctx,) = view["open"]
    lab.engine.resolve("run", lab.key, lab.evidence(ctx, response(ctx)), "succeeded")
    finished = readings(lab, capsys, "run")
    assert finished["terminal"] and finished["uncertain_count"] == 0 and finished["generation"] == 1
    assert finished["event_seq"] > view["event_seq"]


def test_partial_failure_can_still_progress_and_manual_requeue_advances_generation(tmp_path, capsys):
    lab = Lab(tmp_path)
    lab.submit(
        count=2,
        stages={"local": {"plugin": "plugin.py", "contract": "x/v1", "workers": 1, "timeout": 5}},
        policy="standard",
        approved=False,
    )
    submit(lab, job("child", afterok="run"))
    lab.fake.mode = "drift"
    assert lab.engine.step("run") == "uncertain"
    assert not readings(lab, capsys, "run")["terminal"]
    lab.engine.requeue("run")
    now = readings(lab, capsys, "run")
    assert now["generation"] == 2 and now["uncertain_count"] == 0 and not now["terminal"]
    lab.fake.mode = "ok"
    lab.engine.run("run")
    end = readings(lab, capsys, "run")
    assert end["generation"] == 2 and end["terminal"]
    assert not readings(lab, capsys, "child")["terminal"]


def test_failed_label_is_not_an_early_terminal_and_virtual_skip_is_terminal(tmp_path, capsys):
    from keel.execution import process
    from tests.support import write

    lab = Lab(tmp_path, fake=process)
    write(tmp_path / "cases.json", [{"id": "a"}, {"id": "b"}])
    submit(lab, job("batch", "raise SystemExit(9)", mode="batch", inputs="cases.json"))
    submit(lab, job("skip", afterok="batch"))
    assert lab.engine.step("batch") == "failed"
    view = readings(lab, capsys, "batch")
    assert view["state"] == "failed" and view["counts"]["ready"] == 1 and not view["terminal"]
    assert not readings(lab, capsys, "skip")["terminal"]
    assert lab.engine.step("batch") == "failed"
    assert readings(lab, capsys, "batch")["terminal"]
    skipped = readings(lab, capsys, "skip")
    assert skipped["terminal"] and skipped["blocked"] == "dependency_failed: batch"
    lab.engine.requeue("batch")
    assert not readings(lab, capsys, "skip")["terminal"]


def test_core_has_no_consumer_specific_code_or_thread_identifiers():
    from pathlib import Path

    for source in (Path(__file__).resolve().parents[1] / "src" / "keel").glob("**/*.py"):
        content = source.read_text().lower()
        for literal in (
            "codex",
            "thread_id",
            "keel_notify",
            "keel-notify",
            "max_auto_wake",
            "notification",
        ):
            assert literal not in content, (source, literal)
