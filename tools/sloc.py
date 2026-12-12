"""Reproduce the pre-implementation baseline without importing either project."""

import argparse
import ast
import io
import json
import os
import subprocess
import tokenize
from pathlib import Path

REVISION = "6f9f451df3b45a3337998e83930b71cd8f850705"
BASELINE = {
    "shared/mini_scheduler.py": 409,
    "shared/scheduler_runtime.py": 443,
    "shared/scheduler_worker.py": 178,
    "astra_repair/workflows/eval/supervise.py": 305,
    "astra_repair/learning_deferred.py": 429,
    "astra_repair/offline_repair/deferred_inputs.py": 306,
    "astra_repair/offline_repair/deferred_rate.py": 106,
    "astra_repair/offline_repair/decisions.py": 97,
    "shared/isolated_run.py": 315,
    "shared/artifacts.py": 72,
    "astra_repair/offline_repair/launch_policy.py": 155,
    "astra_repair/workflows/eval/launch_astra_demo_pair.py": 367,
    "astra_repair/offline_repair/parallel.py": 254,
}
ROOT = Path(__file__).resolve().parents[1]
IGNORE = {
    tokenize.COMMENT,
    tokenize.NL,
    tokenize.NEWLINE,
    tokenize.ENDMARKER,
    tokenize.INDENT,
    tokenize.DEDENT,
}


def sloc(source):
    skip = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if ast.get_docstring(node, clean=False) is not None:
                doc = node.body[0]
                skip.add((doc.lineno, doc.col_offset))
    covered = set()
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type not in IGNORE and token.start not in skip:
            covered.update(range(token.start[0], token.end[0] + 1))
    return sum(i in covered and bool(line.strip()) for i, line in enumerate(source.splitlines(), 1))


def old_counts(path):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    return {
        name: sloc(
            subprocess.check_output(
                ["git", "--no-optional-locks", "-C", str(path), "show", f"{REVISION}:{name}"],
                env=env,
                text=True,
            )
        )
        for name in BASELINE
    }


def report():
    modules = {str(p.relative_to(ROOT)): sloc(p.read_text()) for p in sorted((ROOT / "src").rglob("*.py"))}
    old, new = sum(BASELINE.values()), sum(modules.values())
    return dict(
        baseline=old,
        kernel=new,
        ceiling=old // 2,
        reduction_percent=(old - new) * 100 / old,
        modules=modules,
        passed=2 * new <= old,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", type=Path, help="read and verify pinned Git blobs")
    args = parser.parse_args()
    if args.baseline:
        counts = old_counts(args.baseline)
        if counts != BASELINE:
            raise SystemExit(f"Unexpected baseline {counts}")
    data = report()
    print(json.dumps(data, indent=2))
    raise SystemExit(0 if data["passed"] else 1)
