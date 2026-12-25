"""Unit tests for Escrow & Milestone Settlement Engine (v2)."""

from __future__ import annotations

import importlib.util
import inspect
import sys
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
API_PATH = Path("/home/rizumita/workspace/xiryu/research/requirement-impl/targets/escrow/api_v2.py")


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


api_v2 = _load_module("escrow_api_v2", API_PATH)
svc = _load_module("escrow_service_v2", HERE / "service.py")

EscrowEngine = svc.EscrowEngine
EscrowError = svc.EscrowError
ValidationError = svc.ValidationError
AuthorizationError = svc.AuthorizationError
NotFoundError = svc.NotFoundError
ConflictError = svc.ConflictError
InvalidStateError = svc.InvalidStateError


class FakeClock:
    def __init__(self, start: int = 100) -> None:
        self.now = start
        self.calls = 0

    def __call__(self) -> int:
        self.calls += 1
        return self.now

    def advance(self, seconds: int) -> int:
        assert seconds >= 0
        self.now += seconds
        return self.now


class EscrowV2Test(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(100)
        self.engine = EscrowEngine(self.clock)

    def assert_invariants(self, snap: dict[str, Any]) -> None:
        self.assertEqual(
            snap["released_total"] + snap["refunded_total"] + snap["held_balance"],
            snap["funded_amount"],
        )
        self.assertGreaterEqual(snap["holdback_balance"], 0)
        self.assertLessEqual(snap["holdback_balance"], snap["held_balance"])
        self.assertEqual(
            snap["holdback_balance"],
            snap["holdback_retained"] - snap["holdback_released"] - snap["holdback_refunded"],
        )
        self.assertEqual(
            sum(m["holdback_retained"] for m in snap["milestones"]),
            snap["holdback_retained"],
        )
        if snap["status"] in {"COMPLETED", "CANCELLED"}:
            self.assertEqual(snap["held_balance"], 0)
            self.assertEqual(snap["holdback_balance"], 0)
        if snap["status"] == "WARRANTY":
            self.assertGreater(snap["holdback_balance"], 0)

    def _create_and_fund(
        self,
        escrow_id: str = "e1",
        amounts: tuple[int, ...] = (1000, 1000),
        review_window: int = 100,
        holdback_bps: int = 0,
        warranty_window: int = 0,
        cooling_off: int = 3600,
    ) -> dict[str, Any]:
        ms = [{"milestone_id": f"m{i + 1}", "amount": amt} for i, amt in enumerate(amounts)]
        self.engine.create_escrow(
            escrow_id,
            "buyer",
            "seller",
            "arbiter",
            ms,
            review_window,
            holdback_bps=holdback_bps,
            warranty_window_seconds=warranty_window,
            arbiter_cooling_off_seconds=cooling_off,
        )
        snap = self.engine.fund_escrow(escrow_id, "buyer", sum(amounts))
        self.assert_invariants(snap)
        return snap

    def test_api_v2_signatures_defaults_and_schema(self) -> None:
        for exc in (ValidationError, AuthorizationError, NotFoundError, ConflictError, InvalidStateError):
            self.assertTrue(issubclass(exc, EscrowError))

        methods = [
            name
            for name, obj in inspect.getmembers(api_v2.EscrowEngine, predicate=inspect.isfunction)
        ]
        for name in methods:
            api_sig = inspect.signature(getattr(api_v2.EscrowEngine, name))
            impl_sig = inspect.signature(getattr(EscrowEngine, name))
            self.assertEqual(list(impl_sig.parameters.keys()), list(api_sig.parameters.keys()), name)
            self.assertEqual(
                [p.default for p in impl_sig.parameters.values()],
                [p.default for p in api_sig.parameters.values()],
                name,
            )

        snap = self.engine.create_escrow(
            "e1", "buyer", "seller", "arbiter", [{"milestone_id": "m1", "amount": 500}], 60
        )
        expected_keys = {
            "escrow_id", "status", "buyer", "seller", "arbiter",
            "review_window_seconds", "holdback_bps", "warranty_window_seconds",
            "arbiter_cooling_off_seconds", "total_amount", "funded_amount",
            "released_total", "refunded_total", "held_balance",
            "holdback_retained", "holdback_released", "holdback_refunded", "holdback_balance",
            "created_at", "funded_at", "warranty_ends_at", "completed_at", "cancelled_at",
            "milestones", "active_dispute", "dispute_history",
            "pending_arbiter_change", "arbiter_history",
        }
        self.assertEqual(set(snap.keys()), expected_keys)
        self.assertEqual(snap["holdback_bps"], 0)
        self.assertEqual(snap["warranty_window_seconds"], 0)
        self.assertEqual(snap["arbiter_cooling_off_seconds"], 3600)
        self.assertIsNone(snap["warranty_ends_at"])
        self.assertIsNone(snap["pending_arbiter_change"])
        self.assertEqual(snap["arbiter_history"], [])
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 0)
        self.assert_invariants(snap)

        # Deep copy isolation on new mutable fields
        snap["arbiter_history"].append({"fake": True})
        self.assertEqual(self.engine.state("e1")["arbiter_history"], [])

    def test_create_escrow_v2_parameter_validation(self) -> None:
        ms = [{"milestone_id": "m1", "amount": 100}]
        for hb, ww in (
            (-1, 0),
            (5001, 10),
            (True, 10),
            (False, 0),
            (100.0, 10),
            (0, 10),
            (100, 0),
            (100, -5),
            (100, True),
            (100, 10.0),
        ):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("eb", "b", "s", "a", ms, 60, hb, ww)  # type: ignore[arg-type]
        for co in (0, -1, True, False, 60.0, "60"):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("ec", "b", "s", "a", ms, 60, arbiter_cooling_off_seconds=co)  # type: ignore[arg-type]
        # Boundary valid values
        self.engine.create_escrow("ok0", "b", "s", "a", ms, 60, 0, 0, 1)
        self.engine.create_escrow("ok5000", "b", "s", "a", ms, 60, 5000, 1, 1)

    def test_holdback_approve_tick_early_release_and_warranty_expiry(self) -> None:
        # Holdback 10% (1000 bps), warranty 300s
        self._create_and_fund("hb1", (1005, 500), review_window=50, holdback_bps=1000, warranty_window=300)
        self.engine.submit_milestone("hb1", "seller", "m1")
        snap = self.engine.approve_milestone("hb1", "buyer", "m1")
        # retained = (1005 * 1000) // 10000 = 100, net = 905
        self.assertEqual(snap["milestones"][0]["released_amount"], 905)
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 100)
        self.assertEqual(snap["released_total"], 905)
        self.assertEqual(snap["holdback_balance"], 100)
        self.assertEqual(snap["held_balance"], 600)
        self.assertEqual(snap["status"], "ACTIVE")
        self.assert_invariants(snap)

        # Auto-release m2 via tick(): retained = 50, net = 450; enters WARRANTY
        self.engine.submit_milestone("hb1", "seller", "m2")
        self.clock.advance(50)  # now = 150
        res = self.engine.tick()
        self.assertEqual(
            res,
            {
                "now": 150,
                "released": [
                    {"escrow_id": "hb1", "milestone_id": "m2", "amount": 450, "holdback_retained": 50}
                ],
                "holdback_releases": [],
            },
        )
        snap = self.engine.state("hb1")
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["warranty_ends_at"], 450)
        self.assertEqual(snap["holdback_balance"], 150)
        self.assertEqual(snap["held_balance"], 150)
        self.assert_invariants(snap)

        # Before expiry, tick skips warranty escrow
        self.clock.advance(299)  # now = 449
        self.assertEqual(self.engine.tick(), {"now": 449, "released": [], "holdback_releases": []})
        # Seller cannot release_holdback; buyer can release early
        with self.assertRaises(AuthorizationError):
            self.engine.release_holdback("hb1", "seller")
        self.clock.advance(1)  # now = 450
        res = self.engine.tick("hb1")
        self.assertEqual(
            res,
            {"now": 450, "released": [], "holdback_releases": [{"escrow_id": "hb1", "amount": 150}]},
        )
        snap = self.engine.state("hb1")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 450)
        self.assertEqual(snap["released_total"], 1505)
        self.assertEqual(snap["holdback_released"], 150)
        self.assert_invariants(snap)

        # Early buyer release during WARRANTY
        self._create_and_fund("hb2", (1000,), review_window=50, holdback_bps=2500, warranty_window=300)
        self.engine.submit_milestone("hb2", "seller", "m1")
        self.engine.approve_milestone("hb2", "buyer", "m1")
        self.clock.advance(10)
        snap = self.engine.release_holdback("hb2", "buyer")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 460)
        self.assertEqual(snap["released_total"], 1000)
        self.assert_invariants(snap)

        # Zero retained cents skips WARRANTY straight to COMPLETED
        self._create_and_fund("hb_zero", (1,), review_window=50, holdback_bps=5000, warranty_window=300)
        self.engine.submit_milestone("hb_zero", "seller", "m1")
        snap = self.engine.approve_milestone("hb_zero", "buyer", "m1")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertIsNone(snap["warranty_ends_at"])
        self.assertEqual(snap["released_total"], 1)
        self.assert_invariants(snap)

    def test_milestone_dispute_applies_holdback_v2_q1_and_holdback_dispute(self) -> None:
        # outcome='release' with holdback_bps=1000 on 1000 -> net=900, retained=100 -> WARRANTY
        self._create_and_fund("md_rel", (1000,), review_window=50, holdback_bps=1000, warranty_window=200)
        self.engine.submit_milestone("md_rel", "seller", "m1")
        disp = self.engine.raise_dispute("md_rel", "buyer", "m1", "defect")
        self.assertEqual(disp["active_dispute"]["kind"], "milestone")
        self.assertEqual(disp["active_dispute"]["milestone_id"], "m1")
        snap = self.engine.resolve_dispute("md_rel", "arbiter", "release")
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["released_total"], 900)
        self.assertEqual(snap["holdback_retained"], 100)
        self.assertEqual(snap["holdback_balance"], 100)
        self.assertEqual(snap["held_balance"], 100)
        self.assertEqual(snap["dispute_history"][0]["kind"], "milestone")
        self.assertEqual(snap["dispute_history"][0]["holdback_retained"], 100)
        self.assertEqual(snap["dispute_history"][0]["released_amount"], 900)
        self.assert_invariants(snap)

        # Raise holdback dispute at exact warranty_ends_at -> rejected (zero side effects, key uncached)
        self.clock.advance(200)
        with self.assertRaises(InvalidStateError):
            self.engine.raise_holdback_dispute("md_rel", "buyer", "late", idempotency_key="hb_late")
        self.assertEqual(self.engine.state("md_rel")["status"], "WARRANTY")

        # outcome='split' with odd cents + holdback:
        # amount=101, seller_share_bps=5000 -> seller_gross=50, buyer_refund=51
        # holdback_bps=3333 -> retained=(50*3333)//10000=16, seller_net=34
        self._create_and_fund("md_split", (101,), review_window=50, holdback_bps=3333, warranty_window=200)
        self.engine.submit_milestone("md_split", "seller", "m1")
        self.engine.raise_dispute("md_split", "seller", "m1", "partial")
        snap = self.engine.resolve_dispute("md_split", "arbiter", "split", 5000)
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["milestones"][0]["released_amount"], 34)
        self.assertEqual(snap["milestones"][0]["refunded_amount"], 51)
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 16)
        self.assertEqual(snap["dispute_history"][0]["holdback_retained"], 16)
        self.assert_invariants(snap)

        # Holdback dispute resolved with split (no extra holdback retention!)
        # holdback_balance=16, seller_share_bps=5001 -> released=(16*5001)//10000=8, refunded=8
        h_disp = self.engine.raise_holdback_dispute("md_split", "buyer", "warranty claim")
        self.assertEqual(h_disp["status"], "DISPUTED")
        self.assertEqual(h_disp["active_dispute"]["kind"], "holdback")
        self.assertIsNone(h_disp["active_dispute"]["milestone_id"])
        # tick skips disputed holdback even after warranty_ends_at
        self.clock.advance(500)
        self.assertEqual(self.engine.tick("md_split"), {"now": 800, "released": [], "holdback_releases": []})
        # resolve holdback dispute -> COMPLETED
        final = self.engine.resolve_dispute("md_split", "arbiter", "split", 5001)
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["completed_at"], 800)
        self.assertEqual(final["holdback_released"], 8)
        self.assertEqual(final["holdback_refunded"], 8)
        self.assertEqual(final["released_total"], 42)
        self.assertEqual(final["refunded_total"], 59)
        self.assertEqual(final["dispute_history"][1]["kind"], "holdback")
        self.assertIsNone(final["dispute_history"][1]["milestone_id"])
        self.assertEqual(final["dispute_history"][1]["holdback_retained"], 0)
        self.assert_invariants(final)

        # outcome='refund' on milestone dispute -> zero holdback, direct COMPLETED
        self._create_and_fund("md_ref", (1000,), review_window=50, holdback_bps=2000, warranty_window=200)
        self.engine.submit_milestone("md_ref", "seller", "m1")
        self.engine.raise_dispute("md_ref", "buyer", "m1", "no delivery")
        snap = self.engine.resolve_dispute("md_ref", "arbiter", "refund")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["refunded_total"], 1000)
        self.assertEqual(snap["holdback_retained"], 0)
        self.assert_invariants(snap)

    def test_cancel_milestone_and_mixed_terminal_warranty_v2_q2(self) -> None:
        # Case A: m1 RELEASED with holdback > 0, then cancel_milestone(m2) -> WARRANTY
        self._create_and_fund("cm_warr", (1000, 2000), review_window=50, holdback_bps=1000, warranty_window=200)
        self.engine.submit_milestone("cm_warr", "seller", "m1")
        self.engine.approve_milestone("cm_warr", "buyer", "m1")
        snap = self.engine.cancel_milestone("cm_warr", "buyer", "m2")
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["warranty_ends_at"], 300)
        self.assertEqual(snap["released_total"], 900)
        self.assertEqual(snap["refunded_total"], 2000)
        self.assertEqual(snap["holdback_balance"], 100)
        self.assertEqual(snap["held_balance"], 100)
        self.assert_invariants(snap)

        # Case B: m1 RELEASED with holdback == 0, then cancel_milestone(m2) -> COMPLETED
        self._create_and_fund("cm_done", (1000, 2000), review_window=50)
        self.engine.submit_milestone("cm_done", "seller", "m1")
        self.engine.approve_milestone("cm_done", "buyer", "m1")
        snap = self.engine.cancel_milestone("cm_done", "buyer", "m2")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 100)
        self.assert_invariants(snap)

        # Case C: cancel_milestone(m1) first, then approve_milestone(m2) with holdback > 0 -> WARRANTY
        self._create_and_fund("cm_rev", (1000, 2000), review_window=50, holdback_bps=1000, warranty_window=200)
        snap = self.engine.cancel_milestone("cm_rev", "buyer", "m1")
        self.assertEqual(snap["status"], "ACTIVE")
        # cancel_escrow after cancel_milestone raises InvalidStateError
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("cm_rev", "buyer")
        self.engine.submit_milestone("cm_rev", "seller", "m2")
        snap = self.engine.approve_milestone("cm_rev", "buyer", "m2")
        self.assertEqual(snap["status"], "WARRANTY")
        self.assert_invariants(snap)

        # Case D: m1 REFUNDED, then cancel_milestone(m2) -> COMPLETED
        self._create_and_fund("cm_ref", (1000, 2000), review_window=50)
        self.engine.submit_milestone("cm_ref", "seller", "m1")
        self.engine.raise_dispute("cm_ref", "buyer", "m1", "bad")
        self.engine.resolve_dispute("cm_ref", "arbiter", "refund")
        snap = self.engine.cancel_milestone("cm_ref", "buyer", "m2")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assert_invariants(snap)

        # Case E: all milestones cancelled individually -> CANCELLED
        self._create_and_fund("cm_all", (1000, 2000), review_window=50)
        self.engine.cancel_milestone("cm_all", "buyer", "m1")
        snap = self.engine.cancel_milestone("cm_all", "buyer", "m2")
        self.assertEqual(snap["status"], "CANCELLED")
        self.assertEqual(snap["cancelled_at"], 100)
        self.assertEqual(snap["refunded_total"], 3000)
        self.assert_invariants(snap)

        # Invalid states & auth for cancel_milestone
        self._create_and_fund("cm_err", (1000, 2000), review_window=50)
        self.engine.submit_milestone("cm_err", "seller", "m1")
        with self.assertRaises(AuthorizationError):
            self.engine.cancel_milestone("cm_err", "seller", "m2")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_milestone("cm_err", "buyer", "m1")
        with self.assertRaises(NotFoundError):
            self.engine.cancel_milestone("cm_err", "buyer", "missing")
        # Allowed even while m1 is SUBMITTED
        snap = self.engine.cancel_milestone("cm_err", "buyer", "m2")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["milestones"][1]["status"], "CANCELLED")

    def test_arbiter_replacement_freeze_q3_counterparty_q4_and_finalization_q5(self) -> None:
        self._create_and_fund("arb_e", (1000, 1000), review_window=50, cooling_off=200)
        # Unauthorized actors cannot propose
        with self.assertRaises(AuthorizationError):
            self.engine.propose_arbiter("arb_e", "arbiter", "arb2")
        with self.assertRaises(ValidationError):
            self.engine.propose_arbiter("arb_e", "buyer", "arbiter")
        with self.assertRaises(ValidationError):
            self.engine.propose_arbiter("arb_e", "buyer", "buyer")
        with self.assertRaises(ValidationError):
            self.engine.propose_arbiter("arb_e", "buyer", "   ")

        # Buyer proposes arb2 at t=100 (effective_at = 300)
        snap = self.engine.propose_arbiter("arb_e", "buyer", "arb2")
        self.assertEqual(
            snap["pending_arbiter_change"],
            {"new_arbiter": "arb2", "proposed_by": "buyer", "proposed_at": 100, "effective_at": 300},
        )
        # Second concurrent proposal -> ConflictError
        with self.assertRaises(ConflictError):
            self.engine.propose_arbiter("arb_e", "seller", "arb3")
        # Seller cannot finalize before effective_at
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("arb_e", "seller")
        # Proposer (buyer) cannot finalize even before or after effective_at (Q4)
        self.clock.advance(200)  # now = 300 (== effective_at)
        self.assertEqual(self.engine.tick("arb_e")["released"], [])  # tick never auto-finalizes (Q5)
        with self.assertRaises(AuthorizationError):
            self.engine.finalize_arbiter_change("arb_e", "buyer")
        with self.assertRaises(AuthorizationError):
            self.engine.finalize_arbiter_change("arb_e", "arbiter")
        with self.assertRaises(AuthorizationError):
            self.engine.finalize_arbiter_change("arb_e", "arb2")
        self.assertEqual(self.engine.state("arb_e")["arbiter"], "arbiter")

        # Dispute m1 while proposal is ready -> arbiter replacement frozen in DISPUTED (Q3)
        self.engine.submit_milestone("arb_e", "seller", "m1")
        self.engine.raise_dispute("arb_e", "buyer", "m1", "check")
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("arb_e", "seller")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_arbiter_change("arb_e", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.propose_arbiter("arb_e", "seller", "arb3")

        # Original arbiter retains authority until finalization (Q5)
        with self.assertRaises(AuthorizationError):
            self.engine.resolve_dispute("arb_e", "arb2", "release")
        snap = self.engine.resolve_dispute("arb_e", "arbiter", "release")
        self.assertEqual(snap["status"], "ACTIVE")

        # Back in ACTIVE, counterparty (seller) finalizes
        snap = self.engine.finalize_arbiter_change("arb_e", "seller")
        self.assertEqual(snap["arbiter"], "arb2")
        self.assertIsNone(snap["pending_arbiter_change"])
        self.assertEqual(
            snap["arbiter_history"],
            [
                {
                    "previous_arbiter": "arbiter",
                    "new_arbiter": "arb2",
                    "proposed_by": "buyer",
                    "finalized_by": "seller",
                    "proposed_at": 100,
                    "finalized_at": 300,
                }
            ],
        )

        # Previous arbiter loses authority; new arbiter resolves dispute on m2
        self.engine.submit_milestone("arb_e", "seller", "m2")
        self.engine.raise_dispute("arb_e", "seller", "m2", "check2")
        with self.assertRaises(AuthorizationError):
            self.engine.resolve_dispute("arb_e", "arbiter", "release")
        snap = self.engine.resolve_dispute("arb_e", "arb2", "release")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assert_invariants(snap)

        # Terminal status rejects all arbiter change ops
        for fn in (
            lambda: self.engine.propose_arbiter("arb_e", "buyer", "arb3"),
            lambda: self.engine.cancel_arbiter_change("arb_e", "buyer"),
            lambda: self.engine.finalize_arbiter_change("arb_e", "seller"),
        ):
            with self.assertRaises(InvalidStateError):
                fn()

        # Cancel/withdraw & sequential re-proposal (including re-appointing former arbiter)
        self._create_and_fund("arb_seq", (1000,), review_window=50, cooling_off=10)
        self.engine.propose_arbiter("arb_seq", "seller", "arb2")
        snap = self.engine.cancel_arbiter_change("arb_seq", "seller")
        self.assertIsNone(snap["pending_arbiter_change"])
        self.engine.propose_arbiter("arb_seq", "seller", "arb2")
        self.clock.advance(10)
        self.engine.finalize_arbiter_change("arb_seq", "buyer")
        self.engine.propose_arbiter("arb_seq", "buyer", "arbiter")
        self.clock.advance(10)
        snap = self.engine.finalize_arbiter_change("arb_seq", "seller")
        self.assertEqual(snap["arbiter"], "arbiter")
        self.assertEqual(len(snap["arbiter_history"]), 2)

    def test_v2_idempotency_defaults_and_v1_regressions(self) -> None:
        ms = [{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 1000}]
        c1 = self.engine.create_escrow("idem", "buyer", "seller", "arbiter", ms, 100, idempotency_key="kc")
        # Explicit default values match omitted defaults as exact replay
        c2 = self.engine.create_escrow(
            "idem", "buyer", "seller", "arbiter", ms, 100,
            holdback_bps=0, warranty_window_seconds=0, arbiter_cooling_off_seconds=3600,
            idempotency_key="kc",
        )
        self.assertEqual(c1, c2)
        with self.assertRaises(ConflictError):
            self.engine.create_escrow(
                "idem", "buyer", "seller", "arbiter", ms, 100,
                holdback_bps=100, warranty_window_seconds=100,
                idempotency_key="kc",
            )
        # v1 Q6 dispute pause & v1 Q5 overdue dispute rejection still hold
        self.engine.fund_escrow("idem", "buyer", 2000)
        self.engine.submit_milestone("idem", "seller", "m1")  # deadline = 200
        self.clock.advance(10)  # now = 110
        self.engine.submit_milestone("idem", "seller", "m2")  # deadline = 210
        self.engine.raise_dispute("idem", "buyer", "m1", "pause test")
        self.clock.advance(50)  # now = 160
        snap = self.engine.resolve_dispute("idem", "arbiter", "release")
        self.assertEqual(snap["milestones"][1]["review_deadline"], 260)
        self.clock.advance(100)  # now = 260 (== deadline)
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("idem", "buyer", "m2", "late")
        res = self.engine.tick("idem")
        self.assertEqual(
            res,
            {
                "now": 260,
                "released": [
                    {"escrow_id": "idem", "milestone_id": "m2", "amount": 1000, "holdback_retained": 0}
                ],
                "holdback_releases": [],
            },
        )
        self.assertEqual(self.engine.state("idem")["status"], "COMPLETED")

        # v2 methods idempotency replay & conflict
        self._create_and_fund("id2", (1000, 1000), review_window=50, holdback_bps=1000, warranty_window=100, cooling_off=20)
        cm1 = self.engine.cancel_milestone("id2", "buyer", "m2", idempotency_key="kcm")
        self.assertEqual(self.engine.cancel_milestone("id2", "buyer", "m2", idempotency_key="kcm"), cm1)
        with self.assertRaises(ConflictError):
            self.engine.cancel_milestone("id2", "buyer", "m1", idempotency_key="kcm")
        pa1 = self.engine.propose_arbiter("id2", "buyer", "arb2", idempotency_key="kpa")
        self.assertEqual(self.engine.propose_arbiter("id2", "buyer", "arb2", idempotency_key="kpa"), pa1)
        with self.assertRaises(ConflictError):
            self.engine.propose_arbiter("id2", "seller", "arb2", idempotency_key="kpa")
        ca1 = self.engine.cancel_arbiter_change("id2", "seller", idempotency_key="kca")
        self.assertEqual(self.engine.cancel_arbiter_change("id2", "seller", idempotency_key="kca"), ca1)
        self.engine.propose_arbiter("id2", "buyer", "arb2")
        self.clock.advance(20)
        fa1 = self.engine.finalize_arbiter_change("id2", "seller", idempotency_key="kfa")
        self.assertEqual(self.engine.finalize_arbiter_change("id2", "seller", idempotency_key="kfa"), fa1)
        self.engine.submit_milestone("id2", "seller", "m1")
        self.engine.approve_milestone("id2", "buyer", "m1")
        rh1 = self.engine.release_holdback("id2", "buyer", idempotency_key="krh")
        self.assertEqual(self.engine.release_holdback("id2", "buyer", idempotency_key="krh"), rh1)
        # Replaying idempotency key from earlier ACTIVE op after COMPLETED still succeeds
        self.assertEqual(self.engine.cancel_milestone("id2", "buyer", "m2", idempotency_key="kcm"), cm1)
        self.assert_invariants(self.engine.state("id2"))


if __name__ == "__main__":
    unittest.main()
