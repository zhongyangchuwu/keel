"""Serialize short writer transactions and take side-effect-free source snapshots."""

import fcntl
import os
import shutil
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .codec import decode, encode, publish, require, sync_dir
from .spec import load, topology

TABLES = (
    "CREATE TABLE meta (queue TEXT PRIMARY KEY, public TEXT, topology TEXT, node_sha TEXT)",
    """CREATE TABLE jobs (id TEXT PRIMARY KEY, path TEXT, manifest TEXT, signatures TEXT,
       control TEXT, caps TEXT, started REAL, cooldown REAL DEFAULT 0)""",
    """CREATE TABLE tasks (job TEXT, stage TEXT, item TEXT, state TEXT DEFAULT 'ready',
       attempt INTEGER DEFAULT 0, token TEXT UNIQUE, context TEXT, launched INTEGER DEFAULT 0, sha TEXT, reason TEXT,
       used_in INTEGER DEFAULT 0, used_out INTEGER DEFAULT 0,
       PRIMARY KEY(job, stage, item), FOREIGN KEY(job) REFERENCES jobs(id),
       CHECK (state IN ('ready','running','uncertain','failed','done')))""",
    "CREATE INDEX live ON tasks(state,job,stage)",
    "CREATE TABLE devices (node TEXT, device TEXT, seen REAL, expires REAL, low INTEGER, sample TEXT, alert TEXT,"
    " PRIMARY KEY(node,device))",
    "CREATE TABLE events (seq INTEGER PRIMARY KEY, at REAL, job TEXT, event TEXT, detail TEXT)",
)


def meta(db):
    return dict(db.execute("SELECT * FROM meta").fetchone())


def job_row(db, job):
    row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
    require(row, "unknown job")
    return dict(row)


def plan_for(db, row):
    plan = load(row["path"], meta(db))
    require(plan.manifest == decode(row["manifest"]) and plan.config["id"] == row["id"], "manifest drift")
    return plan


def active(db):
    return [
        decode(row[0])
        for row in db.execute("SELECT context FROM tasks WHERE state IN ('running','uncertain')")
    ]


def tally(rows, states):
    return {
        key: sum(row[field] for row in rows if row["state"] in states)
        for key, field in [("input", "used_in"), ("output", "used_out")]
    }


class Store:
    def __init__(self, home, clock):
        self.home = Path(home).absolute()
        self.path = self.home / "queue.db"
        self.clock = clock

    @contextmanager
    def transaction(self, *, read=False, create=False):
        fd = os.open(self.home, os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH if read else fcntl.LOCK_EX)
            require(
                create != self.path.exists(), "queue already exists" if create else "queue not initialized"
            )
            temporary = create or (read and self._hot())
            with tempfile.TemporaryDirectory() if temporary else nullcontext() as private:
                db = self._connect(read, private)
                try:
                    with db:
                        if not read:
                            if create:
                                require(
                                    db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal", "no WAL"
                                )
                            db.execute("PRAGMA synchronous=FULL")
                            db.execute("PRAGMA foreign_keys=ON")
                            db.execute("BEGIN IMMEDIATE")
                        else:
                            db.execute("PRAGMA query_only=ON")
                            db.execute("BEGIN")
                        yield db
                finally:
                    db.close()
                if create:
                    # Close/checkpoint a private empty ledger before publishing its name.
                    publish(self.path, (Path(private) / self.path.name).read_bytes())
        finally:
            os.close(fd)

    def _hot(self):
        wal = self.path.with_suffix(".db-wal")
        return wal.is_file() and wal.stat().st_size

    def _connect(self, read, private):
        path = self.path
        if private:
            path = Path(private) / self.path.name
            if read:
                for suffix in ("", "-wal"):
                    shutil.copyfile(str(self.path) + suffix, str(path) + suffix)
        if read and not private:
            db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        else:
            db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        return db

    def init(self, topology_path, public):
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public))
        path = Path(topology_path).absolute()
        node_sha = topology(path)[2]
        self.home.mkdir(parents=True, mode=0o700, exist_ok=True)
        with self.transaction(create=True) as db:
            for name in ("locks", "receipts", "objects"):
                (self.home / name).mkdir(mode=0o700, exist_ok=True)
            for sql in TABLES:
                db.execute(sql)
            db.execute("INSERT INTO meta VALUES(?,?,?,?)", (uuid.uuid4().hex, public, str(path), node_sha))
            result = meta(db)
        sync_dir(self.home)
        sync_dir(self.home.parent)
        return result

    def event(self, db, job, event, **detail):
        db.execute(
            "INSERT INTO events(at,job,event,detail) VALUES(?,?,?,?)",
            (self.clock(), job, event, encode(detail)),
        )

    def submit(self, path):
        path = Path(path).absolute()
        with self.transaction() as db:
            plan = load(path, meta(db))
            job = plan.config["id"]
            control = dict(
                drain=False,
                limits=plan.config["limits"],
                workers={k: v["workers"] for k, v in plan.stages.items()},
            )
            caps = {"limits": control["limits"], "workers": control["workers"]}
            db.execute(
                "INSERT INTO jobs(id,path,manifest,signatures,control,caps) VALUES(?,?,?,?,?,?)",
                (job, str(path), encode(plan.manifest), encode({}), encode(control), encode(caps)),
            )
            db.executemany(
                "INSERT INTO tasks(job,stage,item) VALUES(?,?,?)",
                ((job, stage, item) for stage in plan.stages for item in plan.inputs),
            )
            self.event(db, job, "pending", sha=plan.sha)
            return dict(job=job, state="pending", sha=plan.sha, manifest=plan.manifest)
