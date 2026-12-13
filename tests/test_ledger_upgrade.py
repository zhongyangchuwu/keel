"""Read historical SQLite snapshots without writing or authorizing old attempts."""

import json
import sqlite3
from contextlib import closing, nullcontext

import pytest

from keel.cli import main
from keel.codec import decode, encode
from tests.research import job, submit
from tests.support import Lab, tree_signature


def older_snapshot(lab, db, origin):
    db.execute("PRAGMA user_version=3")
    db.commit()
    if origin == "0.3.1":
        row = db.execute("SELECT manifest FROM jobs WHERE id='history'").fetchone()
        manifest = decode(row[0])
        manifest.pop("strict_priority", None)
        db.execute("UPDATE jobs SET manifest=? WHERE id='history'", (encode(manifest),))


@pytest.mark.parametrize("origin", ["0.3.1", "0.4.0"])
@pytest.mark.parametrize("hot", [False, True])
def test_legacy_ledger_observable_but_refuses_mutating_commands(tmp_path, capsys, origin, hot):
    lab = Lab(tmp_path)
    path = submit(lab, job("history", strict_priority=origin == "0.4.0"))
    with closing(sqlite3.connect(lab.engine.path)) as writer:
        if hot:
            # An older header may exist only in the WAL. Keep it uncheckpointed.
            writer.execute("PRAGMA wal_autocheckpoint=0")
        older_snapshot(lab, writer, origin)
        writer.commit()
    with closing(sqlite3.connect(lab.engine.path)) if hot else nullcontext() as reader:
        if hot:
            reader.execute("PRAGMA wal_autocheckpoint=0")
            marker = lab.engine.path.with_suffix(".db-wal")
            reader.execute("PRAGMA user_version=3")
            reader.commit()
            assert marker.stat().st_size
        before = tree_signature(lab.home)
        common = ["--home", str(lab.home)]
        for args in (["ps"], ["top"], ["watch", "history"]):
            assert main([*common, *args, "--json"]) == 0
            answer = json.loads(capsys.readouterr().out)
            assert answer["data"]["read_only"] and answer["data"]["ledger_version"] == 3
            row = answer["data"]["jobs"][0]
            assert row["state"] == "approved" and row["strict_priority"] == (origin == "0.4.0")
        for args in (
            ["cancel", "history"],
            ["drain", "history"],
            ["resume", "history"],
            ["recover", "history"],
            ["run", "history"],
            ["tick"],
            ["submit", str(path)],
        ):
            assert main([*common, *args, "--json"]) == 1
            error = json.loads(capsys.readouterr().out)
            assert "read-only" in error["error"]["message"], error
            assert tree_signature(lab.home) == before
        assert tree_signature(lab.home) == before
    print(f"Legacy {origin}, hot WAL={hot}, read-only view and all mutations rejected")


def test_recovery_preflight_precedes_touching_an_old_missing_attempt_lock(tmp_path):
    lab = Lab(tmp_path)
    submit(lab, job("history"))
    permit, _ = lab.engine._claim("history")
    permit.lock.close()
    token = permit.context["token"]
    lock = lab.home / "locks" / token
    lock.unlink()
    with closing(sqlite3.connect(lab.engine.path)) as writer:
        older_snapshot(lab, writer, "0.4.0")
    before = tree_signature(lab.home)
    with pytest.raises(ValueError, match="read-only"):
        lab.engine.recover("history")
    assert not lock.exists() and tree_signature(lab.home) == before


def test_old_permit_cannot_publish_receipt_or_object_through_engine_api(tmp_path):
    from tests.support import response

    lab = Lab(tmp_path)
    submit(lab, job("history"))
    permit, _ = lab.engine._claim("history")
    with permit.lock:
        ctx, _ = lab.engine._activate(permit)
        with closing(sqlite3.connect(lab.engine.path)) as writer:
            older_snapshot(lab, writer, "0.4.0")
        before = tree_signature(lab.home)
        with pytest.raises(ValueError, match="read-only"):
            lab.engine.close(ctx, response(ctx))
        assert tree_signature(lab.home) == before, "a legacy receipt or object was published"
