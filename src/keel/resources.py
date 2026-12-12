"""One-shot transports, conservative device snapshots and gang placement."""

import os
import shlex
import subprocess
import sys
from collections import Counter
from pathlib import Path

from . import PROTOCOL
from .codec import decode, encode, require
from .spec import fields, integer

RUNNER = Path(__file__).with_name("runner.py").read_text()


def process(node, code, request, devices, timeout, lock=None):
    """The transport interface. Stage values travel as data, never as shell arguments."""
    remote = "ssh" in node
    argv = [node.get("python", "python3" if remote else sys.executable), "-I", "-B", "-c", RUNNER]
    if remote:
        argv = [
            "ssh",
            "-T",
            "-oBatchMode=yes",
            "-oStrictHostKeyChecking=yes",
            "--",
            node["ssh"],
            shlex.join(argv),
        ]
    visible = ",".join(devices)
    result = subprocess.run(
        argv,
        input=encode([code, request, devices]).encode(),
        capture_output=True,
        timeout=timeout,
        env=dict(os.environ, CUDA_VISIBLE_DEVICES=visible, NVIDIA_VISIBLE_DEVICES=visible or "none"),
        pass_fds=(lock.fileno(),) if lock and not remote else (),
        check=False,
    )
    require(result.returncode == 0, f"plugin exit {result.returncode}")
    return decode(result.stdout)


def observe(transport, node, probe, clock):
    started = clock()
    devices = list(node["devices"])
    request = dict(protocol=PROTOCOL, kind="probe", devices=devices)
    try:
        sample = transport(node, probe, request, devices, node["max_age"])
        fields(sample, devices)
        for reading in sample.values():
            fields(reading, ["free", "pids"])
            integer(reading["free"])
            require(isinstance(reading["pids"], list), "missing process snapshot")
            seen = set()
            for peer in reading["pids"]:
                fields(peer, ["pid", "start", "mib"])
                integer(peer["pid"], 1)
                integer(peer["mib"])
                require(
                    isinstance(peer["start"], str) and peer["start"] and peer["pid"] not in seen,
                    "invalid PID identity",
                )
                seen.add(peer["pid"])
        return started, sample, None
    except Exception as error:
        return started, {}, type(error).__name__


def record_samples(db, plan, observations, active, now):
    snapshots = {}
    for name, (stamp, sample, failure) in observations.items():
        node = plan.nodes[name]
        if not 0 <= now - stamp <= node["max_age"]:
            failure = "stale sample"
        usable = {}
        for device, traits in node["devices"].items():
            reading = sample.get(device)
            free = reading["free"] if reading else None
            alert = failure
            if reading and free < traits["floor"] + reserved(active, name, device):
                alert = "low headroom"
            saved = db.execute(
                """INSERT INTO devices VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(node,device) DO UPDATE SET seen=excluded.seen, expires=excluded.expires,
                low=CASE WHEN excluded.low IS NULL THEN low WHEN low IS NULL THEN excluded.low
                         ELSE min(low,excluded.low) END, sample=excluded.sample, alert=excluded.alert
                WHERE devices.seen <= excluded.seen""",
                (name, device, stamp, stamp + node["max_age"], free, encode(reading), alert),
            )
            if saved.rowcount and not alert:
                usable[device] = free
        snapshots[name] = usable
    return snapshots


def reserved(active, node, device):
    return sum(
        p["devices"][device]["mib"]
        for c in active
        if (p := c["placement"])["node"] == node and device in p["devices"]
    )


def place(stage, nodes, snapshots, active):
    counts = Counter(c["placement"]["node"] for c in active)
    for name in stage["nodes"]:
        node = nodes[name]
        if counts[name] >= node["slots"]:
            continue
        candidates = []
        for role, spec in stage.get("roles", {}).items():
            options = []
            for device, free in snapshots.get(name, {}).items():
                traits = node["devices"][device]
                if traits["kind"] != spec.get("kind", traits["kind"]) or device not in spec.get(
                    "devices", [device]
                ):
                    continue
                if free < traits["floor"] + reserved(active, name, device) + spec["mib"]:
                    continue
                if any(
                    not (spec.get("share") and p["devices"][device]["share"])
                    for c in active
                    if (p := c["placement"])["node"] == name and device in p["devices"]
                ):
                    continue
                options.append(device)
            count = spec.get("count", 1)
            if count > len(options):
                break
            candidates.extend([(role, spec, options)] * count)
        else:
            # Augmenting paths let a constrained role displace a flexible role.
            owners = {}

            def match(index, seen):
                for device in candidates[index][2]:
                    if device in seen:
                        continue
                    seen.add(device)
                    if device not in owners or match(owners[device], seen):
                        owners[device] = index
                        return True
                return False

            if all(match(index, set()) for index in range(len(candidates))):
                roles, devices = {}, {}
                for device, index in owners.items():
                    role, spec, _ = candidates[index]
                    roles.setdefault(role, []).append(device)
                    devices[device] = dict(mib=spec["mib"], share=spec.get("share", False))
                return dict(node=name, roles=roles, devices=devices)
    return None
