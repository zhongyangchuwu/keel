"""Independent lab fixtures. Nothing here queries a GPU, network endpoint or live process."""

import json
from collections import Counter
from copy import deepcopy
from pathlib import Path
from threading import Lock

from keel.codec import keygen
from keel.engine import Engine
from keel.views import inspect

GIB = 1024
COST = {"input": 10, "output": 5}
ACTUAL = {"input": 7, "output": 3}
PAIR = {"policy": {"kind": "fast", "mib": 12 * GIB}, "sim": {"kind": "small", "mib": 8 * GIB}}
PLUGIN = """def run(r):
    return {"status": "ok", "key": r["key"], "contract": r["contract"], "data": r["item"],
            "usage": {"input": 0, "output": 0}}
"""


def write(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False))
    return path


def read(path):
    return json.loads(path.read_bytes())


def node(slots=4):
    return {
        "slots": slots,
        "probe": "probe.py",
        "max_age": 10,
        "devices": {
            name: {"kind": kind, "floor": 6 * GIB}
            for name, kind in zip("abcd", ("fast", "small", "fast", "small"))
        },
    }


def stage(**changes):
    return dict(plugin="plugin.py", nodes=["local"], contract="value/v1", workers=4, timeout=10) | changes


def response(ctx, **changes):
    return (
        dict(
            status="ok",
            key=ctx["key"],
            contract=ctx["contract"],
            usage=ACTUAL.copy() if ctx["cost"] else dict(input=0, output=0),
            data=ctx["item"],
        )
        | changes
    )


def rejection(ctx):
    return dict(status=429, key=ctx["key"], admitted=False, proof="provider-confirmed-not-accepted")


class Clock:
    def __init__(self):
        self.now = 1000

    def __call__(self):
        return self.now


class Fake:
    """The provider's count is independent of the scheduler's state and does not deduplicate."""

    def __init__(self):
        self.lock = Lock()
        self.samples = {d: {"free": 32 * GIB, "pids": []} for d in "abcd"}
        self.charges = Counter()
        self.calls = []
        self.probes = 0
        self.mode = "ok"
        self.sensor_error = False

    def __call__(self, node_config, code, request, devices, timeout, lock=None):
        with self.lock:
            if request["kind"] == "probe":
                self.probes += 1
                if self.sensor_error:
                    raise OSError("no sensor")
                return {d: deepcopy(self.samples[d]) for d in devices}
            self.calls.append(deepcopy(request))
            if self.mode == "429":
                return rejection(request)
            if request["cost"]:
                self.charges[request["key"]] += 1
            if self.mode == "timeout":
                raise TimeoutError("lost response")
            if self.mode == "ambiguous":
                return rejection(request) | {"usage": ACTUAL}
            if self.mode == "partial":
                return '{"status":'
            if self.mode == "drift":
                return response(request, contract="other/v99")
            return response(request)


class Lab:
    def __init__(self, root, *, nodes=None, fake=None):
        self.root = Path(root)
        self.root.mkdir(exist_ok=True)
        self.key = self.root / "owner"
        self.home = self.root / "queue"
        self.plugin = self.root / "plugin.py"
        self.plugin.write_text(PLUGIN)
        (self.root / "probe.py").write_text("def run(request):\n    return {}\n")
        self.topology = write(self.root / "nodes.json", nodes or {"local": {"slots": 4}})
        self.clock = Clock()
        self.fake = fake or Fake()
        self.engine = self.restart()
        self.public = keygen(self.key)["public"]
        self.engine.init(self.topology, self.public)
        self.shas = {}

    def restart(self):
        self.engine = Engine(self.home, clock=self.clock, transport=self.fake)
        return self.engine

    def prepare(self, job="run", *, stages=None, count=8, **changes):
        inputs = self.root / (job + "-items.json")
        write(inputs, [dict(id=f"case-{i}", value=i) for i in range(count)])
        cfg = (
            dict(
                id=job,
                protocol="keel/v1",
                inputs=inputs.name,
                limits=dict(input=10000, output=5000, seconds=1000),
                backoff=[3, 7],
                stages=stages or {"decide": stage(cost=COST)},
            )
            | changes
        )
        return write(self.root / (job + ".json"), cfg)

    def submit(self, job="run", *, approved=True, **kwargs):
        path = self.prepare(job, **kwargs)
        self.shas[job] = self.engine.submit(path)["sha"]
        if approved:
            self.approve(job)
        return path

    def approve(self, job="run", name=None):
        return self.engine.approve(job, self.key, self.shas[job], name)

    def view(self, job="run"):
        return inspect(self.engine, job)["jobs"][0]

    def tasks(self, job="run"):
        with self.engine.transaction(read=True) as db:
            return [dict(t) for t in db.execute("SELECT * FROM tasks WHERE job=? ORDER BY rowid", (job,))]

    def evidence(self, ctx, reply):
        return write(
            self.root / "evidence.json", dict(token=ctx["token"], proof="verified", response=reply)
        )


def tree_signature(root):
    return {
        p.relative_to(root): (
            p.stat().st_mtime_ns,
            p.stat().st_size,
            p.read_bytes() if p.is_file() else None,
        )
        for p in (root, *root.rglob("*"))
    }
