"""Acceptance test suite for the Escrow & Milestone Settlement Engine (v1)."""

from __future__ import annotations

import importlib.util
import os
import sys
import unittest
from pathlib import Path
from typing import Any


def _load_service_module() -> Any:
    raw = os.environ.get("SERVICE_MODULE_PATH")
    path = Path(raw).resolve() if raw else Path(__file__).resolve().with_name("reference_v1.py")
    spec = importlib.util.spec_from_file_location("escrow_service_v1_under_test", path)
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


class EscrowV1AcceptanceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(100)
        self.engine = MOD.EscrowEngine(self.clock)

    def _make_escrow(
        self,
        escrow_id: str = "e1",
        milestones: list[dict[str, Any]] | None = None,
        review_window: int = 60,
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
        )
        if fund:
            total = sum(m["amount"] for m in milestones)
            snap = self.engine.fund_escrow(escrow_id, "buyer_1", total)
        return snap

    def _assert_conservation(self, snap: dict[str, Any]) -> None:
        self.assertEqual(
            snap["released_total"] + snap["refunded_total"] + snap["held_balance"],
            snap["funded_amount"],
        )

    def _milestone(self, snap: dict[str, Any], milestone_id: str) -> dict[str, Any]:
        for ms in snap["milestones"]:
            if ms["milestone_id"] == milestone_id:
                return ms
        raise AssertionError(f"milestone {milestone_id} not found")

    def test_v1_explicit_01(self) -> None:
        created = self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 400}, {"milestone_id": "m2", "amount": 600}],
            review_window=120,
            fund=False,
        )
        self.assertEqual(created["status"], "CREATED")
        self.assertEqual(created["total_amount"], 1000)
        self.assertEqual(created["funded_amount"], 0)
        self.assertEqual(created["held_balance"], 0)
        self.assertEqual(created["created_at"], 100)
        self.assertIsNone(created["funded_at"])
        self._assert_conservation(created)

        with self.assertRaises(MOD.ValidationError):
            self.engine.fund_escrow("e1", "buyer_1", 999)
        with self.assertRaises(MOD.ValidationError):
            self.engine.fund_escrow("e1", "buyer_1", 1001)
        with self.assertRaises(MOD.ValidationError):
            self.engine.fund_escrow("e1", "buyer_1", True)
        with self.assertRaises(MOD.ConflictError):
            self.engine.create_escrow("e1", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}], 60)
        with self.assertRaises(MOD.ValidationError):
            self.engine.create_escrow("e_bad1", "b", "s", "a", [], 60)
        with self.assertRaises(MOD.ValidationError):
            self.engine.create_escrow("e_bad2", "b", "b", "a", [{"milestone_id": "m1", "amount": 100}], 60)
        with self.assertRaises(MOD.ValidationError):
            self.engine.create_escrow("e_bad3", "b", "s", "a", [{"milestone_id": "m1", "amount": 0}], 60)
        with self.assertRaises(MOD.ValidationError):
            self.engine.create_escrow("e_bad4", "b", "s", "a", [{"milestone_id": "m1", "amount": 100.0}], 60)
        with self.assertRaises(MOD.ValidationError):
            self.engine.create_escrow("e_bad5", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}], 0)
        with self.assertRaises(MOD.ConflictError):
            self.engine.create_escrow(
                "e_bad6",
                "b",
                "s",
                "a",
                [{"milestone_id": "dup", "amount": 50}, {"milestone_id": "dup", "amount": 50}],
                60,
            )

        self.clock.advance(15)
        funded = self.engine.fund_escrow("e1", "buyer_1", 1000)
        self.assertEqual(funded["status"], "ACTIVE")
        self.assertEqual(funded["funded_amount"], 1000)
        self.assertEqual(funded["held_balance"], 1000)
        self.assertEqual(funded["funded_at"], 115)
        self._assert_conservation(funded)

    def test_v1_explicit_02(self) -> None:
        self._make_escrow(fund=False)
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.fund_escrow("e1", "seller_1", 1000)
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.fund_escrow("e1", "arbiter_1", 1000)
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.cancel_escrow("e1", "seller_1")
        self.engine.fund_escrow("e1", "buyer_1", 1000)

        with self.assertRaises(MOD.AuthorizationError):
            self.engine.submit_milestone("e1", "buyer_1", "m1")
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.submit_milestone("e1", "outsider", "m1")
        self.engine.submit_milestone("e1", "seller_1", "m1")

        with self.assertRaises(MOD.AuthorizationError):
            self.engine.approve_milestone("e1", "seller_1", "m1")
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.approve_milestone("e1", "arbiter_1", "m1")
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.raise_dispute("e1", "arbiter_1", "m1", "no")
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.raise_dispute("e1", "outsider", "m1", "no")

        self.engine.raise_dispute("e1", "buyer_1", "m1", "quality issue")
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.resolve_dispute("e1", "buyer_1", "refund")
        with self.assertRaises(MOD.AuthorizationError):
            self.engine.resolve_dispute("e1", "seller_1", "release")
        self.assertEqual(self.engine.state("e1")["status"], "DISPUTED")

    def test_v1_explicit_03(self) -> None:
        self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 300}, {"milestone_id": "m2", "amount": 700}]
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.clock.advance(10)
        s1 = self.engine.approve_milestone("e1", "buyer_1", "m1")
        self.assertEqual(s1["status"], "ACTIVE")
        self.assertEqual(s1["released_total"], 300)
        self.assertEqual(s1["held_balance"], 700)
        self.assertEqual(self._milestone(s1, "m1")["status"], "RELEASED")
        self.assertEqual(self._milestone(s1, "m2")["status"], "PENDING")
        self._assert_conservation(s1)

        self.engine.submit_milestone("e1", "seller_1", "m2")
        self.clock.advance(5)
        s2 = self.engine.approve_milestone("e1", "buyer_1", "m2")
        self.assertEqual(s2["status"], "COMPLETED")
        self.assertEqual(s2["released_total"], 1000)
        self.assertEqual(s2["refunded_total"], 0)
        self.assertEqual(s2["held_balance"], 0)
        self.assertEqual(s2["completed_at"], 115)
        self._assert_conservation(s2)

        with self.assertRaises(MOD.InvalidStateError):
            self.engine.submit_milestone("e1", "seller_1", "m1")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.approve_milestone("e1", "buyer_1", "m2")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.cancel_escrow("e1", "buyer_1")

    def test_v1_explicit_04(self) -> None:
        self._make_escrow(review_window=60)
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.clock.advance(59)
        t1 = self.engine.tick()
        self.assertEqual(t1["released"], [])
        self.assertEqual(self._milestone(self.engine.state("e1"), "m1")["status"], "SUBMITTED")

        self.clock.advance(1)
        t2 = self.engine.tick()
        self.assertEqual(t2["now"], 160)
        self.assertEqual(t2["released"], [{"escrow_id": "e1", "milestone_id": "m1", "amount": 1000}])
        st = self.engine.state("e1")
        self.assertEqual(st["status"], "COMPLETED")
        self.assertEqual(st["released_total"], 1000)
        self.assertEqual(st["held_balance"], 0)
        self.assertEqual(self._milestone(st, "m1")["settled_at"], 160)

        t3 = self.engine.tick()
        self.assertEqual(t3["released"], [])

    def test_v1_explicit_05(self) -> None:
        self._make_escrow(escrow_id="e1", milestones=[{"milestone_id": "m1", "amount": 500}], review_window=50)
        self._make_escrow(escrow_id="e2", milestones=[{"milestone_id": "m1", "amount": 800}], review_window=50)
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.submit_milestone("e2", "seller_1", "m1")
        self.clock.advance(50)

        with self.assertRaises(MOD.NotFoundError):
            self.engine.tick("missing")

        res1 = self.engine.tick("e1")
        self.assertEqual(res1["released"], [{"escrow_id": "e1", "milestone_id": "m1", "amount": 500}])
        self.assertEqual(self.engine.state("e1")["status"], "COMPLETED")
        self.assertEqual(self.engine.state("e2")["status"], "ACTIVE")

        res2 = self.engine.tick()
        self.assertEqual(res2["released"], [{"escrow_id": "e2", "milestone_id": "m1", "amount": 800}])
        self.assertEqual(self.engine.state("e2")["status"], "COMPLETED")

    def test_v1_explicit_06(self) -> None:
        self._make_escrow(fund=False)
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.submit_milestone("e1", "seller_1", "m1")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.approve_milestone("e1", "buyer_1", "m1")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.raise_dispute("e1", "buyer_1", "m1", "not funded")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.resolve_dispute("e1", "arbiter_1", "refund")

        self.engine.fund_escrow("e1", "buyer_1", 1000)
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.fund_escrow("e1", "buyer_1", 1000)
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.approve_milestone("e1", "buyer_1", "m1")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.raise_dispute("e1", "buyer_1", "m1", "not submitted")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.resolve_dispute("e1", "arbiter_1", "release")

        self.engine.submit_milestone("e1", "seller_1", "m1")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.submit_milestone("e1", "seller_1", "m1")
        with self.assertRaises(MOD.ValidationError):
            self.engine.raise_dispute("e1", "buyer_1", "m1", "   ")

        self.engine.raise_dispute("e1", "buyer_1", "m1", "defect")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.approve_milestone("e1", "buyer_1", "m1")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.cancel_escrow("e1", "buyer_1")

    def test_v1_explicit_07(self) -> None:
        self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 400}, {"milestone_id": "m2", "amount": 600}]
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.raise_dispute("e1", "buyer_1", "m1", "incomplete")

        with self.assertRaises(MOD.ValidationError):
            self.engine.resolve_dispute("e1", "arbiter_1", "unknown")
        with self.assertRaises(MOD.ValidationError):
            self.engine.resolve_dispute("e1", "arbiter_1", "release", seller_share_bps=5000)
        with self.assertRaises(MOD.ValidationError):
            self.engine.resolve_dispute("e1", "arbiter_1", "refund", seller_share_bps=0)
        with self.assertRaises(MOD.ValidationError):
            self.engine.resolve_dispute("e1", "arbiter_1", "split", seller_share_bps=0)
        with self.assertRaises(MOD.ValidationError):
            self.engine.resolve_dispute("e1", "arbiter_1", "split", seller_share_bps=10000)
        with self.assertRaises(MOD.ValidationError):
            self.engine.resolve_dispute("e1", "arbiter_1", "split", seller_share_bps=True)

        self.clock.advance(20)
        s1 = self.engine.resolve_dispute("e1", "arbiter_1", "refund")
        self.assertEqual(s1["status"], "ACTIVE")
        self.assertIsNone(s1["active_dispute"])
        self.assertEqual(s1["refunded_total"], 400)
        self.assertEqual(s1["held_balance"], 600)
        self.assertEqual(self._milestone(s1, "m1")["status"], "REFUNDED")
        self.assertEqual(len(s1["dispute_history"]), 1)
        self.assertEqual(s1["dispute_history"][0]["outcome"], "refund")
        self._assert_conservation(s1)

        self.engine.submit_milestone("e1", "seller_1", "m2")
        self.engine.raise_dispute("e1", "seller_1", "m2", "scope disagreement")
        self.clock.advance(10)
        s2 = self.engine.resolve_dispute("e1", "arbiter_1", "release")
        self.assertEqual(s2["status"], "COMPLETED")
        self.assertEqual(s2["released_total"], 600)
        self.assertEqual(s2["refunded_total"], 400)
        self.assertEqual(s2["held_balance"], 0)
        self.assertEqual(self._milestone(s2, "m2")["status"], "RELEASED")
        self.assertEqual(len(s2["dispute_history"]), 2)
        self._assert_conservation(s2)

    def test_v1_explicit_08(self) -> None:
        self._make_escrow(milestones=[{"milestone_id": "m1", "amount": 1000}])
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.raise_dispute("e1", "buyer_1", "m1", "partial delivery")
        self.clock.advance(30)
        snap = self.engine.resolve_dispute("e1", "arbiter_1", "split", seller_share_bps=2500)
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["released_total"], 250)
        self.assertEqual(snap["refunded_total"], 750)
        self.assertEqual(snap["held_balance"], 0)
        ms = self._milestone(snap, "m1")
        self.assertEqual(ms["status"], "SPLIT")
        self.assertEqual(ms["released_amount"], 250)
        self.assertEqual(ms["refunded_amount"], 750)
        self.assertEqual(snap["dispute_history"][0]["seller_share_bps"], 2500)
        self._assert_conservation(snap)

    def test_v1_explicit_09(self) -> None:
        self._make_escrow(review_window=60)
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.clock.advance(10)
        self.engine.raise_dispute("e1", "buyer_1", "m1", "broken build")
        self.clock.advance(500)
        res = self.engine.tick()
        self.assertEqual(res["released"], [])
        st = self.engine.state("e1")
        self.assertEqual(st["status"], "DISPUTED")
        self.assertEqual(st["released_total"], 0)
        self.assertEqual(st["held_balance"], 1000)

    def test_v1_explicit_10(self) -> None:
        self._make_escrow(escrow_id="e1", fund=False)
        c1 = self.engine.cancel_escrow("e1", "buyer_1")
        self.assertEqual(c1["status"], "CANCELLED")
        self.assertEqual(c1["funded_amount"], 0)
        self.assertEqual(c1["refunded_total"], 0)
        self.assertEqual(c1["held_balance"], 0)
        self.assertEqual(self._milestone(c1, "m1")["status"], "CANCELLED")
        self.assertEqual(self._milestone(c1, "m1")["refunded_amount"], 0)
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.fund_escrow("e1", "buyer_1", 1000)

        self._make_escrow(
            escrow_id="e2",
            milestones=[{"milestone_id": "m1", "amount": 300}, {"milestone_id": "m2", "amount": 700}],
            fund=True,
        )
        self.clock.advance(5)
        c2 = self.engine.cancel_escrow("e2", "buyer_1")
        self.assertEqual(c2["status"], "CANCELLED")
        self.assertEqual(c2["funded_amount"], 1000)
        self.assertEqual(c2["refunded_total"], 1000)
        self.assertEqual(c2["held_balance"], 0)
        self.assertEqual(c2["cancelled_at"], 105)
        self.assertEqual(self._milestone(c2, "m1")["refunded_amount"], 300)
        self.assertEqual(self._milestone(c2, "m2")["refunded_amount"], 700)
        self._assert_conservation(c2)
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.submit_milestone("e2", "seller_1", "m1")

    def test_v1_explicit_11(self) -> None:
        self._make_escrow(fund=False)
        with self.assertRaises(MOD.ValidationError):
            self.engine.fund_escrow("e1", "buyer_1", 1000, idempotency_key="   ")
        with self.assertRaises(MOD.ValidationError):
            self.engine.fund_escrow("e1", "buyer_1", 999, idempotency_key="fund_k")

        f1 = self.engine.fund_escrow("e1", "buyer_1", 1000, idempotency_key="fund_k")
        f2 = self.engine.fund_escrow("e1", "buyer_1", 1000, idempotency_key="fund_k")
        self.assertEqual(f1, f2)
        self.assertEqual(f2["status"], "ACTIVE")

        s1 = self.engine.submit_milestone("e1", "seller_1", "m1", idempotency_key="sub_k")
        s2 = self.engine.submit_milestone("e1", "seller_1", "m1", idempotency_key="sub_k")
        self.assertEqual(s1, s2)

        a1 = self.engine.approve_milestone("e1", "buyer_1", "m1", idempotency_key="app_k")
        a2 = self.engine.approve_milestone("e1", "buyer_1", "m1", idempotency_key="app_k")
        self.assertEqual(a1, a2)
        self.assertEqual(self.engine.state("e1")["status"], "COMPLETED")

        # Replaying an earlier operation after COMPLETED still returns the original snapshot.
        f3 = self.engine.fund_escrow("e1", "buyer_1", 1000, idempotency_key="fund_k")
        self.assertEqual(f3["status"], "ACTIVE")
        self.assertEqual(f3["released_total"], 0)

    def test_v1_explicit_12(self) -> None:
        self._make_escrow(
            escrow_id="e1",
            milestones=[
                {"milestone_id": "m1", "amount": 300},
                {"milestone_id": "m2", "amount": 500},
                {"milestone_id": "m3", "amount": 200},
            ],
            review_window=40,
        )
        self._make_escrow(escrow_id="e2", milestones=[{"milestone_id": "m1", "amount": 100}])
        self.engine.submit_milestone("e1", "seller_1", "m1", idempotency_key="shared")
        self.engine.submit_milestone("e2", "seller_1", "m1", idempotency_key="shared")

        with self.assertRaises(MOD.NotFoundError):
            self.engine.state("nope")
        with self.assertRaises(MOD.NotFoundError):
            self.engine.submit_milestone("e1", "seller_1", "nope")

        snap = self.engine.state("e1")
        snap["released_total"] = 999999
        snap["milestones"][0]["status"] = "RELEASED"
        self.assertEqual(self.engine.state("e1")["released_total"], 0)
        self.assertEqual(self._milestone(self.engine.state("e1"), "m1")["status"], "SUBMITTED")

        self._assert_conservation(self.engine.approve_milestone("e1", "buyer_1", "m1"))
        self._assert_conservation(self.engine.submit_milestone("e1", "seller_1", "m2"))
        self._assert_conservation(self.engine.raise_dispute("e1", "buyer_1", "m2", "missing tests"))
        self._assert_conservation(self.engine.resolve_dispute("e1", "arbiter_1", "refund"))
        self._assert_conservation(self.engine.submit_milestone("e1", "seller_1", "m3"))
        self.clock.advance(40)
        self.engine.tick("e1")
        final = self.engine.state("e1")
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["released_total"], 500)
        self.assertEqual(final["refunded_total"], 500)
        self.assertEqual(final["held_balance"], 0)
        self._assert_conservation(final)

    def test_v1_decision_V1_D1_a(self) -> None:
        self._make_escrow(milestones=[{"milestone_id": "m1", "amount": 1000}], review_window=100)
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.clock.advance(100)  # Exact review_deadline boundary, tick() not yet called.
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.raise_dispute("e1", "buyer_1", "m1", "too late")
        st = self.engine.state("e1")
        self.assertEqual(st["status"], "ACTIVE")
        self.assertEqual(self._milestone(st, "m1")["status"], "SUBMITTED")
        res = self.engine.tick("e1")
        self.assertEqual(res["released"], [{"escrow_id": "e1", "milestone_id": "m1", "amount": 1000}])

    def test_v1_decision_V1_D1_b(self) -> None:
        self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 600}, {"milestone_id": "m2", "amount": 400}],
            review_window=60,
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.clock.advance(120)  # Well past deadline, tick() not yet called.
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.raise_dispute("e1", "buyer_1", "m1", "late dispute")
        self.assertEqual(self.engine.state("e1")["status"], "ACTIVE")
        res = self.engine.tick("e1")
        self.assertEqual(res["released"], [{"escrow_id": "e1", "milestone_id": "m1", "amount": 600}])
        st = self.engine.state("e1")
        self.assertEqual(st["status"], "ACTIVE")
        self.assertEqual(self._milestone(st, "m2")["status"], "PENDING")

    def test_v1_decision_V1_D2_a(self) -> None:
        self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 500}, {"milestone_id": "m2", "amount": 500}],
            review_window=100,
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")  # t=100, deadline=200
        self.clock.advance(20)
        self.engine.submit_milestone("e1", "seller_1", "m2")  # t=120, deadline=220
        self.clock.advance(30)
        self.engine.raise_dispute("e1", "buyer_1", "m1", "issue")  # t=150
        self.clock.advance(100)  # t=250 (past original m2 deadline of 220)
        self.engine.resolve_dispute("e1", "arbiter_1", "refund")
        res = self.engine.tick("e1")
        self.assertEqual(res["released"], [])
        self.assertEqual(self._milestone(self.engine.state("e1"), "m2")["status"], "SUBMITTED")

    def test_v1_decision_V1_D2_b(self) -> None:
        self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 500}, {"milestone_id": "m2", "amount": 500}],
            review_window=100,
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")  # t=100
        self.clock.advance(20)
        self.engine.submit_milestone("e1", "seller_1", "m2")  # t=120, deadline=220
        self.clock.advance(30)
        self.engine.raise_dispute("e1", "buyer_1", "m1", "issue")  # t=150
        self.clock.advance(100)  # t=250, frozen duration = 100 -> resumed deadline = 320
        self.engine.resolve_dispute("e1", "arbiter_1", "release")
        self.assertEqual(self._milestone(self.engine.state("e1"), "m2")["review_deadline"], 320)
        self.clock.advance(69)  # t=319
        self.assertEqual(self.engine.tick("e1")["released"], [])
        self.clock.advance(1)  # t=320
        self.assertEqual(
            self.engine.tick("e1")["released"], [{"escrow_id": "e1", "milestone_id": "m2", "amount": 500}]
        )

    def test_v1_decision_V1_D3_a(self) -> None:
        self._make_escrow(milestones=[{"milestone_id": "m1", "amount": 101}])
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.raise_dispute("e1", "buyer_1", "m1", "half done")
        snap = self.engine.resolve_dispute("e1", "arbiter_1", "split", seller_share_bps=5000)
        self.assertEqual(snap["released_total"], 50)
        self.assertEqual(snap["refunded_total"], 51)
        self.assertEqual(snap["held_balance"], 0)
        self._assert_conservation(snap)

    def test_v1_decision_V1_D3_b(self) -> None:
        self._make_escrow(milestones=[{"milestone_id": "m1", "amount": 100}])
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.raise_dispute("e1", "buyer_1", "m1", "two thirds done")
        snap = self.engine.resolve_dispute("e1", "arbiter_1", "split", seller_share_bps=6667)
        self.assertEqual(snap["released_total"], 66)
        self.assertEqual(snap["refunded_total"], 34)
        self.assertEqual(snap["held_balance"], 0)
        self._assert_conservation(snap)

    def test_v1_decision_V1_D4_a(self) -> None:
        self._make_escrow(milestones=[{"milestone_id": "m1", "amount": 1000}], review_window=100)
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.clock.advance(10)
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.cancel_escrow("e1", "buyer_1")
        st = self.engine.state("e1")
        self.assertEqual(st["status"], "ACTIVE")
        self.assertEqual(self._milestone(st, "m1")["status"], "SUBMITTED")
        self.assertEqual(st["refunded_total"], 0)

    def test_v1_decision_V1_D4_b(self) -> None:
        self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 400}, {"milestone_id": "m2", "amount": 600}]
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.approve_milestone("e1", "buyer_1", "m1")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.cancel_escrow("e1", "buyer_1")
        st = self.engine.state("e1")
        self.assertEqual(st["status"], "ACTIVE")
        self.assertEqual(self._milestone(st, "m2")["status"], "PENDING")
        self.assertEqual(st["refunded_total"], 0)
        self.assertEqual(st["held_balance"], 600)

    def test_v1_decision_V1_D5_a(self) -> None:
        self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 400}, {"milestone_id": "m2", "amount": 600}]
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.submit_milestone("e1", "seller_1", "m2")
        self.engine.approve_milestone("e1", "buyer_1", "m1", idempotency_key="k1")
        with self.assertRaises(MOD.ConflictError):
            self.engine.approve_milestone("e1", "buyer_1", "m2", idempotency_key="k1")
        self.assertEqual(self._milestone(self.engine.state("e1"), "m2")["status"], "SUBMITTED")

    def test_v1_decision_V1_D5_b(self) -> None:
        self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 400}, {"milestone_id": "m2", "amount": 600}]
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.submit_milestone("e1", "seller_1", "m2")
        self.engine.approve_milestone("e1", "buyer_1", "m1", idempotency_key="k2")
        with self.assertRaises(MOD.ConflictError):
            self.engine.raise_dispute("e1", "buyer_1", "m2", "different op", idempotency_key="k2")
        st = self.engine.state("e1")
        self.assertEqual(st["status"], "ACTIVE")
        self.assertIsNone(st["active_dispute"])

    def test_v1_decision_V1_D6_a(self) -> None:
        self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 400}, {"milestone_id": "m2", "amount": 600}]
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.raise_dispute("e1", "buyer_1", "m1", "blocked")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.submit_milestone("e1", "seller_1", "m2")
        self.assertEqual(self._milestone(self.engine.state("e1"), "m2")["status"], "PENDING")

    def test_v1_decision_V1_D6_b(self) -> None:
        self._make_escrow(
            milestones=[{"milestone_id": "m1", "amount": 400}, {"milestone_id": "m2", "amount": 600}]
        )
        self.engine.submit_milestone("e1", "seller_1", "m1")
        self.engine.submit_milestone("e1", "seller_1", "m2")
        self.engine.raise_dispute("e1", "buyer_1", "m1", "first dispute")
        with self.assertRaises(MOD.InvalidStateError):
            self.engine.raise_dispute("e1", "seller_1", "m2", "second dispute")
        self.assertEqual(self.engine.state("e1")["active_dispute"]["milestone_id"], "m1")


if __name__ == "__main__":
    unittest.main()
