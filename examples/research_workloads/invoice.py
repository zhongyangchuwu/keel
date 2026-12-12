"""Simulate an independent bill before a response can reach the dispatcher."""

import json
import os
import time
from pathlib import Path


def run(request):
    assert os.environ["DRY_RUN"] == "yes" and not os.environ["CUDA_VISIBLE_DEVICES"]
    start = time.monotonic_ns()
    time.sleep(2)
    interval = [start, time.monotonic_ns()]
    result = dict(
        key=request["key"],
        status="ok",
        contract=request["contract"],
        data={"decision": request["item"]["id"]},
        usage=dict(input=7, output=3),
    )
    invoice = Path(os.environ["KEEL_ATTEMPT_DIR"]) / "invoice.json"
    (invoice.parent / "interval.json").write_text(json.dumps(interval))
    with invoice.open("x") as output:
        json.dump(result, output)
        output.flush()
        os.fsync(output.fileno())
    print("invoiced", request["item"]["id"], flush=True)
    if request["item"]["id"] == "lost":
        raise ConnectionError("mock payment recorded before the reply was lost")
    return result
