"""Run the public blueprints verbatim with the current installed kernel."""

import json
import sys
from pathlib import Path

from tests.os_support import run_isolated
from tests.support import tree_signature

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "research_workloads"


def test_public_research_workloads(tmp_path):
    before = tree_signature(EXAMPLES)
    result = run_isolated(
        [sys.executable, "-I", "-B", "-u", EXAMPLES / "demo.py"], timeout=115, cwd=tmp_path
    )
    print(result.stdout)
    assert result.returncode == 0, result.stderr
    ddp, pair, sweep, api = map(json.loads, result.stdout.splitlines())
    assert ddp["ranks"] == 4 and ddp["saved"] == ddp["resumed"] > 0
    assert ddp["master"][0] == "127.0.0.1" and ddp["master"][1] > 0
    assert pair["endpoint"][0] == "127.0.0.1" and pair["endpoint"][1] > 0
    assert sweep["completed"] == sweep["peak"] == 3
    assert api["peak"] == 4 and api["settled"] == {"input": 42, "output": 18}
    assert tree_signature(EXAMPLES) == before
