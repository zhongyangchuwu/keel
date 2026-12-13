"""Run command roles in a single subreaper with a private control channel."""

import fcntl
import http.client
import json
import os
import re
import select
import signal
import socket
import subprocess
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

from .codec import require
from .logs import Capture
from .reaper import Custody
from .workloads import file_sha

LOOPBACK = socket.inet_ntoa(socket.INADDR_LOOPBACK.to_bytes(4, "big"))
EPHEMERAL = socket.getaddrinfo(LOOPBACK, None, socket.AF_INET, socket.SOCK_STREAM)[0][4]


def lease(directory, stack):
    """Let Linux pick the endpoint. Keep a cooperative lock across the bind handoff."""
    for _ in range(64):
        with socket.socket() as sock:
            sock.bind(EPHEMERAL)
            address = sock.getsockname()
            lock = (directory / str(address[1])).open("a")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock.close()
                continue
            stack.enter_context(lock)
            return address
    raise OSError("no free local endpoint")


def healthy(check, address, marker):
    if check["type"] == "file":
        return marker.is_file() and not marker.is_symlink()
    try:
        if check["type"] == "tcp":
            with socket.create_connection(address, 0.1):
                return True
        conn = http.client.HTTPConnection(*address, 0.1)
        try:
            conn.request("GET", check["path"])
            with conn.getresponse() as response:
                return 200 <= response.status < 300
        finally:
            conn.close()
    except (OSError, http.client.HTTPException):
        return False


def expand(arg, variables):
    """Substitute named runtime values only. No shell, eval, globbing or recursive expansion."""

    def replace(match):
        key = match[1]
        require(key in variables, f"unknown runtime value {key}")
        return variables[key]

    return re.sub(
        r"\{((?:item|role|dep)\.[\w.:-]+|master_port|master_addr|checkpoint_dir|resume_dir|gpu_indices)\}",
        replace,
        arg,
    )


def arguments(spec, variables):
    argv = list(spec["argv"])
    for index, arg in enumerate(argv[1:], 1):
        if str(Path(spec["cwd"]) / arg) not in spec["pinned"]:
            argv[index] = expand(arg, variables)
    require(file_sha(argv[0]) == spec["binary"], "executable drift")
    for path, expected in spec["pinned"].items():
        require(file_sha(path) == expected, "command source drift")
    return argv


def failed_role(roles):
    for name, report in roles.items():
        status = report["exit"]
        if "ready" in report:
            received = [-signal.Signals[sig] for sig in report["signals"]]
            if not report.get("leader_signalled") or (status != 0 and status not in received):
                return name
        elif status != 0:
            return name
    return None


class Gang:
    def __init__(self, packet, session, stack, scratch):
        self.code, self.request, _ = packet["call"]
        self.attempt = packet["attempt"]
        self.capacity = packet["log_bytes"]
        self.scratch = scratch
        self.session = session
        self.roles = self.code["commands"]
        self.live = {}
        self.reports = {}
        self.ready = set()
        self.finished = set()
        self.addresses = {}
        self.directories = {}
        self.markers = {}
        self.stack = stack
        self.ranked = self.code["launch"] == "per_device"
        self.groups = {}
        rendezvous = None
        for name in self.code["order"]:
            endpoint = rendezvous or lease(Path(self.attempt["endpoints"]), stack)
            self.addresses[name] = endpoint
            root = self.directories[name] = Path(self.attempt["run"]) / name
            probe = self.roles[name]["ready"]
            filename = probe.get("path", "ready") if probe and probe["type"] == "file" else "ready"
            self.markers[name] = root / filename
            if self.ranked:
                rendezvous = endpoint

    def environment(self, name, temp, assigned):
        spec = self.roles[name]
        address, number = self.addresses[name]
        indices = self.request["indices"]
        physical = ",".join(str(indices[d]) for d in assigned) if indices.keys() >= set(assigned) else ""
        visible = ",".join(assigned)
        checkpoint = self.attempt["checkpoint"]
        resume = checkpoint if self.attempt["attempt"] > 1 else ""
        request_file = temp / "request.json"
        request_file.write_text(json.dumps(self.request, ensure_ascii=False))
        env = dict(
            spec["env"],
            PATH=spec["search"],
            TMPDIR=str(temp),
            CUDA_VISIBLE_DEVICES=visible,
            NVIDIA_VISIBLE_DEVICES=visible or "none",
            MASTER_ADDR=address,
            MASTER_PORT=str(number),
            KEEL_ROLE=name,
            KEEL_GPU_INDICES=physical,
            KEEL_ADDR=address,
            KEEL_PORT=str(number),
            KEEL_READY_FILE=str(self.markers[name]),
            KEEL_JOB=self.request["job"],
            KEEL_ATTEMPT=str(self.attempt["attempt"]),
            KEEL_ATTEMPT_DIR=str(self.directories[name]),
            KEEL_CHECKPOINT_DIR=checkpoint,
            KEEL_RESUME_DIR=resume,
            KEEL_REQUEST_FILE=str(request_file),
            KEEL_ITEM_ID=self.request["item"]["id"],
            KEEL_DEPENDENCIES=json.dumps(self.attempt["dependencies"]),
        )
        if self.ranked:
            rank = str(self.code["order"].index(name))
            world = str(len(assigned))
            env.update(RANK=rank, LOCAL_RANK=rank, WORLD_SIZE=world, LOCAL_WORLD_SIZE=world)
        variables = dict(
            master_addr=address, master_port=str(number), checkpoint_dir=checkpoint, resume_dir=resume
        )
        if physical:
            variables["gpu_indices"] = physical
        for role, (host, allocated) in self.addresses.items():
            env[f"KEEL_{role.upper()}_PORT"] = str(allocated)
            env[f"KEEL_{role.upper()}_ADDR"] = host
            env[f"KEEL_{role.upper()}_READY_FILE"] = str(self.markers[role])
            variables[f"role.{role}.port"] = str(allocated)
            variables[f"role.{role}.addr"] = host
            variables[f"role.{role}.dir"] = str(self.directories[role])
            variables[f"role.{role}.ready_file"] = str(self.markers[role])
        for key, value in self.request["item"].items():
            variables[f"item.{key}"] = str(value)
        for key, path in self.attempt["dependencies"].items():
            variables[f"dep.{key}"] = path
        return env, variables

    def start(self, name):
        spec = self.roles[name]
        temp = self.scratch / name
        temp.mkdir()
        root = self.directories[name]
        root.mkdir()
        assigned = self.request["roles"].get("main" if self.ranked else name, [])
        env, variables = self.environment(name, temp, assigned)
        group = self.session(
            arguments(spec, variables),
            env=env,
            cwd=spec["cwd"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        report = dict(
            pgid=group.pgid,
            sid=group.pgid,
            devices=assigned,
            endpoint=list(self.addresses[name]),
            started=time.time(),
        )
        self.reports[name] = report
        self.groups[name] = group
        self.stack.callback(self.stop, name, group)
        logs = Capture(root, group.child, self.capacity)
        self.live[name] = (group, logs, self.markers[name], time.monotonic())

    def notify_ranks(self):
        self.deadline = time.monotonic() + self.code["grace"]
        first = signal.Signals[self.code["stop"]]
        for group in self.groups.values():
            group.send(first)

    def stop(self, name, group):
        if self.ranked:
            group.finish(self.deadline)
        else:
            group.stop(self.code["grace"], signal.Signals[self.code["stop"]])
        code = group.child.returncode
        detail = self.reports[name]
        detail.update(exit=code, signal=max(0, -code), signals=group.signals, ended=time.time())
        if "ready" in detail:
            detail["leader_signalled"] = group.leader_signalled

    def update(self):
        for name in self.code["order"]:
            if name in self.finished:
                continue
            spec = self.roles[name]
            if name not in self.live:
                if not self.ready.issuperset(spec["depends_on"]):
                    continue
                self.start(name)
            group, _, marker, since = self.live[name]
            status = group.child.poll()
            probe = spec["ready"]
            if status is not None:
                if status or probe:
                    return "role_exit", name
                self.finished.add(name)
            elif probe and name not in self.ready:
                if time.monotonic() - since >= probe["timeout"]:
                    return "readiness_timeout", name
                if healthy(probe, self.addresses[name], marker):
                    self.ready.add(name)
                    self.reports[name]["ready"] = time.time()
        if len(self.finished) + len(self.ready) == len(self.roles):
            for name in self.code["order"]:
                if name in self.ready and self.groups[name].child.poll() is not None:
                    return "role_exit", name
            return "exited", None
        return None

    def monitor(self, channel, duration):
        poller = select.poll()
        poller.register(channel, select.POLLIN | select.POLLHUP | select.POLLERR)
        until = time.monotonic() + duration
        while True:
            if poller.poll(20):
                reason = os.read(channel.fileno(), 64).decode()
                return reason or "disconnect", None
            if time.monotonic() >= until:
                return "timeout", None
            result = self.update()
            if result:
                return result


def run_commands(packet, channel, session):
    with tempfile.TemporaryDirectory() as scratch, ExitStack() as stack:
        gang = Gang(packet, session, stack, Path(scratch))
        custody = Custody()
        stack.callback(custody.finish)
        try:
            cause, failed = gang.monitor(channel, packet["duration"])
        except (ValueError, OSError) as error:
            cause, failed = f"startup: {error}", None
        finally:
            try:
                custody.begin(
                    {g.pgid for g in gang.groups.values()},
                    signal.Signals[gang.code["stop"]],
                    gang.code["grace"],
                )
            finally:
                if gang.ranked:
                    gang.notify_ranks()
    for name, (_, capture, _, _) in gang.live.items():
        gang.reports[name].update(capture.finish())
    if cause == "exited" and (failed := failed_role(gang.reports)):
        cause = "role_exit"
    trace = dict(cause=cause, failed_role=failed, roles=gang.reports, detached=custody.history)
    return trace, b""
