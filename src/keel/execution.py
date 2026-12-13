"""Local process launch with a private control pipe, bounded replies and no shell."""

import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .codec import decode, encode, require
from .gang import failed_role
from .logs import DEFAULT_LOG_BYTES
from .supervisor import Session

DEFAULT_REPLY_BYTES = 8 * 1024 * 1024


@dataclass
class Execution:
    response: object
    trace: dict


def wait_for_exit(session, duration, grace, cancelled):
    child = session.child
    deadline = time.monotonic() + duration + grace + 2
    try:
        while child.poll() is None:
            if time.monotonic() >= deadline:
                raise TimeoutError("supervisor deadline")
            if not child.stdin.closed and cancelled and (reason := cancelled()):
                if isinstance(reason, str):
                    try:
                        os.write(child.stdin.fileno(), reason.encode())
                    except BrokenPipeError:
                        pass
                child.stdin.close()
            try:
                child.wait(0.2)
            except subprocess.TimeoutExpired:
                continue
    finally:
        child.stdin.close()
        if child.poll() is None:
            try:
                child.wait(grace + 1)
            except subprocess.TimeoutExpired:
                session.stop(grace)
    require(child.returncode == 0, f"supervisor exit {child.returncode}")


def process(host, code, request, devices, timeout, lock=None, *, cancelled=None):
    """Only data already bound by the launch digest crosses into the worker."""
    native = isinstance(code, dict)
    grace = code["grace"] * len(code["commands"]) if native else host.get("grace", 0.5)
    capacity = host.get("reply_bytes", DEFAULT_REPLY_BYTES)
    packet = dict(
        call=[code, request, devices],
        duration=timeout,
        grace=grace,
        reply_bytes=capacity,
        environment=host.get("runtime_env", {}) if lock else {},
        attempt=host.get("attempt"),
        log_bytes=host.get("log_bytes", DEFAULT_LOG_BYTES),
    )
    with tempfile.TemporaryFile() as frame, tempfile.TemporaryFile() as result:
        frame.write(encode(packet).encode())
        frame.seek(0)
        descriptors = [frame.fileno()]
        if lock:
            descriptors.append(lock.fileno())
        argv = [sys.executable, "-I", "-B", "-m", "keel.supervisor", *map(str, descriptors)]
        group = Session(
            argv,
            stdin=subprocess.PIPE,
            stdout=result,
            stderr=subprocess.DEVNULL,
            env=dict(PATH=host.get("search_path", os.defpath), TMPDIR=tempfile.gettempdir()),
            pass_fds=descriptors,
        )
        wait_for_exit(group, timeout, grace, cancelled)
        result.seek(0)
        trace = decode(result.readline())
        body = result.read(capacity + 1)
    if native:
        response = local_reply(trace, request, host["attempt"])
    elif trace["cause"] != "exited" or trace["exit"]:
        response = {"failure": f"worker {trace['cause']} (status {trace['exit']})"}
    elif len(body) > capacity:
        response = {"failure": "reply size exceeded"}
    else:
        response = decode(body)
    if lock:
        return Execution(response, trace)
    if isinstance(response, dict) and set(response) == {"failure"}:
        raise RuntimeError(response["failure"])
    return response


def local_reply(trace, request, attempt):
    if trace["cause"] != "exited":
        return {"failure": trace["cause"]}
    if name := failed_role(trace["roles"]):
        return {"failure": f"role_exit: {name}"}
    return dict(
        status="ok",
        key=request["key"],
        contract=request["contract"],
        usage=dict.fromkeys(("input", "output"), 0),
        data=dict(checkpoint=attempt["checkpoint"], run=attempt["run"]),
    )


def recorded_trace(home, token):
    """A dead controller can lose the response. Diagnostics are never settlement authority."""
    path = Path(home) / "locks" / token
    if path.is_file() and path.stat().st_size:
        try:
            value = decode(path.read_bytes())
            return value if isinstance(value, dict) and "cause" in value else None
        except (OSError, ValueError):
            return None
    return None
