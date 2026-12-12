"""A disposable supervisor owns the CLI group, even when the observer disappears."""

import os
import re
import select
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from keel.codec import decode, encode
from keel.engine import Engine
from keel.execution import wait_for_exit
from keel.logs import Capture
from keel.supervisor import Session, adopt_descendants, monitor
from keel.views import summary

from .config import Settings
from .events import message, project


def classify(cause, code, output, thread):
    if cause != "exited" or code or output["log_errors"]:
        return dict(delivery="delivery_unknown", reason=f"cli {cause}, exit={code}")
    tail = output["tail"]
    receipt = re.fullmatch(
        r"Queued message ([a-zA-Z0-9-]{1,128}) for thread " + re.escape(thread) + r"\.?",
        tail["stdout"].strip(),
    )
    if not receipt:
        return dict(delivery="delivery_unknown", reason="unrecognized or mismatched receipt")
    outcome = "queued_resume_warning" if tail["stderr"].strip() else "queued"
    return dict(delivery=outcome, message_id=receipt[1])


def dispatch(config, expected, thread, channel, scratch):
    engine = Engine(config.keel_home)
    env = dict(HOME=str(Path.home()), PATH=os.defpath, CODEX_HOME=config.codex_home, TMPDIR=str(scratch))
    deadline = time.monotonic() + config.delivery_timeout_seconds
    attempts = 0
    while True:
        # Serialize the final generation check and exec with requeue. Never hold this
        # shared lock for the network operation, a timeout, or even a retry delay.
        with engine.transaction(read=True) as db:
            facts = project(summary(db, expected["job"], engine.clock()))
            if not facts or facts["event_id"] != expected["event_id"]:
                return dict(delivery="failed", reason="superseded", attempts=attempts)
            if time.monotonic() >= deadline or select.select([channel], [], [], 0)[0]:
                return dict(delivery="failed", reason="cancelled_before_exec", attempts=attempts)
            argv = [
                config.codex_binary,
                "queue",
                "--resume",
                "--thread",
                thread,
                "--message",
                message(facts),
            ]
            attempts += 1
            try:
                group = Session(
                    argv,
                    env=env,
                    cwd=config.state_dir,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                break
            except OSError as exc:
                # Only an exec error identifying our executable proves non-admission.
                if exc.filename != config.codex_binary:
                    raise
                error = f"exec: {exc.strerror}"
        if attempts > config.max_start_retries or time.monotonic() + config.poll_seconds >= deadline:
            return dict(delivery="failed", reason=error, attempts=attempts)
        time.sleep(config.poll_seconds)
    try:
        capture = Capture(scratch, group.child, 8192)
        cause = monitor(group, channel, deadline - time.monotonic())
    finally:
        group.stop(0)
    result = classify(cause, group.child.returncode, capture.finish(), thread)
    return dict(result, attempts=attempts)


def supervise():
    adopt_descendants()
    channel = sys.stdin.buffer
    config, facts, thread = decode(channel.readline())
    with tempfile.TemporaryDirectory(dir=config["state_dir"]) as scratch:
        result = dispatch(Settings(**config), facts, thread, channel, Path(scratch))
    print(encode(result))


def deliver(config, facts, thread):
    # The observer alone holds the write end of stdin. EOF tells the child to reap
    # the whole CLI session. The child never inherits the journal or service lock.
    with tempfile.TemporaryFile(dir=config.state_dir) as receipt:
        guard = Session(
            [sys.executable, "-I", "-B", "-m", "keel_notify.transport"],
            stdin=subprocess.PIPE,
            stdout=receipt,
            stderr=subprocess.DEVNULL,
            env=dict(HOME=str(Path.home()), PATH=os.defpath, TMPDIR=config.state_dir),
        )
        with guard.child as child:
            child.stdin.write(encode([vars(config), facts, thread]).encode() + b"\n")
            child.stdin.flush()
            wait_for_exit(guard, config.delivery_timeout_seconds, 0, None)
        receipt.seek(0)
        return decode(receipt.read())


if __name__ == "__main__":
    supervise()
