"""Cover each reachable state/action pair using xiryu's existing boundary explorer."""
from pathlib import Path
import subprocess
import json
import sys

here=Path(__file__).resolve().parent
root=here.parents[2]
for key in ["tinydb","cachetools"]:
    d=here/key
    model=d/"model.dsl"
    obs=d/"obs.toml"
    fields="a b marked_a marked_b inconsistent" if key=="tinydb" else "a b c inconsistent"
    obs.write_text('schema = "xiryu-obs/v1"\n\n[map]\n'+''.join(f'{k} = "$.{k}"\n' for k in fields.split()))
    if key=="cachetools":
        obs.write_text(obs.read_text().replace("[map]",'hidden = ["last_a", "last_b", "last_c"]\n[map]'))
    req=d/"required.txt"
    req.write_text("capability refresh: put_a -> mark_a -> put_a -> drop_a\n" if key=="tinydb"
                   else "capability recency: put_a -> put_b -> get_a -> put_c -> get_a\n")
    cases=[]
    for line in model.read_text().splitlines():
        if not line.startswith("action "):
            continue
        action=line.split()[1][:-1]
        plan=json.loads(subprocess.check_output([sys.executable,"-B",root/"scripts/dsfl_plan.py","generate",
                       "--domain","protocol","--req",req,"--boundaries",action,model,obs]))
        cases.extend(plan["cases"][1:] if cases else plan["cases"])
    plan["cases"]=cases
    (d/'plan.json').write_text(json.dumps(plan,indent=2)+'\n')
    print(key,len(cases),sum(len(c['steps']) for c in cases))
    (d/'suite.json').write_text(json.dumps(dict(domain="protocol",spec="model.dsl",obs="obs.toml",
                                  plan="plan.json",whole_plan=True,check_properties=True),indent=2)+'\n')
