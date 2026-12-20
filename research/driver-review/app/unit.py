import json
import sys

from service import extend, items

extend([1])
if items != [1]:
    print(json.dumps(dict(status="failed", test="accept_single")))
    sys.exit(1)
print(json.dumps(dict(status="pass")))
