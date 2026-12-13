"""Exercise both installed console scripts through a live, isolated foreground service."""

import json
import os
import sys
from pathlib import Path

from tests.notify_support import NotificationLab
from tests.os_support import eventually, new_session, run_isolated
from tests.research import job
from tests.support import tree_signature, write


def test_installed_console_submit_to_handled(tmp_path, monkeypatch):
    lab = NotificationLab(tmp_path, monkeypatch)
    scripts = Path(sys.executable).parent
    notify, keel = scripts / "keel-notify", scripts / "keel"
    monkeypatch.setenv("KEEL_HOME", str(lab.home))
    executable_job = write(tmp_path / "smoke.json", job("smoke", "print('offline')"))

    def call(*args):
        result = run_isolated([*args, "--json"], timeout=30, check=True)
        row = json.loads(result.stdout)
        assert row["ok"] and not result.stderr
        return row["data"]

    assert call(keel, "--version") == call(notify, "--version") == {"version": "0.4.1"}
    env = dict(os.environ)
    env.pop("CODEX_THREAD_ID")
    log = tmp_path / "startup"
    with log.open("wb") as out, new_session([notify, "serve", "--json"], env=env, stdout=out):
        assert eventually(lambda: log.read_bytes().endswith(b"\n"), 20)
        startup = json.loads(log.read_text())["data"]
        assert startup["service_active"]
        submitted = call(notify, "submit", executable_job, "--wake")
        assert submitted["thread"] == lab.owner and submitted["service_active"] and not submitted["warning"]
        assert submitted["state"] == "approved"
        (job_view,) = call(keel, "run", "smoke")["jobs"]
        assert job_view["terminal"] and job_view["state"] == "done"
        assert job_view["queue_id"] == startup["queue_id"]
        before = tree_signature(lab.home)

        def queued():
            events = call(notify, "ps")["events"]
            return events and events[0]["delivery"] == "queued"

        assert eventually(queued, 25)
        (event,) = call(notify, "ps")["events"]
        assert call(notify, "ack", event["event_id"])["state"] == "handled"
        (receipt,) = call(notify, "ps")["events"]
        assert receipt["delivery"] == "queued" and receipt["state"] == "handled"
        assert len(lab.calls()) == 1 and lab.calls()[0]["thread"] == lab.owner
        assert tree_signature(lab.home) == before
    assert not call(notify, "ps")["service_active"]
    print("installed scripts: serve ready → submit --wake approved → run done → 1 fake queue → ack handled")
