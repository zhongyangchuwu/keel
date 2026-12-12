"""Trusted local settings. No executable discovery through a job or a search path."""

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from keel.codec import decode, require
from keel.schema import duration, fields, integer, text


@dataclass(frozen=True)
class Settings:
    keel_home: str
    state_dir: str
    codex_home: str
    codex_binary: str
    poll_seconds: float
    delivery_timeout_seconds: float
    max_auto_wake: int
    max_start_retries: int

    @classmethod
    def load(cls, filename):
        require(filename, "set KEEL_NOTIFY_CONFIG or pass --config FILE")
        path = Path(filename).expanduser().resolve()
        options = decode(path.read_bytes())
        fields(options, list(cls.__annotations__))
        for key in ("keel_home", "state_dir", "codex_home", "codex_binary"):
            options[key] = str((path.parent / Path(text(options[key])).expanduser()).resolve())
        for key in ("poll_seconds", "delivery_timeout_seconds"):
            require(duration(options[key]) > 0, f"{key} must be positive")
        for key in ("max_auto_wake", "max_start_retries"):
            integer(options[key])
        ledger = Path(options["keel_home"])
        for key in ("state_dir", "codex_home"):
            require(not Path(options[key]).is_relative_to(ledger), f"{key} must be outside the ledger")
        return cls(**options)

    def preflight(self):
        binary = Path(self.codex_binary)
        require(binary.is_file() and os.access(binary, os.X_OK), f"not executable: {binary}")
        # access(2) alone can lie for privileged users and on a read-only mount.
        for path in (self.state_dir, self.codex_home):
            require(Path(path).stat().st_mode & 0o222, f"directory is read-only: {path}")
            with tempfile.NamedTemporaryFile(dir=path) as probe:
                probe.write(b"ok")
                probe.flush()
                os.fsync(probe.fileno())
