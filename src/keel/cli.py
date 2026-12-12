"""All commands return the same envelope, including argument and integrity errors."""

import argparse
import os
import sys

from . import PROTOCOL, __version__
from .codec import encode, keygen, require
from .engine import Engine
from .spec import LIMITS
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
    sub.add_parser("keygen").add_argument("key")
    init = sub.add_parser("init")
    init.add_argument("topology")
    init.add_argument("--public", required=True)
    sub.add_parser("submit").add_argument("config")
    sub.add_parser("top")
    for name in ("approve", "run", "control", "drain", "resume", "recover", "resolve", "watch", "audit"):
        command = sub.add_parser(name)
        command.add_argument("job")
        if name in ("approve", "resolve"):
            command.add_argument("--key", required=True)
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
        if name == "run":
            command.add_argument("--poll", type=float, default=1)
            command.add_argument(
                "--wait", action="store_true", help="remain in foreground while capacity is blocked"
            )
    return root


def dispatch(args):
    command = args.command
    engine = Engine(args.home)
    if command == "keygen":
        return keygen(args.key)
    if command == "init":
        return engine.init(args.topology, args.public)
    if command == "submit":
        return engine.submit(args.config)
    if command == "top":
        return inspect(engine)
    job = args.job
    if command == "approve":
        return engine.approve(job, args.key, args.sha, args.stage)
    if command in ("drain", "resume"):
        return engine.control(job, drain=command == "drain")
    if command == "control":
        limits = {k: vars(args)[k] for k in LIMITS if vars(args)[k] is not None}
        require(limits or args.workers is not None, "no control change")
        require(bool(args.stage) == (args.workers is not None), "use --stage with --workers")
        return engine.control(
            job, limits=limits, stage=args.stage, workers=args.workers, key=args.key, sha=args.sha
        )
    if command == "recover":
        return engine.recover(job)
    if command == "resolve":
        return engine.resolve(job, args.key, args.evidence)
    if command == "run":
        reason = engine.run(job, args.stage, args.poll, wait_for_capacity=args.wait)
        return inspect(engine, job) | {"boundary": reason}
    return inspect(engine, job, deep=command == "audit")


def screen(lines):
    if len(lines) > 21:
        lines = lines[:20] + ["… see --json for the complete snapshot"]
    compact = (" ".join(line.splitlines()).rstrip() for line in lines)
    return "\n".join(line if len(line) <= 110 else line[:109] + "…" for line in compact)


def human(command, data):
    if command == "version":
        return f"keel {data['version']}"
    if "jobs" not in data:
        keys = ("job", "state", "sha", "public", "queue", "token")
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
        if command != "top":
            lines.append(row["sha"])
            lines.append(
                "  ".join(f"{k} {used[k]}+{held[k]}/{limits[k]}" for k in used)
                + f"  wall {row['elapsed']:.1f}/{limits['seconds']}s"
            )
            for name, stage in row["stages"].items():
                lines.append(
                    f"  {name}  {'signed' if stage['approved'] else 'pending'}  "
                    f"workers={stage['workers']}  {encode(stage['counts'])}  {stage['blocked'] or ''}"
                )
    for d in data["devices"]:
        lines.append(
            f"{d['node']}/{d['device']}  free {(d['sample'] or {}).get('free', '?')} MiB  "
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
        result = dict(
            protocol=PROTOCOL,
            command=command,
            ok=False,
            error=dict(type=type(error).__name__, message=message),
        )
        output = encode(result) if machine else screen(["keel: " + message])
    print(output)
    return 0 if ok else 1
