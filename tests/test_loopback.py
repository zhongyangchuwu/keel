"""The v0.1 baseline is given only a private -F file, never the host SSH setup."""

import json
import os
import shlex
import signal
from concurrent.futures import ThreadPoolExecutor

import pytest

from keel.cli import main
from keel.codec import digest
from keel.engine import Engine
from keel.views import inspect
from tests.loopback import sshd
from tests.os_support import eventually, reap_group, reap_recorded, signal_child
from tests.support import COST, Lab, response, stage
from tests.test_process_tree import TREE_PLUGIN, pid_map, recorded, unlocked


@pytest.fixture
def server(tmp_path, monkeypatch, subreaper):
    with sshd(tmp_path) as server:
        # The old transport only takes a host alias. Pin everything else in a private client file.
        client = tmp_path / "ssh"
        prefix = shlex.join([server.ssh, "-F", str(server.config)])
        client.write_text(f'#!/bin/sh\nexec {prefix} "$@"\n')
        client.chmod(0o700)
        monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
        yield server


def live_job(tmp_path, server, code, **changes):
    lab = Lab(tmp_path, nodes={"local": server.node})
    lab.plugin.write_text(code)
    lab.submit(count=1, stages={"task": stage(cost=COST, **changes)})
    lab.engine = Engine(lab.home)
    return lab


@pytest.mark.parametrize("exit_code", [0, 7])
def test_loopback_returns_verified_artifact_or_business_failure(tmp_path, server, exit_code):
    text = "测试 $HOME 'a b' ; echo unexpected\nend"
    code = """import os
def run(request):
    r = request['params']
    print('private debug ' * 50000)
    if r['exit']:
        raise SystemExit(r['exit'])
    return dict(status='ok', key=request['key'], contract=request['contract'],
                data=[os.geteuid(), r['note']], usage=dict(input=2, output=1))
"""
    lab = live_job(tmp_path, server, code, params={"exit": exit_code, "note": text})
    result = lab.engine.step("run")
    expected = "failed" if exit_code else "done"
    assert result == expected, (lab.tasks()[0]["reason"], server.log.read_text()[-1700:])
    assert not inspect(lab.engine, "run", deep=True)["issues"]
    assert lab.engine.step("run") is None
    if exit_code:
        assert str(exit_code) in lab.tasks()[0]["reason"]
        assert lab.view()["spent"] == COST
    else:
        sha = lab.tasks()[0]["sha"]
        assert digest((lab.home / "objects" / sha).read_bytes()) == sha
        assert lab.engine.object(sha)["response"]["data"] == [server.uid, text]
    print(f"sshd loopback uid={server.uid} port={server.port} exit={exit_code} state={result}")


def test_loopback_loss_holds_then_signed_resolve(tmp_path, server, capsys):
    root = server.remote
    params = dict(root=str(root), finish="disconnect")
    lab = live_job(tmp_path, server, TREE_PLUGIN, params=params, timeout=14)
    ids = {}
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(lab.engine.step, "run")
        try:
            assert eventually(lambda: recorded(root)), server.log.read_text()[-1700:]
            ids = pid_map(root)
            assert not unlocked(root)
            # A debug sshd may retain a privsep child serving the accepted socket.
            # Break that connection without touching the separate remote command session.
            assert all(os.getsid(pid) != server.daemon.pid for pid in ids.values())
            signal_child(server.daemon, signal.SIGKILL, group=True)
            assert server.daemon.wait(5) == -signal.SIGKILL
            assert eventually(lambda: reap_group(server.daemon))
            assert future.result(7) == "uncertain"
            assert lab.view()["reserved"] == COST
            assert lab.engine.run("run") == "idle"
            assert len((root / "bills").read_text().splitlines()) == 1
            assert eventually(lambda: unlocked(root) and reap_recorded(ids.values()), 4), "remote leak"
            assert "255" in lab.tasks()[0]["reason"]
            ctx = lab.view()["open"][0]
            evidence = lab.evidence(ctx, response(ctx))
            args = ["--home", lab.home, "resolve", "run", evidence, "--key", lab.key, "--json"]
            assert main(list(map(str, args))) == 0
            assert json.loads(capsys.readouterr().out)["data"]["state"] == "done"
            assert not inspect(lab.engine, "run", deep=True)["issues"]
            assert lab.engine.step("run") is None and not lab.view()["open"]
            assert len((root / "bills").read_text().splitlines()) == 1
            print(f"loopback loss uid={server.uid} port={server.port} 255 -> uncertain -> done, bills=1")
        finally:
            (root / "stop").touch()
            if ids:
                assert eventually(lambda: reap_recorded(ids.values()))
