#!/usr/bin/env python3
"""Parallel xiryu-stdio/v1 single-use coupon TOCTOU driver (Issue #398).

Modes:
  correct      Serializes check-and-redeem under threading.Lock (CONFORMS, exit 0)
  toctou_racy  Reads remaining before barrier without a lock, allowing double
               redemption of a single-use coupon (NON_LINEARIZABLE, exit 1)
"""
import json
import sys
import threading


MODE = sys.argv[1] if len(sys.argv) > 1 else "correct"
if MODE not in ("correct", "toctou_racy"):
    sys.exit(f"unknown mode {MODE!r}")

lock = threading.Lock()
state: dict[str, int] = {}


def reset() -> None:
    state.clear()
    state.update({"remaining": 1, "redeemed": 0})


def snapshot() -> dict[str, int]:
    return {"remaining": state["remaining"], "redeemed": state["redeemed"]}


def redeem(barrier: threading.Barrier | None = None) -> tuple[str, str | None]:
    if MODE == "toctou_racy":
        seen_remaining = state["remaining"]
        if barrier is not None:
            barrier.wait()
        if seen_remaining <= 0:
            return "rejected", "coupon already redeemed"
        with lock:
            state["remaining"] = max(0, state["remaining"] - 1)
            state["redeemed"] += 1
        return "applied", None
    with lock:
        if state["remaining"] <= 0:
            return "rejected", "coupon already redeemed"
        state["remaining"] -= 1
        state["redeemed"] += 1
        return "applied", None


def run_parallel(actions: list[str]) -> list[dict[str, object]]:
    barrier = threading.Barrier(len(actions))
    results: list[dict[str, object] | None] = [None] * len(actions)

    def worker(i: int, name: str) -> None:
        if name != "redeem":
            results[i] = {"outcome": "rejected", "detail": f"unknown action {name}"}
            return
        if MODE == "toctou_racy":
            outcome, detail = redeem(barrier)
        else:
            barrier.wait()
            outcome, detail = redeem()
        results[i] = {"outcome": outcome} if detail is None else {"outcome": outcome, "detail": detail}

    threads = [threading.Thread(target=worker, args=(i, a)) for i, a in enumerate(actions)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return [r for r in results if r is not None]


def main() -> None:
    reset()
    for line in sys.stdin:
        req = json.loads(line)
        op = req["op"]
        if op == "handshake":
            reply: dict[str, object] = {
                "protocol": "xiryu-stdio/v1",
                "env": [],
                "parallel": True,
            }
        elif op == "reset":
            reset()
            reply = {"state": snapshot()}
        elif op == "step":
            if req["action"] == "redeem":
                outcome, detail = redeem()
            else:
                outcome, detail = "rejected", f"unknown action {req['action']}"
            reply = {"outcome": outcome, "state": snapshot()}
            if detail is not None:
                reply["detail"] = detail
        elif op == "parallel":
            reply = {"results": run_parallel(req["actions"]), "state": snapshot()}
        else:
            raise ValueError(f"unsupported op {op!r}")
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
