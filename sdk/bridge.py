"""Shared runner for checkout SDKs. Only the CLI decides model conformance."""
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "xiryu-forge-rs/target/release" / ("xiryu.exe" if os.name == "nt" else "xiryu")
COVERAGE = "xiryu:action-coverage"
CODES = {"CONFORMS": 0, "CONFORMANCE_VIOLATED": 1, "COVERAGE_INSUFFICIENT": 3,
         "INCOMPLETE": 3, "INVALID_TRACE": 5}
CASE_STATES = {"PASS", "NOT_RUN", "INCOMPLETE", "CONFORMANCE_VIOLATED", "INVALID_TRACE"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_bytes())


def load(path):
    config = read(path)
    require(config.get("whole_plan") is True, "explicit whole_plan=true required even with a test-name filter")
    fields = {"domain", "spec", "obs", "plan", "whole_plan", "timeout", "display",
              "check_properties", "require_action_coverage"}
    require(not config.keys() - fields, "unsupported suite setting")
    for key in ("check_properties", "require_action_coverage"):
        require(type(config.get(key, False)) is bool, "expected boolean check option")
    require(isinstance(config.get("display", []), list) and
            all(isinstance(k, str) for k in config.get("display", [])), "expected display field names")
    for k in ("spec", "obs", "plan"):
        config[k] = str((path.parent / config[k]).resolve())
    plan = read(Path(config["plan"]))
    require(plan["schema"] == "xiryu-test-plan/v1" and plan["domain"] == config["domain"], "plan version/domain mismatch")
    ids = [case["id"] for case in plan["cases"]]
    require(ids and all(isinstance(i, str) and i.strip() for i in ids) and len(set(ids)) == len(ids),
            "empty or duplicate case IDs")
    if config.get("require_action_coverage"):
        require(COVERAGE not in ids, "reserved coverage case ID")
    return config, ids


def normalize(ids, code, report, display, coverage=False):
    require(report["schema"] == "xiryu-conformance/v1", "unsupported report version")
    status = report["status"]
    require(status in CODES and code == report["exit_code"] == CODES[status], "inconsistent CLI exit")
    rows = report["plan"]["results"]
    require([r["id"] for r in rows] == ids, "missing, reordered or duplicate cases")
    require(type(report["exit_code"]) is int, "invalid exit")
    require(status != "COVERAGE_INSUFFICIENT" or coverage, "unexpected coverage verdict")
    states = [r["status"] for r in rows]
    require(all(s in CASE_STATES for s in states), "unknown case status")
    if status in ("CONFORMS", "COVERAGE_INSUFFICIENT"):
        require(all(s == "PASS" for s in states), "unexpected non-passing case")
    else:
        require(status in states, "missing case failure")
    violation = report.get("violation") or {}
    require(bool(violation) == (status not in ("CONFORMS", "COVERAGE_INSUFFICIENT")), "inconsistent violation")
    if violation:
        episode = violation["episode"]
        if episode is None:
            require(violation["reason_code"] == "NEVER_APPLIED", "invalid run-level violation")
        else:
            require(type(episode) is int and 0 <= episode < len(rows), "invalid episode")
    result = {}
    for i, row in enumerate(rows):
        reason = row.get("reason", "")
        parts = [row["id"], row["status"], reason]
        if violation.get("episode") == i:
            require(violation["reason_code"] == reason and row["status"] == status, "inconsistent reason")
            last = violation["log"][-1] if violation["log"] else {}
            parts.extend([f"step={violation['step']}", last.get("action", "")])
            observed = violation.get("observed") or {}
            parts.extend(f"{key}={observed[key]}" for key in display if key in observed)
        result[row["id"]] = {"status": row["status"], "message": " ".join(parts).strip()}
    # Keep global coverage separate from otherwise successful case assertions.
    if coverage:
        state = {"CONFORMS": "PASS", "COVERAGE_INSUFFICIENT": status}.get(status, "NOT_RUN")
        result[COVERAGE] = {"status": state, "message": f"{COVERAGE} {state}"}
    return {"status": status, "cases": result}


def run(config, ids, driver):
    require(driver, "missing driver argv")
    cmd = [os.environ.get("XIRYU_BIN", str(CLI)), "conformance", "--domain", config["domain"],
           config["spec"], config["obs"], "--plan", config["plan"], "--cmd",
           subprocess.list2cmdline(driver) if os.name == "nt" else shlex.join(driver), "--json"]
    for flag in ("check_properties", "require_action_coverage"):
        if config.get(flag):
            cmd.append("--" + flag.replace("_", "-"))
    timeout = config.get("timeout", 30)
    require(type(timeout) is int and 0 < timeout <= 3600, "expected timeout in 1..3600 seconds")
    cmd.extend(["--timeout", str(timeout)])
    child_box = [None]
    pending_stop = [False]
    stopping = [False]

    def stop(*_):
        pending_stop[0] = True
        child = child_box[0]
        if child is None or stopping[0]:
            return
        stopping[0] = True
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            child.terminate()
            child.wait(3)
        except subprocess.TimeoutExpired:
            try:
                child.kill()
            except ProcessLookupError:
                pass
            try:
                child.wait(3)
            except subprocess.TimeoutExpired:
                pass
        except ProcessLookupError:
            try:
                child.wait(3)
            except subprocess.TimeoutExpired:
                pass
        raise TimeoutError("runner timed out or was cancelled")

    previous = signal.signal(signal.SIGTERM, stop)
    child = None
    try:
        child = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        child_box[0] = child
        if pending_stop[0]:
            stop()
        try:
            out, _ = child.communicate(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            stop()
        except BaseException:
            try:
                stop()
            except TimeoutError:
                pass
            raise
    finally:
        if child is not None:
            for stream in (child.stdout, child.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        signal.signal(signal.SIGTERM, previous)
    require(child.returncode in CODES.values(), f"CLI error (exit {child.returncode}), check installation and driver")
    return normalize(ids, child.returncode, json.loads(out), config.get("display", []),
                     config.get("require_action_coverage", False))


def main():
    op, path, *driver = sys.argv[1:]
    config, ids = load(Path(path).resolve())
    require(op in ("list", "run"), "expected list or run")
    if op == "list" and config.get("require_action_coverage"):
        ids.append(COVERAGE)
    print(json.dumps(ids if op == "list" else run(config, ids, driver)))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, TypeError, KeyError, IndexError, AttributeError) as error:
        # Never echo the driver's argv, raw snapshots or stderr by default.
        detail = str(error) if type(error) in (ValueError, TimeoutError) else type(error).__name__
        print(f"xiryu SDK: {detail}", file=sys.stderr)
        sys.exit(2)
