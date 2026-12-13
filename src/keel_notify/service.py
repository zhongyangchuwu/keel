"""Observe committed state without allocating a slot or sending under a writer lock."""

import sqlite3
import time

from keel.codec import require
from keel.engine import Engine
from keel.storage import meta
from keel.views import summary

from .book import service_lock
from .events import project, roots
from .transport import deliver


def bind(book):
    engine = Engine(book.config.keel_home)
    with engine.transaction(read=True) as db:
        engine._version(db, write=True)
        queue = meta(db)["queue"]
    book.bind(queue)
    return engine, queue


def register(book, thread, workflow, *, job=None, path=None):
    engine, queue = bind(book)
    result = {}
    if path:
        result = engine.submit(path)
        job = result["job"]
    try:
        with engine.transaction(read=True) as db:
            view = summary(db, job, engine.clock())
            require(view["queue_id"] == queue, "queue replaced while registering")
            sources = roots(db, job)
        return result | book.attach(job, view["sha"], thread, workflow, sources)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        if result:
            raise RuntimeError(f"submitted {job}, registration failed, use attach: {exc}") from exc
        raise


def scan(book, engine, queue, previous=None):
    jobs = tuple(row[0] for row in book.db.execute("SELECT job FROM watches WHERE active ORDER BY rowid"))
    with engine.transaction(read=True) as db:
        require(meta(db)["queue"] == queue, "queue identity changed")
        # A parent's event can change the derived outcome of an unstarted child.
        stamp = jobs, db.execute("SELECT max(seq) FROM events").fetchone()[0]
        if stamp == previous:
            return stamp
        observations = [project(summary(db, job, engine.clock())) for job in jobs]
    for facts in observations:
        if facts:
            book.claim(facts)
    return stamp


def drain(book):
    while pending := book.take():
        facts, thread = pending
        book.pulse()
        try:
            outcome = deliver(book.config, facts, thread)
        except (OSError, ValueError, RuntimeError) as exc:
            outcome = dict(delivery="delivery_unknown", reason=type(exc).__name__)
        book.finish(facts["event_id"], **outcome)


def serve(book, once=False, ready=None):
    with service_lock(book.config.state_dir):
        engine, queue = bind(book)
        book.recover()
        book.config.preflight()
        book.pulse()
        if ready:
            ready(queue)
        # Settle orphaned claims before they can incorrectly block a later generation.
        drain(book)
        stamp = None
        while True:
            stamp = scan(book, engine, queue, stamp)
            drain(book)
            if once:
                break
            time.sleep(book.config.poll_seconds)
            book.pulse()
    return book.report()
