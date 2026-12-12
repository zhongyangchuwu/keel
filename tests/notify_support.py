"""Only disposable queue clients, UUIDs, processes and homes are used in this suite."""

import json
import os
import sys
import uuid
from pathlib import Path

from keel_notify.cli import main
from keel_notify.config import Settings
from tests.support import Lab, write

FAKE = """
import json, os, signal, subprocess, sys, time
from pathlib import Path

root = Path(os.environ["CODEX_HOME"])
assert root.name == "fake-home" and Path.home() == root.parent
assert os.getpid() == os.getsid(0) == os.getpgrp()
assert sys.argv[1:4] == ["queue", "--resume", "--thread"] and sys.argv[5] == "--message"
assert len(sys.argv) == 7
thread = sys.argv[4]
mode = (root / "mode").read_text()
children = []
if mode == "tree":
    worker = subprocess.Popen([sys.executable, "-I", "-B", "-c", "import time; time.sleep(25)"])
    children.append(worker.pid)
entry = dict(thread=thread, message=sys.argv[6], pid=os.getpid(), guard=os.getppid(),
             env=sorted(os.environ), children=children)
with (root/"calls").open("a") as out:
    out.write(json.dumps(entry) + "\\n")
if mode in ("hang", "tree"):
    time.sleep(25)
if mode == "killed":
    assert os.getpid() == os.getpgid(0) == os.getsid(0)
    os.kill(os.getpid(), signal.SIGKILL)
if mode == "reject":
    print("no access to private directory", file=sys.stderr)
    sys.exit(1)
if mode == "invalid":
    print("unexpected output")
    sys.exit(0)
if mode == "wrong":
    thread = "different-owner"
if mode == "noisy":
    print("x" * (2**20), file=sys.stderr)
if mode == "warning":
    print("Warning: failed to resume", file=sys.stderr)
print("Queued message 1234-abcd for thread " + thread + ".")
"""


class NotificationLab(Lab):
    def __init__(self, tmp_path, monkeypatch):
        for name in tuple(os.environ):
            if name.startswith(("CODEX_", "OPENAI_", "KEEL_")):
                monkeypatch.delenv(name)
        self.owner = str(uuid.uuid4())
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("CODEX_THREAD_ID", self.owner)
        self.data = tmp_path / "fake-home"
        self.data.mkdir()
        self.binary = tmp_path / "fake client"
        self.binary.write_text(f"#!{sys.executable} -I\n" + FAKE)
        self.binary.chmod(0o700)
        self.mode("normal")
        self.file = tmp_path / "notify.json"
        self.state = tmp_path / "inbox"
        self.options = dict(
            keel_home="queue",
            state_dir="inbox",
            codex_home="fake-home",
            codex_binary=self.binary.name,
            poll_seconds=0.05,
            delivery_timeout_seconds=3,
            max_auto_wake=1,
            max_start_retries=2,
        )
        self.configure()
        monkeypatch.setenv("KEEL_NOTIFY_CONFIG", str(self.file))
        super().__init__(tmp_path)

    def configure(self, **updates):
        self.options.update(updates)
        write(self.file, self.options)
        self.config = Settings.load(self.file)
        assert Path(self.config.codex_binary).parent == self.data.parent
        assert Path(self.config.codex_home) == self.data

    def mode(self, value):
        (self.data / "mode").write_text(value)

    def calls(self):
        path = self.data / "calls"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def cli(self, *args):
        return [sys.executable, "-I", "-B", "-m", "keel_notify", "--config", self.file, *args]

    def once(self, capsys):
        return invoke(capsys, "serve", "--once")["events"]


def invoke(capsys, *args, ok=True):
    code = main([*map(str, args), "--json"])
    captured = capsys.readouterr()
    assert not captured.err
    result = json.loads(captured.out)
    assert result["ok"] is ok and code == int(not ok), result
    assert result["protocol"] == "keel-notify/v1"
    return result["data" if ok else "error"]
