"""Read one complete checkpoint produced by the prerequisite command."""

import json
import os
import sys
import time
from pathlib import Path

step = int(sys.argv[2])
checkpoint = Path(sys.argv[1]) / "main" / "main" / f"step-{step}.json"
assert json.loads(checkpoint.read_bytes()) == {"step": step}
time.sleep(2)
result = json.dumps({"step": step, "score": step**2})
(Path(os.environ["KEEL_CHECKPOINT_DIR"]) / "score.json").write_text(result)
print(result)
