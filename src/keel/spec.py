"""Check the complete graph and bind the bytes used to launch each stage."""

import ast
import math
import os
import re
from dataclasses import dataclass
from graphlib import TopologicalSorter
from pathlib import Path

from . import PROTOCOL
from .codec import decode, digest, require

TOKENS = ("input", "output")
LIMITS = (*TOKENS, "seconds")


def units(amounts):
    """Column order of reserved and charged units. Non-billable stages have no cost fields."""
    return tuple(amounts.get(k, 0) for k in TOKENS)


def fields(value, required, optional=()):
    require(
        isinstance(value, dict) and set(required) <= value.keys() <= set(required) | set(optional),
        f"expected fields {required}, optional {optional}",
    )


def integer(n, minimum=0):
    require(type(n) is int and minimum <= n < 2**63, "integer outside allowed range")
    return n


def label(name):
    require(isinstance(name, str) and re.fullmatch(r"[\w][\w.:-]*", name), "invalid identifier")
    return name


def mapping(value):
    require(isinstance(value, dict) and value, "expected a nonempty mapping")
    for name in value:
        label(name)
    return value


def names(value):
    require(isinstance(value, list) and value and len(set(value)) == len(value), "expected distinct IDs")
    return {label(name) for name in value}


def source(base, filename):
    require(isinstance(filename, str) and filename, "expected a file name")
    return (base / filename).read_bytes()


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


def bind_runtime(host):
    if "grace" in host:
        grace = host["grace"]
        require(type(grace) in (int, float) and math.isfinite(grace) and grace >= 0, "invalid grace")
    if "reply_bytes" in host:
        integer(host["reply_bytes"], 1)
    host["search_path"] = os.environ.get("PATH", os.defpath)
    selected = {}
    variables = host.get("environment", [])
    require(isinstance(variables, list), "expected environment variable names")
    protected = {"PATH", "ENV", "BASH_ENV", "TMPDIR", "HOME", "GCONV_PATH", "SHELLOPTS"}
    for name in variables:
        require(isinstance(name, str) and re.fullmatch(r"[A-Za-z_]\w*", name), "bad environment name")
        require(
            name not in protected
            and name not in selected
            and not name.startswith(("LD_", "DYLD_", "PYTHON", "CUDA_", "NVIDIA_", "KEEL_")),
            "reserved or duplicate environment name",
        )
        require(name in os.environ, f"missing environment variable {name}")
        selected[name] = os.environ[name]
    host["runtime_env"] = selected


def topology(path):
    raw = path.read_bytes()
    host = decode(raw)
    fields(host, ["slots"], ["devices", "probe", "max_age", "environment", "grace", "reply_bytes"])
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


def load(path, meta):
    path = Path(path)
    raw = path.read_bytes()
    config = decode(raw)
    fields(config, ["id", "protocol", "inputs", "limits", "stages"], ["backoff"])
    require(config["protocol"] == PROTOCOL and kernel_hash() == BOOT, "protocol or kernel drift")
    label(config["id"])
    fields(config["limits"], LIMITS)
    for amount in config["limits"].values():
        integer(amount)
    require(isinstance(config.get("backoff", []), list), "expected backoff list")
    for delay in config.get("backoff", []):
        integer(delay, 1)
    inputs = source(path.parent, config["inputs"])
    rows = decode(inputs)
    require(isinstance(rows, list) and rows, "empty input slice")
    require(all(isinstance(row, dict) and "id" in row for row in rows), "each input must have an id")
    by_id = {label(row["id"]): row for row in rows}
    require(len(rows) == len(by_id), "duplicate item")
    host, probe, topology_sha = topology(Path(meta["topology"]))
    require(topology_sha == meta["topology_sha"], "topology drift")
    stages = mapping(config["stages"])
    plugins = {}
    graph = TopologicalSorter()
    for name, stage in stages.items():
        fields(
            stage,
            ["plugin", "contract", "workers", "timeout"],
            ["needs", "roles", "params", "cost"],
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
        needs = stage.get("needs", {})
        for parent, version in needs.items():
            require(
                parent in stages and stages[parent]["contract"] == version, "dependency contract mismatch"
            )
        graph.add(name, *needs)
        plugins[name] = plugin(path.parent, stage["plugin"])
    graph.prepare()
    summary = {}
    for name, stage in stages.items():
        summary[name] = {field: stage.get(field, {}) for field in ("contract", "needs", "cost")}
    manifest = dict(
        protocol=PROTOCOL,
        job=config["id"],
        queue=meta["queue"],
        kernel=BOOT,
        config=digest(raw),
        inputs=digest(inputs),
        topology=topology_sha,
        runtime=digest(host),
        stages=summary,
        plugins={k: digest(v.encode()) for k, v in plugins.items()},
        probe=digest(probe.encode()) if probe else None,
    )
    return Plan(config, by_id, host, probe, plugins, manifest)
