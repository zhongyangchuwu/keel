"""Shared validation of declarative job, environment and resource fields."""

import math
import os
import re

from .codec import require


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


def duration(value):
    require(type(value) in (int, float) and math.isfinite(value) and value >= 0, "invalid duration")
    return value


def text(value):
    require(isinstance(value, str) and value and "\x00" not in value, "expected nonempty text")
    return value


def variable(name, *, named=False):
    require(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", text(name)), "bad environment name")
    if named and name in {"PYTHONPATH", "PYTHONHASHSEED", "HOME"}:
        return
    protected = {"PATH", "ENV", "BASH_ENV", "TMPDIR", "HOME", "GCONV_PATH", "SHELLOPTS", "IFS"}
    protected.update({"RANK", "LOCAL_RANK", "WORLD_SIZE", "LOCAL_WORLD_SIZE"})
    require(
        name not in protected
        and not name.startswith(("LD_", "DYLD_", "PYTHON", "NVIDIA_", "KEEL_", "MASTER_"))
        and (not name.startswith("CUDA_") or name in {"CUDA_DEVICE_ORDER", "CUDA_DEVICE_MAX_CONNECTIONS"}),
        "reserved environment name",
    )


def check_value(name, value):
    text(value)
    if name == "PYTHONHASHSEED":
        require(
            value == "random" or (re.fullmatch("[0-9]+", value) and int(value) < 2**32), "invalid hash seed"
        )
    if name in {"PYTHONPATH", "HOME"}:
        parts = value.split(os.pathsep) if name == "PYTHONPATH" else [value]
        require(all(os.path.isabs(part) for part in parts), f"{name} must use absolute paths")
    return value


def runtime(profile, base, *, named=False):
    env = dict(base)
    explicit = profile.get("env", {})
    inherited = profile.get("inherit", [])
    require(isinstance(explicit, dict) and isinstance(inherited, list), "invalid environment declaration")
    for name, value in explicit.items():
        variable(name, named=named)
        require(name not in env, "duplicate environment name")
        env[name] = check_value(name, value)
    for name in inherited:
        variable(name, named=named)
        require(name not in env and name in os.environ, f"duplicate or missing environment variable {name}")
        env[name] = check_value(name, os.environ[name])
    return env


RESOURCES = ("gpus", "mib", "exclusive", "kind", "devices")


def resources(options):
    """Empty demand means CPU. Shared placement always requires an explicit peak."""
    count = integer(options.get("gpus", int(bool(options.get("mib")))))
    exclusive = options.get("exclusive", True)
    require(type(exclusive) is bool, "expected exclusive flag")
    if not count:
        require(not set(options).intersection(RESOURCES[1:]), "GPU options without GPU demand")
        return None
    if "mib" in options:
        integer(options["mib"], 1)
    else:
        require(exclusive, "sharing requires an explicit memory peak")
    result = dict(count=count, share=not exclusive, idle=exclusive)
    for key in ("mib", "kind", "devices"):
        if key in options:
            result[key] = options[key]
    if "devices" in result:
        names(result["devices"])
    if "kind" in result:
        label(result["kind"])
    return result


def profile_for(host, spec):
    key = spec.get("profile")
    if key is None:
        return {}, host["runtime_env"], host["search_path"]
    require(label(key) in host.get("profiles", {}), f"unknown profile {key}")
    template = host["profiles"][key]
    env = runtime(template, host["runtime_env"], named=True)
    return template.get("resources", {}), env, template.get("path", host["search_path"])


def bind_runtime(host):
    if "grace" in host:
        duration(host["grace"])
    for key in ("reply_bytes", "log_bytes"):
        if key in host:
            integer(host[key], 1)
    integer(host.get("backfill", 2), 1)
    host["search_path"] = os.environ.get("PATH", os.defpath)
    host["runtime_env"] = runtime({"inherit": host.get("environment", [])}, {})
    if "profiles" in host:
        for template in mapping(host["profiles"]).values():
            fields(template, [], ["env", "inherit", "path", "resources"])
            if "path" in template:
                parts = text(template["path"]).split(os.pathsep)
                require(all(os.path.isabs(part) for part in parts), "profile path must be absolute")
            if "resources" in template:
                fields(template["resources"], [], RESOURCES)
                resources(template["resources"])
            environment = template.get("env", {})
            require(isinstance(environment, dict), "expected environment mapping")
            for name, value in environment.items():
                variable(name, named=True)
                check_value(name, value)
            inherited = template.get("inherit", [])
            require(isinstance(inherited, list), "expected variable names")
            for name in inherited:
                variable(name, named=True)
