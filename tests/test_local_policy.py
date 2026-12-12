"""Real local argv and profile boundaries, plus explicit cancellation semantics."""

import sys

import pytest

from keel.execution import process
from keel.views import inspect
from tests.research import job, submit
from tests.support import Lab, write


def test_direct_python_file_has_real_location_and_sibling_import(tmp_path):
    package = tmp_path / "project" / "entry"
    package.mkdir(parents=True)
    (package / "adjacent.py").write_text("word = 'local'\n")
    script = package / "app.py"
    script.write_text(
        "from pathlib import Path\nfrom adjacent import word\n"
        f"assert word == 'local' and Path(__file__).resolve() == Path({str(script)!r})\n"
    )
    lab = Lab(tmp_path, fake=process)
    submit(lab, job("direct", command=[sys.executable, "-B", "entry/app.py"], cwd="project"))
    assert lab.engine.step("direct") == "done"


def test_whitelisted_profile_for_module_environment_and_drift(tmp_path, monkeypatch):
    package = tmp_path / "library"
    package.mkdir()
    content = package / "entry.py"
    content.write_text(
        "import os\n"
        f"assert os.environ['HOME'] == {str(tmp_path)!r}\n"
        "assert os.environ['PYTHONHASHSEED'] == '19'\n"
        "assert 'UNREVIEWED' not in os.environ\n"
        "assert os.environ['CUDA_VISIBLE_DEVICES'] == ''\n"
    )
    monkeypatch.setenv("UNREVIEWED", "must not leak")
    monkeypatch.setenv("PYTHONHASHSEED", "19")
    profile = dict(env=dict(PYTHONPATH=str(package), HOME=str(tmp_path)), inherit=["PYTHONHASHSEED"])
    lab = Lab(tmp_path, fake=process, host={"slots": 2, "profiles": {"named": profile}})
    entry = [sys.executable, "-B", "-m", "entry"]
    submit(lab, job("go", command=entry, sources=["library/entry.py"], profile="named"))
    monkeypatch.setenv("PYTHONHASHSEED", "20")
    with pytest.raises(ValueError, match="drift"):
        lab.engine.step("go")
    monkeypatch.setenv("PYTHONHASHSEED", "19")
    assert lab.engine.step("go") == "done"


def test_cancel_before_launch_closes_batch_and_keeps_completed_rows(tmp_path):
    lab = Lab(tmp_path)
    write(tmp_path / "items.json", [dict(id=str(x)) for x in range(3)])
    submit(lab, job("a", mode="batch", inputs="items.json"))
    assert lab.engine.step("a") == "done"
    permit, _ = lab.engine._claim("a")
    lab.engine.cancel("a")
    assert lab.engine._execute(permit) == "aborted"
    row = lab.view("a")
    assert row["terminal"] and row["state"] == "aborted"
    assert row["counts"] == {"done": 1, "aborted": 2}
    lab.engine.control("a", drain=False)
    assert lab.engine.step("a") is None
    assert lab.engine.requeue("a")["requeued"] == 2
    assert lab.engine.run("a") == "idle"
    assert lab.view("a")["counts"] == {"done": 3}
    assert not inspect(lab.engine, "a", deep=True)["issues"]


def test_cancel_waiting_job_is_terminal_and_unlocks_afterany(tmp_path):
    lab = Lab(tmp_path)
    submit(lab, job("upstream"))
    submit(lab, job("waiting", afterok="upstream"))
    submit(lab, job("post", afterany="waiting"))
    lab.engine.cancel("waiting")
    assert lab.view("waiting")["state"] == "aborted"
    assert lab.view("waiting")["terminal"]
    assert lab.engine.step("post") == "done"
    assert lab.engine.step("upstream") == "done"
    assert lab.engine.step("waiting") is None


@pytest.mark.parametrize(
    "key,bad",
    [
        ("HOME", "relative"),
        ("PYTHONPATH", "."),
        ("PYTHONPATH", "/absolute:"),
        ("PYTHONHASHSEED", "-1"),
        ("PYTHONHASHSEED", "4294967296"),
        ("PYTHONHASHSEED", "1.2"),
        ("PYTHONHOME", "/tmp"),
        ("CUDA_VISIBLE_DEVICES", "fake"),
        ("NVIDIA_VISIBLE_DEVICES", "none"),
    ],
)
def test_named_profile_does_not_admit_unstable_or_reserved_values(tmp_path, key, bad):
    with pytest.raises(ValueError):
        Lab(tmp_path, host=dict(slots=1, profiles={"bad": {"env": {key: bad}}}))


@pytest.mark.parametrize("key", ["HOME", "PYTHONPATH", "PYTHONHASHSEED"])
def test_only_explicit_named_environment_profiles_are_eligible(tmp_path, monkeypatch, key):
    monkeypatch.setenv(key, "19" if key == "PYTHONHASHSEED" else str(tmp_path))
    with pytest.raises(ValueError, match="reserved"):
        Lab(tmp_path, host=dict(slots=1, environment=[key]))


def test_signed_runtime_cannot_inherit_changed_profile_after_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = dict(slots=1, profiles={"custom": dict(inherit=["HOME"], env={"PYTHONHASHSEED": "random"})})
    lab = Lab(tmp_path, host=settings)
    submit(lab, job("signed", policy="strict", profile="custom"))
    lab.approve("signed")
    permit, _ = lab.engine._claim("signed")
    monkeypatch.setenv("HOME", str(tmp_path / "new"))
    with pytest.raises(ValueError, match="manifest drift"):
        lab.engine._execute(permit)
    assert not lab.fake.calls
    assert lab.engine.recover("signed")["recovered"][permit.context["token"]] == "ready"


def test_cancel_standard_plugin_stops_worker_and_keeps_strict_path_separate(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from tests.os_support import eventually
    from tests.support import stage

    lab = Lab(tmp_path, fake=process)
    lab.plugin.write_text("def run(request):\n    import time\n    time.sleep(12)\n")
    for policy, expected in (("standard", "aborted"), ("strict", "uncertain")):
        lab.submit(policy, policy=policy, approved=policy == "strict", count=1, stages={"s": stage()})
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(lab.engine.step, policy)
            assert eventually(lambda: any(t["launched"] for t in lab.view(policy)["open"]))
            assert lab.engine.cancel(policy)["requested"] == 1
            assert pending.result(timeout=10) == expected
        assert lab.view(policy)["state"] == expected
        assert lab.view(policy)["terminal"] == (policy == "standard")
        assert not inspect(lab.engine, policy, deep=True)["issues"]


def test_recovery_of_abandoned_cancelled_reservation_is_terminal(tmp_path):
    lab = Lab(tmp_path)
    submit(lab, job("cancelled"))
    permit, _ = lab.engine._claim("cancelled")
    lab.engine.cancel("cancelled")
    permit.lock.close()
    result = lab.restart().recover("cancelled")
    assert result["recovered"][permit.context["token"]] == "aborted"
    row = lab.view("cancelled")
    assert row["terminal"] and row["state"] == "aborted"
    assert not lab.fake.calls


def test_signed_abort_of_one_row_keeps_remaining_work_live(tmp_path):
    lab = Lab(tmp_path)
    lab.submit(count=2)
    lab.fake.mode = "timeout"
    assert lab.engine.step("run") == "uncertain"
    (ctx,) = lab.view("run")["open"]
    bill = dict(key=ctx["key"], status="aborted", usage=dict(input=0, output=0))
    lab.engine.resolve("run", lab.key, lab.evidence(ctx, bill), "aborted")
    row = lab.view("run")
    assert row["state"] == "aborted" and not row["terminal"]
    lab.fake.mode = "ok"
    assert lab.engine.step("run") == "done"
    assert lab.view("run")["terminal"]
    assert not inspect(lab.engine, "run", deep=True)["issues"]


def test_cancel_after_controller_loss_cannot_erase_batch_uncertainty(tmp_path):
    from keel.codec import encode

    lab = Lab(tmp_path)
    write(tmp_path / "row.json", [{"id": "a"}])
    submit(lab, job("issued", mode="batch", inputs="row.json"))
    permit, _ = lab.engine._claim("issued")
    with permit.lock:
        ctx, _ = lab.engine._activate(permit)
        permit.lock.write(encode(dict(cause="disconnect", failed_role=None)).encode())
    lab.engine.cancel("issued")
    report = lab.engine.recover("issued")
    assert report["recovered"][ctx["token"]] == "uncertain"
    assert lab.view("issued")["uncertain_count"] == 1
    assert not lab.view("issued")["terminal"]
