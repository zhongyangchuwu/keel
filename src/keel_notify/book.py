"""Private delivery journal. All writes below belong to this database only."""

import fcntl
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from keel.codec import decode, digest, encode, require


SCHEMA = """
CREATE TABLE IF NOT EXISTS service (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), queue_id TEXT, config TEXT, heartbeat REAL
);
CREATE TABLE IF NOT EXISTS watches (
    job TEXT PRIMARY KEY, sha TEXT NOT NULL, thread TEXT NOT NULL, workflow TEXT, active INTEGER
);
CREATE TABLE IF NOT EXISTS scopes (
    job TEXT, pool TEXT, PRIMARY KEY(job,pool)
);
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY, job TEXT, generation INTEGER, event_kind TEXT, facts TEXT,
    delivery TEXT CHECK(delivery IN ('waiting_budget','claimed','delivering','queued',
                                     'queued_resume_warning','delivery_unknown','failed')),
    charged INTEGER, reason TEXT, attempts INTEGER, message_id TEXT, created_at REAL, handled_at REAL,
    UNIQUE(job,generation,event_kind)
);
CREATE INDEX IF NOT EXISTS outstanding ON events(delivery);
"""


@contextmanager
def journal(config):
    root = Path(config.state_dir)
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = root.stat()
    require(
        info.st_uid == os.geteuid() and info.st_mode & 0o777 == 0o700, f"need private directory: {root}"
    )
    path = root / "notify.db"
    require(not path.is_symlink() and (not path.exists() or path.stat().st_nlink == 1), "unsafe journal")
    with closing(sqlite3.connect(path, isolation_level="IMMEDIATE")) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        db.executescript(SCHEMA)
        yield Book(config, db)


@contextmanager
def service_lock(directory, *, probe=False):
    """Probe with a shared lock so simultaneous readers never impersonate a service."""
    fd = os.open(directory, os.O_DIRECTORY)
    try:
        try:
            mode = fcntl.LOCK_SH if probe else fcntl.LOCK_EX
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("keel-notify serve already running") from None
        yield
    finally:
        os.close(fd)


def occupied(directory):
    try:
        with service_lock(directory, probe=True):
            return False
    except ValueError:
        return True


class Book:
    def __init__(self, config, db):
        self.config = config
        self.db = db
        self.signature = digest(vars(config))

    def bind(self, queue):
        with self.db as db:
            db.execute("INSERT OR IGNORE INTO service(singleton,queue_id) VALUES(1,?)", (queue,))
            row = db.execute("SELECT queue_id FROM service").fetchone()
            require(row[0] == queue, "queue identity changed, choose a separate state_dir")

    def pulse(self):
        with self.db as db:
            db.execute("UPDATE service SET config=?, heartbeat=?", (self.signature, time.monotonic()))

    def health(self):
        row = self.db.execute("SELECT config,heartbeat FROM service").fetchone()
        window = 3 * self.config.poll_seconds + self.config.delivery_timeout_seconds
        live = bool(
            row
            and row["config"] == self.signature
            and 0 <= time.monotonic() - row["heartbeat"] <= window
            and occupied(self.config.state_dir)
        )
        warning = None if live else "no active service heartbeat for this config, start keel-notify serve"
        return dict(service_active=live, warning=warning)

    def attach(self, job, sha, thread, workflow, sources):
        with self.db as db:
            db.execute("INSERT OR IGNORE INTO watches VALUES(?,?,?,?,1)", (job, sha, thread, workflow))
            row = db.execute("SELECT sha,thread,workflow FROM watches WHERE job=?", (job,)).fetchone()
            require(tuple(row) == (sha, thread, workflow), "manifest, owner or workflow differs")
            pools = [f"root:{name}" for name in sources]
            if workflow:
                pools.append(f"workflow:{workflow}")
            db.executemany("INSERT OR IGNORE INTO scopes VALUES(?,?)", [(job, pool) for pool in pools])
            db.execute("UPDATE watches SET active=1 WHERE job=?", (job,))
        return dict(
            job=job,
            sha=sha,
            thread=thread,
            workflow=workflow,
            watching=True,
            watch_state="watching",
            **self.health(),
        )

    def detach(self, job):
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                "SELECT 1 FROM events WHERE job=? AND delivery='delivering'", (job,)
            ).fetchone()
            require(not active, "already delivering, wait for its receipt")
            require(db.execute("UPDATE watches SET active=0 WHERE job=?", (job,)).rowcount, "unknown watch")
            db.execute(
                """UPDATE events SET delivery='failed',charged=0,reason='detached'
                   WHERE job=? AND delivery IN ('claimed','waiting_budget')""",
                (job,),
            )
        return dict(job=job, watching=False, watch_state="detached")

    def used(self, job, *, committed=False):
        # Count each pool independently. A join is limited by its most depleted root.
        rows = self.db.execute(
            """SELECT sum(e.charged) FROM scopes AS mine
               JOIN scopes AS shared USING(pool) JOIN events AS e ON e.job=shared.job
               WHERE mine.job=? AND (NOT ? OR e.delivery NOT IN ('claimed','delivering'))
               GROUP BY mine.pool""",
            (job, committed),
        )
        return max((row[0] for row in rows), default=0)

    def claim(self, facts):
        job = facts["job"]
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM watches WHERE job=? AND active", (job,)).fetchone()
            if not row:
                return
            require(row["sha"] == facts["sha"], "watched manifest changed")
            allowed = self.used(job) < self.config.max_auto_wake
            db.execute(
                """INSERT INTO events(event_id,job,generation,event_kind,facts,delivery,charged,
                   reason,attempts,created_at) VALUES(?,?,?,?,?,?,?,?,0,?)
                   ON CONFLICT(job,generation,event_kind) DO NOTHING""",
                (
                    facts["event_id"],
                    job,
                    facts["generation"],
                    facts["event_kind"],
                    encode(facts),
                    "claimed" if allowed else "waiting_budget",
                    allowed,
                    None,
                    time.time(),
                ),
            )

    def recover(self):
        # Only the holder of service_lock calls this. No live writer can still be sending.
        with self.db as db:
            db.execute("UPDATE service SET config=NULL, heartbeat=NULL")
            db.execute(
                """UPDATE events SET delivery='delivery_unknown',reason='observer_lost'
                   WHERE delivery='delivering'"""
            )

    def take(self):
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """SELECT e.event_id,e.facts,w.thread,e.job,e.charged
                   FROM events e JOIN watches w USING(job)
                   WHERE delivery IN ('claimed','waiting_budget') ORDER BY charged DESC,e.rowid"""
            ).fetchall()
            limit = self.config.max_auto_wake
            for row in rows:
                job = row["job"]
                if self.used(job, committed=True) >= limit:
                    db.execute(
                        """UPDATE events SET delivery='failed',charged=0,reason='wake_limit'
                           WHERE event_id=?""",
                        (row[0],),
                    )
                    continue
                if self.used(job) - row["charged"] >= limit:
                    if row["charged"]:
                        db.execute(
                            "UPDATE events SET delivery='waiting_budget',charged=0 WHERE event_id=?",
                            (row[0],),
                        )
                    continue
                # The supervisor reports the exact attempt count on return. Until then
                # a missing receipt must never be interpreted as zero invocations.
                db.execute(
                    "UPDATE events SET delivery='delivering',charged=1,attempts=NULL WHERE event_id=?",
                    (row[0],),
                )
                return decode(row["facts"]), row["thread"]

    def finish(self, event_id, delivery, reason=None, attempts=None, message_id=None):
        with self.db as db:
            db.execute(
                """UPDATE events SET delivery=?,reason=?,attempts=?,message_id=?,charged=?
                   WHERE event_id=? AND delivery='delivering'""",
                (delivery, reason, attempts, message_id, delivery != "failed", event_id),
            )

    def ack(self, event_id, thread):
        with self.db as db:
            result = db.execute(
                """UPDATE events SET handled_at=coalesce(handled_at,?)
                   WHERE event_id=? AND job IN (SELECT job FROM watches WHERE thread=?)
                   AND delivery NOT IN ('waiting_budget','claimed','delivering')""",
                (time.time(), event_id, thread),
            )
            require(result.rowcount, "unknown, unfinished or differently owned event")
        return dict(event_id=event_id, state="handled")

    def report(self):
        watches = []
        for row in self.db.execute("SELECT * FROM watches ORDER BY rowid"):
            status = "watching" if row["active"] else "detached"
            watches.append(
                dict(row) | dict(state=status, used=self.used(row["job"]), limit=self.config.max_auto_wake)
            )
        events = []
        for row in self.db.execute("SELECT * FROM events ORDER BY rowid"):
            event = dict(row)
            event.update(decode(event.pop("facts")))
            event["state"] = "handled" if event["handled_at"] is not None else event["delivery"]
            events.append(event)
        return dict(watches=watches, events=events, **self.health())
