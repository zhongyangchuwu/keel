"""Conservative snapshots and all-or-nothing device matching on one machine."""

from fractions import Fraction

from . import PROTOCOL
from .codec import encode, require
from .schema import fields, integer


def validate_reading(device, reading, indices):
    fields(reading, ["free", "pids"], ["index", "uuid", "total", "used", "utilization"])
    if reading.get("utilization") is not None:
        require(integer(reading["utilization"]) <= 100, "invalid utilization")
    free = integer(reading["free"])
    if reading.keys() & {"index", "uuid", "total", "used"}:
        fields(reading, ["index", "uuid", "total", "used", "free", "pids"], ["utilization"])
        index = integer(reading["index"])
        require(index not in indices, "duplicate physical device index")
        indices.add(index)
        total = integer(reading["total"], 1)
        require(integer(reading["used"]) + free <= total, "inconsistent memory")
        require(reading["uuid"] == device, "device UUID differs from its assignment")
    require(isinstance(reading["pids"], list), "missing process snapshot")
    seen = set()
    for peer in reading["pids"]:
        fields(peer, ["pid", "start", "mib"], ["name", "stable_mib"])
        integer(peer["pid"], 1)
        amount = integer(peer["mib"])
        if "stable_mib" in peer:
            require(integer(peer["stable_mib"]) <= amount, "bad process counters")
        require(isinstance(peer.get("name", ""), str), "invalid process name")
        require(
            isinstance(peer["start"], str) and peer["start"].strip() and peer["pid"] not in seen,
            "invalid PID identity",
        )
        seen.add(peer["pid"])


def observe(transport, plan, clock):
    started = clock()
    host = plan.host
    builtin = isinstance(host["probe"], dict)
    devices = list(host.get("pool", host["devices"]) if builtin else host["devices"])
    request = dict(protocol=PROTOCOL, kind="probe", devices=devices)
    if builtin:
        request["options"] = host["probe"]
    try:
        sample = transport(host, plan.probe, request, devices, host["max_age"])
        fields(sample, [] if builtin else devices, devices)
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
        if device not in host.get("pool", host["devices"]) and isinstance(host.get("probe"), dict):
            continue
        reading = sample.get(device)
        free = reading["free"] if reading else None
        alert = failure
        if not reading:
            alert = alert or "missing or unstable sample"
        if reading and free < traits["floor"] + reserved(active, device, reading):
            alert = "low headroom"
        saved = db.execute(
            """INSERT INTO devices VALUES(?,?,?,?,?,?)
            ON CONFLICT(device) DO UPDATE SET seen=excluded.seen, expires=excluded.expires,
            low=CASE WHEN excluded.low IS NULL THEN low WHEN low IS NULL THEN excluded.low
                     ELSE min(low,excluded.low) END, sample=excluded.sample, alert=excluded.alert
            WHERE devices.seen <= excluded.seen""",
            (device, stamp, stamp + host["max_age"], free, encode(reading), alert),
        )
        if reading and host.get("avoid_busy") and any("owner" not in p for p in reading["pids"]):
            continue
        # Concurrent sensors can finish out of order. Never overwrite a newer frame or
        # forfeit a valid FIFO grant solely because an identical fresh reading won the race.
        if (
            not saved.rowcount
            and not db.execute(
                """SELECT 1 FROM devices WHERE device=? AND seen<=? AND expires>=?
               AND alert IS NULL AND sample=?""",
                (device, now, now, encode(reading)),
            ).fetchone()
        ):
            continue
        if not alert and device in host.get("pool", host["devices"]):
            usable[device] = reading
    return usable


def occupants(active, device):
    for context in active:
        allocation = context["placement"]["devices"]
        if device in allocation:
            yield context, allocation[device]


def reserved(active, device, reading=None):
    credits = (reading or {}).get("credits", {})
    return sum(
        max(0, claim["mib"] - credits.get(context.get("token"), 0))
        for context, claim in occupants(active, device)
    )


def accepts(spec, device, traits):
    return ("kind" not in spec or traits["kind"] == spec["kind"]) and (
        "devices" not in spec or device in spec["devices"]
    )


def fits(spec, room):
    return room > 0 and ("mib" not in spec or room >= spec["mib"])


def load(active, device, reading, priority):
    claims = list(occupants(active, device))
    higher = any(ctx.get("priority", 0) > priority for ctx, _ in claims)
    used = reading["used"] if "used" in reading else sum(peer["mib"] for peer in reading.get("pids", ()))
    pressure = reserved(active, device, reading) + used
    utilization = reading.get("utilization")
    return higher, Fraction(pressure, reading.get("total", 1)), utilization is None, utilization or 0


def extend(best, options, counts, weight, ordinal):
    """Take this card at most once. Keep the best partial match for each vector of role counts."""
    updated = best.copy()
    for filled, (cost, margins, choice) in best.items():
        for index, space in options:
            if filled[index] >= counts[index]:
                continue
            next_counts = list(filled)
            next_counts[index] += 1
            key = tuple(next_counts)
            assignment = list(choice)
            assignment[index] += (ordinal,)
            # Lexicographic minimization: the worst remaining margin is compared first.
            # Extending two equal-sized partial assignments preserves this ordering.
            value = (
                tuple(a + b for a, b in zip(cost, weight)),
                tuple(sorted((*margins, -space), reverse=True)),
                tuple(assignment),
            )
            if key not in updated or value < updated[key]:
                updated[key] = value
    return updated


def place(stage, host, snapshot, active, busy=(), *, priority=0):
    if len(active) >= host["slots"]:
        return None
    roles = list(stage.get("roles", {}).items())
    if not roles:
        return dict(roles={}, devices={})
    counts = tuple(spec.get("count", 1) for _, spec in roles)
    pool = host.get("pool", host.get("devices", {}))
    frames = {k: v if isinstance(v, dict) else {"free": v} for k, v in snapshot.items() if k in pool}
    if sum(counts) > len(frames):
        return None
    cards = sorted(frames, key=lambda k: (frames[k].get("index", float("inf")), k))
    best = {(0,) * len(roles): ((0, 0, 0, 0), (), ((),) * len(roles))}
    available = {}
    for ordinal, device in enumerate(cards):
        reading = frames[device]
        traits = host["devices"][device]
        room = reading["free"] - traits["floor"] - reserved(active, device, reading)
        available[device] = room
        options = []
        for i, (_, spec) in enumerate(roles):
            if not accepts(spec, device, traits) or not fits(spec, room):
                continue
            if spec.get("idle") and (device in busy or reading.get("pids")):
                continue
            if any(not (spec.get("share") and other["share"]) for _, other in occupants(active, device)):
                continue
            options.append((i, room - spec["mib"] if "mib" in spec else room))
        if options:
            best = extend(best, options, counts, load(active, device, reading, priority), ordinal)
    if counts not in best:
        return None
    allocation, devices = {}, {}
    for (role, spec), selected in zip(roles, best[counts][2]):
        allocation[role] = [cards[i] for i in selected]
        for key in allocation[role]:
            devices[key] = dict(
                mib=spec.get("mib", available[key]),
                share=spec.get("share", False),
                idle=spec.get("idle", False),
            )
    return dict(roles=allocation, devices=devices)
