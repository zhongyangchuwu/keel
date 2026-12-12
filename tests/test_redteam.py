"""Black-box failures first reproduced against f98d051. No live services or paid calls."""

import ast
import json
import sqlite3
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from keel.cli import main
from keel.resources import process
from keel.views import inspect
from tests.os_support import new_session
from tests.support import COST, Lab, rejection, response, stage, write

ROOT = Path(__file__).resolve().parents[1]


def test_core_respects_declared_width():
    width = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["ruff"]["line-length"]
    overflow = []
    for path in (ROOT / "src/keel").rglob("*.py"):
        for index, line in enumerate(path.read_text().splitlines(), 1):
            if len(line) > width:
                overflow.append((path.name, index, len(line)))
    assert width == 108 and not overflow, overflow


def test_no_statement_packing_or_nested_comprehensions():
    nested = []
    for path in (ROOT / "src/keel").rglob("*.py"):
        source = path.read_text()
        tree = ast.parse(source)
        statements = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.stmt)]
        assert len(statements) == len(set(statements))
        comprehensions = (ast.DictComp, ast.SetComp, ast.ListComp, ast.GeneratorExp)
        for node in ast.walk(tree):
            if isinstance(node, comprehensions):
                if any(isinstance(n, comprehensions) for n in ast.walk(node) if n != node):
                    nested.append((path.name, node.lineno))
    assert not nested, nested


LOCKER = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('BEGIN IMMEDIATE')
print('locked', flush=True)
sys.stdin.readline()
db.rollback()
db.close()
"""


def test_sqlite_busy_is_actionable_and_atomic(tmp_path, capsys):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    with new_session(
        [sys.executable, "-I", "-B", "-c", LOCKER, lab.engine.path],
        text=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as writer:
        try:
            assert writer.stdout.readline().strip() == "locked"
            with sqlite3.connect(lab.engine.path, timeout=0) as other:
                with pytest.raises(sqlite3.OperationalError) as info:
                    other.execute("BEGIN IMMEDIATE")
                assert info.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
            assert main(["--home", str(lab.home), "run", "run", "--json"]) == 1
            error = json.loads(capsys.readouterr().out)["error"]
            assert lab.view()["started"] is None
            assert lab.view()["counts"] == {"ready": 1}
        finally:
            writer.communicate(input="release\n", timeout=5)
    assert lab.engine.step("run") == "done"
    assert len(lab.fake.calls) == 1
    assert error.get("code") == "SQLITE_BUSY" and error.get("retryable") is True, error


def test_clock_rollback_cannot_reopen_expired_budget(tmp_path):
    lab = Lab(tmp_path)
    lab.submit(count=2)
    assert lab.engine.step("run") == "done"
    lab.clock.now += 1001
    assert lab.engine.run("run") == "wall clock"
    lab.clock.now -= 990  # still later than first admission
    assert lab.restart().step("run") is None, "rollback re-opened a closed wall-clock budget"
    assert len(lab.fake.calls) == 1
    assert lab.view()["blocked"] == "clock rollback"


@pytest.mark.parametrize("damage", ["truncated", "deep"])
def test_other_process_damages_receipt_recovery_stays_per_item(tmp_path, damage):
    lab = Lab(tmp_path)
    lab.submit(count=2)
    for _ in range(2):
        permit, _ = lab.engine._claim("run", None)
        assert lab.engine._activate(permit)
        permit.lock.close()
    first, second = (task["token"] for task in lab.tasks())
    script = """
import os, sys
with open(sys.argv[1], 'wb') as f:
    f.write(b'{"sha":' if sys.argv[2] == 'truncated' else b'[' * 4096)
    f.flush()
    os.fsync(f.fileno())
"""
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, lab.home / "receipts" / first, damage],
        check=True,
        start_new_session=True,
    )
    assert lab.restart().recover("run")["recovered"] == {first: "uncertain", second: "uncertain"}
    assert lab.engine.step("run") is None and not lab.fake.calls
    assert lab.view()["reserved"] == {k: v * 2 for k, v in COST.items()}


def test_uncertain_receipt_truncated_after_quarantine_is_detected(tmp_path):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    lab.fake.mode = "timeout"
    assert lab.engine.step("run") == "uncertain"
    token = lab.tasks()[0]["token"]
    assert not inspect(lab.engine, "run", deep=True)["issues"]
    path = lab.home / "receipts" / token
    with path.open("r+b") as stream:
        stream.truncate(11)
    assert any(token in issue for issue in inspect(lab.engine, "run", deep=True)["issues"])


@pytest.mark.parametrize("change", ["delete", "edit", "retime"])
def test_audit_detects_missing_or_edited_resolution(tmp_path, change):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    lab.fake.mode = "timeout"
    assert lab.engine.step("run") == "uncertain"
    ctx = lab.view()["open"][0]
    lab.engine.resolve("run", lab.key, lab.evidence(ctx, response(ctx)))
    assert not inspect(lab.engine, "run", deep=True)["issues"]
    statements = {
        "delete": "DELETE FROM events WHERE event='done'",
        "edit": "UPDATE events SET event='ready' WHERE event='done'",
        "retime": "UPDATE events SET at=at-1 WHERE event='done'",
    }
    with lab.engine.transaction() as db:
        assert db.execute(statements[change]).rowcount == 1
    assert inspect(lab.engine, "run", deep=True)["issues"], change


@pytest.mark.parametrize(
    "action,expected", [("succeeded", "done"), ("requeue", "ready"), ("aborted", "aborted")]
)
def test_signed_resolution_has_explicit_dispositions(tmp_path, capsys, action, expected):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    permit, _ = lab.engine._claim("run", None)
    lab.engine._activate(permit)
    permit.lock.close()
    lab.engine.recover("run")
    ctx = lab.view()["open"][0]
    replies = {
        "succeeded": response(ctx),
        "requeue": rejection(ctx),
        "aborted": dict(status="aborted", key=ctx["key"], usage=COST),
    }
    evidence = lab.evidence(ctx, replies[action])
    args = ["--home", lab.home, "resolve", "run", evidence, "--key", lab.key, "--as", action, "--json"]
    exit_code = main(list(map(str, args)))
    result = json.loads(capsys.readouterr().out)
    assert exit_code == 0, result
    assert result["data"]["state"] == expected and result["data"]["action"] == action
    assert not lab.fake.calls and not lab.view()["open"]
    assert not inspect(lab.engine, "run", deep=True)["issues"]
    if action == "requeue":
        assert lab.engine.step("run") is None
        lab.clock.now = lab.view()["cooldown"]
        assert lab.engine.step("run") == "done"
        assert lab.fake.calls[0]["key"] == ctx["key"]
        assert lab.fake.calls[0]["token"] != ctx["token"]
    else:
        assert lab.engine.step("run") is None
        if action == "aborted":
            assert lab.view()["spent"] == COST


def test_private_key_discovery_and_public_file(tmp_path, capsys, monkeypatch):
    key = tmp_path / "signer"
    monkeypatch.setenv("KEEL_SIGNING_KEY", str(key))
    monkeypatch.setenv("KEEL_HOME", str(tmp_path / "queue"))
    assert main(["keygen", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    public = tmp_path / "signer.pub"
    assert public.read_text().strip() == data["public"]
    assert key.stat().st_mode & 0o777 == 0o600
    monkeypatch.setenv("KEEL_PUBLIC_KEY_FILE", str(public))
    nodes = write(tmp_path / "nodes.json", {"desk": {"slots": 1}})
    assert main(["init", str(nodes), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["public"] == data["public"]


@pytest.mark.parametrize("change", ["symlink", "accessible"])
def test_private_key_must_stay_private(tmp_path, change):
    lab = Lab(tmp_path)
    lab.submit(approved=False)
    key = lab.key
    if change == "symlink":
        key = tmp_path / "link"
        key.symlink_to(lab.key)
    else:
        key.chmod(0o644)
    with pytest.raises((ValueError, OSError)):
        lab.engine.approve("run", key, lab.shas["run"])
    assert lab.view()["state"] == "pending"


def test_unreviewed_environment_is_not_inherited(tmp_path, monkeypatch):
    lab = Lab(tmp_path, fake=process)
    lab.plugin.write_text(
        "import os\n"
        "def run(r):\n"
        "    return dict(status='ok', key=r['key'], contract=r['contract'],\n"
        "                data=os.getenv('UNREVIEWED_OPTION'), usage=dict(input=0, output=0))\n"
    )
    lab.submit(count=1)
    permit, _ = lab.engine._claim("run", None)
    monkeypatch.setenv("UNREVIEWED_OPTION", "changed-after-approval")
    assert lab.engine._execute(permit) == "done"
    assert lab.engine.object(lab.tasks()[0]["sha"])["response"]["data"] is None


def test_inherited_path_is_not_a_launch_selector(tmp_path, monkeypatch):
    lab = Lab(tmp_path, fake=process)
    lab.submit(count=1)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ValueError, match="drift"):
        lab.engine.step("run")
    assert lab.view()["counts"] == {"ready": 1}


def test_large_native_stdout_cannot_corrupt_reply(tmp_path):
    code = """import os
def run(r):
    for i in range(128):
        os.write(1, b'x' * 65536)
        os.write(2, b'y' * 65536)
    return r
"""
    payload = {"value": "汉字 '$()'\n"}
    assert process({}, code, payload, [], 8) == payload


def test_signed_smi_probe_is_accepted_without_importing_vendor_modules(tmp_path):
    hardware = {
        "command": "nvidia-smi",
        "gpu_args": [
            "--query-gpu=index,uuid,memory.total,memory.used,memory.free",
            "--format=csv,noheader,nounits",
        ],
        "process_args": [
            "--query-compute-apps=gpu_uuid,pid,process_name,used_gpu_memory",
            "--format=csv,noheader,nounits",
        ],
        "proc_root": "/proc",
    }
    node = dict(slots=1, max_age=10, devices={"GPU-first": dict(kind="test", floor=1)}, probe=hardware)
    lab = Lab(tmp_path, nodes={"local": node})
    lab.submit(stages={"s": stage(roles={"x": {"mib": 5}})}, count=1)
    assert lab.view()["state"] == "approved"


def test_accept_real_inventory_not_only_free_counter(tmp_path):
    from tests.support import node

    lab = Lab(tmp_path, nodes={"local": node()})
    lab.submit(stages={"s": stage(roles={"x": {"mib": 5}})}, count=1)
    for index, (device, sample) in enumerate(lab.fake.samples.items()):
        sample.update(index=index, uuid="GPU-" + device, total=65536, used=100)
        sample["pids"].append(dict(pid=789, start="boot/4", name="unknown", mib=0))
    assert lab.engine.step("run") == "done"


@pytest.mark.parametrize("rc,expected", [(7, "failed"), (255, "uncertain")])
def test_ssh_return_status_survives_the_transport_boundary(tmp_path, monkeypatch, rc, expected):
    # No network. An isolated executable replaces the client, recording its own arguments.
    out = tmp_path / "options.json"
    ssh = tmp_path / "ssh"
    ssh.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "sys.stdin.buffer.readline()\n"
        f"with open({str(out)!r}, 'w') as log: json.dump(sys.argv, log)\n"
        f"sys.exit({rc})\n"
    )
    ssh.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    lab = Lab(tmp_path, fake=process, nodes={"local": {"slots": 1, "ssh": "unit.invalid"}})
    lab.submit(count=1)
    assert lab.engine.step("run") == expected
    record = lab.tasks()[0]
    assert str(rc) in record["reason"], record["reason"]
    assert lab.engine.step("run") is None
    if rc == 255:
        assert lab.view()["reserved"] == COST
    else:
        assert lab.view()["spent"] == COST
    argv = json.loads(out.read_text())
    assert "-oBatchMode=yes" in argv and "-oStrictHostKeyChecking=yes" in argv


def test_human_ledger_surfaces_reconciliation_identity(tmp_path, capsys):
    lab = Lab(tmp_path)
    lab.submit(count=1)
    lab.fake.mode = "timeout"
    lab.engine.step("run")
    ctx = lab.view()["open"][0]
    assert main(["--home", str(lab.home), "watch", "run"]) == 0
    screen = capsys.readouterr().out
    assert ctx["key"] in screen and ctx["token"] in screen
    assert "resolve" in screen


def test_signed_ssh_configuration_and_deadlines(tmp_path):
    config = tmp_path / "private option file"
    config.write_text("Host unit.invalid\n  BatchMode yes\n")
    node = dict(
        slots=1,
        ssh="unit.invalid",
        ssh_config=str(config),
        connect_timeout=4,
        server_alive_interval=2,
        grace=0.25,
    )
    lab = Lab(tmp_path, nodes={"local": node})
    lab.submit(count=1)
    permit, _ = lab.engine._claim("run", None)
    try:
        config.write_text("Host unit.invalid\n  BatchMode no\n")
        with pytest.raises(ValueError, match="drift"):
            lab.engine._execute(permit)
        assert not lab.fake.calls
    finally:
        permit.lock.close()


def test_declared_environment_bound_at_activation_not_logged(tmp_path, monkeypatch):
    value = "private-test-only-execution-value"
    monkeypatch.setenv("TEST_OPTION", value)
    lab = Lab(tmp_path, nodes={"local": {"slots": 1, "environment": ["TEST_OPTION"]}})
    lab.submit(count=1)
    permit, _ = lab.engine._claim("run", None)
    monkeypatch.setenv("TEST_OPTION", "different")
    with pytest.raises(ValueError, match="drift"):
        lab.engine._execute(permit)
    assert not lab.fake.calls
    assert value not in json.dumps(inspect(lab.engine, "run", deep=True))
    assert value.encode() not in lab.engine.path.read_bytes()


def test_ssh_exit_255_does_not_get_reclassified_by_stderr(tmp_path, monkeypatch):
    ssh = tmp_path / "ssh"
    ssh.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "sys.stdin.buffer.readline()\n"
        "print('remote status=429 and not charged', file=sys.stderr)\n"
        "print(json.dumps({'status': 429, 'admitted': False, 'proof': 'text'}))\n"
        "sys.exit(255)\n"
    )
    ssh.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    lab = Lab(tmp_path, fake=process, nodes={"local": {"slots": 1, "ssh": "unit.invalid"}})
    lab.submit(count=1)
    assert lab.engine.step("run") == "uncertain"
    assert lab.view()["reserved"] == COST and not lab.view()["cooldown"]
    assert lab.engine.step("run") is None


def test_cross_process_truncated_cas_remains_terminal(tmp_path):
    lab = Lab(tmp_path)
    lab.submit(count=1, stages={"a": stage(cost=COST), "b": stage(needs={"a": "value/v1"})})
    assert lab.engine.step("run") == "done"
    path = lab.home / "objects" / lab.tasks()[0]["sha"]
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", "import os,sys; os.truncate(sys.argv[1],5)", path],
        check=True,
        start_new_session=True,
    )
    with pytest.raises(ValueError, match="artifact"):
        lab.restart().step("run")
    assert lab.view()["counts"] == {"done": 1, "ready": 1}
    assert len(lab.fake.calls) == 1
    assert inspect(lab.engine, "run", deep=True)["issues"]
