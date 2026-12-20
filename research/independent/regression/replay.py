"""Additional probes for already disclosed regressions only."""
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

here = Path(__file__).resolve().parent
root = here.parents[2]
sys.path.insert(0, str(root/"scripts"))
from dsfl_plan import CLI
from paired_evidence import compare

actions = dict(chunked="negative_size", sliced="negative_size", seekable="repeat_peek_without_cache",
               peekable="reverse_prefix")


def trial(rev, api):
    with tempfile.TemporaryDirectory() as td:
        folder = Path(td)
        src = subprocess.check_output(["git", "-C", sys.argv[1], "archive", rev, "more_itertools"])
        subprocess.run(["tar", "xf", "-"], cwd=folder, input=src, check=True)
        shutil.copy(here/"driver.py", folder)
        shutil.copy(root/"examples/conformance/payment/stdio_driver.py", folder)
        case = dict(id=api, purpose="strict_probe", steps=[dict(action=actions[api])])
        plan = folder/"plan.json"
        plan.write_text(json.dumps(dict(schema="xiryu-test-plan/v1", domain="protocol", cases=[case])))
        cmd = shlex.join([sys.executable, "-B", str(folder/"driver.py"), api])
        proc = subprocess.run([CLI, "conformance", "--domain", "protocol", here/"model.dsl", here/"obs.toml",
                               "--check-properties", "--plan", plan, "--cmd", cmd, "--json"],
                              cwd=folder, capture_output=True, timeout=30)
        if proc.returncode not in (0, 1):
            raise ValueError(proc.stderr[-500:])
        doc = json.loads(proc.stdout)
        v = doc.get("violation") or {}
        return [proc.returncode, doc["status"], v.get("reason_code"), v.get("step")]


data = json.loads((here.parent/"later-results.json").read_bytes())
rows = []
for row in data["rows"]:
    key, api = row["id"], row.get("api")
    if key not in data["summary"]["comparable"]:
        continue
    runs = [[trial(rev, api) for _ in range(2)] for rev in (key+"^", key)]
    ok = [0, "CONFORMS", None, None]
    fail = [1, "CONFORMANCE_VIOLATED", "EFFECT_MISMATCH", 1]
    detected = None
    if runs[1] == [ok, ok] and runs[0] in ([ok, ok], [fail, fail]):
        detected = runs[0][0] == fail
    rows.append(dict(id=key, api=api, action=actions[api], unit=row["unit"], extended=row["extended"],
                     additional_probe=detected, runs=runs))
print(json.dumps(dict(scope="post-disclosure", rows=rows,
                      summary=compare(rows, ["unit", "extended", "additional_probe"])), indent=2))
