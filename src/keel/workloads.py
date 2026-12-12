"""Compile reviewed command arrays to one gang and an ordered role graph."""

import hashlib
import os
import re
import shutil
from graphlib import TopologicalSorter
from pathlib import Path

from .codec import require
from .schema import (
    RESOURCES,
    duration,
    fields,
    integer,
    label,
    mapping,
    names,
    profile_for,
    resources,
    text,
)

ROLE = ("command", "profile", "cwd", "sources", *RESOURCES)
STOP = ("SIGTERM", "SIGUSR1", "SIGUSR2", "SIGINT")


def readiness(spec):
    fields(spec, ["type", "timeout"], ["path"])
    kind = spec["type"]
    require(kind in ("tcp", "http", "file"), "unknown readiness probe")
    require(duration(spec["timeout"]) > 0, "empty readiness window")
    if kind == "http":
        path = text(spec.get("path"))
        require(path.startswith(os.sep) and not any(char.isspace() for char in path), "bad health path")
    elif kind == "file" and "path" in spec:
        path = Path(text(spec["path"]))
        require(path.name and not path.is_absolute() and ".." not in path.parts, "unsafe ready file")
    else:
        require("path" not in spec, "unexpected readiness path")


def file_sha(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def frozen_command(base, spec, search):
    argv = spec["command"]
    require(isinstance(argv, list) and argv, "expected an argument vector")
    argv = [text(arg) for arg in argv]
    root = (base / text(spec.get("cwd", "."))).resolve(strict=True)
    require(root.is_dir(), "working directory missing")
    program = argv[0]
    if os.sep in program:
        program = str(root / program)
    resolved = shutil.which(program, path=search)
    require(resolved and os.path.isabs(resolved), f"cannot locate executable {program}")
    argv[0] = resolved
    binary = file_sha(resolved)
    sources = spec.get("sources", [])
    require(isinstance(sources, list), "expected source file list")
    pinned = {}
    for filename in sources:
        path = root / text(filename)
        pinned[str(path)] = file_sha(path)
    # Preserve the original script path, its import root and __file__. Rehash immediately
    # before spawning. The deployment must remain immutable for the life of the job.
    for arg in argv[1:]:
        if arg.endswith((".py", ".sh")) and not arg.startswith("-"):
            path = root / arg
            pinned[str(path)] = file_sha(path)
    return dict(argv=argv, binary=binary, pinned=pinned, cwd=str(root))


def command_stage(base, config, host):
    mode = config["mode"]
    extra = ["seconds", "grace_seconds", "stop_signal", "max_restarts", "transient_exit_codes"]
    if mode == "coupled":
        fields(config, ["id", "mode", "seconds", "roles"], [*COMMON, *extra])
        roles = mapping(config["roles"])
        require(len(roles) > 1, "expected multiple coupled roles")
    else:
        required = ["id", "mode", "seconds", "command"]
        if mode == "batch":
            required.append("inputs")
            extra.append("workers")
        else:
            extra.append("launch")
        fields(config, required, [*ROLE, *COMMON, *extra])
        roles = {"main": {k: config[k] for k in ROLE if k in config}}
    graph = TopologicalSorter()
    demands, commands, services = {}, {}, set()
    for name, spec in roles.items():
        require(re.fullmatch("[a-z][a-z0-9_]*", name), "use lowercase role identifiers")
        fields(spec, ["command"], [*ROLE, "depends_on", "ready"])
        deps = names(spec["depends_on"]) if "depends_on" in spec else set()
        require(deps <= roles.keys(), "unknown prerequisite role")
        services.update(deps)
        graph.add(name, *sorted(deps))
        defaults, env, search = profile_for(host, spec)
        if demand := resources(defaults | spec):
            demands[name] = demand
        if "ready" in spec:
            readiness(spec["ready"])
        commands[name] = frozen_command(base, spec, search) | dict(
            depends_on=sorted(deps), ready=spec.get("ready"), env=env, search=search
        )
    order = list(graph.static_order())
    for name in services:
        require(commands[name]["ready"], "a prerequisite needs a readiness contract")
    require(all(not commands[k]["ready"] or k in services for k in roles), "unused readiness contract")
    stop = config.get("stop_signal", "SIGTERM")
    require(stop in STOP, "unsupported shutdown signal")
    grace = duration(config.get("grace_seconds", host.get("grace", 0.5)))
    codes = config.get("transient_exit_codes", [])
    require(isinstance(codes, list) and all(integer(n, 1) < 256 for n in codes), "invalid transient codes")
    integer(config.get("max_restarts", 0))
    wall = integer(config["seconds"], 1)
    config["limits"] = dict.fromkeys(("input", "output"), 0) | {"seconds": wall}
    stage = dict(
        contract="local/v1",
        workers=integer(config["workers"] if "workers" in config else 1, 1),
        roles=demands,
        timeout=wall,
    )
    config["stages"] = {"main": stage}
    launch = config.get("launch", "single")
    require(launch in ("single", "per_device"), "expected single or per_device launch")
    if launch == "per_device":
        require("main" in demands, "per_device needs a device group")
        count = demands["main"]["count"]
        require(count <= len(host.get("devices", {})), "rank count exceeds inventory")
        order = [f"rank{index}" for index in range(count)]
        commands = {name: commands["main"] for name in order}
    return {"main": dict(commands=commands, order=order, grace=grace, stop=stop, launch=launch)}


COMMON = (
    "protocol",
    "mode",
    "policy",
    "priority",
    "strict_priority",
    "afterok",
    "afterany",
    "pre_dispatch",
    "requires",
)


def validate_job(config, base):
    native = "command" in config or config.get("mode") == "coupled"
    mode = config.setdefault("mode", "batch")
    require(mode in {"continuous", "coupled", "batch"}, "invalid job mode")
    label(config["id"])
    require(native or mode == "batch", "continuous needs a command")
    policy = config.setdefault("policy", "standard" if native else "strict")
    require(policy in {"standard", "strict"}, "unknown policy tier")
    priority = config.setdefault("priority", 0)
    require(type(priority) is int and abs(priority) < 2**63, "invalid priority")
    require(type(config.setdefault("strict_priority", False)) is bool, "invalid strict priority")
    seen = {config["id"]}
    for edge in ("afterok", "afterany"):
        labels = config.get(edge, [])
        if isinstance(labels, str):
            labels = [labels]
        require(isinstance(labels, list), "expected job dependencies")
        if labels:
            group = names(labels)
            require(not group.intersection(seen), "repeated or circular dependency")
            seen.update(group)
        config[edge] = labels
    waits = config.get("pre_dispatch", [])
    require(isinstance(waits, list), "expected a finite retry schedule")
    for delay in waits:
        integer(delay)
    paths = config.get("requires", [])
    require(isinstance(paths, list), "expected prerequisite files")
    config["requires"] = [str(base / text(value)) for value in paths]
    return native
