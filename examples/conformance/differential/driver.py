"""Compare settings.py with dict and the standard tomllib after every call. Pass --fixed for the corrected writer.

Replace ACTIONS, target() and reference() for a real project. Keep the reference free of target code.
"""
from pathlib import Path
import sys
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "payment"))
from settings import Settings
from stdio_driver import serve

ACTIONS = {"put_name": ("put", "name", "web"), "put_quote": ("put", "motd", 'say "hi"'),
           "put_path": ("put", "root", "C:\\temp"), "drop_name": ("drop", "name")}


def target(store, op, *args):
    getattr(store, op)(*args)


def reference(data, op, key, *value):
    if op == "put":
        data[key] = value[0]
    else:
        del data[key]


def attempt(call, *args):
    try:
        call(*args)
    except Exception as exc:
        return type(exc)


now = {}


def reset():
    now.update(store=Settings("--fixed" in sys.argv), data={}, error=False, text=False)


def step(action):
    call = ACTIONS[action]
    now["error"] = attempt(target, now["store"], *call) != attempt(reference, now["data"], *call)
    text = now["store"].text()
    try:
        read = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        read = exc
    now["text"] = read != now["data"]
    return "applied", f"{text!r} reads as {read!r}, expected {now['data']!r}" if now["text"] else None


def snapshot():
    return {"state": "diverged" if now["error"] or now["text"] else "agrees",
            "error_diff": now["error"], "text_diff": now["text"]}


serve(reset, step, snapshot)
