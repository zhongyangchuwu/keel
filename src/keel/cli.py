"""All commands return the same envelope, including argument and integrity errors."""

import argparse
import os
import sqlite3
import sys
from pathlib import Path

from . import PROTOCOL, __version__
from .codec import decode, digest, encode, keygen, require
from .engine import Engine
from .execution import process
from .logs import stream_logs
from .schema import integer
from .smi import validate
from .spec import LIMITS, plugin
from .storage import meta
from .views import inspect


class Help(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)
        self.add_argument("--home", default=argparse.SUPPRESS, help="local ledger directory")
        self.add_argument("--json", action="store_true", help="one machine-readable result")

    def print_help(self, file=None):
        raise Help(self)

    def error(self, message):
        raise ValueError(message)


def parser():
    root = Parser(prog="keel", description=__doc__)
    root.set_defaults(home=os.environ.get("KEEL_HOME", ".keel"))
    root.add_argument("--version", action="store_true")
    sub = root.add_subparsers(dest="command")
    sub.add_parser("keygen").add_argument("key", nargs="?", help="private key path or KEEL_SIGNING_KEY")
    init = sub.add_parser("init")
    init.add_argument("topology")
    trust = init.add_mutually_exclusive_group()
    trust.add_argument("--public", help="trusted Ed25519 public key in hex")
    trust.add_argument("--public-file", help="public key file or KEEL_PUBLIC_KEY_FILE")
    sub.add_parser("submit").add_argument("config")
    for name in ("top", "ps"):
        sub.add_parser(name).add_argument("--live", action="store_true", help="overlay read-only inventory")
    logs = sub.add_parser("logs")
    logs.add_argument("job")
    logs.add_argument("--role")
    logs.add_argument("--tail", type=int, default=50)
    logs.add_argument("-f", "--follow", action="store_true")
    sub.add_parser("tick", help="dispatch and wait for one bounded wave")
    scheduler = sub.add_parser("scheduler", help="serve the local queue in the foreground")
    scheduler.add_argument("--poll", type=float, default=1)
    scheduler.add_argument("--until-idle", action="store_true", help="exit when no current grant can run")
    sub.add_parser("probe", help="read live physical device inventory").add_argument("topology")
    actions = ("approve", "run", "control", "drain", "resume", "cancel", "recover", "resolve")
    for name in (*actions, "watch", "audit", "requeue"):
        command = sub.add_parser(name)
        command.add_argument("job")
        if name in ("approve", "resolve"):
            command.add_argument("--key", help="private key file or KEEL_SIGNING_KEY")
        if name in ("approve", "control", "run"):
            command.add_argument("--stage")
        if name == "approve":
            command.add_argument("--sha", required=True, help="digest shown by submit")
        if name == "control":
            command.add_argument("--key", help="sign an increase beyond the current ceiling")
            command.add_argument("--sha", help="reviewed digest for a signed extension")
            for field in ("workers", *LIMITS):
                command.add_argument("--" + field, type=int)
        if name == "resolve":
            command.add_argument("evidence")
            command.add_argument(
                "--as", dest="action", required=True, choices=("succeeded", "requeue", "aborted")
            )
        if name == "audit":
            command.add_argument("--anchor", help="previous trusted event digest")
        if name == "run":
            command.add_argument("--poll", type=float, default=1)
            command.add_argument(
                "--wait", action="store_true", help="remain in foreground while capacity is blocked"
            )
    return root


def signing_key(value):
    path = value or os.environ.get("KEEL_SIGNING_KEY")
    require(path, "specify the private key path or set KEEL_SIGNING_KEY")
    return path


def public_key(args):
    if args.public:
        return args.public
    path = args.public_file or os.environ.get("KEEL_PUBLIC_KEY_FILE")
    if not path and os.environ.get("KEEL_SIGNING_KEY"):
        path = os.environ["KEEL_SIGNING_KEY"] + ".pub"
    return Path(path).read_text().strip() if path else None


def inventory(host):
    validate(host["probe"])
    duration = integer(host["max_age"], 1)
    code = plugin(Path(__file__).parent, "smi.py")
    request = dict(kind="inventory", options=host["probe"])
    return process({"search_path": os.environ.get("PATH", os.defpath)}, code, request, [], duration)


def overview(engine, live):
    data = inspect(engine)
    if live:
        with engine.transaction(read=True) as db:
            machine = meta(db)
        raw = Path(machine["topology"]).read_bytes()
        require(digest(raw) == machine["topology_sha"], "topology drift")
        host = decode(raw)
        require(isinstance(host.get("probe"), dict), "live display requires the built-in inventory")
        report = inventory(host)
        require(report["available"], report.get("reason"))
        pool = host.get("pool", host["devices"])
        data["devices"] = [
            dict(device=card["uuid"], sample=card, managed=card["uuid"] in pool, seen=engine.clock())
            for card in report["devices"]
        ]
    data["live"] = live
    return data


def dispatch(args):
    command = args.command
    engine = Engine(args.home)
    if command == "keygen":
        return keygen(signing_key(args.key))
    if command == "init":
        return engine.init(args.topology, public_key(args))
    if command == "submit":
        return engine.submit(args.config)
    if command in ("top", "ps"):
        return overview(engine, args.live)
    if command in ("scheduler", "tick"):
        once = command == "tick"
        reason = engine.run(
            tick=once, poll=getattr(args, "poll", 1), wait_for_capacity=not once and not args.until_idle
        )
        return inspect(engine) | {"boundary": reason}
    if command == "probe":
        return inventory(decode(Path(args.topology).read_bytes()))
    job = args.job
    if command == "approve":
        return engine.approve(job, signing_key(args.key), args.sha, args.stage)
    if command in ("drain", "resume"):
        return engine.control(job, drain=command == "drain")
    if command == "cancel":
        return engine.cancel(job)
    if command == "requeue":
        return engine.requeue(job)
    if command == "control":
        limits = {k: vars(args)[k] for k in LIMITS if vars(args)[k] is not None}
        require(limits or args.workers is not None, "no control change")
        require(bool(args.stage) == (args.workers is not None), "use --stage with --workers")
        key = signing_key(args.key) if args.sha else args.key
        return engine.control(
            job, limits=limits, stage=args.stage, workers=args.workers, key=key, sha=args.sha
        )
    if command == "recover":
        return engine.recover(job)
    if command == "resolve":
        return engine.resolve(job, signing_key(args.key), args.evidence, args.action)
    if command == "run":
        reason = engine.run(job, args.stage, args.poll, wait_for_capacity=args.wait)
        return inspect(engine, job) | {"boundary": reason}
    return inspect(engine, job, deep=command == "audit", anchor=getattr(args, "anchor", None))


def screen(lines):
    if len(lines) > 21:
        lines = lines[:20] + ["… see --json for the complete snapshot"]
    compact = (" ".join(line.splitlines()).rstrip() for line in lines)
    return "\n".join(line if len(line) <= 110 else line[:109] + "…" for line in compact)


def utilization(reading):
    value = reading.get("utilization")
    return "?" if value is None else f"{value}%"


def board(data):
    title = "live" if data.get("live") else "snapshot"
    lines = [f"KEEL  {len(data['jobs'])} jobs  {title}  {data.get('boundary', '')}"]
    aliases = {}
    for entry in data["devices"]:
        reading = entry["sample"] or {}
        device = entry["device"]
        index = str(reading.get("index", device))
        aliases[device] = index
        note = entry.get("alert") or ("" if entry.get("managed", True) else "outside pool")
        processes = reading.get("pids", [])
        used = sum(process["mib"] for process in processes)
        lines.append(
            f"GPU {index:>3}  util {utilization(reading)}  "
            f"used {reading.get('used', '?')}/{reading.get('total', '?')}  "
            f"free {reading.get('free', '?')} MiB  procs {len(processes)} ({used} MiB)  {note}"
        )
    lines.append("JOB              MODE        PRI  STATE       TIME    STAGE  DEVICES  WAIT")
    order = {"running": 0, "draining": 0, "uncertain": 1, "queued": 2, "approved": 2, "done": 4}
    for row in sorted(data["jobs"], key=lambda item: order.get(item["state"], 3)):
        stages = set()
        cards = []
        for task in row["open"]:
            stages.add(task["stage"])
            cards.extend(aliases.get(key, key) for key in task["placement"]["devices"])
        message = row["blocked"] or (row["latest"] or {}).get("reason")
        if " (strict_priority: " in (row["blocked"] or ""):
            demand, _, barrier = message.rpartition(" (")
            message = barrier.removesuffix(")") + "  " + demand.removeprefix("waiting_gpus: ")
        details = " ".join(filter(None, (",".join(sorted(stages)), ",".join(cards), message)))
        lines.append(
            f"{row['job']:<16} {row['mode']:<10} {row['priority']:>4}  {row['state']:<10} "
            f"{row['elapsed']:5.1f}s  {details}"
        )
    return screen(lines)


def print_logs(args, machine):
    for data in stream_logs(Engine(args.home), args.job, args.role, args.tail, args.follow):
        if machine:
            print(encode(dict(protocol=PROTOCOL, command="logs", ok=True, data=data)), flush=True)
        else:
            for row in data["entries"]:
                prefix = f"{row['role']}/{row['item']}#{row['attempt']} {row['stream']}"
                for line in row["text"].splitlines():
                    print(f"[{prefix}] {line}", flush=True)
    return 0


def human(command, data):
    if command == "version":
        return f"keel {data['version']}"
    if command in ("top", "ps", "tick", "scheduler"):
        return board(data)
    if command == "probe":
        if not data["available"]:
            return "No live inventory: " + data["reason"]
        lines = []
        for card in data["devices"]:
            lines.append(
                f"{card['index']}  {card['uuid']}  total {card['total']}  used {card['used']}  "
                f"free {card['free']} MiB  util {utilization(card)}  processes {len(card['pids'])}"
            )
        return screen(lines)
    if "jobs" not in data:
        keys = (
            "job",
            "action",
            "state",
            "sha",
            "public",
            "public_file",
            "queue",
            "token",
            "requested",
            "requeued",
            "seal",
            "head",
        )
        lines = [f"{k}  {data[k]}" for k in keys if k in data]
        lines.extend(f"signed  {name}" for name in data.get("stages", ()))
        if "control" in data:
            control = data["control"]
            lines.append("drain  " + ("on" if control["drain"] else "off"))
            lines.append("  ".join(f"{k} {v}" for k, v in control["limits"].items()))
            lines.extend(f"  {name}  workers={n}" for name, n in control["workers"].items())
        if "recovered" in data:
            lines.append(f"recovered  {len(data['recovered'])}")
            lines.extend(f"  {token}  {state}" for token, state in data["recovered"].items())
        return screen(lines)
    lines = [
        f"KEEL  {command}  {len(data['jobs'])} jobs   {len(data['alerts'])} alerts   "
        + data.get("boundary", "")
    ]
    lines.extend(f"! {a}" for a in data["alerts"][:3])
    for row in data["jobs"]:
        limits, used, held = row["control"]["limits"], row["spent"], row["reserved"]
        lines.append(
            f"{row['job']}  {row['state']}  {row['counts'].get('done', 0)}/{row['total']}  "
            f"{row['blocked'] or ''}"
        )
        lines.append(row["sha"])
        pending = [item for item in row["open"] if item["state"] == "uncertain"]
        if pending:
            lines.append(f"  token  {pending[0]['token']}")
            lines.append(f"  key    {pending[0]['key']}")
            lines.append(f"  keel resolve {row['job']} EVIDENCE --as ACTION")
            lines.append("  ACTION = succeeded, requeue, aborted")
            if len(pending) > 1:
                lines.append(f"  {len(pending)} uncertain attempts, see --json")
        lines.append(
            "  ".join(f"{k} {used[k]}+{held[k]}/{limits[k]}" for k in used)
            + f"  wall {row['elapsed']:.1f}/{limits['seconds']}s"
        )
        for name, stage in row["stages"].items():
            approval = "auto" if row["policy"] == "standard" else "signed"
            lines.append(
                f"  {name}  {approval if stage['approved'] else 'pending'}  "
                f"workers={stage['workers']}  {encode(stage['counts'])}  {stage['blocked'] or ''}"
            )
    for d in data["devices"]:
        lines.append(
            f"{d['device']}  free {(d['sample'] or {}).get('free', '?')} MiB  "
            f"low {d['low']}  pids {len(d['sample']['pids']) if d['sample'] else '?'}  seen {d['seen']}"
        )
    if "issues" in data:
        lines.insert(1, f"{len(data['events'])} events   {len(data['issues'])} integrity issues")
    return screen(lines)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    machine = "--json" in argv
    command = None
    try:
        args = parser().parse_args([a for a in argv if a != "--json"])
        require(bool(args.command) != args.version, "choose one command or --version")
        command = args.command or "version"
        if command == "logs":
            return print_logs(args, machine)
        data = dispatch(args) if args.command else {"version": __version__}
        ok = not data.get("issues")
        result = dict(protocol=PROTOCOL, command=command, ok=ok, data=data)
        output = encode(result) if machine else human(command, data)
    except Help as info:
        target = info.args[0]
        command = target.prog.partition(" ")[2] or None
        ok = True
        help_text = target.format_help().rstrip()
        result = dict(protocol=PROTOCOL, command=command, ok=ok, data={"help": help_text})
        output = encode(result) if machine else help_text
    except Exception as error:
        ok = False
        message = str(error).encode(errors="backslashreplace").decode() or type(error).__name__
        details = dict(type=type(error).__name__, message=message)
        if getattr(error, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_BUSY:
            details.update(code="SQLITE_BUSY", retryable=True)
            message += " (retry the ledger command after the writer finishes)"
            details["message"] = message
        result = dict(protocol=PROTOCOL, command=command, ok=False, error=details)
        output = encode(result) if machine else screen(["keel: " + message])
    print(output)
    return 0 if ok else 1
