"""Local Linux supervisor. The worker session is distinct from the controller and supervisor."""

import ctypes
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import time

PR_SET_CHILD_SUBREAPER = 36


def adopt_descendants():
    # Only this disposable, single-job interpreter becomes a subreaper.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "cannot adopt worker descendants")


class Session:
    """Own a new session. No PID, PGID or process list is accepted from the caller."""

    def __init__(self, argv, **options):
        if signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
            raise RuntimeError("managed sessions require exclusive child reaping")
        self.child = subprocess.Popen(argv, start_new_session=True, **options)
        self.pgid = self.child.pid
        self.signals = []
        self.leader_signalled = False
        self.verify_leader()

    def verify_leader(self):
        pid = self.child.pid
        if pid <= 1 or pid == os.getpgrp() or self.pgid != pid:
            raise RuntimeError("invalid managed group")
        if os.getpgid(pid) != pid or os.getsid(pid) != pid:
            raise RuntimeError("managed session identity changed")

    def live(self):
        if self.pgid != self.child.pid or self.pgid <= 1 or self.pgid == os.getpgrp():
            raise RuntimeError("invalid managed group")
        if self.child.poll() is None:
            # Sole waiter. A racing exit leaves an unreaped leader pinning this ID.
            self.verify_leader()
            return True
        # After leader exit, wait only for *our own* adopted children in that PGID.
        # A live, waitable child pins the original group until this supervisor reaps it.
        try:
            while os.waitpid(-self.pgid, os.WNOHANG)[0]:
                continue
        except ChildProcessError:
            return False
        return True

    def send(self, sig):
        if not self.live():
            return False
        leader_alive = self.child.returncode is None
        os.killpg(self.pgid, sig)
        self.leader_signalled |= leader_alive
        self.signals.append(sig.name)
        return True

    def stop(self, grace, first=signal.SIGTERM):
        if not self.send(first):
            return
        self.finish(time.monotonic() + grace)

    def finish(self, until):
        """Rendezvousing ranks receive the signal together before any individual wait."""
        while self.live():
            remaining = until - time.monotonic()
            if remaining <= 0:
                self.send(signal.SIGKILL)
                break
            time.sleep(min(remaining, 0.02))
        self.child.wait()
        # Drain any terminated grandchildren before releasing a result or the token lock.
        try:
            while True:
                os.waitpid(-self.pgid, 0)
        except ChildProcessError:
            return


def monitor(session, channel, duration):
    """A local cancellation has a positive control message. EOF alone proves no disposition."""
    poller = select.poll()
    poller.register(channel, select.POLLIN | select.POLLHUP | select.POLLERR)
    until = time.monotonic() + duration
    while session.child.poll() is None:
        remaining = until - time.monotonic()
        if remaining <= 0:
            return "timeout"
        if poller.poll(min(remaining * 1000, 40)):
            return "cancel" if os.read(channel.fileno(), 64) == b"cancel" else "disconnect"
    return "exited"


def supervise(packet, channel):
    adopt_descendants()
    if isinstance(packet["call"][0], dict):
        from keel.gang import run_commands

        return run_commands(packet, channel, Session)
    return run_plugin(packet, channel)


def run_plugin(packet, channel):
    from keel.reaper import Custody

    argv = [sys.executable, "-I", "-B", "-u", "-m", "keel.runner"]
    with tempfile.TemporaryDirectory() as scratch, tempfile.TemporaryFile() as request:
        with tempfile.TemporaryFile() as reply:
            fd = reply.fileno()
            payload = [*packet["call"], fd, packet["reply_bytes"]]
            request.write(json.dumps(payload, allow_nan=False).encode())
            request.seek(0)
            environment = dict(packet["environment"])
            environment.update(TMPDIR=scratch, PATH=os.environ.get("PATH", os.defpath))
            capture = None
            attempt = packet.get("attempt")
            output = subprocess.PIPE if attempt else subprocess.DEVNULL
            if attempt:
                from pathlib import Path

                from keel.logs import Capture

                root = Path(attempt["run"]) / packet["call"][1]["stage"]
                root.mkdir()
                environment.update(KEEL_ATTEMPT_DIR=str(root), KEEL_CHECKPOINT_DIR=attempt["checkpoint"])
            custody = Custody()
            group = Session(
                argv,
                stdin=request,
                stdout=output,
                stderr=output,
                pass_fds=(fd,),
                env=environment,
                cwd=scratch,
            )
            try:
                if attempt:
                    capture = Capture(root, group.child, packet["log_bytes"])
                cause = monitor(group, channel, packet["duration"])
            finally:
                try:
                    custody.begin({group.pgid}, signal.SIGTERM, packet["grace"])
                finally:
                    group.stop(packet["grace"])
                    custody.finish()
            trace = dict(
                pgid=group.pgid,
                sid=group.pgid,
                signals=group.signals,
                detached=custody.history,
                cause=cause,
                exit=group.child.returncode,
            )
            if capture:
                trace.update(capture.finish())
                trace["signal"] = max(0, -group.child.returncode)
            reply.seek(0)
            return trace, reply.read(packet["reply_bytes"] + 1)


def serve():
    with os.fdopen(int(sys.argv[1]), "rb") as frame:
        packet = json.load(frame)
    if len(sys.argv) > 2 and packet["call"][2]:
        from keel.lineage import announce

        announce(int(sys.argv[2]))
    trace, body = supervise(packet, sys.stdin.buffer)
    record = json.dumps(trace).encode() + b"\n"
    if len(sys.argv) > 2:
        with os.fdopen(int(sys.argv[2]), "wb") as lock:
            lock.seek(0)
            lock.truncate()
            lock.write(record)
            lock.flush()
            os.fsync(lock.fileno())
    sys.stdout.buffer.write(record + body)


if __name__ == "__main__":
    serve()
