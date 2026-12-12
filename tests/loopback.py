"""One real OpenSSH connection per ephemeral, unprivileged server. No user SSH files."""

import ctypes.util
import os
import pwd
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.os_support import eventually, new_session


def executable(name):
    path = shutil.which(name)
    if not path:
        pytest.skip(f"OpenSSH prerequisite missing: {name}")
    return path


def nss_library():
    override = os.environ.get("KEEL_TEST_NSS_WRAPPER")
    if override:
        return str(Path(override).resolve(strict=True))
    library = ctypes.util.find_library("nss_wrapper")
    if library:
        return library
    unpacked = Path(__file__).resolve().parents[1] / ".keel/deps/nss/usr/lib"
    for lib in unpacked.glob("*/libnss_wrapper.so"):
        return str(lib)
    pytest.skip("root test runner needs libnss-wrapper to use a private unprivileged test identity")


def private_account(directory):
    """No account changes. Root drops to a fresh UID before exec of sshd."""
    if os.geteuid() != 0:
        return pwd.getpwuid(os.geteuid()).pw_name, {}, {}
    uid = secrets.randbelow(1 << 25) + (1 << 20)
    try:
        pwd.getpwuid(uid)
    except KeyError:
        pass
    else:
        pytest.fail("random test UID is already assigned")
    name = "keeltest"
    passwd, group = directory / "passwd", directory / "group"
    passwd.write_text(f"{name}:x:{uid}:{uid}:fixture:{directory}:/bin/sh\n")
    group.write_text(f"{name}:x:{uid}:\n")
    env = dict(LD_PRELOAD=nss_library(), NSS_WRAPPER_PASSWD=str(passwd), NSS_WRAPPER_GROUP=str(group))
    return name, dict(user=uid, group=uid, extra_groups=[]), env


def port_for_test():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def directory_access(tmp_path):
    # Only this test's temporary directory and its dedicated pytest session may be traversed.
    original = {}
    try:
        if os.geteuid() == 0:
            for directory in (tmp_path, tmp_path.parent):
                original[directory] = stat.S_IMODE(directory.stat().st_mode)
                directory.chmod(original[directory] | 0o001)
        yield
    finally:
        for directory, mode in original.items():
            directory.chmod(mode)


@contextmanager
def sshd(tmp_path):
    ssh, server, keygen = map(executable, ("ssh", "sshd", "ssh-keygen"))
    with directory_access(tmp_path), tempfile.TemporaryDirectory(dir=tmp_path) as folder:
        base = Path(folder)
        base.chmod(0o711)
        remote = base / "remote"
        remote.mkdir(mode=0o700)
        name, credentials, server_env = private_account(remote)
        client_key, host_key = base / "client", remote / "host"
        for target in (host_key, client_key):
            subprocess.run(
                [keygen, "-q", "-t", "ed25519", "-N", "", "-C", "keel-test", "-f", target],
                check=True,
                start_new_session=True,
            )
        authorized = remote / "allowed"
        authorized.write_text("restrict " + client_key.with_suffix(".pub").read_text())
        authorized.chmod(0o600)
        port = port_for_test()
        known = base / "known"
        known.write_text(f"[127.0.0.1]:{port} " + host_key.with_suffix(".pub").read_text())
        config = remote / "server.conf"
        config.write_text(f"""ListenAddress 127.0.0.1
Port {port}
HostKey "{host_key}"
PidFile "{remote / "daemon.pid"}"
AuthorizedKeysFile "{authorized}"
StrictModes yes
UsePAM no
PasswordAuthentication no
KbdInteractiveAuthentication no
AuthenticationMethods publickey
PermitRootLogin no
PermitUserRC no
AllowUsers {name}
PermitTTY no
DisableForwarding yes
UseDNS no
SetEnv TMPDIR={remote}
""")
        options = base / "client.conf"
        options.write_text(f"""Host 127.0.0.1
    HostName 127.0.0.1
    Port {port}
    User {name}
    IdentityFile "{client_key}"
    IdentitiesOnly yes
    UserKnownHostsFile "{known}"
    GlobalKnownHostsFile none
    UpdateHostKeys no
    IdentityAgent none
    ControlMaster no
    PasswordAuthentication no
    CheckHostIP no
    LogLevel ERROR
""")
        if credentials:
            for path in [remote, *remote.iterdir()]:
                os.chown(path, credentials["user"], credentials["group"])
        log = base / "server.log"
        # Debug mode is single-connection, so killing this exact sshd breaks the live link.
        with (
            log.open("wb") as output,
            new_session(
                [server, "-D", "-e", "-ddd", "-f", str(config)],
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                env=dict(PATH=os.defpath, HOME=str(remote), TMPDIR=str(remote), **server_env),
                **credentials,
            ) as daemon,
        ):

            def listening():
                return daemon.poll() is not None or b"Server listening on 127.0.0.1" in log.read_bytes()

            assert eventually(listening) and daemon.poll() is None, log.read_text()[-1800:]
            status = Path(f"/proc/{daemon.pid}/status").read_text()
            uid = int(next(line for line in status.splitlines() if line.startswith("Uid:")).split()[1])
            assert uid == credentials.get("user", os.geteuid()) != 0
            assert os.getpgid(daemon.pid) == os.getsid(daemon.pid) == daemon.pid
            yield SimpleNamespace(
                daemon=daemon,
                remote=remote,
                config=options,
                ssh=ssh,
                log=log,
                node=dict(slots=1, ssh="127.0.0.1", python=sys.executable),
                uid=uid,
                port=port,
            )
    assert not base.exists()
