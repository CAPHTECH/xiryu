"""Unit tests for EscrowEngine (v2): holdback, partial cancellation, arbiter replacement, and v1 regressions."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_SERVICE_PATH = pathlib.Path(__file__).with_name("service.py")
_SPEC = importlib.util.spec_from_file_location("escrow_v2_service", _SERVICE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _MOD
_SPEC.loader.exec_module(_MOD)

EscrowEngine = _MOD.EscrowEngine
EscrowError = _MOD.EscrowError
ValidationError = _MOD.ValidationError
AuthorizationError = _MOD.AuthorizationError
NotFoundError = _MOD.NotFoundError
ConflictError = _MOD.ConflictError
InvalidStateError = _MOD.InvalidStateError


class FakeClock:
    def __init__(self, start: int = 0) -> None:
        self.now = start
        self.calls = 0

    def __call__(self) -> int:
        self.calls += 1
        return self.now

    def advance(self, seconds: int) -> None:
        assert seconds >= 0
        self.now += seconds


class EscrowEngineV2Test(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(100)
        self.engine = EscrowEngine(self.clock)

    def assert_invariants(self, snap: dict) -> None:
        self.assertEqual(
            snap["released_total"] + snap["refunded_total"] + snap["held_balance"],
            snap["funded_amount"],
        )
        self.assertEqual(
            snap["holdback_retained"] - snap["holdback_released"] - snap["holdback_refunded"],
            snap["holdback_balance"],
        )
        self.assertGreaterEqual(snap["holdback_balance"], 0)
        self.assertLessEqual(snap["holdback_balance"], snap["held_balance"])
        if snap["status"] == "CREATED":
            self.assertEqual(snap["funded_amount"], 0)
        elif snap["status"] == "CANCELLED":
            self.assertIn(snap["funded_amount"], (0, snap["total_amount"]))
        else:
            self.assertEqual(snap["funded_amount"], snap["total_amount"])
        if snap["status"] in ("COMPLETED", "CANCELLED"):
            self.assertEqual(snap["held_balance"], 0)
            self.assertEqual(snap["holdback_balance"], 0)
        if snap["status"] == "WARRANTY":
            self.assertGreater(snap["holdback_balance"], 0)
        self.assertEqual(
            sum(m["amount"] for m in snap["milestones"]),
            snap["total_amount"],
        )
        self.assertEqual(
            sum(m["holdback_retained"] for m in snap["milestones"]),
            snap["holdback_retained"],
        )

    def create_and_fund(
        self,
        escrow_id: str = "e1",
        milestones: list[dict] | None = None,
        window: int = 60,
        holdback_bps: int = 0,
        warranty_window_seconds: int = 0,
        arbiter_cooling_off_seconds: int = 3600,
        idempotency_key: str | None = None,
    ) -> dict:
        if milestones is None:
            milestones = [
                {"milestone_id": "m1", "amount": 1000},
                {"milestone_id": "m2", "amount": 2000},
            ]
        created = self.engine.create_escrow(
            escrow_id=escrow_id,
            buyer="buyer",
            seller="seller",
            arbiter="a1",
            milestones=milestones,
            review_window_seconds=window,
            holdback_bps=holdback_bps,
            warranty_window_seconds=warranty_window_seconds,
            arbiter_cooling_off_seconds=arbiter_cooling_off_seconds,
            idempotency_key=idempotency_key,
        )
        self.assert_invariants(created)
        funded = self.engine.fund_escrow(escrow_id, "buyer", created["total_amount"])
        self.assert_invariants(funded)
        return funded

    def test_v2_create_defaults_validation_and_schema(self) -> None:
        snap = self.engine.create_escrow(
            "e1", "buyer", "seller", "a1", [{"milestone_id": "m1", "amount": 100}], 30
        )
        self.assertEqual(snap["holdback_bps"], 0)
        self.assertEqual(snap["warranty_window_seconds"], 0)
        self.assertEqual(snap["arbiter_cooling_off_seconds"], 3600)
        self.assertEqual(snap["holdback_retained"], 0)
        self.assertEqual(snap["holdback_released"], 0)
        self.assertEqual(snap["holdback_refunded"], 0)
        self.assertEqual(snap["holdback_balance"], 0)
        self.assertIsNone(snap["warranty_ends_at"])
        self.assertIsNone(snap["pending_arbiter_change"])
        self.assertEqual(snap["arbiter_history"], [])
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 0)
        self.assert_invariants(snap)

        for kwargs in (
            {"holdback_bps": -1, "warranty_window_seconds": 0},
            {"holdback_bps": 5001, "warranty_window_seconds": 10},
            {"holdback_bps": True, "warranty_window_seconds": 10},
            {"holdback_bps": 100.0, "warranty_window_seconds": 10},
            {"holdback_bps": 1000, "warranty_window_seconds": 0},
            {"holdback_bps": 1000, "warranty_window_seconds": -5},
            {"holdback_bps": 1000, "warranty_window_seconds": True},
            {"holdback_bps": 0, "warranty_window_seconds": 10},
            {"holdback_bps": 0, "warranty_window_seconds": 0, "arbiter_cooling_off_seconds": 0},
            {"holdback_bps": 0, "warranty_window_seconds": 0, "arbiter_cooling_off_seconds": False},
            {"holdback_bps": 0, "warranty_window_seconds": 0, "arbiter_cooling_off_seconds": 10.5},
        ):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow(
                    "e_bad", "buyer", "seller", "a1", [{"milestone_id": "m1", "amount": 100}], 30, **kwargs  # type: ignore[arg-type]
                )

    def test_v2_holdback_approve_tick_warranty_and_release(self) -> None:
        self.create_and_fund(
            "e1",
            [{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 505}],
            window=20,
            holdback_bps=1000,
            warranty_window_seconds=100,
        )
        # Approve m1: retained=100, net=900
        self.engine.submit_milestone("e1", "seller", "m1")
        snap = self.engine.approve_milestone("e1", "buyer", "m1")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["released_total"], 900)
        self.assertEqual(snap["holdback_retained"], 100)
        self.assertEqual(snap["holdback_balance"], 100)
        self.assertEqual(snap["held_balance"], 605)
        self.assertEqual(snap["milestones"][0]["released_amount"], 900)
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 100)
        self.assert_invariants(snap)

        # Tick releases m2: retained=(505*1000)//10000=50, net=455; enters WARRANTY
        self.engine.submit_milestone("e1", "seller", "m2")
        self.clock.advance(20)  # t = 120
        res = self.engine.tick("e1")
        self.assertEqual(
            res,
            {
                "now": 120,
                "released": [
                    {
                        "escrow_id": "e1",
                        "milestone_id": "m2",
                        "amount": 455,
                        "holdback_retained": 50,
                    }
                ],
                "holdback_releases": [],
            },
        )
        snap = self.engine.state("e1")
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["warranty_ends_at"], 220)
        self.assertEqual(snap["holdback_balance"], 150)
        self.assertEqual(snap["held_balance"], 150)
        self.assertIsNone(snap["completed_at"])
        self.assert_invariants(snap)

        # Before expiry, tick skips WARRANTY
        self.clock.advance(99)  # t = 219
        self.assertEqual(
            self.engine.tick("e1"),
            {"now": 219, "released": [], "holdback_releases": []},
        )
        # Q8: buyer release_holdback permitted even at or after warranty_ends_at before tick()
        self.clock.advance(1)  # t = 220
        with self.assertRaises(AuthorizationError):
            self.engine.release_holdback("e1", "seller")
        snap = self.engine.release_holdback("e1", "buyer")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 220)
        self.assertEqual(snap["released_total"], 1505)
        self.assertEqual(snap["holdback_released"], 150)
        self.assertEqual(snap["holdback_balance"], 0)
        self.assert_invariants(snap)

        # Tick auto-releases holdback on a second escrow
        self.create_and_fund(
            "e2",
            [{"milestone_id": "m1", "amount": 1000}],
            window=10,
            holdback_bps=2500,
            warranty_window_seconds=50,
        )
        self.engine.submit_milestone("e2", "seller", "m1")
        self.engine.approve_milestone("e2", "buyer", "m1")  # warranty_ends_at = 270
        self.clock.advance(50)  # t = 270
        res = self.engine.tick()
        self.assertEqual(
            res,
            {
                "now": 270,
                "released": [],
                "holdback_releases": [{"escrow_id": "e2", "amount": 250}],
            },
        )
        snap2 = self.engine.state("e2")
        self.assertEqual(snap2["status"], "COMPLETED")
        self.assertEqual(snap2["holdback_released"], 250)
        self.assert_invariants(snap2)

    def test_v2_tiny_holdback_rounds_to_zero_and_skips_warranty(self) -> None:
        self.create_and_fund(
            "e1",
            [{"milestone_id": "m1", "amount": 1}],
            window=10,
            holdback_bps=5000,
            warranty_window_seconds=100,
        )
        self.engine.submit_milestone("e1", "seller", "m1")
        snap = self.engine.approve_milestone("e1", "buyer", "m1")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["holdback_balance"], 0)
        self.assertEqual(snap["released_total"], 1)
        self.assertIsNone(snap["warranty_ends_at"])
        self.assert_invariants(snap)

    def test_v2_holdback_dispute_and_resolution(self) -> None:
        self.create_and_fund(
            "e1",
            [{"milestone_id": "m1", "amount": 1000}],
            window=10,
            holdback_bps=1000,
            warranty_window_seconds=100,
        )
        self.engine.submit_milestone("e1", "seller", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_holdback_dispute("e1", "buyer", "too early")
        self.engine.approve_milestone("e1", "buyer", "m1")  # hb=100, ends at 200

        with self.assertRaises(AuthorizationError):
            self.engine.raise_holdback_dispute("e1", "a1", "not allowed")
        with self.assertRaises(ValidationError):
            self.engine.raise_holdback_dispute("e1", "buyer", "   ")

        # At warranty_ends_at, raise_holdback_dispute rejected without mutating
        self.clock.advance(100)  # t = 200
        with self.assertRaises(InvalidStateError):
            self.engine.raise_holdback_dispute("e1", "buyer", "late defect")
        self.assertEqual(self.engine.state("e1")["status"], "WARRANTY")

        # Raise before deadline on e2 and split holdback (101 @ 5000 bps -> 50/51)
        self.create_and_fund(
            "e2",
            [{"milestone_id": "m1", "amount": 1010}],
            window=10,
            holdback_bps=1000,
            warranty_window_seconds=100,
        )
        self.engine.submit_milestone("e2", "seller", "m1")
        self.engine.approve_milestone("e2", "buyer", "m1")  # hb=101, ends at 300
        self.clock.advance(99)  # t = 299
        disp = self.engine.raise_holdback_dispute("e2", "buyer", "warranty issue")
        self.assertEqual(disp["status"], "DISPUTED")
        self.assertEqual(
            disp["active_dispute"],
            {
                "kind": "holdback",
                "milestone_id": None,
                "raised_by": "buyer",
                "reason": "warranty issue",
                "raised_at": 299,
            },
        )
        self.clock.advance(50)  # t = 349
        self.assertEqual(self.engine.tick("e2")["holdback_releases"], [])
        resolved = self.engine.resolve_dispute("e2", "a1", "split", seller_share_bps=5000)
        self.assertEqual(resolved["status"], "COMPLETED")
        self.assertEqual(resolved["completed_at"], 349)
        self.assertEqual(resolved["holdback_retained"], 101)
        self.assertEqual(resolved["holdback_released"], 50)
        self.assertEqual(resolved["holdback_refunded"], 51)
        self.assertEqual(resolved["holdback_balance"], 0)
        self.assertEqual(resolved["released_total"], 909 + 50)
        self.assertEqual(resolved["refunded_total"], 51)
        self.assertEqual(resolved["dispute_history"][-1]["kind"], "holdback")
        self.assertIsNone(resolved["dispute_history"][-1]["milestone_id"])
        self.assertEqual(resolved["dispute_history"][-1]["holdback_retained"], 0)
        self.assertEqual(resolved["dispute_history"][-1]["released_amount"], 50)
        self.assertEqual(resolved["dispute_history"][-1]["refunded_amount"], 51)
        self.assert_invariants(resolved)

    def test_v2_q1_holdback_on_milestone_dispute_rulings(self) -> None:
        # Release: 1000 @ 1000 bps -> net 900, retained 100
        self.create_and_fund(
            "e_rel",
            [{"milestone_id": "m1", "amount": 1000}],
            window=50,
            holdback_bps=1000,
            warranty_window_seconds=100,
        )
        self.engine.submit_milestone("e_rel", "seller", "m1")
        self.engine.raise_dispute("e_rel", "buyer", "m1", "check")
        snap = self.engine.resolve_dispute("e_rel", "a1", "release")
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["released_total"], 900)
        self.assertEqual(snap["holdback_retained"], 100)
        self.assertEqual(snap["holdback_balance"], 100)
        self.assertEqual(snap["milestones"][0]["released_amount"], 900)
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 100)
        self.assertEqual(snap["dispute_history"][0]["kind"], "milestone")
        self.assertEqual(snap["dispute_history"][0]["released_amount"], 900)
        self.assertEqual(snap["dispute_history"][0]["holdback_retained"], 100)
        self.assert_invariants(snap)

        # Split: 101 @ 5000 bps -> seller_gross=50, buyer_refund=51; hb=1000 bps -> retained=5, net=45
        self.create_and_fund(
            "e_spl",
            [{"milestone_id": "m1", "amount": 101}],
            window=50,
            holdback_bps=1000,
            warranty_window_seconds=100,
        )
        self.engine.submit_milestone("e_spl", "seller", "m1")
        self.engine.raise_dispute("e_spl", "buyer", "m1", "partial")
        snap = self.engine.resolve_dispute("e_spl", "a1", "split", seller_share_bps=5000)
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["released_total"], 45)
        self.assertEqual(snap["refunded_total"], 51)
        self.assertEqual(snap["holdback_retained"], 5)
        self.assertEqual(snap["holdback_balance"], 5)
        self.assertEqual(snap["held_balance"], 5)
        self.assertEqual(snap["milestones"][0]["released_amount"], 45)
        self.assertEqual(snap["milestones"][0]["refunded_amount"], 51)
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 5)
        self.assertEqual(snap["dispute_history"][0]["holdback_retained"], 5)
        self.assert_invariants(snap)

        # Refund: buyer unaffected, retained=0 -> COMPLETED
        self.create_and_fund(
            "e_ref",
            [{"milestone_id": "m1", "amount": 1000}],
            window=50,
            holdback_bps=1000,
            warranty_window_seconds=100,
        )
        self.engine.submit_milestone("e_ref", "seller", "m1")
        self.engine.raise_dispute("e_ref", "buyer", "m1", "none")
        snap = self.engine.resolve_dispute("e_ref", "a1", "refund")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["refunded_total"], 1000)
        self.assertEqual(snap["holdback_retained"], 0)
        self.assertEqual(snap["dispute_history"][0]["holdback_retained"], 0)
        self.assert_invariants(snap)

    def test_v2_q2_cancel_milestone_and_mixed_terminal_transitions(self) -> None:
        # Case 1: all CANCELLED -> CANCELLED
        self.create_and_fund("e_all", [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}])
        with self.assertRaises(AuthorizationError):
            self.engine.cancel_milestone("e_all", "seller", "m1")
        with self.assertRaises(NotFoundError):
            self.engine.cancel_milestone("e_all", "buyer", "missing")
        s1 = self.engine.cancel_milestone("e_all", "buyer", "m1")
        self.assertEqual(s1["status"], "ACTIVE")
        self.assertEqual(s1["refunded_total"], 100)
        # v2 Q5: cancel_escrow still rejected once m1 is CANCELLED
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e_all", "buyer")
        s2 = self.engine.cancel_milestone("e_all", "buyer", "m2")
        self.assertEqual(s2["status"], "CANCELLED")
        self.assertEqual(s2["cancelled_at"], 100)
        self.assertEqual(s2["refunded_total"], 300)
        self.assert_invariants(s2)

        # Case 2 (v2 Q2): RELEASED (with holdback) + cancel_milestone(m2) -> WARRANTY
        self.create_and_fund(
            "e_warr",
            [{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 500}],
            window=20,
            holdback_bps=1000,
            warranty_window_seconds=80,
        )
        self.engine.submit_milestone("e_warr", "seller", "m1")
        self.engine.approve_milestone("e_warr", "buyer", "m1")  # hb=100
        self.clock.advance(10)  # t = 110
        snap = self.engine.cancel_milestone("e_warr", "buyer", "m2")
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["warranty_ends_at"], 190)
        self.assertEqual(snap["holdback_balance"], 100)
        self.assertEqual(snap["released_total"], 900)
        self.assertEqual(snap["refunded_total"], 500)
        self.assert_invariants(snap)

        # Case 3: RELEASED (no holdback) + cancel_milestone(m2) -> COMPLETED
        self.create_and_fund("e_comp", [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}])
        self.engine.submit_milestone("e_comp", "seller", "m1")
        self.engine.approve_milestone("e_comp", "buyer", "m1")
        snap = self.engine.cancel_milestone("e_comp", "buyer", "m2")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 110)
        self.assert_invariants(snap)

        # Case 4: REFUNDED + cancel_milestone(m2) -> COMPLETED
        self.create_and_fund("e_ref", [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}])
        self.engine.submit_milestone("e_ref", "seller", "m1")
        self.engine.raise_dispute("e_ref", "buyer", "m1", "bad")
        self.engine.resolve_dispute("e_ref", "a1", "refund")
        snap = self.engine.cancel_milestone("e_ref", "buyer", "m2")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assert_invariants(snap)

        # Case 5: cancel_milestone while other milestone is SUBMITTED
        self.create_and_fund("e_sub", [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}])
        self.engine.submit_milestone("e_sub", "seller", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_milestone("e_sub", "buyer", "m1")
        snap = self.engine.cancel_milestone("e_sub", "buyer", "m2")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["milestones"][1]["status"], "CANCELLED")
        self.assert_invariants(snap)

    def test_v2_q3_q4_q7_q8_arbiter_replacement(self) -> None:
        # Allowed in CREATED (Q8)
        self.engine.create_escrow(
            "e1", "buyer", "seller", "a1", [{"milestone_id": "m1", "amount": 1000}], 60,
            holdback_bps=1000, warranty_window_seconds=100, arbiter_cooling_off_seconds=50,
        )
        with self.assertRaises(AuthorizationError):
            self.engine.propose_arbiter("e1", "a1", "a2")
        for bad_arb in ("", "   ", "buyer", "seller", "a1"):
            with self.assertRaises(ValidationError):
                self.engine.propose_arbiter("e1", "buyer", bad_arb)

        snap = self.engine.propose_arbiter("e1", "buyer", "a2")
        self.assertEqual(
            snap["pending_arbiter_change"],
            {"new_arbiter": "a2", "proposed_by": "buyer", "proposed_at": 100, "effective_at": 150},
        )
        # Duplicate pending proposal raises ConflictError; ValidationError still precedes ConflictError
        with self.assertRaises(ValidationError):
            self.engine.propose_arbiter("e1", "seller", "buyer")
        with self.assertRaises(ConflictError):
            self.engine.propose_arbiter("e1", "seller", "a3")

        # Q7: cancel_arbiter_change allowed even at/after effective_at
        self.clock.advance(60)  # t = 160 >= 150
        self.assertEqual(self.engine.tick("e1")["released"], [])  # tick never auto-finalizes
        self.assertIsNotNone(self.engine.state("e1")["pending_arbiter_change"])
        with self.assertRaises(AuthorizationError):
            self.engine.cancel_arbiter_change("e1", "a1")
        snap = self.engine.cancel_arbiter_change("e1", "seller")
        self.assertIsNone(snap["pending_arbiter_change"])
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_arbiter_change("e1", "buyer")

        # Propose again in ACTIVE, enter DISPUTED -> Q3 freezes all three operations!
        self.engine.fund_escrow("e1", "buyer", 1000)
        self.engine.propose_arbiter("e1", "buyer", "a2")  # effective_at = 210
        self.engine.submit_milestone("e1", "seller", "m1")
        self.engine.raise_dispute("e1", "buyer", "m1", "hold everything")
        self.clock.advance(100)  # t = 260 >= 210
        with self.assertRaises(InvalidStateError):
            self.engine.propose_arbiter("e1", "buyer", "a3")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_arbiter_change("e1", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("e1", "seller")

        # Resolve with current arbiter a1 -> WARRANTY; now Q4 counterparty finalize works!
        snap = self.engine.resolve_dispute("e1", "a1", "release")
        self.assertEqual(snap["status"], "WARRANTY")
        # Q4: proposer (buyer), current arbiter (a1), new arbiter (a2), stranger all rejected
        for bad_fin in ("buyer", "a1", "a2", "stranger"):
            with self.assertRaises(AuthorizationError):
                self.engine.finalize_arbiter_change("e1", bad_fin)
        # Counterparty (seller) finalizes in WARRANTY (Q8)
        snap = self.engine.finalize_arbiter_change("e1", "seller")
        self.assertEqual(snap["arbiter"], "a2")
        self.assertIsNone(snap["pending_arbiter_change"])
        self.assertEqual(
            snap["arbiter_history"],
            [
                {
                    "previous_arbiter": "a1",
                    "new_arbiter": "a2",
                    "proposed_by": "buyer",
                    "finalized_by": "seller",
                    "proposed_at": 160,
                    "finalized_at": 260,
                }
            ],
        )

        # Sequential replacement back to former arbiter a1 (Q6)
        self.engine.propose_arbiter("e1", "seller", "a1")  # effective_at = 310
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("e1", "buyer")  # too early
        self.clock.advance(50)  # t = 310
        snap = self.engine.finalize_arbiter_change("e1", "buyer")
        self.assertEqual(snap["arbiter"], "a1")
        self.assertEqual(len(snap["arbiter_history"]), 2)

        # Holdback dispute uses current arbiter (a1) and rejects previous arbiter (a2)
        self.engine.raise_holdback_dispute("e1", "buyer", "issue")
        with self.assertRaises(AuthorizationError):
            self.engine.resolve_dispute("e1", "a2", "release")
        snap = self.engine.resolve_dispute("e1", "a1", "release")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assert_invariants(snap)

    def test_v2_idempotency_across_new_methods_and_defaults(self) -> None:
        c1 = self.engine.create_escrow(
            "e1", "buyer", "seller", "a1",
            [{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 1000}],
            60,
            idempotency_key="c1",
        )
        # Explicit defaults produce identical canonical fingerprint
        c2 = self.engine.create_escrow(
            "e1", "buyer", "seller", "a1",
            [{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 1000}],
            60,
            holdback_bps=0,
            warranty_window_seconds=0,
            arbiter_cooling_off_seconds=3600,
            idempotency_key="c1",
        )
        self.assertEqual(c1, c2)
        with self.assertRaises(ConflictError):
            self.engine.create_escrow(
                "e1", "buyer", "seller", "a1",
                [{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 1000}],
                60,
                holdback_bps=100,
                warranty_window_seconds=60,
                idempotency_key="c1",
            )

        self.engine.fund_escrow("e1", "buyer", 2000)
        p1 = self.engine.propose_arbiter("e1", "buyer", "a2", idempotency_key="p1")
        self.assertEqual(self.engine.propose_arbiter("e1", "buyer", "a2", idempotency_key="p1"), p1)
        with self.assertRaises(ConflictError):
            self.engine.propose_arbiter("e1", "buyer", "a3", idempotency_key="p1")

        # Failed finalize does not consume key
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("e1", "seller", idempotency_key="fin1")
        self.clock.advance(3600)
        fin = self.engine.finalize_arbiter_change("e1", "seller", idempotency_key="fin1")
        self.assertEqual(fin["arbiter"], "a2")

        cm = self.engine.cancel_milestone("e1", "buyer", "m1", idempotency_key="cm1")
        self.assertEqual(self.engine.cancel_milestone("e1", "buyer", "m1", idempotency_key="cm1"), cm)
        self.engine.cancel_milestone("e1", "buyer", "m2")
        self.assertEqual(self.engine.state("e1")["status"], "CANCELLED")
        # Replays still return cached snapshots after terminal status
        self.assertEqual(self.engine.cancel_milestone("e1", "buyer", "m1", idempotency_key="cm1"), cm)
        self.assertEqual(self.engine.finalize_arbiter_change("e1", "seller", idempotency_key="fin1"), fin)
        with self.assertRaises(InvalidStateError):
            self.engine.propose_arbiter("e1", "buyer", "a3")

        # Remaining new methods: cancel_arbiter_change, raise_holdback_dispute, release_holdback
        self.create_and_fund(
            "e_hb",
            [{"milestone_id": "m1", "amount": 1000}],
            window=10,
            holdback_bps=1000,
            warranty_window_seconds=100,
        )
        self.engine.propose_arbiter("e_hb", "buyer", "a2")
        ca = self.engine.cancel_arbiter_change("e_hb", "seller", idempotency_key="ca1")
        self.assertEqual(self.engine.cancel_arbiter_change("e_hb", "seller", idempotency_key="ca1"), ca)
        with self.assertRaises(ConflictError):
            self.engine.cancel_arbiter_change("e_hb", "buyer", idempotency_key="ca1")
        self.engine.submit_milestone("e_hb", "seller", "m1")
        self.engine.approve_milestone("e_hb", "buyer", "m1")
        rh = self.engine.release_holdback("e_hb", "buyer", idempotency_key="rh1")
        self.assertEqual(self.engine.release_holdback("e_hb", "buyer", idempotency_key="rh1"), rh)
        with self.assertRaises(ConflictError):
            self.engine.cancel_escrow("e_hb", "buyer", idempotency_key="rh1")

        self.create_and_fund(
            "e_hd",
            [{"milestone_id": "m1", "amount": 1000}],
            window=10,
            holdback_bps=1000,
            warranty_window_seconds=100,
        )
        self.engine.submit_milestone("e_hd", "seller", "m1")
        self.engine.approve_milestone("e_hd", "buyer", "m1")
        hd = self.engine.raise_holdback_dispute("e_hd", "buyer", "defect", idempotency_key="hd1")
        self.assertEqual(
            self.engine.raise_holdback_dispute("e_hd", "buyer", "defect", idempotency_key="hd1"), hd
        )
        with self.assertRaises(ConflictError):
            self.engine.raise_holdback_dispute("e_hd", "buyer", "other", idempotency_key="hd1")

    def test_v1_regressions_deadline_pause_and_freeze(self) -> None:
        self.create_and_fund(
            "e1",
            [
                {"milestone_id": "m1", "amount": 100},
                {"milestone_id": "m2", "amount": 100},
                {"milestone_id": "m3", "amount": 100},
            ],
            window=100,
        )
        self.engine.submit_milestone("e1", "seller", "m3")  # deadline 200
        self.clock.advance(10)  # t = 110
        self.engine.submit_milestone("e1", "seller", "m2")  # deadline 210
        self.clock.advance(10)  # t = 120
        self.engine.submit_milestone("e1", "seller", "m1")  # deadline 220
        self.clock.advance(80)  # t = 200
        # v1 Q3: m3 is at deadline -> raise_dispute rejected
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m3", "late")
        self.engine.raise_dispute("e1", "buyer", "m1", "on time")
        # v1 Q11: whole-escrow freeze while DISPUTED
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m2", "second")
        self.clock.advance(150)  # t = 350
        snap = self.engine.resolve_dispute("e1", "a1", "split", seller_share_bps=5000)
        ms = {m["milestone_id"]: m for m in snap["milestones"]}
        # v1 Q4: m2 shifted (210 + 150 = 360); m3 unchanged (200)
        self.assertEqual(ms["m2"]["review_deadline"], 360)
        self.assertEqual(ms["m3"]["review_deadline"], 200)
        res = self.engine.tick("e1")
        self.assertEqual(
            res["released"],
            [{"escrow_id": "e1", "milestone_id": "m3", "amount": 100, "holdback_retained": 0}],
        )
        self.assert_invariants(self.engine.state("e1"))


if __name__ == "__main__":
    unittest.main()
