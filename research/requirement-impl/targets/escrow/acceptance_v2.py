"""Acceptance test suite for the Escrow & Milestone Settlement Engine (v2)."""

from __future__ import annotations

import importlib.util
import os
import sys
import unittest
from pathlib import Path
from typing import Any


def _load_service_module() -> Any:
    raw = os.environ.get("SERVICE_MODULE_PATH")
    path = Path(raw).resolve() if raw else Path(__file__).resolve().with_name("reference_v2.py")
    spec = importlib.util.spec_from_file_location("escrow_service_v2_under_test", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load module from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


MOD = _load_service_module()


class FakeClock:
    def __init__(self, start: int = 0) -> None:
        self.now = start

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        assert seconds >= 0
        self.now += seconds


class EscrowV2AcceptanceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(100)
        self.engine = MOD.EscrowEngine(self.clock)

    def _make_escrow(
        self,
        escrow_id: str = "e1",
        milestones: list[dict[str, Any]] | None = None,
        review_window: int = 60,
        holdback_bps: int = 0,
        warranty_window: int = 0,
        cooling_off: int = 100,
        fund: bool = True,
    ) -> dict[str, Any]:
        if milestones is None:
            milestones = [{"milestone_id": "m1", "amount": 1000}]
        snap = self.engine.create_escrow(
            escrow_id=escrow_id,
            buyer="buyer_1",
            seller="seller_1",
            arbiter="arbiter_1",
            milestones=milestones,
            review_window_seconds=review_window,
            holdback_bps=holdback_bps,
            warranty_window_seconds=warranty_window,
            arbiter_cooling_off_seconds=cooling_off,
        )
        if fund:
            snap = self.engine.fund_escrow(escrow_id, "buyer_1", sum(m["amount"] for m in milestones))
        return snap

    def _assert_invariants(self, snap: dict[str, Any]) -> None:
        self.assertEqual(
            snap["released_total"] + snap["refunded_total"] + snap["held_balance"],
            snap["funded_amount"],
        )
        self.assertGreaterEqual(snap["holdback_balance"], 0)
        self.assertLessEqual(snap["holdback_balance"], snap["held_balance"])
        self.assertEqual(
            snap["holdback_retained"] - snap["holdback_released"] - snap["holdback_refunded"],
            snap["holdback_balance"],
        )

    def _milestone(self, snap: dict[str, Any], milestone_id: str) -> dict[str, Any]:
        for ms in snap["milestones"]:
            if ms["milestone_id"] == milestone_id:
                return ms
        raise AssertionError(f"milestone {milestone_id} not found")

    def test_v2_regression_01(self) -> None:
        # Default v1-compatible create_escrow bypasses holdback and WARRANTY.
        self.engine.create_escrow(
            "e_legacy",
            "buyer_1",
            "seller_1",
            "arbiter_1",
            [{"milestone_id": "m1", "amount": 400}, {"milestone_id": "m2", "amount": 600}],
            60,
        )
        self.engine.fund_escrow("e_legacy", "buyer_1", 1000)
        self.engine.submit_milestone("e_legacy", "seller_1", "m1")
        s1 = self.engine.approve_milestone("e_legacy", "buyer_1", "m1")
        self.assertEqual(s1["released_total"], 400)
        self.assertEqual(s1["holdback_balance"], 0)
        self.engine.submit_milestone("e_legacy", "seller_1", "m2")
        self.clock.advance(60)
        tick_res = self.engine.tick("e_legacy")
        self.assertEqual(
            tick_res["released"],
            [{"escrow_id": "e_legacy", "milestone_id": "m2", "amount": 600, "holdback_retained": 0}],
        )
        self.assertEqual(tick_res["holdback_releases"], [])
        st = self.engine.state("e_legacy")
        self.assertEqual(st["status"], "COMPLETED")
        self.assertIsNone(st["warranty_ends_at"])
        self._assert_invariants(st)

    def test_v2_regression_02(self) -> None:
        self._make_escrow(
            milestones=[
                {"milestone_id": "m1", "amount": 1000},
                {"milestone_id": "m2", "amount": 500},
                {"milestone_id": "m3", "amount": 500},
            ],
            holdback_bps=1500,
            warranty_window=200,
        )
        self._assert_invariants(self.engine.submit_milestone("e1", "seller_1", "m1"))
        self._assert_invariants(self.engine.approve_milestone("e1", "buyer_1", "m1"))
        self._assert_invariants(self.engine.cancel_milestone("e1", "buyer_1", "m2"))
        self._assert_invariants(self.engine.submit_milestone("e1", "seller_1", "m3"))
        self._assert_invariants(self.engine.approve_milestone("e1", "buyer_1", "m3"))
        self.assertEqual(self.engine.state("e1")["status"], "WARRANTY")
        self._assert_invariants(self.engine.raise_holdback_dispute("e1", "buyer_1", "late defect"))
        final = self.engine.resolve_dispute("e1", "arbiter_1", "split", seller_share_bps=5000)
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["held_balance"], 0)
        self._assert_invariants(final)

    def test_v2_regression_03(self) -> None:
        self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 600}, {"milestone_id": "m2", "amount": 400}],
            review_window=50,
            holdback_bps=1000,
            warranty_window=100,
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.raise_dispute("e1", "buyer_1", "m1", "defect")
        self.clock.advance(200)
        self.assertEqual(self.engine.tick("e1")["released"], [])
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.cancel_milestone("e1", "buyer_1", "m2")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.submit_milestone("e1", "seller_1", "m2")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.release_holdback("e1", "buyer_1")

    def test_v2_regression_04(self) -> None:
        self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 500}, {"milestone_id": "m2", "amount": 500}],
            review_window=100,
            holdback_bps=1000,
            warranty_window=200,
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")  # t=100
        self.clock.advance(20)
        self.engine.submit_milestone("e1", "seller_1", "m2")  # t=120, deadline=220
        self.clock.advance(30)
        self.engine.raise_dispute("e1", "buyer_1", "m1", "issue")  # t=150
        self.clock.advance(100)  # t=250
        self.engine.resolve_dispute("e1", "arbiter_1", "refund")
        self.assertEqual(self.engine.tick("e1")["released"], [])
        self.assertEqual(self._milestone(self.engine.state("e1"), "m2")["review_deadline"], 320)

    def test_v2_regression_05(self) -> None:
        self._make_escrow(escrow_id="e1", holdback_bps=1000, warranty_window=50)
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.approve_milestone("e1", "buyer_1", "m1")
        self.engine.release_holdback("e1", "buyer_1")
        self.assertEqual(self.engine.state("e1")["status"], "COMPLETED")
        for fn in (
            lambda: self.engine.cancel_milestone("e1", "buyer_1", "m1"),
            lambda: self.engine.release_holdback("e1", "buyer_1"),
            lambda: self.engine.raise_holdback_dispute("e1", "buyer_1", "late"),
            lambda: self.engine.propose_arbiter("e1", "buyer_1", "arbiter_2"),
            lambda: self.engine.cancel_arbiter_change("e1", "buyer_1"),
            lambda: self.engine.finalize_arbiter_change("e1", "seller_1"),
        ):
            with self.assertRaises(MOD.InvalidStateError):
                fn()

        self._make_escrow(escrow_id="e2", holdback_bps=1000, warranty_window=50)
        self.engine.cancel_milestone("e2", "buyer_1", "m1")
        self.assertEqual(self.engine.state("e2")["status"], "CANCELLED")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.propose_arbiter("e2", "buyer_1", "arbiter_2")

    def test_v2_regression_06(self) -> None:
        self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 500}],
            holdback_bps=1000,
            warranty_window=100,
        )
        c1 = self.engine.cancel_milestone("e1", "buyer_1", "m2", idempotency_key="cm1")
        c2 = self.engine.cancel_milestone("e1", "buyer_1", "m2", idempotency_key="cm1")
        self.assertEqual(c1, c2)
        with self.assertRaises(MOD.ConflictError):
            self.engine.cancel_milestone("e1", "buyer_1", "m1", idempotency_key="cm1")

        p1 = self.engine.propose_arbiter("e1", "buyer_1", "arbiter_2", idempotency_key="pa1")
        p2 = self.engine.propose_arbiter("e1", "buyer_1", "arbiter_2", idempotency_key="pa1")
        self.assertEqual(p1, p2)
        with self.assertRaises(MOD.ConflictError):
            self.engine.propose_arbiter("e1", "buyer_1", "arbiter_3", idempotency_key="pa1")

        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.approve_milestone("e1", "buyer_1", "m1")
        r1 = self.engine.release_holdback("e1", "buyer_1", idempotency_key="rh1")
        r2 = self.engine.release_holdback("e1", "buyer_1", idempotency_key="rh1")
        self.assertEqual(r1, r2)
        # Replay cancel_milestone even after COMPLETED.
        self.assertEqual(
            self.engine.cancel_milestone("e1", "buyer_1", "m2", idempotency_key="cm1")["status"], "ACTIVE"
        )

    def test_v2_regression_07(self) -> None:
        self._make_escrow(escrow_id="e1", milestones=[{"milestone_id": "m1", "amount": 101}], holdback_bps=0)
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.raise_dispute("e1", "buyer_1", "m1", "odd split")
        s1 = self.engine.resolve_dispute("e1", "arbiter_1", "split", seller_share_bps=5000)
        self.assertEqual(s1["released_total"], 50)
        self.assertEqual(s1["refunded_total"], 51)

        # Holdback pool of 101 cents split 50/50 -> seller gets 50, buyer gets 51.
        self._make_escrow(
            escrow_id="e2",
            milestones=[{"milestone_id": "m1", "amount": 1010}],
            holdback_bps=1000,
            warranty_window=100,
        )
        self.engine.submit_milestone("e2", "seller_1", "m1")
        self.engine.approve_milestone("e2", "buyer_1", "m1")
        self.assertEqual(self.engine.state("e2")["holdback_balance"], 101)
        self.engine.raise_holdback_dispute("e2", "buyer_1", "warranty odd split")
        s2 = self.engine.resolve_dispute("e2", "arbiter_1", "split", seller_share_bps=5000)
        self.assertEqual(s2["holdback_released"], 50)
        self.assertEqual(s2["holdback_refunded"], 51)
        self.assertEqual(s2["released_total"], 909 + 50)
        self.assertEqual(s2["refunded_total"], 51)
        self._assert_invariants(s2)

    def test_v2_regression_08(self) -> None:
        self._make_escrow(
            escrow_id="e1",
            milestones=[{"milestone_id": "m1", "amount": 400}, {"milestone_id": "m2", "amount": 600}],
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.cancel_escrow("e1", "buyer_1")

        # Partial cancellation of m2 followed by whole-escrow cancellation refunds only m1.
        self._make_escrow(
            escrow_id="e2",
            milestones=[{"milestone_id": "m1", "amount": 400}, {"milestone_id": "m2", "amount": 600}],
        )
        self.engine.cancel_milestone("e2", "buyer_1", "m2")
        cancelled = self.engine.cancel_escrow("e2", "buyer_1")
        self.assertEqual(cancelled["status"], "CANCELLED")
        self.assertEqual(cancelled["refunded_total"], 1000)
        self.assertEqual(cancelled["held_balance"], 0)
        self._assert_invariants(cancelled)

    def test_v2_explicit_01(self) -> None:
        with self.assertRaises(MOD.ValidationError):
            self._make_escrow(escrow_id="b1", holdback_bps=-1, warranty_window=0)
        with self.assertRaises(MOD.ValidationError):
            self._make_escrow(escrow_id="b2", holdback_bps=5001, warranty_window=10)
        with self.assertRaises(MOD.ValidationError):
            self._make_escrow(escrow_id="b3", holdback_bps=1000, warranty_window=0)
        with self.assertRaises(MOD.ValidationError):
            self._make_escrow(escrow_id="b4", holdback_bps=0, warranty_window=10)
        with self.assertRaises(MOD.ValidationError):
            self._make_escrow(escrow_id="b5", holdback_bps=True, warranty_window=10)
        with self.assertRaises(MOD.ValidationError):
            self._make_escrow(escrow_id="b6", cooling_off=0)

        self._make_escrow(
            escrow_id="ok",
            milestones=[{"milestone_id": "m1", "amount": 105}],
            holdback_bps=1000,
            warranty_window=200,
        )
        self.engine.submit_milestone("ok", "seller_1", "m1")
        snap = self.engine.approve_milestone("ok", "buyer_1", "m1")
        self.assertEqual(snap["released_total"], 95)
        self.assertEqual(snap["holdback_retained"], 10)
        self.assertEqual(snap["holdback_balance"], 10)
        self.assertEqual(snap["held_balance"], 10)
        self.assertEqual(self._milestone(snap, "m1")["holdback_retained"], 10)
        self._assert_invariants(snap)

    def test_v2_explicit_02(self) -> None:
        self._make_escrow(holdback_bps=1000, warranty_window=300)
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.clock.advance(25)
        snap = self.engine.approve_milestone("e1", "buyer_1", "m1")
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["warranty_ends_at"], 425)
        self.assertEqual(snap["holdback_balance"], 100)

        self.clock.advance(299)  # t=424
        t1 = self.engine.tick("e1")
        self.assertEqual(t1["holdback_releases"], [])
        self.assertEqual(self.engine.state("e1")["status"], "WARRANTY")

        self.clock.advance(1)  # t=425
        t2 = self.engine.tick("e1")
        self.assertEqual(t2["holdback_releases"], [{"escrow_id": "e1", "amount": 100}])
        st = self.engine.state("e1")
        self.assertEqual(st["status"], "COMPLETED")
        self.assertEqual(st["released_total"], 1000)
        self.assertEqual(st["holdback_balance"], 0)
        self.assertEqual(st["held_balance"], 0)
        self.assertEqual(self.engine.tick("e1")["holdback_releases"], [])
        self._assert_invariants(st)

    def test_v2_explicit_03(self) -> None:
        self._make_escrow(holdback_bps=2000, warranty_window=500)
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.release_holdback("e1", "buyer_1")
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.approve_milestone("e1", "buyer_1", "m1")
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.release_holdback("e1", "seller_1")
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.release_holdback("e1", "arbiter_1")
        self.clock.advance(10)
        done = self.engine.release_holdback("e1", "buyer_1")
        self.assertEqual(done["status"], "COMPLETED")
        self.assertEqual(done["released_total"], 1000)
        self.assertEqual(done["holdback_released"], 200)
        self.assertEqual(done["holdback_balance"], 0)
        self.assertEqual(done["completed_at"], 110)
        self._assert_invariants(done)

    def test_v2_explicit_04(self) -> None:
        self._make_escrow(escrow_id="e1", holdback_bps=1000, warranty_window=200)
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.approve_milestone("e1", "buyer_1", "m1")
        self.clock.advance(199)
        d = self.engine.raise_holdback_dispute("e1", "buyer_1", "latent bug")
        self.assertEqual(d["status"], "DISPUTED")
        self.assertEqual(d["active_dispute"]["kind"], "holdback")
        self.assertIsNone(d["active_dispute"]["milestone_id"])
        self.clock.advance(500)
        self.assertEqual(self.engine.tick("e1")["holdback_releases"], [])
        resolved = self.engine.resolve_dispute("e1", "arbiter_1", "release")
        self.assertEqual(resolved["status"], "COMPLETED")
        self.assertEqual(resolved["released_total"], 1000)
        self.assertEqual(resolved["holdback_balance"], 0)
        self.assertEqual(resolved["dispute_history"][0]["kind"], "holdback")
        self.assertEqual(resolved["dispute_history"][0]["holdback_retained"], 0)
        self._assert_invariants(resolved)

        # Holdback dispute at or after warranty_ends_at is rejected.
        self._make_escrow(escrow_id="e2", holdback_bps=1000, warranty_window=100)
        self.engine.submit_milestone("e2", "seller_1", "m1")
        self.engine.approve_milestone("e2", "buyer_1", "m1")
        self.clock.advance(100)
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.raise_holdback_dispute("e2", "buyer_1", "expired")
        self.assertEqual(self.engine.tick("e2")["holdback_releases"], [{"escrow_id": "e2", "amount": 100}])

    def test_v2_explicit_05(self) -> None:
        self._make_escrow(
            escrow_id="e1",
            milestones=[
                {"milestone_id": "m1", "amount": 400},
                {"milestone_id": "m2", "amount": 600},
            ],
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.cancel_milestone("e1", "seller_1", "m2")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.cancel_milestone("e1", "buyer_1", "m1")
        with self.assertRaises(MOD.NotFoundError):
            self.engine.cancel_milestone("e1", "buyer_1", "missing")

        snap = self.engine.cancel_milestone("e1", "buyer_1", "m2")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(self._milestone(snap, "m2")["status"], "CANCELLED")
        self.assertEqual(self._milestone(snap, "m2")["refunded_amount"], 600)
        self.assertEqual(snap["refunded_total"], 600)
        self.assertEqual(snap["held_balance"], 400)
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.cancel_milestone("e1", "buyer_1", "m2")
        self._assert_invariants(snap)

        # Cancelling every milestone transitions escrow to CANCELLED.
        self._make_escrow(
            escrow_id="e2",
            milestones=[{"milestone_id": "m1", "amount": 200}, {"milestone_id": "m2", "amount": 300}],
            holdback_bps=1000,
            warranty_window=100,
        )
        self.engine.cancel_milestone("e2", "buyer_1", "m1")
        all_cancelled = self.engine.cancel_milestone("e2", "buyer_1", "m2")
        self.assertEqual(all_cancelled["status"], "CANCELLED")
        self.assertEqual(all_cancelled["refunded_total"], 500)
        self.assertEqual(all_cancelled["holdback_balance"], 0)
        self.assertIsNotNone(all_cancelled["cancelled_at"])
        self._assert_invariants(all_cancelled)

    def test_v2_explicit_06(self) -> None:
        self._make_escrow(cooling_off=100)
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.propose_arbiter("e1", "arbiter_1", "arbiter_2")
        with self.assertRaises(MOD.ValidationError):
            self.engine.propose_arbiter("e1", "buyer_1", "buyer_1")
        with self.assertRaises(MOD.ValidationError):
            self.engine.propose_arbiter("e1", "buyer_1", "seller_1")
        with self.assertRaises(MOD.ValidationError):
            self.engine.propose_arbiter("e1", "buyer_1", "arbiter_1")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.cancel_arbiter_change("e1", "buyer_1")

        p = self.engine.propose_arbiter("e1", "buyer_1", "arbiter_2")
        self.assertEqual(
            p["pending_arbiter_change"],
            {"new_arbiter": "arbiter_2", "proposed_by": "buyer_1", "proposed_at": 100, "effective_at": 200},
        )
        with self.assertRaises(MOD.ConflictError):
            self.engine.propose_arbiter("e1", "seller_1", "arbiter_3")
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.cancel_arbiter_change("e1", "arbiter_1")

        cleared = self.engine.cancel_arbiter_change("e1", "seller_1")
        self.assertIsNone(cleared["pending_arbiter_change"])
        reproposed = self.engine.propose_arbiter("e1", "seller_1", "arbiter_3")
        self.assertEqual(reproposed["pending_arbiter_change"]["new_arbiter"], "arbiter_3")

    def test_v2_explicit_07(self) -> None:
        self._make_escrow(cooling_off=120)
        self.engine.propose_arbiter("e1", "buyer_1", "arbiter_2")
        self.clock.advance(119)
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.finalize_arbiter_change("e1", "seller_1")
        self.clock.advance(1)
        self.engine.tick("e1")
        self.assertEqual(self.engine.state("e1")["arbiter"], "arbiter_1")

        done = self.engine.finalize_arbiter_change("e1", "seller_1")
        self.assertEqual(done["arbiter"], "arbiter_2")
        self.assertIsNone(done["pending_arbiter_change"])
        self.assertEqual(len(done["arbiter_history"]), 1)
        self.assertEqual(done["arbiter_history"][0]["previous_arbiter"], "arbiter_1")
        self.assertEqual(done["arbiter_history"][0]["new_arbiter"], "arbiter_2")
        self.assertEqual(done["arbiter_history"][0]["finalized_by"], "seller_1")

        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.raise_dispute("e1", "buyer_1", "m1", "test")
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.resolve_dispute("e1", "arbiter_1", "release")
        resolved = self.engine.resolve_dispute("e1", "arbiter_2", "refund")
        self.assertEqual(resolved["status"], "COMPLETED")
        self.assertEqual(resolved["refunded_total"], 1000)

    def test_v2_explicit_08(self) -> None:
        self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 500}],
            holdback_bps=1000,
            warranty_window=200,
            cooling_off=50,
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self._assert_invariants(self.engine.approve_milestone("e1", "buyer_1", "m1"))
        self._assert_invariants(self.engine.cancel_milestone("e1", "buyer_1", "m2"))
        self.assertEqual(self.engine.state("e1")["status"], "WARRANTY")
        self.engine.propose_arbiter("e1", "buyer_1", "arbiter_2")
        self.clock.advance(50)
        self.engine.finalize_arbiter_change("e1", "seller_1")
        self.engine.raise_holdback_dispute("e1", "buyer_1", "warranty issue")
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.resolve_dispute("e1", "arbiter_1", "release")
        final = self.engine.resolve_dispute("e1", "arbiter_2", "split", seller_share_bps=4000)
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["released_total"], 940)
        self.assertEqual(final["refunded_total"], 560)
        self.assertEqual(final["held_balance"], 0)
        self._assert_invariants(final)

    def test_v2_decision_V2_D1_a(self) -> None:
        self._make_escrow(milestones=[{"milestone_id": "m1", "amount": 1000}], holdback_bps=1000, warranty_window=200)
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.raise_dispute("e1", "buyer_1", "m1", "quality review")
        snap = self.engine.resolve_dispute("e1", "arbiter_1", "release")
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["released_total"], 900)
        self.assertEqual(snap["holdback_balance"], 100)
        self.assertEqual(self._milestone(snap, "m1")["holdback_retained"], 100)
        self._assert_invariants(snap)

    def test_v2_decision_V2_D1_b(self) -> None:
        self._make_escrow(milestones=[{"milestone_id": "m1", "amount": 1000}], holdback_bps=1000, warranty_window=200)
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.raise_dispute("e1", "buyer_1", "m1", "partial delivery")
        snap = self.engine.resolve_dispute("e1", "arbiter_1", "split", seller_share_bps=6000)
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["released_total"], 540)
        self.assertEqual(snap["refunded_total"], 400)
        self.assertEqual(snap["holdback_balance"], 60)
        self.assertEqual(self._milestone(snap, "m1")["holdback_retained"], 60)
        self._assert_invariants(snap)

    def test_v2_decision_V2_D2_a(self) -> None:
        self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 1000}],
            holdback_bps=1000,
            warranty_window=300,
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.approve_milestone("e1", "buyer_1", "m1")
        snap = self.engine.cancel_milestone("e1", "buyer_1", "m2")
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["warranty_ends_at"], 400)
        self.assertEqual(snap["released_total"], 900)
        self.assertEqual(snap["refunded_total"], 1000)
        self.assertEqual(snap["holdback_balance"], 100)
        self._assert_invariants(snap)

    def test_v2_decision_V2_D2_b(self) -> None:
        self._make_escrow(
            milestones=[
                {"milestone_id": "m1", "amount": 1000},
                {"milestone_id": "m2", "amount": 500},
                {"milestone_id": "m3", "amount": 500},
            ],
            holdback_bps=1000,
            warranty_window=300,
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.approve_milestone("e1", "buyer_1", "m1")
        self.clock.advance(50)
        s1 = self.engine.cancel_milestone("e1", "buyer_1", "m2")
        self.assertEqual(s1["status"], "ACTIVE")
        self.assertIsNone(s1["warranty_ends_at"])
        self.clock.advance(150)  # t=300
        s2 = self.engine.cancel_milestone("e1", "buyer_1", "m3")
        self.assertEqual(s2["status"], "WARRANTY")
        self.assertEqual(s2["warranty_ends_at"], 600)
        self.assertEqual(s2["holdback_balance"], 100)
        self.clock.advance(299)  # t=599
        self.assertEqual(self.engine.tick("e1")["holdback_releases"], [])
        self.clock.advance(1)  # t=600
        self.assertEqual(self.engine.tick("e1")["holdback_releases"], [{"escrow_id": "e1", "amount": 100}])

    def test_v2_decision_V2_D3_a(self) -> None:
        self._make_escrow(cooling_off=100)
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.raise_dispute("e1", "buyer_1", "m1", "disputed")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.propose_arbiter("e1", "buyer_1", "arbiter_2")
        st = self.engine.state("e1")
        self.assertEqual(st["arbiter"], "arbiter_1")
        self.assertIsNone(st["pending_arbiter_change"])

    def test_v2_decision_V2_D3_b(self) -> None:
        self._make_escrow(cooling_off=100)
        self.engine.propose_arbiter("e1", "buyer_1", "arbiter_2")
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.clock.advance(50)
        self.engine.raise_dispute("e1", "buyer_1", "m1", "freeze arbiter")
        self.clock.advance(100)  # Past effective_at=200 while still DISPUTED.
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.finalize_arbiter_change("e1", "seller_1")
        self.assertEqual(self.engine.state("e1")["arbiter"], "arbiter_1")
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.resolve_dispute("e1", "arbiter_2", "refund")

    def test_v2_decision_V2_D4_a(self) -> None:
        self._make_escrow(cooling_off=100)
        self.engine.propose_arbiter("e1", "buyer_1", "arbiter_2")
        self.clock.advance(100)
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.finalize_arbiter_change("e1", "buyer_1")
        self.assertEqual(self.engine.state("e1")["arbiter"], "arbiter_1")
        self.assertIsNotNone(self.engine.state("e1")["pending_arbiter_change"])
        done = self.engine.finalize_arbiter_change("e1", "seller_1")
        self.assertEqual(done["arbiter"], "arbiter_2")

    def test_v2_decision_V2_D4_b(self) -> None:
        self._make_escrow(cooling_off=100)
        self.engine.propose_arbiter("e1", "seller_1", "arbiter_3")
        self.clock.advance(150)
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.finalize_arbiter_change("e1", "seller_1")
        self.assertEqual(self.engine.state("e1")["arbiter"], "arbiter_1")
        self.assertIsNotNone(self.engine.state("e1")["pending_arbiter_change"])
        done = self.engine.finalize_arbiter_change("e1", "buyer_1")
        self.assertEqual(done["arbiter"], "arbiter_3")


if __name__ == "__main__":
    unittest.main()
