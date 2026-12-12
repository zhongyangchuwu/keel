"""Mandatory source gate. Only configuration or a reviewed plugin may carry domain constants."""

import ast
import re
import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOMAIN = re.compile(r"spotter|robocasa|astra|davian", re.I)
ABSOLUTE = re.compile(r"(?:^|[\s=])(?:/(?!/)|[a-z]:[\\/]|\\\\)", re.I)
MODEL = re.compile(r"\b(?:gpt|claude|gemini|qwen|llama|deepseek|mistral|o[134])(?:[.-]?\d|[-:/])", re.I)
DEVICE = re.compile(
    r"gpu|cuda|visible_devices|device_?(?:ids?|index|ordinal)|^devices?$|sim_card|policy_card", re.I
)
PORT = re.compile(r"(?:^|_)ports?(?:_|$)|port_base|master_port|listen_port", re.I)
BUDGET = re.compile(
    r"budget|tokens?|backoff|headroom|_mib|_gib|timeout|(?:^|_)limits?$|(?:^|_)cost$|wall_?(?:time|clock)|"
    r"^(?:input|output|seconds|floor|mib|wall|worker[s]?|parallelism)$",
    re.I,
)
TEXT_VALUE = re.compile(
    r"(?:\b(?:gpus?|cuda|ports?|devices?|token_budget|timeout|budget)\s*[=:#_-]?\s*\d+|"
    r"(?://[\w-]+|localhost|\b[\w.-]+\.[a-z]{2,}|(?:\d+\.){3}\d+):\d+\b|"
    r"\b\d+(?:\.\d+)?\s*(?:[mg]i?b|tokens?)\b|"
    r"\b(?:model|CUDA_VISIBLE_DEVICES)\s*[=:]\s*\S+)",
    re.I,
)


def violations(source):
    """Find constants, including defaults, aliases, dictionaries and constructed literals."""
    tree = ast.parse(source)
    found = set()
    aliases = {}
    fragments = {part for f in ast.walk(tree) if isinstance(f, ast.JoinedStr) for part in f.values[1:]}

    def flag(node, reason):
        found.add((node.lineno, reason))

    def values(node):
        if isinstance(node, ast.Name):
            yield from aliases.get(node.id, ())
        elif isinstance(node, ast.Constant):
            yield node.value
        elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            for elt in node.elts:
                yield from values(elt)
        elif isinstance(
            node,
            (
                ast.BinOp,
                ast.UnaryOp,
                ast.DictComp,
                ast.ListComp,
                ast.SetComp,
                ast.JoinedStr,
                ast.FormattedValue,
                ast.IfExp,
            ),
        ):
            for child in ast.iter_child_nodes(node):
                yield from values(child)
        elif isinstance(node, ast.Dict):
            for child in [*node.keys, *node.values]:
                yield from values(child)
        elif isinstance(node, ast.Call) and ast.unparse(node.func) in (
            "int",
            "float",
            "str",
            "range",
            "tuple",
            "list",
            "dict",
            "set",
        ):
            for arg in node.args:
                yield from values(arg)

    def context(node, key, value):
        name = key.strip("-").replace("-", "_").lower()
        numeric = any(
            type(x) in (int, float) or isinstance(x, str) and re.search(r"\d", x) for x in values(value)
        )
        if numeric and (DEVICE.search(name) or PORT.search(name) or BUDGET.search(name)):
            flag(node, f"numeric domain value in {key}")
        if "model" in name and any(isinstance(x, str) and x for x in values(value)):
            flag(node, f"fixed model in {key}")

    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    aliases[target.id] = list(values(node.value))

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
            text = node.value if isinstance(node.value, str) else node.value.decode(errors="replace")
            path_text = "x" + text if node in fragments else text
            if ABSOLUTE.search(path_text) or any(test.search(text) for test in (DOMAIN, MODEL, TEXT_VALUE)):
                flag(node, "forbidden literal")
        if isinstance(node, (ast.BinOp, ast.JoinedStr)):
            parts = list(values(node))
            if parts and all(isinstance(s, str) for s in parts) and DOMAIN.search("".join(parts)):
                flag(node, "constructed domain name")
        if isinstance(node, (ast.List, ast.Tuple)):
            for key, val in zip(node.elts, node.elts[1:]):
                if (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                    and key.value.startswith("--")
                ):
                    context(node, key.value, val)
        if isinstance(node, ast.Compare):
            left = node.left
            if isinstance(left, (ast.Name, ast.Attribute, ast.Subscript)):
                name = (
                    ast.unparse(left.slice).strip("'\"")
                    if isinstance(left, ast.Subscript)
                    else ast.unparse(left).split(".")[-1]
                )
                for val in node.comparators:
                    context(node, name, val)
        if isinstance(node, ast.ImportFrom) and DOMAIN.search(node.module or ""):
            flag(node, "domain import")
        if isinstance(node, (ast.Name, ast.arg, ast.Attribute, ast.FunctionDef, ast.ClassDef, ast.alias)):
            name = next(
                getattr(node, field) for field in ("id", "arg", "attr", "name") if hasattr(node, field)
            )
            if DOMAIN.search(name) or DOMAIN.search(getattr(node, "asname", "") or ""):
                flag(node, "domain identifier")
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Subscript):
                    context(node, ast.unparse(target.slice).strip("'\""), node.value)
                else:
                    context(node, ast.unparse(target).split(".")[-1], node.value)
        if isinstance(node, ast.Dict):
            for key, val in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    context(node, key.value, val)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            a = node.args
            if hasattr(node, "name"):
                for statement in node.body:
                    if isinstance(statement, ast.Return):
                        context(statement, node.name, statement.value)
            for arg, default in zip(reversed(a.posonlyargs + a.args), reversed(a.defaults)):
                context(node, arg.arg, default)
            for arg, default in zip(a.kwonlyargs, a.kw_defaults):
                context(node, arg.arg, default)
        if isinstance(node, ast.Call):
            function = ast.unparse(node.func)
            if function.endswith((".device", ".set_device", ".cuda")) and node.args:
                context(node, "gpu", node.args[0])
            for kw in node.keywords:
                context(kw, kw.arg or "", kw.value)
                if kw.arg == "default" and node.args and isinstance(node.args[0], ast.Constant):
                    context(kw, str(node.args[0].value), kw.value)
            if (
                function.endswith((".bind", ".connect"))
                and node.args
                and isinstance(node.args[0], ast.Tuple)
            ):
                context(node, "port", node.args[0])
            if function.endswith((".get", ".setdefault", "getenv")) and len(node.args) > 1:
                key = node.args[0]
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    context(node, key.value, node.args[1])
    return sorted(found)


def test_entire_package_has_no_domain_literals():
    sources = list((ROOT / "src" / "keel").rglob("*.py"))
    assert sources
    failures = {str(p.relative_to(ROOT)): issues for p in sources if (issues := violations(p.read_text()))}
    assert failures == {}


@pytest.mark.parametrize(
    "source",
    [
        'root = Path("/srv/experiment")',
        'x = f"/tmp/{name}"',
        r'p = r"C:\jobs\new"',
        'argv = ["--root=/var/lib"]',
        "gpu = 0",
        "if gpu == 0: pass",
        "import os as Spotter",
        'x = cfg.get("input", 0)',
        'x = cfg.get("output", 0)',
        "GPU_IDS = [2, 6]",
        "GPU_PORTS = {i: 8000 + i for i in range(4)}",
        "GPU_COUNTS = (1, 2, 4)",
        "port = 9430",
        'config = {"port": 80}',
        'sock.bind(("", 7331))',
        'url = "http://127.0.0.1:8000"',
        'CUDA_VISIBLE_DEVICES = "2,3"',
        'd["CUDA_VISIBLE_DEVICES"] = "0"',
        'target = "cuda:1"',
        'name = "sPoTTeR"',
        "from robocasa import launcher",
        'tag = "as" + "tra"',
        "def serve(davian): pass",
        'x = "GPT-6"',
        'def execute(model="foo"): pass',
        'args.add_argument("--input-tokens", default=900)',
        'cfg.get("output_tokens", 12345)',
        "limit = 400_000",
        "limits = dict(input=42)",
        "A=9\nMAX_BUDGET=A",
        'fn(model_name="abc")',
        'SETTINGS = {"model": "generic", "token_budget": 9}',
        "def f(*, port=22): pass",
        'x = ["--gpus", "0,1"]',
        'd = ["--master-port", "30200"]',
        's = "--gpus=3"',
        'if cfg["gpu"] == 4: pass',
        "if cfg.port < 65535: pass",
        "value = torch.device(3)",
        "def get_port(): return 8042",
        'os.getenv("MASTER_PORT", "2020")',
        's = "https://host:8443/api"',
        'parameters = {"wall_time": 10800}',
        "MAX_INPUT_LIMIT = 700",
        'cfg = {"input": 0}',
        "timeout_seconds = 120",
        "DEADLINE_BUDGET = 24 * 3600",
    ],
)
def test_gate_can_fail(source):
    assert violations(source), source


def test_dynamic_values_are_legal():
    assert not violations(
        'gpu = settings["gpu"]\nport = cfg.port\nmodel = args.model\nworkers = cfg["workers"]'
    )


def test_sloc_gate_includes_every_installed_module():
    stats = runpy.run_path(str(ROOT / "tools" / "sloc.py"))
    report = stats["report"]()
    assert report["baseline"] == 3436
    sources = sorted((ROOT / "src").rglob("*.py"))
    counts = {str(path.relative_to(ROOT)): stats["sloc"](path.read_text()) for path in sources}
    assert report["modules"] == counts and report["kernel"] == sum(counts.values()) > 0
    # Keep the historical 50% threshold visible, including a failing result for an oversized build.
    assert report["ceiling"] == 1718
    assert report["passed"] == (report["kernel"] <= 1718), report
