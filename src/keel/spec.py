"""Check the complete graph and bind the bytes used to launch each stage."""

import ast
import re
from dataclasses import dataclass
from graphlib import TopologicalSorter
from pathlib import Path

from . import PROTOCOL
from .codec import decode, digest, require
from .schema import bind_runtime, fields, integer, label, mapping, names, profile_for, resources, source
from .workloads import COMMON, command_stage, validate_job

TOKENS = ("input", "output")
LIMITS = (*TOKENS, "seconds")


def units(amounts):
    """Column order of reserved and charged units. Non-billable stages have no cost fields."""
    return tuple(amounts.get(k, 0) for k in TOKENS)


def plugin(base, filename):
    code = source(base, filename).decode()
    definitions = [f for f in ast.parse(code).body if isinstance(f, ast.FunctionDef) and f.name == "run"]
    require(len(definitions) == 1, "plugin must define run(request)")
    args = definitions[0].args
    require(
        len(args.posonlyargs + args.args) == 1
        and not args.kwonlyargs
        and not args.vararg
        and not args.kwarg
        and not args.defaults,
        "expected one plugin argument",
    )
    compile(code, filename, "exec")
    return code


def topology(path):
    raw = path.read_bytes()
    host = decode(raw)
    options = ["devices", "probe", "max_age", "environment", "grace", "reply_bytes"]
    fields(host, ["slots"], [*options, "log_bytes", "pool", "profiles", "backfill", "avoid_busy"])
    require(type(host.get("avoid_busy", False)) is bool, "invalid external occupancy option")
    if "pool" in host:
        require(names(host["pool"]) <= host.get("devices", {}).keys(), "unknown pool member")
    integer(host["slots"], 1)
    bind_runtime(host)
    probe = None
    if host.keys() & {"devices", "probe", "max_age"}:
        require({"devices", "probe", "max_age"} <= host.keys(), "incomplete device topology")
        for device in mapping(host["devices"]).values():
            fields(device, ["kind", "floor"])
            label(device["kind"])
            integer(device["floor"])
        integer(host["max_age"], 1)
        if isinstance(host["probe"], dict):
            from .smi import validate

            validate(host["probe"])
            probe = plugin(Path(__file__).parent, "smi.py")
        else:
            probe = plugin(path.parent, host["probe"])
    return host, probe, digest(raw)


def kernel_hash():
    root = Path(__file__).parent
    return digest({str(p.relative_to(root)): digest(p.read_bytes()) for p in root.rglob("*.py")})


BOOT = kernel_hash()


@dataclass
class Plan:
    config: dict
    inputs: dict
    host: dict
    probe: str | None
    plugins: dict
    manifest: dict

    @property
    def sha(self):
        return digest(self.manifest)

    @property
    def stages(self):
        return self.config["stages"]


def deployment(meta):
    """Share validated kernel and topology bytes only within a single queue scan."""
    host, probe, topology_sha = topology(Path(meta["topology"]))
    require(topology_sha == meta["topology_sha"], "topology drift")
    require(kernel_hash() == BOOT, "protocol or kernel drift")
    return host, probe, topology_sha


def load(path, meta, machine=None):
    path = Path(path)
    raw = path.read_bytes()
    config = decode(raw)
    native = validate_job(config, path.parent)
    config.setdefault("protocol", PROTOCOL)
    host, probe, topology_sha = machine or deployment(meta)
    if native:
        plugins = command_stage(path.parent, config, host)
    else:
        fields(config, ["id", "inputs", "limits", "stages"], [*COMMON, "backoff"])
        plugins = batch_stages(path.parent, config, host)
    if config["policy"] == "strict":
        require(meta["public"], "strict jobs require a queue initialized with a public key")
    require(config["protocol"] == PROTOCOL, "protocol or kernel drift")
    fields(config["limits"], LIMITS)
    for amount in config["limits"].values():
        integer(amount)
    require(isinstance(config.get("backoff", []), list), "expected backoff list")
    for delay in config.get("backoff", []):
        integer(delay, 1)
    if config["mode"] == "batch":
        inputs = source(path.parent, config["inputs"])
    else:
        inputs = b'[{"id":"main"}]'
    rows = decode(inputs)
    require(isinstance(rows, list) and rows, "empty input slice")
    require(all(isinstance(row, dict) and "id" in row for row in rows), "each input must have an id")
    by_id = {label(row["id"]): row for row in rows}
    require(len(rows) == len(by_id), "duplicate item")
    stages = config["stages"]
    summary = {}
    for name, stage in stages.items():
        summary[name] = {field: stage.get(field, {}) for field in ("contract", "needs", "cost", "roles")}
    manifest = dict(
        protocol=PROTOCOL,
        native=native,
        log_roles=plugins["main"]["order"] if native else list(stages),
        mode=config["mode"],
        policy=config["policy"],
        priority=config["priority"],
        strict_priority=config["strict_priority"],
        afterok=config["afterok"],
        afterany=config["afterany"],
        job=config["id"],
        queue=meta["queue"],
        kernel=BOOT,
        config=digest(raw),
        inputs=digest(inputs),
        topology=topology_sha,
        runtime=digest([host, [stage.get("runtime") for stage in stages.values()]]),
        stages=summary,
        plugins={k: digest(v.encode() if isinstance(v, str) else v) for k, v in plugins.items()},
        probe=digest(probe.encode()) if probe else None,
    )
    return Plan(config, by_id, host, probe, plugins, manifest)


def batch_stages(base, config, host):
    stages = mapping(config["stages"])
    plugins = {}
    graph = TopologicalSorter()
    for name, stage in stages.items():
        fields(
            stage,
            ["plugin", "contract", "workers", "timeout"],
            ["needs", "roles", "params", "cost", "profile"],
        )
        require(
            isinstance(stage["contract"], str) and re.fullmatch(r"[\w.-]+/v[1-9]\d*", stage["contract"]),
            "unversioned contract",
        )
        integer(stage["workers"], 1)
        integer(stage["timeout"], 1)
        for field in ("params", "roles", "needs"):
            require(isinstance(stage.get(field, {}), dict), f"expected {field} mapping")
        if "cost" in stage:
            require(config["policy"] == "strict", "billable stages require strict policy")
            fields(stage["cost"], TOKENS)
            for amount in stage["cost"].values():
                integer(amount)
        for role, spec in stage.get("roles", {}).items():
            label(role)
            fields(spec, ["mib"], ["kind", "count", "devices", "share"])
            integer(spec["mib"], 1)
            integer(spec.get("count", 1), 1)
            require(type(spec.get("share", False)) is bool, "invalid sharing option")
            if "devices" in spec:
                names(spec["devices"])
            if "kind" in spec:
                label(spec["kind"])
        defaults, env, search = profile_for(host, stage)
        if defaults:
            require(not stage.get("roles"), "choose stage roles or profile resources")
            if demand := resources(defaults):
                stage["roles"] = {name: demand}
        stage["runtime"] = dict(runtime_env=env, search_path=search)
        needs = stage.get("needs", {})
        for parent, version in needs.items():
            require(
                parent in stages and stages[parent]["contract"] == version, "dependency contract mismatch"
            )
        graph.add(name, *needs)
        plugins[name] = plugin(base, stage["plugin"])
    graph.prepare()
    return plugins
