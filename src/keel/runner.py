"""Execution in the supervisor's private scratch directory. FD 1 and FD 2 are disposable."""

import json
import os
import sys


def main():
    code, request, devices, fd, capacity = json.load(sys.stdin)
    visible = ",".join(devices)
    os.environ.update(CUDA_VISIBLE_DEVICES=visible, NVIDIA_VISIBLE_DEVICES=visible or "none")
    namespace = {"__name__": "__keel_plugin__"}
    exec(compile(code, "<approved-plugin>", "exec"), namespace)
    reply = namespace["run"](request)
    body = json.dumps(reply, allow_nan=False, ensure_ascii=False).encode()
    with os.fdopen(fd, "wb") as stream:
        stream.write(body[: capacity + 1])


if __name__ == "__main__":
    main()
