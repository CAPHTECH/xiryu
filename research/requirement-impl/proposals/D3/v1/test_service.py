"""Unit tests for Escrow & Milestone Settlement Engine (v1)."""

from __future__ import annotations

import importlib.util
import inspect
import sys
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
API_PATH = Path("/home/rizumita/workspace/xiryu/research/requirement-impl/targets/escrow/api_v1.py")


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


api_v1 = _load_module("escrow_api_v1", API_PATH)
svc = _load_module("escrow_service_v1", HERE / "service.py")

EscrowEngine = svc.EscrowEngine
EscrowError = svc.EscrowError
ValidationError = svc.ValidationError
AuthorizationError = svc.AuthorizationError
NotFoundError = svc.NotFoundError
ConflictError = svc.ConflictError
InvalidStateError = svc.InvalidStateError


class FakeClock:
    def __init__(self, start: int = 0) -> None:
        self.now = start
        self.calls = 0

    def __call__(self) -> int:
        self.calls += 1
        return self.now

    def advance(self, seconds: int) -> int:
        assert seconds >= 0
        self.now += seconds
        return self.now


class EscrowV1Test(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(10)
        self.engine = EscrowEngine(self.clock)

    def assert_conservation(self, snap: dict[str, Any]) -> None:
        self.assertEqual(
            snap["released_total"] + snap["refunded_total"] + snap["held_balance"],
            snap["funded_amount"],
        )
        if snap["funded_at"] is None:
            self.assertEqual(snap["funded_amount"], 0)
        else:
            self.assertEqual(snap["funded_amount"], snap["total_amount"])
        if snap["status"] in {"COMPLETED", "CANCELLED"}:
            self.assertEqual(snap["held_balance"], 0)
        self.assertEqual(
            sum(m["released_amount"] for m in snap["milestones"]),
            snap["released_total"],
        )
        self.assertEqual(
            sum(m["refunded_amount"] for m in snap["milestones"]),
            snap["refunded_total"],
        )

    def _create_and_fund(
        self,
        escrow_id: str = "e1",
        amounts: tuple[int, ...] = (100, 200),
        window: int = 100,
    ) -> dict[str, Any]:
        milestones = [{"milestone_id": f"m{i + 1}", "amount": amt} for i, amt in enumerate(amounts)]
        self.engine.create_escrow(
            escrow_id, "buyer", "seller", "arbiter", milestones, window
        )
        snap = self.engine.fund_escrow(escrow_id, "buyer", sum(amounts))
        self.assert_conservation(snap)
        return snap

    def test_api_contract_and_exception_hierarchy(self) -> None:
        for exc in (ValidationError, AuthorizationError, NotFoundError, ConflictError, InvalidStateError):
            self.assertTrue(issubclass(exc, EscrowError))

        for name in (
            "__init__",
            "create_escrow",
            "fund_escrow",
            "submit_milestone",
            "approve_milestone",
            "raise_dispute",
            "resolve_dispute",
            "cancel_escrow",
            "tick",
            "state",
        ):
            self.assertEqual(
                list(inspect.signature(getattr(EscrowEngine, name)).parameters.keys()),
                list(inspect.signature(getattr(api_v1.EscrowEngine, name)).parameters.keys()),
                f"Parameter mismatch on {name}",
            )
            self.assertEqual(
                [p.default for p in inspect.signature(getattr(EscrowEngine, name)).parameters.values()],
                [p.default for p in inspect.signature(getattr(api_v1.EscrowEngine, name)).parameters.values()],
                f"Default mismatch on {name}",
            )

    def test_snapshot_schema_and_deepcopy_isolation(self) -> None:
        milestones = [{"milestone_id": "m1", "amount": 100}]
        created = self.engine.create_escrow("e1", "b", "s", "a", milestones, 60)
        # Mutate input list and returned snapshot
        milestones[0]["amount"] = 999
        milestones.append({"milestone_id": "m2", "amount": 50})
        created["milestones"][0]["amount"] = 777
        created["dispute_history"].append({"fake": True})

        expected_keys = {
            "escrow_id", "status", "buyer", "seller", "arbiter", "review_window_seconds",
            "total_amount", "funded_amount", "released_total", "refunded_total", "held_balance",
            "created_at", "funded_at", "completed_at", "cancelled_at",
            "milestones", "active_dispute", "dispute_history",
        }
        snap = self.engine.state("e1")
        self.assertEqual(set(snap.keys()), expected_keys)
        self.assertEqual(snap["status"], "CREATED")
        self.assertEqual(snap["total_amount"], 100)
        self.assertEqual(len(snap["milestones"]), 1)
        self.assertEqual(snap["milestones"][0]["amount"], 100)
        self.assertEqual(snap["milestones"][0]["status"], "PENDING")
        self.assertIsNone(snap["milestones"][0]["submitted_at"])
        self.assertIsNone(snap["milestones"][0]["review_deadline"])
        self.assertIsNone(snap["milestones"][0]["settled_at"])
        self.assertEqual(snap["dispute_history"], [])
        self.assertIsNone(snap["active_dispute"])
        self.assert_conservation(snap)

    def test_validation_types_actors_and_milestones(self) -> None:
        # bool / float / non-positive ints
        for bad_window in (0, -10, True, False, 10.0, "10", None):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("ew", "b", "s", "a", [{"milestone_id": "m1", "amount": 1}], bad_window)
        for bad_amount in (0, -5, True, False, 1.0, "1", None):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("ea", "b", "s", "a", [{"milestone_id": "m1", "amount": bad_amount}], 10)
        # Distinct, non-empty actors and escrow_id
        with self.assertRaises(ValidationError):
            self.engine.create_escrow("", "b", "s", "a", [{"milestone_id": "m1", "amount": 1}], 10)
        with self.assertRaises(ValidationError):
            self.engine.create_escrow("   ", "b", "s", "a", [{"milestone_id": "m1", "amount": 1}], 10)
        with self.assertRaises(ValidationError):
            self.engine.create_escrow("e_dup_actor", "b", "b", "a", [{"milestone_id": "m1", "amount": 1}], 10)
        with self.assertRaises(ValidationError):
            self.engine.create_escrow("e_blank_actor", "b", "   ", "a", [{"milestone_id": "m1", "amount": 1}], 10)
        # Malformed milestones
        for bad_ms in (
            [],
            ({"milestone_id": "m1", "amount": 1},),
            ["not-a-dict"],
            [{"milestone_id": "m1"}],
            [{"milestone_id": "m1", "amount": 1, "extra": 2}],
            [{"milestone_id": "", "amount": 1}],
            [{"milestone_id": "  ", "amount": 1}],
        ):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("em", "b", "s", "a", bad_ms, 10)  # type: ignore[arg-type]
        # Duplicate milestone_id -> ConflictError
        with self.assertRaises(ConflictError):
            self.engine.create_escrow(
                "edup",
                "b",
                "s",
                "a",
                [{"milestone_id": "m1", "amount": 10}, {"milestone_id": "m1", "amount": 20}],
                10,
            )
        # Validation precedes ConflictError for invalid later milestone
        with self.assertRaises(ValidationError):
            self.engine.create_escrow(
                "edup2",
                "b",
                "s",
                "a",
                [
                    {"milestone_id": "m1", "amount": 10},
                    {"milestone_id": "m1", "amount": 20},
                    {"milestone_id": "m2", "amount": -1},
                ],
                10,
            )
        # Create valid escrow; check invalid milestones/escrow_id before duplicate escrow_id
        self.engine.create_escrow("e1", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}], 10)
        with self.assertRaises(ConflictError):
            self.engine.create_escrow("e1", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}], 10)
        with self.assertRaises(ValidationError):
            self.engine.create_escrow("e1", "b", "s", "a", [], 10)
        # fund_escrow strict int & exact amount
        for bad_amt in (99, 101, True, 100.0, "100"):
            with self.assertRaises(ValidationError):
                self.engine.fund_escrow("e1", "b", bad_amt)  # type: ignore[arg-type]
        # Case-sensitive authorization
        with self.assertRaises(AuthorizationError):
            self.engine.fund_escrow("e1", "B", 100)
        with self.assertRaises(AuthorizationError):
            self.engine.fund_escrow("e1", "s", 100)
        with self.assertRaises(AuthorizationError):
            self.engine.fund_escrow("e1", "stranger", 100)

    def test_happy_path_submit_approve_and_clock_once(self) -> None:
        self.clock.calls = 0
        self.engine.create_escrow(
            "e1",
            "buyer",
            "seller",
            "arbiter",
            [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 250}],
            60,
        )
        self.assertEqual(self.clock.calls, 1)
        self.clock.advance(5)
        snap = self.engine.fund_escrow("e1", "buyer", 350)
        self.assertEqual(self.clock.calls, 2)
        self.assertEqual(snap["funded_at"], 15)

        self.clock.advance(10)
        snap = self.engine.submit_milestone("e1", "seller", "m1")
        self.assertEqual(snap["milestones"][0]["submitted_at"], 25)
        self.assertEqual(snap["milestones"][0]["review_deadline"], 85)
        self.assertEqual(snap["status"], "ACTIVE")

        self.clock.advance(5)
        snap = self.engine.approve_milestone("e1", "buyer", "m1")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["released_total"], 100)
        self.assertEqual(snap["held_balance"], 250)
        self.assertEqual(snap["milestones"][0]["settled_at"], 30)
        self.assert_conservation(snap)

        self.clock.advance(10)
        self.engine.submit_milestone("e1", "seller", "m2")
        self.clock.advance(10)
        snap = self.engine.approve_milestone("e1", "buyer", "m2")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 50)
        self.assertEqual(snap["released_total"], 350)
        self.assertEqual(snap["held_balance"], 0)
        self.assert_conservation(snap)

        # Terminal state blocks further mutations
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e1", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "buyer", "m2")

    def test_split_rounding_floor_favors_buyer_q1(self) -> None:
        cases = [
            (101, 5000, 50, 51),
            (100, 3333, 33, 67),
            (1, 1, 0, 1),
            (1, 9999, 0, 1),
            (1000, 9999, 999, 1),
            (1000, 1, 0, 1000),
            (1000, 10, 1, 999),
        ]
        for idx, (amount, bps, exp_rel, exp_ref) in enumerate(cases):
            eid = f"split_{idx}"
            self._create_and_fund(eid, (amount,), window=100)
            self.engine.submit_milestone(eid, "seller", "m1")
            self.engine.raise_dispute(eid, "buyer", "m1", "partial work")
            snap = self.engine.resolve_dispute(eid, "arbiter", "split", bps)
            self.assertEqual(snap["status"], "COMPLETED")
            ms = snap["milestones"][0]
            self.assertEqual(ms["status"], "SPLIT")
            self.assertEqual(ms["released_amount"], exp_rel)
            self.assertEqual(ms["refunded_amount"], exp_ref)
            self.assertEqual(snap["dispute_history"][0]["seller_share_bps"], bps)
            self.assertEqual(snap["dispute_history"][0]["released_amount"], exp_rel)
            self.assertEqual(snap["dispute_history"][0]["refunded_amount"], exp_ref)
            self.assert_conservation(snap)

        # Invalid outcome / bps combinations
        self._create_and_fund("bad_res", (100,), window=100)
        self.engine.submit_milestone("bad_res", "seller", "m1")
        self.engine.raise_dispute("bad_res", "seller", "m1", "check")
        for outcome, bps in (
            ("invalid", None),
            ("release", 0),
            ("release", False),
            ("refund", 5000),
            ("split", None),
            ("split", 0),
            ("split", 10000),
            ("split", True),
            ("split", 5000.0),
        ):
            with self.assertRaises(ValidationError):
                self.engine.resolve_dispute("bad_res", "arbiter", outcome, bps)  # type: ignore[arg-type]

    def test_cancel_rules_q2_q3_q4(self) -> None:
        # CREATED escrow cancel -> settled_at stays None, refunded stays 0
        self.engine.create_escrow("c_created", "buyer", "seller", "arbiter", [{"milestone_id": "m1", "amount": 100}], 60)
        self.clock.advance(40)
        snap = self.engine.cancel_escrow("c_created", "buyer")
        self.assertEqual(snap["status"], "CANCELLED")
        self.assertEqual(snap["cancelled_at"], 50)
        self.assertEqual(snap["funded_amount"], 0)
        self.assertEqual(snap["refunded_total"], 0)
        self.assertEqual(snap["held_balance"], 0)
        self.assertEqual(snap["milestones"][0]["status"], "CANCELLED")
        self.assertEqual(snap["milestones"][0]["refunded_amount"], 0)
        self.assertIsNone(snap["milestones"][0]["settled_at"])
        self.assert_conservation(snap)

        # ACTIVE escrow with all PENDING milestones -> allowed, full refund
        self._create_and_fund("c_active_pending", (100, 200), window=60)
        self.clock.advance(5)
        snap = self.engine.cancel_escrow("c_active_pending", "buyer")
        self.assertEqual(snap["status"], "CANCELLED")
        self.assertEqual(snap["cancelled_at"], 55)
        self.assertEqual(snap["refunded_total"], 300)
        self.assertEqual(snap["held_balance"], 0)
        for ms, amt in zip(snap["milestones"], (100, 200)):
            self.assertEqual(ms["status"], "CANCELLED")
            self.assertEqual(ms["refunded_amount"], amt)
            self.assertEqual(ms["settled_at"], 55)
        self.assert_conservation(snap)

        # ACTIVE escrow with a SUBMITTED milestone (pre-deadline) -> InvalidStateError (Q3)
        self._create_and_fund("c_sub", (100, 200), window=60)
        self.engine.submit_milestone("c_sub", "seller", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("c_sub", "buyer")
        self.assertEqual(self.engine.state("c_sub")["status"], "ACTIVE")

        # ACTIVE escrow with a settled milestone (RELEASED / REFUNDED / SPLIT) -> InvalidStateError (Q2)
        for resolve_args in (("release", None), ("refund", None), ("split", 5000)):
            eid = f"c_settled_{resolve_args[0]}"
            self._create_and_fund(eid, (100, 200), window=60)
            self.engine.submit_milestone(eid, "seller", "m1")
            if resolve_args[0] == "release":
                self.engine.approve_milestone(eid, "buyer", "m1")
            else:
                self.engine.raise_dispute(eid, "buyer", "m1", "issue")
                self.engine.resolve_dispute(eid, "arbiter", resolve_args[0], resolve_args[1])
            with self.assertRaises(InvalidStateError):
                self.engine.cancel_escrow(eid, "buyer")
            self.assertEqual(self.engine.state(eid)["status"], "ACTIVE")

    def test_overdue_dispute_rejected_q5_and_tick_finality(self) -> None:
        self._create_and_fund("e1", (100,), window=50)
        self.engine.submit_milestone("e1", "seller", "m1")  # deadline = 60

        # Exact boundary clock == review_deadline rejects raise_dispute with zero side effects
        self.clock.advance(50)  # now = 60
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m1", "too late", idempotency_key="d1")
        snap = self.engine.state("e1")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertIsNone(snap["active_dispute"])
        self.assertEqual(snap["milestones"][0]["status"], "SUBMITTED")

        # tick() releases the overdue milestone and marks escrow COMPLETED
        res = self.engine.tick()
        self.assertEqual(
            res,
            {"now": 60, "released": [{"escrow_id": "e1", "milestone_id": "m1", "amount": 100}]},
        )
        snap = self.engine.state("e1")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 60)
        self.assert_conservation(snap)

        # Repeated tick() does nothing
        self.assertEqual(self.engine.tick(), {"now": 60, "released": []})

        # Just before deadline (deadline - 1) allows raise_dispute
        self._create_and_fund("e2", (100,), window=50)
        self.engine.submit_milestone("e2", "seller", "m1")  # deadline = 110
        self.clock.advance(49)  # now = 109
        snap = self.engine.raise_dispute("e2", "buyer", "m1", "in time")
        self.assertEqual(snap["status"], "DISPUTED")

    def test_dispute_pause_shifts_undisputed_deadlines_q6_and_freezes_escrow_q7(self) -> None:
        self._create_and_fund("e1", (100, 100, 100, 100), window=100)
        # m1 submitted at 10 (deadline 110) -> will be ALREADY overdue at raised_at=110 (==)
        self.engine.submit_milestone("e1", "seller", "m1")
        self.clock.advance(20)  # now = 30
        # m2 submitted at 30 (deadline 130) -> will be disputed at 110? Wait: m2 deadline > 110
        self.engine.submit_milestone("e1", "seller", "m2")
        self.clock.advance(20)  # now = 50
        # m3 submitted at 50 (deadline 150) -> undisputed, strictly > raised_at (110)
        self.engine.submit_milestone("e1", "seller", "m3")

        self.clock.advance(60)  # now = 110 (m1 deadline == 110, m2 deadline == 130, m3 deadline == 150)
        # Dispute m2 (not overdue) while m1 has review_deadline == raised_at (not strictly greater!)
        self.engine.raise_dispute("e1", "buyer", "m2", "quality issue")

        # Whole-escrow freeze (Q7): submit m4, approve m3, raise_dispute m3, cancel, fund all fail
        with self.assertRaises(InvalidStateError):
            self.engine.submit_milestone("e1", "seller", "m4")
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "buyer", "m3")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m3", "second dispute")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e1", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.fund_escrow("e1", "buyer", 400)

        # Advance 170 seconds while disputed (now = 280); tick() skips disputed escrow
        self.clock.advance(170)
        self.assertEqual(self.engine.tick(), {"now": 280, "released": []})
        self.assertEqual(self.engine.tick("e1"), {"now": 280, "released": []})

        # Resolve m2 at t=280 (pause = 280 - 110 = 170)
        snap = self.engine.resolve_dispute("e1", "arbiter", "release")
        self.assertEqual(snap["status"], "ACTIVE")
        m_by_id = {m["milestone_id"]: m for m in snap["milestones"]}
        # m1 had deadline 110 == raised_at 110 -> NOT shifted!
        self.assertEqual(m_by_id["m1"]["review_deadline"], 110)
        # m3 had deadline 150 > raised_at 110 -> shifted by 170 to 320!
        self.assertEqual(m_by_id["m3"]["review_deadline"], 320)

        # tick() at 280 releases ONLY m1, NOT m3
        res = self.engine.tick()
        self.assertEqual(
            res,
            {"now": 280, "released": [{"escrow_id": "e1", "milestone_id": "m1", "amount": 100}]},
        )
        # At 319, m3 still not due; at 320, m3 releases
        self.clock.advance(39)  # 319
        self.assertEqual(self.engine.tick(), {"now": 319, "released": []})
        self.clock.advance(1)  # 320
        res = self.engine.tick()
        self.assertEqual(
            res,
            {"now": 320, "released": [{"escrow_id": "e1", "milestone_id": "m3", "amount": 100}]},
        )
        self.assert_conservation(self.engine.state("e1"))

    def test_idempotency_fingerprint_conflicts_and_scoping_q8(self) -> None:
        ms = [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}]
        c1 = self.engine.create_escrow("e1", "buyer", "seller", "arbiter", ms, 60, idempotency_key="k_create")
        self.clock.advance(10)
        # Exact replay returns original snapshot (created_at = 10) without calling clock
        calls_before = self.clock.calls
        c2 = self.engine.create_escrow("e1", "buyer", "seller", "arbiter", ms, 60, idempotency_key="k_create")
        self.assertEqual(self.clock.calls, calls_before)
        self.assertEqual(c1, c2)
        c2["total_amount"] = 999999  # mutate replay return; must not corrupt cache
        self.assertEqual(
            self.engine.create_escrow("e1", "buyer", "seller", "arbiter", ms, 60, idempotency_key="k_create")["total_amount"],
            300,
        )
        # Reordered milestones / different review window / different key -> ConflictError
        with self.assertRaises(ConflictError):
            self.engine.create_escrow("e1", "buyer", "seller", "arbiter", list(reversed(ms)), 60, idempotency_key="k_create")
        with self.assertRaises(ConflictError):
            self.engine.create_escrow("e1", "buyer", "seller", "arbiter", ms, 61, idempotency_key="k_create")
        with self.assertRaises(ConflictError):
            self.engine.create_escrow("e1", "buyer", "seller", "arbiter", ms, 60, idempotency_key="other_key")
        with self.assertRaises(ConflictError):
            self.engine.create_escrow("e1", "buyer", "seller", "arbiter", ms, 60)
        # Reusing create_escrow key on fund_escrow -> ConflictError
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "buyer", 300, idempotency_key="k_create")

        # Same key allowed on a DIFFERENT escrow
        other = self.engine.create_escrow("e2", "buyer", "seller", "arbiter", ms, 60, idempotency_key="k_create")
        self.assertEqual(other["escrow_id"], "e2")

        # Failed request does not cache key (R6.3)
        with self.assertRaises(ValidationError):
            self.engine.fund_escrow("e1", "buyer", 100, idempotency_key="k_fund")
        f1 = self.engine.fund_escrow("e1", "buyer", 300, idempotency_key="k_fund")
        # Mismatched actor or amount or op raises ConflictError
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "seller", 300, idempotency_key="k_fund")
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "buyer", 299, idempotency_key="k_fund")
        with self.assertRaises(ConflictError):
            self.engine.submit_milestone("e1", "seller", "m1", idempotency_key="k_fund")

        # Complete e1; replay of k_fund and k_create still returns original snapshots
        self.engine.submit_milestone("e1", "seller", "m1")
        self.engine.approve_milestone("e1", "buyer", "m1")
        self.engine.submit_milestone("e1", "seller", "m2")
        self.engine.approve_milestone("e1", "buyer", "m2")
        self.assertEqual(self.engine.state("e1")["status"], "COMPLETED")
        self.assertEqual(self.engine.fund_escrow("e1", "buyer", 300, idempotency_key="k_fund"), f1)
        self.assertEqual(self.engine.create_escrow("e1", "buyer", "seller", "arbiter", ms, 60, idempotency_key="k_create")["status"], "CREATED")

        # Invalid idempotency_key values
        for bad_key in ("", "   ", 123, True):
            with self.assertRaises(ValidationError):
                self.engine.submit_milestone("e2", "seller", "m1", idempotency_key=bad_key)  # type: ignore[arg-type]

    def test_tick_creation_order_and_non_active_states(self) -> None:
        self._create_and_fund("ea", (10, 20), window=10)
        self.engine.create_escrow("eb", "buyer", "seller", "arbiter", [{"milestone_id": "m1", "amount": 30}], 10)
        self._create_and_fund("ec", (40, 50), window=10)
        self.engine.submit_milestone("ea", "seller", "m1")
        self.engine.submit_milestone("ea", "seller", "m2")
        self.engine.submit_milestone("ec", "seller", "m1")
        self.engine.submit_milestone("ec", "seller", "m2")
        self.clock.advance(10)
        res = self.engine.tick()
        self.assertEqual(
            res["released"],
            [
                {"escrow_id": "ea", "milestone_id": "m1", "amount": 10},
                {"escrow_id": "ea", "milestone_id": "m2", "amount": 20},
                {"escrow_id": "ec", "milestone_id": "m1", "amount": 40},
                {"escrow_id": "ec", "milestone_id": "m2", "amount": 50},
            ],
        )
        self.assertEqual(self.engine.state("ea")["status"], "COMPLETED")
        self.assertEqual(self.engine.state("ec")["status"], "COMPLETED")
        self.assertEqual(self.engine.tick("eb"), {"now": 20, "released": []})
        self.assertEqual(self.engine.tick("ea"), {"now": 20, "released": []})
        with self.assertRaises(NotFoundError):
            self.engine.tick("missing")
        with self.assertRaises(NotFoundError):
            self.engine.tick("")

    def test_error_precedence_r6_7(self) -> None:
        self._create_and_fund("e1", (100,), window=50)
        self.engine.submit_milestone("e1", "seller", "m1")
        self.engine.approve_milestone("e1", "buyer", "m1")  # COMPLETED
        # NotFoundError / ValidationError precede InvalidStateError
        with self.assertRaises(NotFoundError):
            self.engine.submit_milestone("e1", "seller", "missing")
        with self.assertRaises(ValidationError):
            self.engine.raise_dispute("e1", "buyer", "missing", "   ")
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "bogus")
        with self.assertRaises(ValidationError):
            self.engine.fund_escrow("e1", "buyer", 999)
        with self.assertRaises(NotFoundError):
            self.engine.state("missing")

    def test_sequential_disputes_and_seller_dispute_and_auth(self) -> None:
        self._create_and_fund("seq", (50, 50, 50, 50), window=100)
        self.engine.submit_milestone("seq", "seller", "m1")  # deadline = 110
        self.clock.advance(20)  # now = 30
        self.engine.submit_milestone("seq", "seller", "m2")  # deadline = 130
        self.engine.submit_milestone("seq", "seller", "m3")  # deadline = 130
        self.engine.submit_milestone("seq", "seller", "m4")  # deadline = 130

        # Dispute m1 at t=120 when m1 is already overdue -> rejected; m2 raised by seller at t=120 (deadline 130 > 120)
        self.clock.advance(90)  # now = 120
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("seq", "seller", "m1", "too late", idempotency_key="retry_d")
        snap = self.engine.raise_dispute("seq", "seller", "m2", "blocked buyer", idempotency_key="retry_d")
        self.assertEqual(snap["active_dispute"]["raised_by"], "seller")
        self.assertEqual(snap["active_dispute"]["raised_at"], 120)

        # Resolve m2 at t=150 (pause = 30): m1 (110 < 120) stays 110; m3, m4 (130 > 120) shift to 160
        self.clock.advance(30)  # now = 150
        snap = self.engine.resolve_dispute("seq", "arbiter", "refund")
        by_id = {m["milestone_id"]: m for m in snap["milestones"]}
        self.assertEqual(by_id["m1"]["review_deadline"], 110)
        self.assertEqual(by_id["m3"]["review_deadline"], 160)
        self.assertEqual(by_id["m4"]["review_deadline"], 160)
        self.assertEqual(snap["dispute_history"][0]["outcome"], "refund")
        self.assertIsNone(snap["dispute_history"][0]["seller_share_bps"])
        self.assert_conservation(snap)

        # Dispute m3 at t=155 (155 < 160), resolve at t=175 (pause = 20): m4 shifts 160 -> 180
        self.clock.advance(5)  # now = 155
        self.engine.raise_dispute("seq", "buyer", "m3", "second dispute")
        self.clock.advance(20)  # now = 175
        snap = self.engine.resolve_dispute("seq", "arbiter", "release")
        by_id = {m["milestone_id"]: m for m in snap["milestones"]}
        self.assertEqual(by_id["m4"]["review_deadline"], 180)
        self.assertEqual(len(snap["dispute_history"]), 2)
        self.assert_conservation(snap)

        # tick() at 175 releases m1 (deadline 110) only, keeping m4 (deadline 180)
        self.assertEqual(
            self.engine.tick("seq"),
            {"now": 175, "released": [{"escrow_id": "seq", "milestone_id": "m1", "amount": 50}]},
        )
        self.clock.advance(5)  # now = 180
        self.assertEqual(
            self.engine.tick("seq"),
            {"now": 180, "released": [{"escrow_id": "seq", "milestone_id": "m4", "amount": 50}]},
        )
        final = self.engine.state("seq")
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["released_total"], 150)
        self.assertEqual(final["refunded_total"], 50)
        self.assertEqual(final["held_balance"], 0)
        self.assert_conservation(final)

        # Unauthorized actor checks
        self._create_and_fund("auth_e", (100,), window=50)
        with self.assertRaises(AuthorizationError):
            self.engine.submit_milestone("auth_e", "buyer", "m1")
        with self.assertRaises(AuthorizationError):
            self.engine.cancel_escrow("auth_e", "seller")
        self.engine.submit_milestone("auth_e", "seller", "m1")
        with self.assertRaises(AuthorizationError):
            self.engine.approve_milestone("auth_e", "arbiter", "m1")
        with self.assertRaises(AuthorizationError):
            self.engine.raise_dispute("auth_e", "arbiter", "m1", "not allowed")
        self.engine.raise_dispute("auth_e", "buyer", "m1", "valid")
        with self.assertRaises(AuthorizationError):
            self.engine.resolve_dispute("auth_e", "buyer", "release")


if __name__ == "__main__":
    unittest.main()
