"""Check journal interleavings against an independent per-pool reservation model."""

import tempfile
from collections import Counter
from pathlib import Path

from hypothesis import HealthCheck, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule, run_state_machine_as_test

from keel.codec import digest
from keel_notify.book import journal
from keel_notify.config import Settings
from keel_notify.events import project


JOBS = {"a": {"a"}, "b": {"b"}, "sibling": {"a"}, "join": {"a", "b"}}
NAMES = st.sampled_from(tuple(JOBS))
QUEUE = "a" * 32
OWNER = "00000000-0000-4000-8000-000000000001"
STEPS = Counter()


class NotificationMachine(RuleBasedStateMachine):
    """Treat a worker death before commit as a possibly accepted CLI submission."""

    def __init__(self):
        super().__init__()
        self.temp = tempfile.TemporaryDirectory()
        home = Path(self.temp.name)
        self.config = Settings(
            str(home / "queue"),
            str(home / "local"),
            str(home / "fake-home"),
            str(home / "no-exec"),
            1,
            2,
            2,
            1,
        )
        self.connect()
        self.active = set()
        self.records = {}
        self.keys = {}
        self.generations = Counter()
        self.sent = set()
        for name in JOBS:
            self.attach(name)

    def connect(self):
        self.context = journal(self.config)
        self.book = self.context.__enter__()
        self.book.bind(QUEUE)
        self.book.recover()

    def attach(self, name):
        self.book.attach(name, digest(name), OWNER, None, JOBS[name])
        self.active.add(name)

    def usage(self):
        used = Counter()
        for name, _, charged in self.records.values():
            if charged:
                used.update(JOBS[name])
        return used

    @rule(name=NAMES, reopen=st.booleans(), held=st.booleans())
    def observe(self, name, reopen, held):
        STEPS["steps"] += 1
        self.generations[name] += int(reopen)
        g = 1 + self.generations[name]
        facts = project(
            dict(
                job=name,
                generation=g,
                event_seq=STEPS["steps"],
                sha=digest(name),
                queue_id=QUEUE,
                terminal=not held,
                state="done",
                uncertain_count=int(held),
                counts={"done": int(not held)},
                total=1,
                blocked=None,
            )
        )
        self.book.claim(facts)
        key = (name, g, held)
        if name not in self.active:
            return
        if key in self.keys:
            STEPS["duplicates"] += 1
            assert self.keys[key] == facts["event_id"]
            return
        allowed = all(self.usage()[pool] < 2 for pool in JOBS[name])
        self.keys[key] = facts["event_id"]
        self.records[facts["event_id"]] = [name, "claimed" if allowed else "waiting_budget", allowed]
        STEPS["claims" if allowed else "limited"] += 1

    @rule(
        outcome=st.sampled_from(["queued", "failed", "killed", "queued_resume_warning", "delivery_unknown"])
    )
    def start(self, outcome):
        STEPS["steps"] += 1
        row = self.book.take()
        event = next((k for k, v in self.records.items() if v[1] == "claimed"), None)
        if event is None:
            for key, (name, state, _) in self.records.items():
                if state == "waiting_budget":
                    if any(self.usage()[pool] >= 2 for pool in JOBS[name]):
                        self.records[key][1] = "failed"
                    else:
                        event = key
                        STEPS["released_wait"] += 1
                        break
        if not event:
            assert not row
            return
        facts, thread = row
        assert facts["event_id"] == event and thread == OWNER
        if outcome != "failed":
            assert event not in self.sent
            self.sent.add(event)
        STEPS[outcome] += 1
        if outcome == "killed":
            self.restart()
            outcome = "delivery_unknown"
        else:
            self.book.finish(event, outcome)
        self.records[event][1:] = [outcome, outcome != "failed"]

    def restart(self):
        self.context.__exit__(None, None, None)
        self.connect()
        STEPS["restart"] += 1

    @rule()
    def reopen_database(self):
        STEPS["steps"] += 1
        self.restart()

    @rule(name=NAMES)
    def toggle(self, name):
        STEPS["steps"] += 1
        if name not in self.active:
            self.attach(name)
            return
        self.book.detach(name)
        self.active.remove(name)
        for row in self.records.values():
            if row[0] == name and row[1] in {"claimed", "waiting_budget"}:
                row[1:] = ["failed", False]

    @rule(index=st.integers(0, 100))
    def acknowledge(self, index):
        STEPS["steps"] += 1
        finished = [k for k, row in self.records.items() if row[1] not in {"claimed", "waiting_budget"}]
        if finished:
            event = finished[index % len(finished)]
            self.book.ack(event, OWNER)
            self.records[event][1] = "handled"
            STEPS["ack"] += 1

    @invariant()
    def matches(self):
        snapshot = self.book.report()
        assert len(snapshot["events"]) == len(self.keys) == len(self.records)
        assert self.records == {
            row["event_id"]: [row["job"], row["state"], bool(row["charged"])] for row in snapshot["events"]
        }
        for row in snapshot["watches"]:
            assert (row["job"] in self.active) == bool(row["active"])
            assert row["used"] == max(self.usage()[k] for k in JOBS[row["job"]]) <= 2

    def teardown(self):
        self.context.__exit__(None, None, None)
        self.temp.cleanup()


def test_notification_crash_and_budget_interleavings():
    STEPS.clear()
    run_state_machine_as_test(
        NotificationMachine,
        settings=settings(
            max_examples=10,
            stateful_step_count=100,
            deadline=None,
            database=None,
            derandomize=True,
            suppress_health_check=[HealthCheck.too_slow],
        ),
    )
    print("NotificationMachine", dict(STEPS))
    assert STEPS["steps"] == 1000
    assert all(
        STEPS[key]
        for key in (
            "claims",
            "limited",
            "duplicates",
            "killed",
            "restart",
            "ack",
            "queued",
            "failed",
        )
    )
