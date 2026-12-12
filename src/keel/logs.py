"""Bounded binary log capture and read-only tailing of per-attempt streams."""

import os
import re
import threading
import time
from collections import deque

from .codec import decode, require
from .schema import integer, label
from .storage import job_row

STREAMS = ("stdout", "stderr")
DEFAULT_LOG_BYTES = 8 * 1024 * 1024
CHUNK = 65536


class Capture:
    """Drain both pipes concurrently, including after a disk write error."""

    def __init__(self, root, child, capacity):
        self.threads = []
        self.tails = {}
        self.errors = {}
        for name in STREAMS:
            stream = getattr(child, name)
            thread = threading.Thread(target=self._copy, args=(root, name, stream, capacity))
            thread.start()
            self.threads.append(thread)

    def _copy(self, root, name, stream, capacity):
        path = root / f"{name}.log"
        tail = b""
        with stream:
            try:
                rotate(stream, path, capacity, self.tails, name)
            except OSError as error:
                self.errors[name] = str(error)
                while data := stream.read(CHUNK):
                    tail = (tail + data)[-1024:]
                self.tails[name] = tail.decode(errors="replace")

    def finish(self):
        for thread in self.threads:
            thread.join()
        return dict(tail=self.tails, log_errors=self.errors)


def rotate(stream, path, capacity, tails, name):
    size = 0
    latest = b""
    target = path.open("xb", buffering=0)
    try:
        while data := os.read(stream.fileno(), CHUNK):
            latest = (latest + data)[-1024:]
            # No need to copy discarded generations to disk, even with tiny configured files.
            if len(data) > capacity * 2:
                data = data[-capacity * 2 :]
                size = capacity
            while data:
                if size == capacity:
                    target.close()
                    path.replace(path.with_suffix(".log.1"))
                    target = path.open("xb", buffering=0)
                    size = 0
                written = target.write(data[: capacity - size])
                size += written
                data = data[written:]
    finally:
        target.close()
    tails[name] = latest.decode(errors="replace")


def sources(engine, job, role):
    """Resolve paths only from validated identifiers, never from arbitrary event paths."""
    with engine.transaction(read=True) as db:
        manifest = decode(job_row(db, job)["manifest"])
        if role:
            require(label(role) in manifest["log_roles"], "unknown log role")
        running = db.execute("SELECT 1 FROM tasks WHERE job=? AND state='running'", (job,)).fetchone()
        rows = db.execute(
            "SELECT detail FROM events WHERE job=? AND event='running' ORDER BY seq", (job,)
        ).fetchall()
    files = []
    for row in rows:
        ctx = decode(row[0])
        token = ctx["token"]
        require(re.fullmatch("[a-f0-9]{32}", token), "invalid log identity")
        for name in ctx["roles"]:
            if not role or name == role:
                root = engine.home / "runs" / label(job) / token / label(name)
                require(root.resolve() == root, "log directory contains a link")
                for stream in STREAMS:
                    detail = dict(
                        role=name, stream=stream, item=ctx["item"], attempt=ctx["attempt"], token=token
                    )
                    files.append((root / f"{stream}.log", detail))
    return files, bool(running)


def read_new(path, offsets):
    """Identify a rotation by inode. Read the older generation before the current one."""
    parts = []
    for file in (path.with_suffix(".log.1"), path):
        try:
            with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
                key = (path, os.fstat(src.fileno()).st_ino)
                src.seek(offsets.get(key, 0))
                parts.append(src.read())
                offsets[key] = src.tell()
        except FileNotFoundError:
            continue
    return b"".join(parts).decode(errors="replace")


def stream_logs(engine, job, role=None, tail=50, follow=False):
    integer(tail)
    offsets = {}
    first = True
    while True:
        files, running = sources(engine, job, role)
        entries = []
        last = deque(maxlen=tail)
        for path, detail in files:
            text = read_new(path, offsets)
            if text and first:
                last.extend(detail | {"text": line} for line in text.splitlines(keepends=True))
            elif text:
                entries.append(detail | {"text": text})
        if first:
            entries = list(last)
        if entries or not follow or not running:
            yield dict(job=job, entries=entries, running=running)
        if not follow or not running:
            return
        first = False
        time.sleep(0.1)
