"""Child only. Never accepts a target PID. Death points are in this process's own code."""

import json
import os
import signal
import sys
from pathlib import Path
from unittest.mock import patch

from keel import ledger
from keel.engine import Engine
from tests.support import rejection, response

CUTS = (
    "transaction",
    "reserved",
    "arming",
    "activated",
    "billed",
    "partial",
    "temporary",
    "linked",
    "receipt",
    "publishing",
    "object",
    "closing",
    "committed",
    "rejected",
)


def worker(root, cut, now):
    def die(phase):
        if cut == phase:
            assert os.getpgid(0) == os.getsid(0) == os.getpid()
            os.write(sys.stdout.fileno(), f"cut={phase}\n".encode())
            os.kill(os.getpid(), signal.SIGKILL)

    def transport(node, code, request, devices, timeout, lock):
        if cut == "rejected":
            return rejection(request)
        # This is an independent, non-idempotent mock provider.
        record = dict(key=request["key"], item=request["item"]["id"], token=request["token"])
        with (root / "bills").open("ab", buffering=0) as stream:
            stream.write((json.dumps(record) + "\n").encode())
            os.fsync(stream.fileno())
        die("billed")
        return response(request)

    class Victim(Engine):
        def _issue(self, *args):
            permit = super()._issue(*args)
            die("transaction")
            return permit

        def _activate(self, permit):
            die("reserved")
            result = super()._activate(permit)
            die("activated")
            return result

        def event(self, db, job, event, **kwargs):
            super().event(db, job, event, **kwargs)
            if event == "activated":
                die("arming")
            if event == "done":
                die("closing")

    engine = Victim(root / "queue", clock=lambda: now, transport=transport)
    original = ledger.publish
    link = os.link

    def publish(path, raw):
        if cut == "partial" and path.parent.name == "receipts":
            path.write_bytes(raw[: len(raw) // 2])
            die("partial")
        original(path, raw)
        if path.parent.name == "receipts":
            die("receipt")
            die("rejected")
        else:
            die("object")

    def before_link(source, dest, **kwargs):
        if Path(dest).parent.name == "receipts":
            die("temporary")
        else:
            die("publishing")
        link(source, dest, **kwargs)
        if Path(dest).parent.name == "receipts":
            die("linked")

    with patch.object(ledger, "publish", publish), patch.object(os, "link", before_link):
        if cut == "restart":
            engine.recover("run")
        engine.step("run")
        die("committed")


if __name__ == "__main__":
    worker(Path(sys.argv[1]), sys.argv[2], float(sys.argv[3]))
