import json
from service import take

if take(iter([1, 2]), 1) != [1]:
    print(json.dumps(dict(status="failed", test="first")))
    raise SystemExit(1)
print(json.dumps(dict(status="pass")))
