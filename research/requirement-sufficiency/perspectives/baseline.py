"""Only the initial suite. No tests of new candidates here."""
import json
from blinker import Signal

rows = []
for path in ("emit", "attach emit", "attach detach emit"):
    signal = Signal()
    calls = []

    def record(sender, **kwargs):
        calls.append(sender)

    for step in path.split():
        if step == "attach":
            signal.connect(record)
        elif step == "detach":
            signal.disconnect(record)
        else:
            signal.send(data=42)
    rows.append(dict(steps=path.split(), snapshot=dict(state="ready", count=len(calls))))
print(json.dumps(rows, indent=2))
