"""Read-only whole-device inventory. This file is also the signed built-in probe."""

import csv
import io
import math
import re
import subprocess
from fractions import Fraction
from pathlib import Path

CARD = {"index", "uuid", "memory.total", "memory.used", "memory.free"}
APP = {"gpu_uuid", "pid", "process_name", "used_gpu_memory"}
BINARY = ("B", "KiB", "MiB", "GiB")
DECIMAL = ("B", "KB", "MB", "GB")


class Unavailable(RuntimeError):
    """The utility or the local driver is absent."""


class Changed(RuntimeError):
    """Process membership changed across the sample."""


def layout(args, query, columns):
    if not isinstance(args, list) or len(args) != 2 or not all(isinstance(a, str) for a in args):
        raise ValueError("expected one read-only query and a CSV format")
    options = {}
    for argument in args:
        name, _, value = argument.partition("=")
        options[name] = value
    if set(options) != {query, "--format"}:
        raise ValueError("only inventory queries are allowed")
    flags = options["--format"].split(",")
    if set(flags) not in ({"csv", "noheader"}, {"csv", "noheader", "nounits"}):
        raise ValueError("expected CSV without header")
    keys = options[query].split(",")
    if query == "--query-gpu" and "utilization.gpu" in keys:
        columns = columns | {"utilization.gpu"}
    if set(keys) != columns or len(keys) != len(columns):
        raise ValueError(f"required query fields: {sorted(columns)}")
    return keys


def validate(options):
    required = {"command", "proc_root", "gpu_args", "process_args"}
    if not isinstance(options, dict) or set(options) != required:
        raise ValueError(f"expected inventory options {sorted(required)}")
    for field in ("command", "proc_root"):
        path = options[field]
        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            raise ValueError(f"invalid {field}")
    return (
        layout(options["gpu_args"], "--query-gpu", CARD),
        layout(options["process_args"], "--query-compute-apps", APP),
    )


def memory(text, *, free=False):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([A-Za-z]+)?", text.strip())
    if not match:
        raise ValueError("invalid memory counter")
    unit = match[2] or "MiB"
    if unit in BINARY:
        scale = 1024 ** BINARY.index(unit)
    elif unit in DECIMAL:
        scale = 1000 ** DECIMAL.index(unit)
    else:
        raise ValueError("unknown memory unit")
    value = Fraction(match[1]) * scale / (1 << 20)
    result = math.floor(value) if free else math.ceil(value)
    if result >= 2**63:
        raise ValueError("memory counter overflow")
    return result


def rows(raw, columns):
    for row in csv.reader(io.StringIO(raw), skipinitialspace=True, strict=True):
        if not row:
            continue
        # Some driver versions leave commas in process names unquoted.
        extra = len(row) - len(columns)
        if extra > 0 and "process_name" in columns:
            start = columns.index("process_name")
            row[start : start + extra + 1] = [",".join(row[start : start + extra + 1])]
        if len(row) != len(columns):
            raise ValueError("incomplete inventory row")
        yield dict(zip(columns, (cell.strip() for cell in row)))


def utilization(text):
    if text in (None, "N/A", "[N/A]", "-"):
        return None
    match = re.fullmatch(r"(\d+)\s*%?", text)
    if not match or int(match[1]) > 100:
        raise ValueError("invalid utilization")
    return int(match[1])


def card_reading(row, index):
    total = memory(row["memory.total"])
    used = memory(row["memory.used"])
    free = memory(row["memory.free"], free=True)
    if not total or used + free > total:
        raise ValueError("inconsistent physical memory")
    return dict(
        index=index,
        uuid=row["uuid"],
        total=total,
        used=used,
        free=free,
        pids=[],
        utilization=utilization(row.get("utilization.gpu")),
    )


def cards(raw, columns, devices):
    result, indices, invalid, seen = {}, {}, set(), set()
    for row in rows(raw, columns):
        uuid = row["uuid"]
        if devices is not None and uuid not in devices:
            continue
        try:
            index = int(row["index"])
            if index < 0 or not uuid.startswith("GPU-"):
                raise ValueError("invalid physical device")
            previous = indices.setdefault(index, uuid)
            if previous != uuid or uuid in seen:
                invalid.add(previous)
                raise ValueError("duplicate physical device")
            seen.add(uuid)
            result[uuid] = card_reading(row, index)
        except ValueError:
            if devices is None:
                raise
            invalid.add(uuid)
    healthy = {key: value for key, value in result.items() if key not in invalid}
    if not healthy:
        raise Unavailable("no physical devices reported")
    return healthy


def identity(root, pid):
    # comm can contain spaces, arbitrary bytes and closing parentheses. Field 22 is starttime.
    raw = (root / str(pid) / "stat").read_bytes()
    tail = raw.rpartition(b")")[2].split()
    if not raw.startswith(f"{pid} (".encode()) or len(tail) <= 19 or not tail[19].isdigit():
        raise ValueError("bad process start time")
    return int(tail[19])


def processes(table, root, boot):
    result = {}
    for row in table:
        pid = int(row["pid"])
        if pid <= 0 or pid in result:
            raise ValueError("invalid or duplicate compute process")
        name = row["process_name"]
        if name.lower() in ("", "n/a", "[n/a]", "[not found]", "[unknown]"):
            name = "unknown"
        try:
            start = identity(root, pid)
        except FileNotFoundError as error:
            raise Changed("process vanished during sampling") from error
        amount = row["used_gpu_memory"]
        result[pid] = dict(
            pid=pid,
            name=name,
            start=f"{boot}/{start}",
            mib=memory(amount),
            stable_mib=memory(amount, free=True),
        )
    return result


def peers(raw, columns, root, devices):
    boot = (root / "sys" / "kernel" / "random" / "boot_id").read_text().strip()
    if not boot:
        raise ValueError("missing boot identity")
    by_card = {}
    for row in rows(raw, columns):
        key = row["gpu_uuid"]
        if devices is None or key in devices:
            by_card.setdefault(key, []).append(row)
    result, broken, seen = {}, set(), {}
    for key, table in by_card.items():
        try:
            result[key] = processes(table, root, boot)
        except (OSError, ValueError, Changed):
            if devices is None:
                raise
            broken.add(key)
            continue
        for pid, peer in result[key].items():
            owners, starts = seen.setdefault(pid, (set(), set()))
            owners.add(key)
            starts.add(peer["start"])
    for owners, starts in seen.values():
        if len(starts) > 1:
            if devices is None:
                raise Changed("PID reused across devices")
            broken.update(owners)
    return result, broken


def query(command, args):
    try:
        result = subprocess.run(
            [command, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
    except FileNotFoundError as error:
        raise Unavailable("inventory command not installed") from error
    if result.returncode in (6, 9):
        raise Unavailable(f"device or driver unavailable (exit {result.returncode})")
    if result.returncode:
        raise RuntimeError(f"inventory command exit {result.returncode}")
    return result.stdout.decode(errors="replace")


def inventory(options, devices=None):
    card_columns, app_columns = validate(options)
    root = Path(options["proc_root"])

    def sample_apps():
        return peers(query(options["command"], options["process_args"]), app_columns, root, devices)

    # Bracket the memory query. Never join a new PID's identity to its predecessor's usage.
    for _ in range(3):
        try:
            before, failed_before = sample_apps()
            result = cards(query(options["command"], options["gpu_args"]), card_columns, devices)
            after, failed_after = sample_apps()
        except Changed:
            continue
        if devices is None and (before.keys() | after.keys()) - result.keys():
            raise ValueError("unmatched process device")
        failed = failed_before | failed_after
        for key, card in result.items():
            prior, latest = before.get(key, {}), after.get(key, {})
            if prior.keys() != latest.keys() or any(
                prior[k]["start"] != v["start"] for k, v in latest.items()
            ):
                failed.add(key)
                continue
            for pid, peer in latest.items():
                if peer["mib"] > card["total"]:
                    if devices is None:
                        raise ValueError("unmatched process memory")
                    failed.add(key)
                    break
                if prior[pid] != peer:
                    del peer["stable_mib"]
                card["pids"].append(peer)
        if devices is None and failed:
            continue
        if healthy := {key: frame for key, frame in result.items() if key not in failed}:
            return healthy
    raise Changed("unstable or invisible compute process identity")


def run(request):
    kind = request["kind"]
    if kind == "probe":
        return inventory(request["options"], set(request["devices"]))
    if kind != "inventory":
        raise ValueError("invalid inventory request")
    try:
        report = inventory(request["options"])
    except Unavailable as error:
        return dict(available=False, reason=str(error), devices=[])
    return dict(available=True, devices=sorted(report.values(), key=lambda card: card["index"]))
