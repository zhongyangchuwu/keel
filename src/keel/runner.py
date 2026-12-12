"""Self-contained worker bootstrap, streamed over stdin to a fresh interpreter."""

import contextlib
import json
import os
import sys
import tempfile


def main():
    code, request, devices = json.load(sys.stdin)
    visible = ",".join(devices)
    os.environ.update(CUDA_VISIBLE_DEVICES=visible, NVIDIA_VISIBLE_DEVICES=visible or "none")
    namespace = {"__name__": "__keel_plugin__"}
    with (
        tempfile.TemporaryDirectory() as scratch,
        contextlib.chdir(scratch),
        contextlib.redirect_stdout(sys.stderr),
    ):
        exec(compile(code, "<approved-plugin>", "exec"), namespace)
        reply = namespace["run"](request)
    print(json.dumps(reply, allow_nan=False))


if __name__ == "__main__":
    main()
