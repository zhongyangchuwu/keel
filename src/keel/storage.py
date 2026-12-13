"""Serialize short writer transactions and take side-effect-free source snapshots."""

import fcntl
import os
import shutil
import sqlite3
import tempfile
import uuid
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .codec import decode, digest, encode, publish, require, sync_dir
from .spec import load, topology

LEDGER_VERSION = 4
HISTORICAL_VERSION = 3

TASKS = """CREATE TABLE tasks (job TEXT, stage TEXT, item TEXT, state TEXT DEFAULT 'ready',
       attempt INTEGER DEFAULT 0, token TEXT UNIQUE, context TEXT, launched INTEGER DEFAULT 0,
       sha TEXT, reason TEXT, used_in INTEGER DEFAULT 0, used_out INTEGER DEFAULT 0,
       cancelled INTEGER DEFAULT 0, pre_failures INTEGER DEFAULT 0,
       PRIMARY KEY(job, stage, item), FOREIGN KEY(job) REFERENCES jobs(id),
       CHECK (state IN ('ready','running','uncertain','failed','aborted','done')))"""
LIVE = "CREATE INDEX live ON tasks(state,job,stage)"
CHECKPOINTS = (
    """CREATE TRIGGER keep_event BEFORE DELETE ON events
       BEGIN SELECT raise(ABORT,'immutable event'); END""",
    """CREATE TRIGGER no_edit BEFORE UPDATE ON events
       BEGIN SELECT raise(ABORT,'immutable event'); END""",
    """CREATE TRIGGER no_overwrite BEFORE INSERT ON events
       WHEN EXISTS(SELECT 1 FROM events WHERE seq=new.seq)
       BEGIN SELECT raise(ABORT,'immutable event'); END""",
    """CREATE TABLE resolutions (token TEXT PRIMARY KEY, job TEXT NOT NULL,
       seal TEXT NOT NULL, head TEXT NOT NULL, FOREIGN KEY(job) REFERENCES jobs(id))""",
    """CREATE TRIGGER keep_resolution BEFORE DELETE ON resolutions
       BEGIN SELECT raise(ABORT,'immutable reconciliation'); END""",
    """CREATE TRIGGER no_rewrite BEFORE UPDATE ON resolutions
       BEGIN SELECT raise(ABORT,'immutable reconciliation'); END""",
    """CREATE TRIGGER no_replace BEFORE INSERT ON resolutions
       WHEN EXISTS(SELECT 1 FROM resolutions WHERE token=new.token)
       BEGIN SELECT raise(ABORT,'immutable reconciliation'); END""",
    f"PRAGMA user_version={LEDGER_VERSION}",
)
TABLES = (
    "CREATE TABLE meta (queue TEXT PRIMARY KEY, public TEXT, topology TEXT, topology_sha TEXT)",
    """CREATE TABLE jobs (id TEXT PRIMARY KEY, path TEXT, manifest TEXT, signatures TEXT,
       control TEXT, caps TEXT, started REAL, cooldown REAL DEFAULT 0, last_seen REAL, head TEXT,
       skips INTEGER DEFAULT 0, waiting TEXT)""",
    TASKS,
    LIVE,
    """CREATE TABLE devices (device TEXT, seen REAL, expires REAL,
       low INTEGER, sample TEXT, alert TEXT, PRIMARY KEY(device))""",
    "CREATE TABLE events (seq INTEGER PRIMARY KEY, at REAL, job TEXT, event TEXT, detail TEXT)",
    "CREATE INDEX history_order ON events(job,seq)",
    "CREATE INDEX history_by_kind ON events(job,event,seq)",
    *CHECKPOINTS,
)


def advance(previous, seq, at, job, event, detail):
    return digest([previous, seq, float(at), job, event, detail])


def meta(db):
    return dict(db.execute("SELECT * FROM meta").fetchone())


def job_row(db, job):
    row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
    require(row, "unknown job")
    return dict(row)


def plan_for(db, row, machine=None):
    plan = load(row["path"], meta(db), machine)
    require(plan.manifest == decode(row["manifest"]) and plan.config["id"] == row["id"], "manifest drift")
    submission = db.execute(
        "SELECT detail FROM events WHERE job=? ORDER BY seq LIMIT 1", (row["id"],)
    ).fetchone()
    expected = dict(sha=plan.sha, policy=plan.config["policy"])
    require(submission and decode(submission[0]) == expected, "changed submission authority")
    return plan


def active(db):
    return [
        decode(row[0]) | {"state": row[1], "launched": bool(row[2])}
        for row in db.execute(
            "SELECT context,state,launched FROM tasks WHERE state IN ('running','uncertain')"
        )
    ]


def tally(rows, states):
    totals = dict.fromkeys(("input", "output"), 0)
    for row in rows:
        if row["state"] in states:
            totals["input"] += row["used_in"]
            totals["output"] += row["used_out"]
    return totals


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
            # A write-capable WAL connection can create sidecars even before its first update.
            # Reject foreign schemas from a read-only snapshot, including uncheckpointed WAL.
            if not create:
                with self._snapshot(write=not read) as snapshot:
                    if read:
                        yield snapshot
                        return
            with tempfile.TemporaryDirectory() if create else nullcontext() as private:
                with closing(self._connect(False, private)) as db, db:
                    if create:
                        require(db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal", "no WAL")
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute("BEGIN IMMEDIATE")
                    if not create:
                        self._version(db, write=True)
                    yield db
                if create:
                    # Close/checkpoint a private empty ledger before publishing its name.
                    publish(self.path, (Path(private) / self.path.name).read_bytes())
        finally:
            os.close(fd)

    @contextmanager
    def _snapshot(self, *, write):
        with tempfile.TemporaryDirectory() if self._hot() else nullcontext() as private:
            with closing(self._connect(True, private)) as db:
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                self._version(db, write=write)
                yield db

    @staticmethod
    def _version(db, *, write=False):
        version = db.execute("PRAGMA user_version").fetchone()[0]
        require(version in (LEDGER_VERSION, HISTORICAL_VERSION), "unsupported ledger version")
        if write:
            require(version == LEDGER_VERSION, "legacy ledger is read-only, choose a new home")
        return version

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

    def init(self, topology_path, public=None):
        if public is not None:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(public))
        path = Path(topology_path).absolute()
        topology_sha = topology(path)[2]
        self.home.mkdir(parents=True, mode=0o700, exist_ok=True)
        with self.transaction(create=True) as db:
            for name in ("locks", "receipts", "objects", "runs", "state", "endpoints"):
                (self.home / name).mkdir(mode=0o700, exist_ok=True)
            for sql in TABLES:
                db.execute(sql)
            db.execute(
                "INSERT INTO meta VALUES(?,?,?,?)", (uuid.uuid4().hex, public, str(path), topology_sha)
            )
            result = meta(db)
        sync_dir(self.home)
        sync_dir(self.home.parent)
        return result

    def event(self, db, job, event, *, at=None, **detail):
        at = self.clock() if at is None else at
        previous = db.execute("SELECT head FROM jobs WHERE id=?", (job,)).fetchone()[0]
        cursor = db.execute(
            "INSERT INTO events(at,job,event,detail) VALUES(?,?,?,?)",
            (at, job, event, encode(detail)),
        )
        head = advance(previous, cursor.lastrowid, at, job, event, detail)
        db.execute("UPDATE jobs SET head=? WHERE id=?", (head, job))
        return head

    def submit(self, path):
        path = Path(path).absolute()
        with self.transaction() as db:
            plan = load(path, meta(db))
            job = plan.config["id"]
            for parent in plan.config["afterok"] + plan.config["afterany"]:
                job_row(db, parent)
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
            for stage in plan.stages:
                db.executemany(
                    "INSERT INTO tasks(job,stage,item) VALUES(?,?,?)",
                    ((job, stage, item) for item in plan.inputs),
                )
            state = "pending" if plan.config["policy"] == "strict" else "approved"
            self.event(db, job, state, sha=plan.sha, policy=plan.config["policy"])
            return dict(job=job, state=state, sha=plan.sha, manifest=plan.manifest)
