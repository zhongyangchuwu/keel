import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from keel import PROTOCOL
from keel.cli import main
from keel.codec import keygen
from tests.support import Lab, response, tree_signature, write


def invoke(capsys, *args, ok=True, json_first=False):
    argv = [str(x) for x in args]
    argv = ["--json", *argv] if json_first else [*argv, "--json"]
    result = main(argv)
    captured = capsys.readouterr()
    assert not captured.err
    assert len(captured.out.splitlines()) == 1
    row = json.loads(captured.out)
    assert row["ok"] is ok and row["protocol"] == PROTOCOL, row
    assert result == (0 if ok else 1)
    return row


def test_all_commands_have_a_machine_contract(tmp_path, capsys, monkeypatch):
    home = tmp_path / "state"
    monkeypatch.setenv("KEEL_HOME", str(home))
    private = tmp_path / "reviewer"
    public = invoke(capsys, "keygen", private)["data"]["public"]
    assert len(public) == 64 and private.stat().st_mode & 0o777 == 0o600
    nodes = write(tmp_path / "nodes.json", {"local": {"slots": 2}})
    invoke(capsys, "init", nodes, "--public", public, json_first=True)
    with sqlite3.connect((home / "queue.db").as_uri() + "?mode=ro", uri=True) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    write(tmp_path / "rows.json", [dict(id="x")])
    (tmp_path / "job.py").write_text("def run(r):\n    raise TimeoutError('paid?')\n")
    cfg = write(
        tmp_path / "job.json",
        {
            "id": "example",
            "protocol": PROTOCOL,
            "inputs": "rows.json",
            "limits": {"input": 50, "output": 25, "seconds": 100},
            "stages": {
                "decide": {
                    "plugin": "job.py",
                    "nodes": ["local"],
                    "contract": "result/v2",
                    "timeout": 15,
                    "workers": 2,
                    "cost": {"input": 10, "output": 5},
                }
            },
        },
    )
    submit = invoke(capsys, "submit", cfg)["data"]
    assert submit["state"] == "pending"
    error = invoke(capsys, "run", "example", ok=False)
    assert "pending" in error["error"]["message"]
    invoke(capsys, "approve", "example", "--key", private, "--sha", submit["sha"])
    invoke(capsys, "control", "example", "--workers", 1, "--stage", "decide", "--seconds", 90)
    invoke(capsys, "drain", "example")
    assert invoke(capsys, "run", "example")["data"]["boundary"] == "drain"
    invoke(capsys, "resume", "example")
    result = invoke(capsys, "run", "example")["data"]
    assert result["jobs"][0]["state"] == "uncertain"
    assert result["alerts"]
    invoke(capsys, "recover", "example")
    ctx = result["jobs"][0]["open"][0]
    evidence = write(
        tmp_path / "evidence.json",
        dict(proof="independent receipt", token=ctx["token"], response=response(ctx)),
    )
    invoke(capsys, "resolve", "example", evidence, "--key", private)
    before = tree_signature(home)
    for command in ["top", "watch", "audit"]:
        rest = [] if command == "top" else ["example"]
        result = invoke(capsys, command, *rest)
        assert result["data"]["jobs"][0]["state"] == "done"
        assert result["command"] == command
        assert main([command, *rest]) == 0
        human = capsys.readouterr().out
        assert "example" in human and "done" in human and len(human.splitlines()) <= 21
    assert tree_signature(home) == before


@pytest.mark.parametrize("command", ["watch", "top", "audit"])
def test_missing_read_only_queue_does_not_create_anything(tmp_path, capsys, command):
    home = tmp_path / "missing"
    args = ["--home", home, command]
    if command != "top":
        args.append("missing")
    assert invoke(capsys, *args, ok=False)["error"]["type"] == "FileNotFoundError"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "bad_args",
    [
        [],
        ["mystery"],
        ["submit"],
        ["approve", "x"],
        ["run", "--bogus"],
        ["control", "foo", "--workers", "not-a-number"],
        ["control", "x", "--workers", "5"],
    ],
)
def test_usage_failures_are_json_without_tracebacks(capsys, bad_args):
    result = invoke(capsys, *bad_args, ok=False)
    assert result["error"]["type"] == "ValueError"
    assert result["error"]["message"]


def test_audit_failure_is_actionable_and_read_only(tmp_path, capsys):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    lab.engine.step("run")
    task = lab.tasks()[0]
    (lab.home / "objects" / task["sha"]).write_bytes(b"{")
    before = tree_signature(lab.home)
    response = invoke(capsys, "--home", lab.home, "audit", "run", ok=False)
    assert any("artifact" in issue for issue in response["data"]["issues"])
    assert tree_signature(lab.home) == before


def test_console_entry_point_installed_and_works_outside_checkout(tmp_path):
    binary = Path(sys.executable).with_name("keel")
    exe = [binary] if binary.is_file() else [sys.executable, "-B", "-m", "keel"]
    private = tmp_path / "key"
    result = subprocess.run(
        [*exe, "keygen", private, "--json"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=True,
        timeout=15,
    )
    assert json.loads(result.stdout)["command"] == "keygen"
    before = private.read_bytes()
    with pytest.raises(FileExistsError):
        keygen(private)
    assert private.read_bytes() == before


def test_offline_example_fits_in_100_lines_and_runs_without_hardware(tmp_path):
    root = Path(__file__).resolve().parents[1] / "examples" / "spotter_adapter_blueprint"
    configs = list(root.glob("*.json"))
    assert len(configs) == 4 and sum(len(p.read_text().splitlines()) for p in configs) < 100
    before = tree_signature(root)
    result = subprocess.run(
        [sys.executable, "-B", root / "dry_run.py"],
        check=True,
        text=True,
        capture_output=True,
        cwd=tmp_path,
        timeout=30,
        env=dict(os.environ, CUDA_VISIBLE_DEVICES="", NVIDIA_VISIBLE_DEVICES="none"),
    )
    paired, split = map(json.loads, result.stdout.splitlines())
    assert paired["total"] == 4 and split["total"] == 16
    assert paired["spent"] == split["spent"] == {"input": 92, "output": 28}
    assert paired["state"] == split["state"] == "done"
    assert tree_signature(root) == before


@pytest.mark.parametrize("args", [[], ["control"], ["approve"], ["watch"], ["run"]])
def test_help_is_json_too(capsys, args):
    row = invoke(capsys, *args, "--help")
    assert row["command"] == (args[0] if args else None)
    assert "usage: keel" in row["data"]["help"]
    assert main([*args, "-h"]) == 0
    assert "usage: keel" in capsys.readouterr().out


def test_watch_distinguishes_each_stage_blocker(tmp_path, capsys):
    from tests.support import COST, stage

    lab = Lab(tmp_path)
    lab.submit(
        stages={
            "decide": stage(cost=COST),
            "replay": stage(needs={"decide": "value/v1"}),
            "manual": stage(),
        },
        approved=False,
    )
    lab.approve(name="decide")
    lab.approve(name="replay")
    lab.engine.control("run", limits={"input": 0})
    args = ["--home", str(lab.home), "watch", "run"]
    row = invoke(capsys, *args)["data"]["jobs"][0]
    assert {k: v["blocked"] for k, v in row["stages"].items()} == {
        "decide": "budget",
        "replay": "dependencies",
        "manual": "approval",
    }
    assert main(args) == 0
    human = capsys.readouterr().out
    assert all(word in human for word in ("budget", "dependencies", "approval"))
    assert lab.engine.step("run") is None and not lab.fake.calls


def test_json_rejects_unpaired_unicode_before_submission(tmp_path, capsys):
    lab = Lab(tmp_path)
    path = lab.prepare()
    (tmp_path / "run-items.json").write_bytes(b'[{"id":"x","t":"\\ud800"}]')
    result = invoke(capsys, "--home", lab.home, "submit", path, ok=False)
    assert result["error"]["type"] == "UnicodeEncodeError"
    assert not invoke(capsys, "--home", lab.home, "top")["data"]["jobs"]


def test_readers_include_committed_wal_without_modifying_even_shm(tmp_path, capsys):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    control = lab.view()["control"] | {"drain": True}
    db = sqlite3.connect(lab.engine.path)
    try:
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("UPDATE jobs SET control=?", (json.dumps(control),))
        db.commit()
        assert lab.engine.path.with_suffix(".db-wal").stat().st_size > 0
        before = tree_signature(lab.home)
        for args in [["watch", "run"], ["top"], ["audit", "run"]]:
            result = invoke(capsys, "--home", lab.home, *args)
            assert result["data"]["jobs"][0]["control"] == control
            assert result["data"]["jobs"][0]["state"] == "paused"
            assert tree_signature(lab.home) == before
    finally:
        db.close()


def test_single_screen_human_display_includes_review_identity_and_device_health(tmp_path, capsys):
    from tests.support import PAIR, node, stage

    lab = Lab(tmp_path, nodes={"local": node()})
    path = lab.prepare(count=1, stages={"s": stage(roles=PAIR)})
    args = ["--home", str(lab.home)]
    assert main([*args, "submit", str(path)]) == 0
    summary = capsys.readouterr().out
    sha = lab.view()["sha"]
    assert "pending" in summary and sha in summary
    assert main([*args, "approve", "run", "--key", str(lab.key), "--sha", sha]) == 0
    assert sha in capsys.readouterr().out
    assert lab.engine.step("run") == "done"
    assert main([*args, "watch", "run"]) == 0
    assert "MiB" in capsys.readouterr().out
    for i in range(25):
        lab.submit(f"job-{i}", count=1, approved=False)
    assert main([*args, "top"]) == 0
    screen = capsys.readouterr().out.splitlines()
    assert len(screen) == 21 and "--json" in screen[-1]
    data = invoke(capsys, *args, "top")["data"]
    assert len(data["jobs"]) == 26


def test_installed_version_and_home_flag_on_either_side(tmp_path, capsys, monkeypatch):
    import runpy
    from importlib.metadata import version

    lab = Lab(tmp_path)
    row = invoke(capsys, "--version")
    assert row["command"] == "version" and row["data"]["version"] == version("keel") == "0.1.0"
    monkeypatch.setattr(sys, "argv", ["keel", "--version"])
    with pytest.raises(SystemExit) as info:
        runpy.run_module("keel", run_name="__main__")
    assert info.value.code == 0
    assert "keel 0.1.0" in capsys.readouterr().out
    assert invoke(capsys, "top", "--home", lab.home)["data"]["jobs"] == []
    assert invoke(capsys, "--home", lab.home, "top")["data"]["jobs"] == []


def test_worker_protocol_isolates_cwd_stdout_and_non_ascii_payloads(tmp_path, capsys, monkeypatch):
    import io
    import runpy

    old = Path.cwd()
    snippet = """import os
from pathlib import Path
def run(request):
    print("plugin diagnostic")
    Path("plugin-file").write_text(request["note"])
    return [os.getcwd(), request["note"], os.environ["CUDA_VISIBLE_DEVICES"]]
"""
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    monkeypatch.setenv("NVIDIA_VISIBLE_DEVICES", "none")
    request = {"note": "实验 'text' && $value\n"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps([snippet, request, []])))
    runpy.run_module("keel.runner", run_name="__main__")
    captured = capsys.readouterr()
    assert captured.err.strip() == "plugin diagnostic"
    scratch, note, visible = json.loads(captured.out)
    assert note == request["note"] and not visible
    assert Path.cwd() == old and Path(scratch) != old and not Path(scratch).exists()


def test_importing_worker_does_not_read_stdin_or_run_a_plugin(capsys):
    import runpy

    worker = runpy.run_module("keel.runner", run_name="bootstrap")
    assert callable(worker["main"])
    captured = capsys.readouterr()
    assert not captured.out and not captured.err


def test_human_control_and_recovery_print_complete_values_on_separate_rows(tmp_path, capsys):
    from tests.support import stage

    lab = Lab(tmp_path)
    lab.submit(stages={name: stage() for name in ["prepare", "decide", "replay", "audit"]})
    args = ["--home", str(lab.home)]
    assert main([*args, "control", "run", "--stage", "prepare", "--workers", "3", "--input", "23"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "  prepare  workers=3" in lines and "  replay  workers=4" in lines
    assert "input 23" in " ".join(lines)
    assert main([*args, "drain", "run"]) == 0
    assert "drain  on" in capsys.readouterr().out
    lab.engine.control("run", drain=False)
    permits = [lab.engine._claim("run", "prepare")[0] for _ in range(3)]
    for permit in permits:
        permit.lock.close()
    assert main([*args, "recover", "run"]) == 0
    text = capsys.readouterr().out
    assert "recovered  3" in text and text.count("ready") == 3
    assert all(p.context["token"] in text for p in permits)
