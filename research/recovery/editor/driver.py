from pathlib import Path
import sys
from editor import Editor

sys.path.insert(0, str(Path(__file__).resolve().parents[3]/"examples/conformance/payment"))
from stdio_driver import serve


def reset():
    global service
    service = Editor()


def step(action):
    if action == "job_start":
        ok = not service.requests and service.start()
    elif action == "dict_update":
        ok = service.update()
    elif action == "job_cancel":
        ok = service.cancel()
    elif action == "job_finish_and_ui_show":
        ok = service.finish(0, "old")
    else:
        raise ValueError(action)
    if service.display is not None and service.display != "old":
        return "error", "unexpected conversion text"
    return ("applied" if ok else "rejected"), None


def snapshot():
    return dict(job_started=bool(service.requests), job_pending=service.active is not None,
                dict_changed=bool(service.version), ui_shown=service.display is not None)


if __name__ == "__main__":
    serve(reset, step, snapshot)
