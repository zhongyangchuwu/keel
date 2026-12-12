"""CPU commands and a synthetic four-card queue used by research workload tests."""

import sys
from pathlib import Path

from tests.support import Lab, hardware, write


def command(code="pass"):
    return [sys.executable, "-I", "-B", "-u", "-c", code]


def job(name, code="pass", **fields):
    return dict(id=name, mode="continuous", seconds=60, command=command(code)) | fields


def duo(name, server="pass", client="pass", *, health="file", period=2, **fields):
    healthcheck = dict(type=health, timeout=period)
    if health == "http":
        healthcheck["path"] = "/ready"
    roles = {
        "server": dict(command=command(server), ready=healthcheck),
        "client": dict(command=command(client), depends_on=["server"]),
    }
    return dict(id=name, mode="coupled", seconds=30, roles=roles) | fields


def submit(lab, spec):
    path = write(lab.root / (spec["id"] + ".json"), spec)
    result = lab.engine.submit(path)
    lab.shas[spec["id"]] = result["sha"]
    return path


def queue(tmp_path, **host):
    lab = Lab(tmp_path, host=hardware(6) | host)
    write(Path(tmp_path) / "rows.json", [{"id": "row"}])
    return lab


def workload(name, kind, **fields):
    if kind == "gang":
        spec = job(name, gpus=4, exclusive=True, mib=16000)
    elif kind == "pair":
        spec = duo(name)
        spec["roles"]["server"].update(gpus=1, mib=12000, kind="fast")
        spec["roles"]["client"].update(gpus=1, mib=8000, kind="small")
    else:
        spec = job(name, mode="batch", inputs="rows.json")
        if kind == "share":
            spec.update(gpus=1, mib=8000, exclusive=False)
    return spec | fields
