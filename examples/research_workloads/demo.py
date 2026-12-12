"""Four isolated CPU-only exercises of the installed single-host scheduler."""

import json
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from keel.codec import keygen
from keel.engine import Engine
from keel.logs import stream_logs
from keel.views import inspect

HERE = Path(__file__).resolve().parent


def wait_until(check):
    end = time.monotonic() + 20
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.03)
    raise RuntimeError("example did not reach the expected boundary")


def exercise(root):
    key = root / "owner"
    engine = Engine(root / "ledger")
    engine.init(HERE / "machine.json", keygen(key)["public"])

    def report(job):
        view = inspect(engine, job, deep=True)
        assert not view["issues"], view["issues"]
        return view["jobs"][0]

    def submit(job):
        return engine.submit(HERE / f"{job}.json")

    def output(job, role):
        page = next(stream_logs(engine, job, role))
        return "".join(row["text"] for row in page["entries"])

    submit("ddp")
    with ThreadPoolExecutor(1) as pool:
        run = pool.submit(engine.run, "ddp", poll=0.05)
        wait_until(lambda: "bound" in output("ddp", "rank0"))
        engine.control("ddp", drain=True)
        assert run.result() == "drain"
    pause = report("ddp")["latest"]["execution"]
    ranks = list(pause["roles"].values())
    assert len({role["pgid"] for role in ranks}) == len(ranks) == 4
    assert all(role["signals"] == ["SIGUSR1"] and role["exit"] == 0 for role in ranks)
    assert len({tuple(role["endpoint"]) for role in ranks}) == 1
    saved = engine.home / "state" / "ddp" / "main" / "main" / "saved"
    step = int(saved.read_text())
    assert all((saved.parent / f"rank-{i}.saved").read_text() == str(step) for i in range(4))
    engine.requeue("ddp")
    engine.run("ddp", poll=0.1)
    assert f"resume {step}" in output("ddp", "rank0")
    assert report("ddp")["state"] == "done"
    print(
        json.dumps(
            dict(job="ddp", ranks=4, master=ranks[0]["endpoint"], saved=step, resumed=step, state="done")
        )
    )

    submit("pair")
    engine.run(poll=0.1)
    pair = report("pair")
    assert pair["state"] == "done" and "handshake" in output("pair", "client")
    roles = pair["latest"]["execution"]["roles"]
    assert roles["server"]["signals"] == ["SIGTERM"]
    print(json.dumps(dict(job="pair", endpoint=roles["server"]["endpoint"], state="done")))

    submit("fit")
    submit("sweep")
    assert report("sweep")["blocked"] == "waiting_dep: fit"
    engine.run(poll=0.05)
    assert report("fit")["state"] == "done" and report("sweep")["counts"] == {"done": 3}
    scoring = [
        event["detail"]["execution"]["roles"]["main"]
        for event in inspect(engine, "sweep", deep=True)["events"]
        if event["event"] == "done"
    ]
    assert len(scoring) == 3 and max(r["started"] for r in scoring) < min(r["ended"] for r in scoring)
    print(json.dumps(dict(job="sweep", afterok="fit", completed=3, peak=len(scoring))))

    pending = submit("api")
    assert pending["state"] == "pending"
    engine.approve("api", key, pending["sha"])
    engine.control("api", workers=1, stage="decide")
    with ThreadPoolExecutor(1) as pool:
        run = pool.submit(engine.run, "api", poll=0.05)
        wait_until(lambda: report("api")["counts"].get("running") == 1)
        engine.control(
            "api", workers=4, stage="decide", limits={"seconds": 90}, key=key, sha=pending["sha"]
        )
        wait_until(lambda: report("api")["counts"].get("running") == 4)
        run.result()
    held = report("api")
    assert held["state"] == "uncertain"
    engine.run("api")
    (context,) = held["open"]
    files = list((engine.home / "runs" / "api").glob("*/decide/invoice.json"))
    assert len(files) == 6
    intervals = [json.loads(f.with_name("interval.json").read_bytes()) for f in files]
    peak = max(sum(a <= at < b for a, b in intervals) for at, _ in intervals)
    assert peak == 4
    invoice = Path(context["run"]) / "decide" / "invoice.json"
    evidence = root / "evidence.json"
    evidence.write_text(
        json.dumps(
            dict(
                token=context["token"],
                proof="local invoice matched",
                response=json.loads(invoice.read_bytes()),
            )
        )
    )
    seal = engine.resolve("api", key, evidence, "succeeded")
    assert not inspect(engine, "api", deep=True, anchor=seal["head"])["issues"]
    assert report("api")["state"] == "done"
    print(json.dumps(dict(job="api", peak=peak, invoices=len(files), settled=report("api")["spent"])))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as private:
        exercise(Path(private))
