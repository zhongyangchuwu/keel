"""Check the complete graph and bind the bytes used to launch each stage."""

import ast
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


def topology(path):
    raw = path.read_bytes()
    nodes = mapping(decode(raw))
    probes = {}
    endpoints = set()
    for name, node in nodes.items():
        fields(node, ["slots"], ["ssh", "python", "devices", "probe", "max_age"])
        integer(node["slots"], 1)
        endpoint = node.get("ssh")
        if "ssh" in node:
            require(isinstance(endpoint, str) and re.fullmatch(r"[\w][\w.@-]*", endpoint), "bad SSH alias")
        require(endpoint not in endpoints, "duplicate node endpoint")
        endpoints.add(endpoint)
        if "python" in node:
            require(isinstance(node["python"], str) and node["python"], "bad interpreter")
        if node.get("devices", {}) != {} or node.keys() & {"probe", "max_age"}:
            require({"devices", "probe", "max_age"} <= node.keys(), "incomplete device topology")
            for device in mapping(node["devices"]).values():
                fields(device, ["kind", "floor"])
                label(device["kind"])
                integer(device["floor"])
            integer(node["max_age"], 1)
            probes[name] = plugin(path.parent, node["probe"])
    return nodes, probes, digest(raw)


def kernel_hash():
    root = Path(__file__).parent
    return digest({str(p.relative_to(root)): digest(p.read_bytes()) for p in root.rglob("*.py")})


BOOT = kernel_hash()


@dataclass
class Plan:
    config: dict
    inputs: dict
    nodes: dict
    probes: dict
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
    nodes, probes, node_sha = topology(Path(meta["topology"]))
    require(node_sha == meta["node_sha"], "topology drift")
    stages = mapping(config["stages"])
    plugins = {}
    graph = TopologicalSorter()
    for name, stage in stages.items():
        fields(
            stage,
            ["plugin", "contract", "nodes", "workers", "timeout"],
            ["needs", "roles", "params", "cost"],
        )
        require(
            isinstance(stage["contract"], str) and re.fullmatch(r"[\w.-]+/v[1-9]\d*", stage["contract"]),
            "unversioned contract",
        )
        require(names(stage["nodes"]) <= nodes.keys(), "unknown node")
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
    manifest = dict(
        protocol=PROTOCOL,
        job=config["id"],
        queue=meta["queue"],
        kernel=BOOT,
        config=digest(raw),
        inputs=digest(inputs),
        topology=node_sha,
        stages={k: {x: v.get(x, {}) for x in ("contract", "needs", "cost")} for k, v in stages.items()},
        plugins={k: digest(v.encode()) for k, v in plugins.items()},
        probes={k: digest(v.encode()) for k, v in probes.items()},
    )
    return Plan(config, by_id, nodes, probes, plugins, manifest)
