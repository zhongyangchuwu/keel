"""Run both blueprints entirely offline, with ephemeral keys and storage."""

from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from keel.codec import encode, keygen
from keel.engine import Engine
from keel.resources import process
from keel.views import inspect

HERE = Path(__file__).resolve().parent


def main():
    together = Barrier(4, timeout=15)

    def offline(node, code, request, devices, timeout, lock=None):
        # Only the synthetic role IDs travel in JSON. Never forward an SSH target or expose devices.
        stage = request.get("stage")
        if stage == "decide":
            assert not devices
            together.wait()  # Four simultaneous decision permits, without sleeps or paid requests.
        if stage == "replay":
            assert node.get("ssh") == "offline.invalid" and len(devices) == 1
        if stage == "end_to_end":
            assert len(set(devices)) == 2 and set(request["roles"]) == {"policy", "sim"}
        return process({}, code, request, [], timeout, lock)

    with TemporaryDirectory() as directory:
        root = Path(directory)
        key = root / "reviewer"
        engine = Engine(root / "queue", transport=offline)
        engine.init(HERE / "topology.json", keygen(key)["public"])
        for job in ("paired", "split"):
            sha = engine.submit(HERE / f"{job}.json")["sha"]
            if job == "paired":
                engine.approve(job, key, sha)
                engine.run(job)
            else:
                for name in ("prepare", "decide"):
                    engine.approve(job, key, sha, name)
                engine.run(job, "prepare")
                engine.run(job, "decide")
                before = inspect(engine, job)["jobs"][0]
                assert before["counts"]["done"] == 8
                assert not before["stages"]["replay"]["approved"]
                engine = Engine(root / "queue", transport=offline)
                for name in ("replay", "audit"):
                    engine.approve(job, key, sha, name)
                    engine.run(job, name)
                assert inspect(engine, job)["jobs"][0]["spent"] == before["spent"]
            report = inspect(engine, job, deep=True)
            assert not report["issues"] and report["jobs"][0]["state"] == "done"
            if job == "split":
                for sha in report["artifacts"]["audit"].values():
                    assert engine.object(sha)["response"]["data"]["matches"]
            print(encode(report["jobs"][0]))


if __name__ == "__main__":
    main()
