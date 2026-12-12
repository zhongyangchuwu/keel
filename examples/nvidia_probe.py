"""Opt-in Linux NVML probe for *whole* GPUs, addressed only by configured UUID.

Not used by the dry run. The node interpreter must have nvidia-ml-py. Permission,
identity and unsupported counter errors deliberately propagate and block placement.
"""

from pathlib import Path

MIB = 1 << 20


def identity(pid):
    # stat field 2 (comm) may itself contain spaces and parentheses.
    suffix = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return str(int(suffix[19]))  # field 22, boot-relative starttime


def snapshot(api, handle, boot, start):
    peers = {}
    for query in (api.nvmlDeviceGetComputeRunningProcesses, api.nvmlDeviceGetGraphicsRunningProcesses):
        for row in query(handle):
            stamp = start(row.pid)
            used = row.usedGpuMemory
            if type(used) is not int or not 0 <= used < (1 << 64) - 1:
                raise ValueError("unsupported process memory counter")
            peer = peers.setdefault(row.pid, dict(pid=row.pid, start=boot + "/" + stamp, mib=0))
            if peer["start"] != boot + "/" + stamp:
                raise ValueError("PID identity changed")
            peer["mib"] = max(peer["mib"], (used + MIB - 1) // MIB)
    free = api.nvmlDeviceGetMemoryInfo(handle).free
    if any(peer["start"] != boot + "/" + start(pid) for pid, peer in peers.items()):
        raise ValueError("PID changed while reading memory")
    return {"free": free // MIB, "pids": list(peers.values())}


def run(request):
    import pynvml as api

    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if not boot or request["kind"] != "probe":
        raise ValueError("invalid host identity or request")
    api.nvmlInit()
    try:
        result = {}
        for uuid in request["devices"]:
            if not uuid.startswith("GPU-"):
                raise ValueError("expected a GPU UUID")
            handle = api.nvmlDeviceGetHandleByUUID(uuid)
            if api.nvmlDeviceGetUUID(handle) != uuid:
                raise ValueError("partial or incorrect GPU UUID")
            result[uuid] = snapshot(api, handle, boot, identity)
        return result
    finally:
        api.nvmlShutdown()
