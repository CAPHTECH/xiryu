import json
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parents[3]
for arm in ["D","S"]:
    fields = ["occupied","pair","front_b","back_b","bad"]
    obs = 'schema = "xiryu-obs/v1"\n'
    if arm == "D":
        fields += ["returned","value_b"]
    else:
        obs += 'hidden = ["returned","value_b"]\n'
    Path(arm+".toml").write_text(obs+"[map]\n"+"".join(f'{x} = "$.{x}"\n' for x in fields))
    plan = subprocess.check_output([sys.executable,"-B",root/"scripts/dsfl_plan.py","generate",
        "--domain","protocol","--req","cases.txt","queue.dsl",arm+".toml"])
    Path(arm+".json").write_bytes(plan)
    Path(arm+"-suite.json").write_text(json.dumps(dict(domain="protocol",spec="queue.dsl",
        obs=arm+".toml",plan=arm+".json",whole_plan=True,check_properties=True),indent=2)+"\n")
assert json.loads(Path("D.json").read_text())["cases"]==json.loads(Path("S.json").read_text())["cases"]
