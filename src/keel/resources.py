"""Conservative snapshots and all-or-nothing device matching on one machine."""

from . import PROTOCOL
from .codec import encode, require
from .spec import fields, integer


def validate_reading(device, reading, indices):
    fields(reading, ["free", "pids"], ["index", "uuid", "total", "used"])
    free = integer(reading["free"])
    if len(reading) > 2:
        fields(reading, ["index", "uuid", "total", "used", "free", "pids"])
        index = integer(reading["index"])
        require(index not in indices, "duplicate physical device index")
        indices.add(index)
        total = integer(reading["total"], 1)
        require(integer(reading["used"]) + free <= total, "inconsistent memory")
        require(reading["uuid"] == device, "device UUID differs from its assignment")
    require(isinstance(reading["pids"], list), "missing process snapshot")
    seen = set()
    for peer in reading["pids"]:
        fields(peer, ["pid", "start", "mib"], ["name"])
        integer(peer["pid"], 1)
        integer(peer["mib"])
        require(isinstance(peer.get("name", ""), str), "invalid process name")
        require(
            isinstance(peer["start"], str) and peer["start"].strip() and peer["pid"] not in seen,
            "invalid PID identity",
        )
        seen.add(peer["pid"])


def observe(transport, plan, clock):
    started = clock()
    host = plan.host
    devices = list(host["devices"])
    request = dict(protocol=PROTOCOL, kind="probe", devices=devices)
    if isinstance(host["probe"], dict):
        request["options"] = host["probe"]
    try:
        sample = transport(host, plan.probe, request, devices, host["max_age"])
        fields(sample, devices)
        indices = set()
        for device, reading in sample.items():
            validate_reading(device, reading, indices)
        return started, sample, None
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
        return started, {}, type(error).__name__


def record_sample(db, host, observation, active, now):
    stamp, sample, failure = observation
    if not 0 <= now - stamp <= host["max_age"]:
        failure = "stale sample"
    usable = {}
    for device, traits in host["devices"].items():
        reading = sample.get(device)
        free = reading["free"] if reading else None
        alert = failure
        if reading and free < traits["floor"] + reserved(active, device):
            alert = "low headroom"
        saved = db.execute(
            """INSERT INTO devices VALUES(?,?,?,?,?,?)
            ON CONFLICT(device) DO UPDATE SET seen=excluded.seen, expires=excluded.expires,
            low=CASE WHEN excluded.low IS NULL THEN low WHEN low IS NULL THEN excluded.low
                     ELSE min(low,excluded.low) END, sample=excluded.sample, alert=excluded.alert
            WHERE devices.seen <= excluded.seen""",
            (device, stamp, stamp + host["max_age"], free, encode(reading), alert),
        )
        if saved.rowcount and not alert:
            usable[device] = free
    return usable


def occupants(active, device):
    for context in active:
        allocation = context["placement"]["devices"]
        if device in allocation:
            yield allocation[device]


def reserved(active, device):
    return sum(claim["mib"] for claim in occupants(active, device))


def compatible(spec, device, traits, free, active):
    if "kind" in spec and traits["kind"] != spec["kind"]:
        return False
    if "devices" in spec and device not in spec["devices"]:
        return False
    if free < traits["floor"] + reserved(active, device) + spec["mib"]:
        return False
    return all(spec.get("share") and other["share"] for other in occupants(active, device))


def place(stage, host, snapshot, active):
    if len(active) >= host["slots"]:
        return None
    candidates = []
    for role, spec in stage.get("roles", {}).items():
        options = [
            device
            for device, free in snapshot.items()
            if compatible(spec, device, host["devices"][device], free, active)
        ]
        count = spec.get("count", 1)
        if count > len(options):
            return None
        candidates.extend([(role, spec, options)] * count)

    # Augmenting paths let a constrained role displace a flexible role.
    owners = {}

    def match(index, seen):
        for device in candidates[index][2]:
            if device in seen:
                continue
            seen.add(device)
            if device not in owners or match(owners[device], seen):
                owners[device] = index
                return True
        return False

    if not all(match(index, set()) for index in range(len(candidates))):
        return None
    roles, devices = {}, {}
    for device, index in owners.items():
        role, spec, _ = candidates[index]
        roles.setdefault(role, []).append(device)
        devices[device] = dict(mib=spec["mib"], share=spec.get("share", False))
    return dict(roles=roles, devices=devices)
