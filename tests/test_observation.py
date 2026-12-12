"""Tail a live local job in another process, inspect recorded failure evidence and verify no writes."""

import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from keel import logs
from keel.cli import main
from keel.execution import process, wait_for_exit
from keel.logs import stream_logs
from keel.supervisor import Session
from tests.os_support import eventually, new_session
from tests.research import duo, job, queue, submit
from tests.support import Lab, read, tree_signature
from tests.test_cli import invoke
from tests.test_nvidia_probe import PROFILE


def test_live_reader_sees_each_stream_before_and_after_release(tmp_path, capsys):
    lab = Lab(tmp_path, fake=process)
    lab.clock = time.time
    lab.restart()
    message = """
import os,sys,time
from pathlib import Path
root=Path(os.environ['KEEL_CHECKPOINT_DIR'])
print("begin live", flush=True)
print("diagnostic",file=sys.stderr,flush=True)
until=time.monotonic()+15
while time.monotonic()<until and not (root/'finish').exists():
    time.sleep(0.025)
print("closed live",flush=True)
"""
    submit(lab, job("stream", message))
    ledger = ["--home", str(lab.home)]
    cmd = [
        sys.executable,
        "-I",
        "-B",
        "-m",
        "keel",
        *ledger,
        "logs",
        "stream",
        "--role",
        "main",
        "-f",
        "--json",
    ]
    output = tmp_path / "read.jsonl"
    paths = lab.home / "state" / "stream" / "main" / "main"
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(lab.engine.run, "stream", poll=0.05)
        assert eventually(lambda: bool(lab.view("stream")["open"]))
        with output.open("wb") as stream, new_session(cmd, stdout=stream) as child:
            try:
                assert eventually(lambda: "diagnostic" in output.read_text())
                assert "begin live" in output.read_text() and not task.done()
                assert main([*ledger, "ps"]) == 0
                board = capsys.readouterr().out
                assert "running" in board and "main" in board
                print(board.rstrip())
                with pytest.raises(ValueError, match="running"):
                    lab.engine.requeue("stream")
            finally:
                (paths / "finish").touch()
            assert child.wait(15) == 0
        assert task.result() == "idle"
    pages = [json.loads(line) for line in output.read_text().splitlines()]
    assert pages[0]["data"]["running"] and not pages[-1]["data"]["running"]
    assert all(row["ok"] and row["command"] == "logs" for row in pages)
    combined = "".join(entry["text"] for row in pages for entry in row["data"]["entries"])
    for expected in ("begin live", "diagnostic", "closed live"):
        assert combined.count(expected) == 1
    before = tree_signature(lab.home)
    assert main([*ledger, "logs", "stream", "--tail", "3"]) == 0
    transcript = capsys.readouterr().out
    assert "diagnostic" in transcript and "closed live" in transcript
    assert len(invoke(capsys, *ledger, "logs", "stream", "--tail", "1")["data"]["entries"]) == 1
    assert not invoke(capsys, *ledger, "logs", "stream", "--tail", "0")["data"]["entries"]
    assert (
        "unknown log role"
        in invoke(capsys, *ledger, "logs", "stream", "--role", "absent", ok=False)["error"]["message"]
    )
    assert before == tree_signature(lab.home)
    print(transcript.rstrip())
    print("logs -f: sibling CLI received stdout + stderr live, then final line exactly once")


def test_log_follow_without_a_preexisting_line(tmp_path):
    lab = Lab(tmp_path)
    submit(lab, job("stream"))
    p, _ = lab.engine._claim("stream")
    directory = Path(p.context["run"]) / "main"
    directory.mkdir(parents=True)

    def publish():
        time.sleep(0.2)
        (directory / "stdout.log").write_text("late\n")

    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(publish)
        pages = stream_logs(lab.engine, "stream", "main", 0, True)
        assert next(pages)["entries"][0]["text"] == "late\n"
        result.result()
        assert lab.engine._execute(p) == "done"
        assert not next(pages)["running"]
        assert not list(pages)


def test_rotated_log_budget_large_native_fds_and_tail(tmp_path):
    lab = Lab(tmp_path, fake=process, host={"slots": 1, "log_bytes": 512})
    code = """
import os
for stream in (1,2):
    for _ in range(64):
        os.write(stream,b'x'*65536)
    os.write(stream,b'\\nfinal-'+str(stream).encode()+b'\\n')
"""
    submit(lab, job("big", code))
    assert lab.engine.step("big") == "done"
    root = next((lab.home / "runs" / "big").iterdir()) / "main"
    for std in ("stdout", "stderr"):
        files = list(root.glob(std + ".log*"))
        assert len(files) == 2 and all(f.stat().st_size <= 512 for f in files)
    records = next(stream_logs(lab.engine, "big"))["entries"]
    assert [r["text"] for r in records if r["text"].startswith("final")] == ["final-1\n", "final-2\n"]
    latest = lab.view("big")["latest"]["execution"]["roles"]["main"]
    assert latest["tail"]["stderr"].endswith("final-2\n") and not latest["log_errors"]
    print("two 4 MiB streams drained, retained at most 2 x 512 bytes per stream")


def test_log_capture_degraded_disk_does_not_deadlock_or_corrupt_reply(tmp_path):
    first, second = os.pipe()
    child = type("Child", (), {"stdout": os.fdopen(first, "rb")})
    third, fourth = os.pipe()
    child.stderr = os.fdopen(third, "rb")
    capture = logs.Capture(tmp_path / "missing", child, 20)
    with os.fdopen(second, "wb") as out, os.fdopen(fourth, "wb") as err:
        out.write(b"x" * 100000 + b"end")
        err.write(b"stderr")
    report = capture.finish()
    assert set(report["log_errors"]) == {"stderr", "stdout"}
    assert report["tail"]["stdout"].endswith("end") and report["tail"]["stderr"] == "stderr"


def test_follow_rotated_inode_and_reject_symlink_alias(tmp_path):
    target = tmp_path / "sample.log"
    target.write_text("first\n")
    offsets = {}
    assert logs.read_new(target, offsets) == "first\n"
    target.rename(tmp_path / "sample.log.1")
    target.write_text("second\n")
    assert logs.read_new(target, offsets) == "second\n"
    target.unlink()
    private = tmp_path / "unrelated"
    private.write_text("wrong")
    target.symlink_to(private)
    with pytest.raises(OSError):
        logs.read_new(target, offsets)


def test_role_log_filter_and_failure_summary(tmp_path, capsys):
    lab = Lab(tmp_path, fake=process)
    server = """import os,pathlib,time
print("secret server marker")
pathlib.Path(os.environ["KEEL_READY_FILE"]).touch()
time.sleep(10)"""
    submit(lab, duo("dual", server, "print('client output')"))
    assert lab.engine.step("dual") == "done"
    cmd = ["--home", str(lab.home)]
    page = invoke(capsys, *cmd, "logs", "dual", "--role", "client")["data"]
    assert len(page["entries"]) == 1 and page["entries"][0]["text"] == "client output\n"
    submit(lab, job("bad", "raise SystemExit(12)"))
    assert lab.engine.step("bad") == "failed"
    failure = invoke(capsys, *cmd, "watch", "bad")["data"]["jobs"][0]
    assert failure["latest"]["execution"]["roles"]["main"]["exit"] == 12
    assert invoke(capsys, *cmd, "requeue", "bad")["data"]["requeued"] == 1
    assert invoke(capsys, *cmd, "ps")["data"]["jobs"][1]["state"] == "approved"


def test_live_overlay_is_explicit_read_only_and_never_runs_custom_probe(tmp_path, capsys, monkeypatch):
    from keel import cli

    lab = queue(tmp_path)
    monkeypatch.setattr(cli, "inventory", lambda *_: pytest.fail("probe executed from snapshot"))
    assert not invoke(capsys, "top", "--home", lab.home)["data"]["live"]
    assert "built-in" in invoke(capsys, "top", "--live", "--home", lab.home, ok=False)["error"]["message"]


def test_real_top_with_all_live_cards_is_a_read_only_overlay(tmp_path, capsys):
    if not shutil.which("nvidia-smi"):
        pytest.skip("nvidia-smi not installed")
    peek = invoke(capsys, "probe", PROFILE)["data"]
    if not peek["available"]:
        pytest.skip(peek["reason"])
    cards = peek["devices"]
    host = read(PROFILE)
    host["devices"] = {card["uuid"]: dict(kind="local", floor=card["total"]) for card in cards}
    lab = Lab(tmp_path, host=host, fake=process)
    before = tree_signature(lab.home)
    args = ["--home", str(lab.home), "top", "--live"]
    view = invoke(capsys, *args)["data"]
    assert view["live"] and len(view["devices"]) == len(cards)
    assert all(entry["managed"] for entry in view["devices"])
    assert main(args) == 0
    board = capsys.readouterr().out
    assert "live" in board and "MiB" in board and "procs" in board
    assert tree_signature(lab.home) == before
    print(board.rstrip())


def test_supervisor_control_pipe_already_closed_by_child(tmp_path):
    marker = tmp_path / "closed"
    code = "import os,sys,time;os.close(0);open(sys.argv[1],'wb').close();time.sleep(0.5)"
    session = Session([sys.executable, "-I", "-B", "-c", code, marker], stdin=subprocess.PIPE)
    assert eventually(marker.exists)
    wait_for_exit(session, 3, 0.5, lambda: "drain")
    assert session.child.returncode == 0 and not session.signals


def test_waiting_scheduler_ctrl_c_requests_only_its_own_grants(tmp_path, monkeypatch):
    lab = Lab(tmp_path, fake=process)
    submit(lab, job("first", "import time;time.sleep(5)"))

    def interrupted(*_args, **_kwargs):
        assert eventually(lambda: lab.view("first")["open"][0]["launched"])
        raise KeyboardInterrupt

    monkeypatch.setattr("keel.engine.wait", interrupted)
    assert lab.engine.run(wait_for_capacity=True) == "cancelled"
    info = lab.view("first")
    assert info["latest"]["execution"]["cause"] == "cancel"


def test_scheduler_accepts_a_job_submitted_while_waiting(tmp_path):
    lab = Lab(tmp_path, fake=process)
    cmd = [
        sys.executable,
        "-I",
        "-B",
        "-m",
        "keel",
        "--home",
        str(lab.home),
        "scheduler",
        "--poll",
        "0.04",
        "--json",
    ]
    from tests.os_support import signal_child
    import signal

    with new_session(cmd, stdout=subprocess.PIPE, text=True) as child:
        time.sleep(0.5)
        assert child.poll() is None
        submit(lab, job("late", "print('spontaneous')"))
        assert eventually(lambda: lab.view("late")["state"] == "done", 15)
        signal_child(child, signal.SIGINT)
        output = child.communicate(timeout=12)[0]
        assert child.returncode == 0
    assert json.loads(output)["data"]["boundary"] == "cancelled"


def test_two_cli_schedulers_share_one_gang_ledger_and_unique_endpoints(tmp_path, capsys):
    from contextlib import ExitStack
    from keel.engine import Engine
    from keel.views import inspect
    from tests.support import write

    base = Path(__file__).resolve().parents[1] / "examples" / "research_workloads"
    engine = Engine(tmp_path / "shared")
    engine.init(base / "machine.json")
    script = """
import json,os,socket,sys,time
from pathlib import Path
root=Path(sys.argv[1])
job=os.environ["KEEL_JOB"]
with socket.socket() as sock:
    sock.bind((os.environ["MASTER_ADDR"],int(os.environ["MASTER_PORT"])))
    sock.listen()
    with (root/(job+"-grant")).open("x") as out:
        json.dump([os.environ["CUDA_VISIBLE_DEVICES"],sock.getsockname()[1]],out)
    print("started",job,flush=True)
    until=time.monotonic()+25
    while time.monotonic()<until and not (root/"release").exists():
        time.sleep(0.03)
"""
    for name in ("trainA", "trainB", "trainC"):
        spec = job(name, script, gpus=2, mib=10000, exclusive=True)
        spec["command"].append(str(tmp_path))
        engine.submit(write(tmp_path / f"{name}.json", spec))
    args = ["--home", str(engine.home)]
    cmd = [
        sys.executable,
        "-I",
        "-B",
        "-m",
        "keel",
        *args,
        "scheduler",
        "--until-idle",
        "--poll",
        "0.1",
        "--json",
    ]
    with ExitStack() as stack:
        controllers = [
            stack.enter_context(new_session(cmd, stdout=subprocess.PIPE, text=True)) for _ in range(2)
        ]
        try:
            assert eventually(
                lambda: all((tmp_path / (job_id + "-grant")).exists() for job_id in ("trainA", "trainB")),
                25,
            )
            assert eventually(lambda: any(row["state"] == "queued" for row in inspect(engine)["jobs"]), 15)
            one, two = (read(tmp_path / (name + "-grant")) for name in ("trainA", "trainB"))
            assert one[1] != two[1] and len(set((one[0] + "," + two[0]).split(","))) == 4
            assert not (tmp_path / "trainC-grant").exists()
            assert main([*args, "top"]) == 0
            screen = capsys.readouterr().out
            assert screen.count("running") == 2 and "waiting_gpus" in screen
            print(screen.rstrip())
        finally:
            (tmp_path / "release").touch()
        for child in controllers:
            result = child.communicate(timeout=35)[0]
            assert child.returncode == 0 and json.loads(result)["ok"]
    assert all(row["state"] == "done" for row in inspect(engine)["jobs"])
    for name in ("trainA", "trainB", "trainC"):
        audit = inspect(engine, name, deep=True)
        assert not audit["issues"]
        assert sum(e["event"] == "activated" for e in audit["events"]) == 1
    print(
        "two scheduler processes, distinct active rendezvous ports", one[1], two[1], "three single grants"
    )


def test_tiny_rotation_survives_both_full_and_short_chunks(tmp_path):
    source = tmp_path / "data"
    source.write_bytes(b"abcdef" * 500)
    tails = {}
    with source.open("rb") as stream:
        logs.rotate(stream, tmp_path / "stdout.log", 128, tails, "stdout")
    assert (tmp_path / "stdout.log").read_bytes() == source.read_bytes()[-128:]
    assert (tmp_path / "stdout.log.1").read_bytes() == source.read_bytes()[-256:-128]
    assert len(tails["stdout"]) == 1024


def test_screen_prioritizes_active_and_waiting_over_history():
    from keel.cli import board

    def row(name, state):
        return dict(
            job=name,
            state=state,
            mode="batch",
            priority=0,
            elapsed=1,
            open=[],
            latest=None,
            blocked="waiting_dep: processing" if state == "queued" else None,
        )

    history = [row(f"old-{i}", "done") for i in range(25)]
    jobs = history + [row("later", "queued"), row("processing", "running"), row("lost", "uncertain")]
    result = board({"devices": [], "jobs": jobs})
    assert result.index("running") < result.index("uncertain") < result.index("waiting_dep")
    assert result.index("waiting_dep") < result.index("old-0")
    assert "--json" in result and "old-24" not in result
