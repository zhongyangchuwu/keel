"""Hardware acceptance run. Run inside the interpreter where the package is installed."""

import csv
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / ".keel" / "verification"


def check(phase):
    """An absent compute row for this PID is stricter than a zero-size allocation."""
    raw = subprocess.check_output(
        ["nvidia-smi", "--query-compute-apps=pid,used_gpu_memory", "--format=csv,noheader,nounits"],
        text=True,
    )
    rows = [row for row in csv.reader(raw.splitlines()) if row]
    own = [value for pid, value in rows if int(pid) == os.getpid()]
    if own:
        raise RuntimeError(f"test PID appeared in the compute table: {own!r}")
    forbidden = {"torch", "jax", "jaxlib", "cupy", "cuda", "pycuda", "numba.cuda"}
    if found := forbidden.intersection(sys.modules):
        raise RuntimeError(f"unexpected compute imports: {sorted(found)}")
    print(f"GPU {phase} pid={os.getpid()} rows={len(rows)} self_mib=0", flush=True)


def main():
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    for name in tuple(os.environ):
        if name.startswith(("CODEX_", "OPENAI_", "KEEL_")):
            del os.environ[name]
    OUT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=OUT) as private:
        os.environ.update(
            TMPDIR=private,
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
            PYTHONDONTWRITEBYTECODE="1",
            CUDA_VISIBLE_DEVICES="",
            NVIDIA_VISIBLE_DEVICES="none",
            HYPOTHESIS_STORAGE_DIRECTORY=str(ROOT / ".hypothesis"),
        )
        tempfile.tempdir = private
        check("before")
        try:
            import coverage
            import pytest

            print("Python", sys.version.split()[0], "package", importlib.util.find_spec("keel").origin)
            measure = coverage.Coverage(
                config_file=False,
                source=["keel", "keel_notify"],
                branch=True,
                data_file=str(OUT / "coverage"),
            )
            with measure.collect():
                result = pytest.main(
                    ["-q", "-s", "--tb=short", "--basetemp", str(Path(private) / "pytest")]
                )
        finally:
            check("after")
    measure.save()
    measure.report(show_missing=True)
    report = OUT / "coverage.json"
    measure.json_report(outfile=str(report))
    print(json.loads(report.read_bytes())["totals"])
    return result


if __name__ == "__main__":
    sys.exit(main())
