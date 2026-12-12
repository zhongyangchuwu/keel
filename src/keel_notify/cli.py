"""Bind one queue to an independent local notification journal."""

import argparse
import os
import sqlite3
import sys
import uuid

from keel import __version__
from keel.cli import Help
from keel.codec import encode, require
from keel.schema import label

from .book import journal
from .config import Settings
from .service import register, serve


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)
        self.add_argument("--config", default=argparse.SUPPRESS, help="JSON file or KEEL_NOTIFY_CONFIG")
        self.add_argument("--json", action="store_true", help="machine-readable result")

    def print_help(self, file=None):
        raise Help(self)

    def error(self, message):
        raise ValueError(message)


def parser():
    root = Parser(prog="keel-notify", description=__doc__)
    root.add_argument("--version", action="store_true")
    sub = root.add_subparsers(dest="command")
    for name, target in (("submit", "path"), ("attach", "job")):
        command = sub.add_parser(name)
        command.add_argument(target)
        command.add_argument("--wake", action="store_true", required=True, help="enable automatic delivery")
        command.add_argument("--thread", help="owner UUID, defaults to CODEX_THREAD_ID")
        command.add_argument(
            "--workflow", help="additional shared budget for jobs without dependency edges"
        )
    sub.add_parser("ps", help="list subscriptions, budgets and receipts")
    sub.add_parser("detach").add_argument("job")
    sub.add_parser("ack", help="confirm handling from the owning thread").add_argument("event_id")
    sub.add_parser("serve", help="watch the queue in the foreground").add_argument(
        "--once", action="store_true", help="scan once and exit"
    )
    return root


def owner(explicit=None):
    thread = explicit if explicit is not None else os.environ.get("CODEX_THREAD_ID")
    require(thread, "owner UUID required, set CODEX_THREAD_ID")
    require(str(uuid.UUID(thread)) == thread, "expected canonical thread UUID")
    return thread


def dispatch(args, machine):
    config = Settings.load(getattr(args, "config", os.environ.get("KEEL_NOTIFY_CONFIG")))
    with journal(config) as book:
        if args.command == "serve":

            def ready(queue):
                result = dict(
                    protocol="keel-notify/v1",
                    command="serve",
                    ok=True,
                    data=dict(service_active=True, queue_id=queue),
                )
                print(encode(result) if machine else f"watching queue {queue}", flush=True)

            return serve(book, args.once, None if args.once else ready)
        if args.command == "ps":
            return book.report()
        if args.command == "ack":
            return book.ack(args.event_id, owner())
        if args.command == "detach":
            return book.detach(args.job)
        workflow = label(args.workflow) if args.workflow is not None else None
        target = {"job": args.job} if args.command == "attach" else {"path": args.path}
        return register(book, owner(args.thread), workflow, **target)


def human(data):
    if "help" in data:
        return data["help"]
    if "version" in data:
        return "keel-notify " + data["version"]
    if "event_id" in data:
        return "handled " + data["event_id"]
    if "watching" in data:
        lines = [" ".join(filter(None, [data["job"], data.get("state"), data["watch_state"]]))]
        if "sha" in data:
            lines.append(f"sha {data['sha']}")
    else:
        lines = ["JOB  WATCH  WAKE  THREAD"]
        for row in data["watches"]:
            lines.append(
                f"{row['job']}  {row['state']}  {row['used']}/{row['limit']}  {row['thread'][:8]}…"
            )
        for event in data["events"]:
            lines.append(
                f"{event['job']}@{event['generation']}  {event['event_kind']}  "
                f"{event['state']}  {event['event_id']}  {event['reason'] or ''}"
            )
    if data.get("warning"):
        lines.append("WARNING: " + data["warning"])
    return "\n".join(lines)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    machine = "--json" in argv
    result = dict(protocol="keel-notify/v1", command=None, ok=True)
    try:
        args = parser().parse_args([a for a in argv if a != "--json"])
        require(bool(args.command) != args.version, "choose one command or --version")
        result["command"] = args.command or "version"
        result["data"] = dispatch(args, machine) if args.command else dict(version=__version__)
    except KeyboardInterrupt:
        return 130
    except Help as info:
        result["data"] = dict(help=info.args[0].format_help().rstrip())
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        result.update(ok=False, error=dict(type=type(exc).__name__, message=str(exc)))
    if machine:
        print(encode(result))
    elif result["ok"]:
        print(human(result["data"]))
    else:
        print("keel-notify: " + result["error"]["message"], file=sys.stderr)
    return 0 if result["ok"] else 1
