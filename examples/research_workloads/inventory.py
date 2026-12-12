"""Synthetic identifiers. This fixture never loads an accelerator driver."""


def run(request):
    return {
        name: dict(index=i, uuid=name, free=77824, used=4096, total=81920, pids=[], utilization=0)
        for i, name in enumerate(sorted(request["devices"]))
    }
