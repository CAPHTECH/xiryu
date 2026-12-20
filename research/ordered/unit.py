import contextlib
import io
import json
import pytest

with contextlib.redirect_stdout(io.StringIO()):
    status = pytest.main(["-q", "-p", "no:cacheprovider", "-o", "addopts=", "test.py"])
print(json.dumps({"status": "pass" if status == 0 else "failed"}))
raise SystemExit(status)
