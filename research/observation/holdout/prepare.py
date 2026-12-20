"""Freeze the original test cases and the previously selected order before evaluating variants."""
from pathlib import Path
from argparse import Namespace
import json
import shlex
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
EX = HERE.parent/"outbox"
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT/"scripts"))
import dsfl_diagnose as diagnosis
import dsfl_plan as plans

if __name__ == "__main__":
    assert __debug__
    order = [r["field"] for r in json.loads((EX/"ranking.json").read_bytes())["ranking"]]
    assert order == ["queued", "receipt"]
    with tempfile.TemporaryDirectory() as td:
        args = Namespace(domain="protocol", spec=EX/"model.dsl", req=EX/"required.txt",
                         obs=EX/"obs.toml", boundaries=None)
        plan = plans.generate(args)
        plan["check_properties"] = True
        dest = Path(td)/"pbt"
        cmd = shlex.join([sys.executable, "-B", str(EX/"service.py")])
        subprocess.run([plans.CLI, "conformance", "--domain", args.domain, args.spec, args.obs,
                        "--cmd", cmd, "--pbt", dest, "--pbt-strategy", "coverage",
                        "--episodes", "3", "--depth", "4", "--seed", "7"], check=True)
        pbt = diagnosis.load_pbt(dest/"plan.json", plan)
        diagnosis.write(HERE/"cases.json", dict(requirements=plan, pbt=pbt))
        for obs in diagnosis.suggest_projections(args.obs, Path(td)):
            field, = diagnosis.check_projection(args.obs, obs)
            (HERE/(field+".toml")).write_bytes(obs.read_bytes())
