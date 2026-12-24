"""Unit tests for the v2 Escrow & Milestone Settlement Engine."""

from __future__ import annotations

import inspect
import sys
import unittest
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import service  # noqa: E402
from service import (  # noqa: E402
    AuthorizationError,
    ConflictError,
    EscrowEngine,
    EscrowError,
    InvalidStateError,
    NotFoundError,
    ValidationError,
)


class ManualClock:
    def __init__(self, start: int = 0) -> None:
        self.now = start
        self.calls = 0

    def __call__(self) -> int:
        self.calls += 1
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


SNAPSHOT_KEYS = {
    "escrow_id",
    "status",
    "buyer",
    "seller",
    "arbiter",
    "review_window_seconds",
    "holdback_bps",
    "warranty_window_seconds",
    "arbiter_cooling_off_seconds",
    "total_amount",
    "funded_amount",
    "released_total",
    "refunded_total",
    "held_balance",
    "holdback_retained",
    "holdback_released",
    "holdback_refunded",
    "holdback_balance",
    "created_at",
    "funded_at",
    "warranty_ends_at",
    "completed_at",
    "cancelled_at",
    "milestones",
    "active_dispute",
    "dispute_history",
    "pending_arbiter_change",
    "arbiter_history",
}

MILESTONE_KEYS = {
    "milestone_id",
    "amount",
    "status",
    "submitted_at",
    "review_deadline",
    "settled_at",
    "released_amount",
    "refunded_amount",
    "holdback_retained",
}

DISPUTE_HISTORY_KEYS = {
    "kind",
    "milestone_id",
    "raised_by",
    "reason",
    "raised_at",
    "resolved_at",
    "resolved_by",
    "outcome",
    "seller_share_bps",
    "released_amount",
    "refunded_amount",
    "holdback_retained",
}

ARBITER_HISTORY_KEYS = {
    "previous_arbiter",
    "new_arbiter",
    "proposed_by",
    "finalized_by",
    "proposed_at",
    "finalized_at",
}


class EscrowEngineV2Test(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = ManualClock(0)
        self.engine = EscrowEngine(self.clock)

    def _assert_invariants(self, snap: dict) -> None:
        self.assertEqual(set(snap.keys()), SNAPSHOT_KEYS)
        for ms in snap["milestones"]:
            self.assertEqual(set(ms.keys()), MILESTONE_KEYS)
        for entry in snap["dispute_history"]:
            self.assertEqual(set(entry.keys()), DISPUTE_HISTORY_KEYS)
        for entry in snap["arbiter_history"]:
            self.assertEqual(set(entry.keys()), ARBITER_HISTORY_KEYS)
        self.assertEqual(
            snap["released_total"] + snap["refunded_total"] + snap["held_balance"],
            snap["funded_amount"],
        )
        self.assertEqual(
            snap["holdback_balance"],
            snap["holdback_retained"] - snap["holdback_released"] - snap["holdback_refunded"],
        )
        self.assertGreaterEqual(snap["holdback_balance"], 0)
        self.assertLessEqual(snap["holdback_balance"], snap["held_balance"])
        if snap["status"] in ("COMPLETED", "CANCELLED"):
            self.assertEqual(snap["held_balance"], 0)
            self.assertEqual(snap["holdback_balance"], 0)

    def _create(
        self,
        escrow_id: str = "e1",
        milestones: list[dict] | None = None,
        review_window_seconds: int = 60,
        holdback_bps: int = 0,
        warranty_window_seconds: int = 0,
        arbiter_cooling_off_seconds: int = 3600,
        idempotency_key: str | None = None,
    ) -> dict:
        if milestones is None:
            milestones = [
                {"milestone_id": "m1", "amount": 100},
                {"milestone_id": "m2", "amount": 200},
            ]
        return self.engine.create_escrow(
            escrow_id=escrow_id,
            buyer="buyer",
            seller="seller",
            arbiter="arbiter",
            milestones=milestones,
            review_window_seconds=review_window_seconds,
            holdback_bps=holdback_bps,
            warranty_window_seconds=warranty_window_seconds,
            arbiter_cooling_off_seconds=arbiter_cooling_off_seconds,
            idempotency_key=idempotency_key,
        )

    def test_exception_hierarchy_and_v2_signatures(self) -> None:
        for exc_cls in (
            ValidationError,
            AuthorizationError,
            NotFoundError,
            ConflictError,
            InvalidStateError,
        ):
            self.assertTrue(issubclass(exc_cls, EscrowError))
        expected = {
            "__init__": ["self", "clock"],
            "create_escrow": [
                "self",
                "escrow_id",
                "buyer",
                "seller",
                "arbiter",
                "milestones",
                "review_window_seconds",
                "holdback_bps",
                "warranty_window_seconds",
                "arbiter_cooling_off_seconds",
                "idempotency_key",
            ],
            "fund_escrow": ["self", "escrow_id", "actor", "amount", "idempotency_key"],
            "submit_milestone": ["self", "escrow_id", "actor", "milestone_id", "idempotency_key"],
            "approve_milestone": ["self", "escrow_id", "actor", "milestone_id", "idempotency_key"],
            "raise_dispute": ["self", "escrow_id", "actor", "milestone_id", "reason", "idempotency_key"],
            "raise_holdback_dispute": ["self", "escrow_id", "actor", "reason", "idempotency_key"],
            "resolve_dispute": [
                "self",
                "escrow_id",
                "actor",
                "outcome",
                "seller_share_bps",
                "idempotency_key",
            ],
            "release_holdback": ["self", "escrow_id", "actor", "idempotency_key"],
            "cancel_milestone": ["self", "escrow_id", "actor", "milestone_id", "idempotency_key"],
            "cancel_escrow": ["self", "escrow_id", "actor", "idempotency_key"],
            "propose_arbiter": ["self", "escrow_id", "actor", "new_arbiter", "idempotency_key"],
            "cancel_arbiter_change": ["self", "escrow_id", "actor", "idempotency_key"],
            "finalize_arbiter_change": ["self", "escrow_id", "actor", "idempotency_key"],
            "tick": ["self", "escrow_id"],
            "state": ["self", "escrow_id"],
        }
        for name, params in expected.items():
            sig = inspect.signature(getattr(service.EscrowEngine, name))
            self.assertEqual(list(sig.parameters.keys()), params, name)

    def test_v1_compat_no_holdback_skips_warranty(self) -> None:
        s0 = self.engine.create_escrow(
            "e1", "buyer", "seller", "arbiter", [{"milestone_id": "m1", "amount": 100}], 60
        )
        self._assert_invariants(s0)
        self.assertEqual(s0["holdback_bps"], 0)
        self.assertEqual(s0["warranty_window_seconds"], 0)
        self.assertEqual(s0["arbiter_cooling_off_seconds"], 3600)
        self.engine.fund_escrow("e1", "buyer", 100)
        self.engine.submit_milestone("e1", "seller", "m1")
        self.clock.now = 60
        res = self.engine.tick()
        self.assertEqual(
            res,
            {
                "now": 60,
                "released": [
                    {"escrow_id": "e1", "milestone_id": "m1", "amount": 100, "holdback_retained": 0}
                ],
                "holdback_releases": [],
            },
        )
        s_done = self.engine.state("e1")
        self._assert_invariants(s_done)
        self.assertEqual(s_done["status"], "COMPLETED")
        self.assertIsNone(s_done["warranty_ends_at"])

    def test_holdback_validation_boundaries(self) -> None:
        bad_kwargs = [
            dict(holdback_bps=-1, warranty_window_seconds=0),
            dict(holdback_bps=5001, warranty_window_seconds=10),
            dict(holdback_bps=True, warranty_window_seconds=10),
            dict(holdback_bps=100.0, warranty_window_seconds=10),
            dict(holdback_bps=100, warranty_window_seconds=0),
            dict(holdback_bps=100, warranty_window_seconds=-5),
            dict(holdback_bps=0, warranty_window_seconds=10),
            dict(holdback_bps=0, warranty_window_seconds=False),
            dict(arbiter_cooling_off_seconds=0),
            dict(arbiter_cooling_off_seconds=-1),
            dict(arbiter_cooling_off_seconds=True),
            dict(arbiter_cooling_off_seconds=60.0),
        ]
        for overrides in bad_kwargs:
            with self.assertRaises(ValidationError, msg=f"{overrides}"):
                self._create("bad", **overrides)
        ok = self._create("max_hb", holdback_bps=5000, warranty_window_seconds=1, arbiter_cooling_off_seconds=1)
        self.assertEqual(ok["holdback_bps"], 5000)

    def test_holdback_approve_tick_warranty_and_early_release(self) -> None:
        self._create("e1", holdback_bps=1000, warranty_window_seconds=300, review_window_seconds=60)
        self.engine.fund_escrow("e1", "buyer", 300)
        self.engine.submit_milestone("e1", "seller", "m1")
        s1 = self.engine.approve_milestone("e1", "buyer", "m1")
        self._assert_invariants(s1)
        self.assertEqual(s1["released_total"], 90)
        self.assertEqual(s1["holdback_retained"], 10)
        self.assertEqual(s1["holdback_balance"], 10)
        self.assertEqual(s1["held_balance"], 210)
        self.assertEqual(s1["milestones"][0]["released_amount"], 90)
        self.assertEqual(s1["milestones"][0]["holdback_retained"], 10)

        self.engine.submit_milestone("e1", "seller", "m2")
        self.clock.now = 60
        t1 = self.engine.tick()
        self.assertEqual(
            t1,
            {
                "now": 60,
                "released": [
                    {"escrow_id": "e1", "milestone_id": "m2", "amount": 180, "holdback_retained": 20}
                ],
                "holdback_releases": [],
            },
        )
        sw = self.engine.state("e1")
        self._assert_invariants(sw)
        self.assertEqual(sw["status"], "WARRANTY")
        self.assertEqual(sw["warranty_ends_at"], 360)
        self.assertEqual(sw["holdback_balance"], 30)
        self.assertEqual(sw["held_balance"], 30)

        # Before expiry, tick skips holdback.
        self.clock.now = 359
        self.assertEqual(self.engine.tick(), {"now": 359, "released": [], "holdback_releases": []})

        # Early release by buyer completes escrow.
        self.assertRaises(AuthorizationError, self.engine.release_holdback, "e1", "seller")
        sd = self.engine.release_holdback("e1", "buyer")
        self._assert_invariants(sd)
        self.assertEqual(sd["status"], "COMPLETED")
        self.assertEqual(sd["completed_at"], 359)
        self.assertEqual(sd["released_total"], 300)
        self.assertEqual(sd["holdback_released"], 30)
        self.assertEqual(sd["holdback_balance"], 0)

        # Separate escrow: tick auto-releases warranty holdback at exact warranty_ends_at.
        self._create("e2", milestones=[{"milestone_id": "m1", "amount": 100}], holdback_bps=1500, warranty_window_seconds=100)
        self.engine.fund_escrow("e2", "buyer", 100)
        self.engine.submit_milestone("e2", "seller", "m1")
        self.engine.approve_milestone("e2", "buyer", "m1")  # warranty_ends_at = 359 + 100 = 459
        self.clock.now = 459
        t2 = self.engine.tick()
        self.assertEqual(
            t2,
            {"now": 459, "released": [], "holdback_releases": [{"escrow_id": "e2", "amount": 15}]},
        )
        self.assertEqual(self.engine.state("e2")["status"], "COMPLETED")
        self._assert_invariants(self.engine.state("e2"))

    def test_milestone_dispute_applies_holdback_to_seller_gross_only(self) -> None:
        # v2 Q1: release and split withhold holdback from seller_gross; buyer refund unaffected.
        self._create(
            "e_disp",
            milestones=[
                {"milestone_id": "m1", "amount": 101},
                {"milestone_id": "m2", "amount": 101},
                {"milestone_id": "m3", "amount": 100},
            ],
            holdback_bps=1000,
            warranty_window_seconds=200,
        )
        self.engine.fund_escrow("e_disp", "buyer", 302)

        # split: seller_gross = (101 * 5000)//10000 = 50, refund = 51, retained = (50 * 1000)//10000 = 5, net = 45
        self.engine.submit_milestone("e_disp", "seller", "m1")
        self.engine.raise_dispute("e_disp", "buyer", "m1", "partial")
        r1 = self.engine.resolve_dispute("e_disp", "arbiter", "split", 5000)
        self._assert_invariants(r1)
        self.assertEqual(r1["milestones"][0]["released_amount"], 45)
        self.assertEqual(r1["milestones"][0]["refunded_amount"], 51)
        self.assertEqual(r1["milestones"][0]["holdback_retained"], 5)
        self.assertEqual(r1["dispute_history"][0]["kind"], "milestone")
        self.assertEqual(r1["dispute_history"][0]["released_amount"], 45)
        self.assertEqual(r1["dispute_history"][0]["refunded_amount"], 51)
        self.assertEqual(r1["dispute_history"][0]["holdback_retained"], 5)

        # release: seller_gross = 101, retained = (101 * 1000)//10000 = 10, net = 91
        self.engine.submit_milestone("e_disp", "seller", "m2")
        self.engine.raise_dispute("e_disp", "seller", "m2", "ok")
        r2 = self.engine.resolve_dispute("e_disp", "arbiter", "release")
        self._assert_invariants(r2)
        self.assertEqual(r2["milestones"][1]["released_amount"], 91)
        self.assertEqual(r2["milestones"][1]["refunded_amount"], 0)
        self.assertEqual(r2["milestones"][1]["holdback_retained"], 10)
        self.assertEqual(r2["dispute_history"][1]["holdback_retained"], 10)

        # refund: seller_gross = 0, retained = 0, refund = 100 -> enters WARRANTY with hb=15
        self.engine.submit_milestone("e_disp", "seller", "m3")
        self.engine.raise_dispute("e_disp", "buyer", "m3", "bad")
        r3 = self.engine.resolve_dispute("e_disp", "arbiter", "refund")
        self._assert_invariants(r3)
        self.assertEqual(r3["status"], "WARRANTY")
        self.assertEqual(r3["holdback_balance"], 15)
        self.assertEqual(r3["dispute_history"][2]["holdback_retained"], 0)

    def test_holdback_dispute_time_finality_and_split(self) -> None:
        self._create("e_hb", milestones=[{"milestone_id": "m1", "amount": 1010}], holdback_bps=1000, warranty_window_seconds=100)
        self.engine.fund_escrow("e_hb", "buyer", 1010)
        self.engine.submit_milestone("e_hb", "seller", "m1")
        self.engine.approve_milestone("e_hb", "buyer", "m1")  # hb = 101, warranty_ends_at = 100

        # Cannot raise outside WARRANTY or at/after warranty_ends_at.
        self.clock.now = 100
        with self.assertRaises(InvalidStateError):
            self.engine.raise_holdback_dispute("e_hb", "buyer", "too late")
        # Q7 discretion: release_holdback still works at warranty_ends_at before tick().
        sd = self.engine.release_holdback("e_hb", "buyer")
        self.assertEqual(sd["status"], "COMPLETED")
        self.assertEqual(sd["holdback_released"], 101)

        # Second escrow: raise holdback dispute at warranty_ends_at - 1 and split odd hb=101.
        self._create("e_hb2", milestones=[{"milestone_id": "m1", "amount": 1010}], holdback_bps=1000, warranty_window_seconds=100)
        self.clock.now = 200
        self.engine.fund_escrow("e_hb2", "buyer", 1010)
        self.engine.submit_milestone("e_hb2", "seller", "m1")
        self.engine.approve_milestone("e_hb2", "buyer", "m1")  # warranty_ends_at = 300
        self.clock.now = 299
        s_disp = self.engine.raise_holdback_dispute("e_hb2", "buyer", "defect found")
        self.assertEqual(s_disp["status"], "DISPUTED")
        self.assertEqual(s_disp["active_dispute"]["kind"], "holdback")
        self.assertIsNone(s_disp["active_dispute"]["milestone_id"])

        # tick skips DISPUTED holdback even past warranty_ends_at; release_holdback rejected.
        self.clock.now = 400
        self.assertEqual(self.engine.tick("e_hb2"), {"now": 400, "released": [], "holdback_releases": []})
        with self.assertRaises(InvalidStateError):
            self.engine.release_holdback("e_hb2", "buyer")

        s_res = self.engine.resolve_dispute("e_hb2", "arbiter", "split", 5000)
        self._assert_invariants(s_res)
        self.assertEqual(s_res["status"], "COMPLETED")
        self.assertEqual(s_res["holdback_released"], 50)
        self.assertEqual(s_res["holdback_refunded"], 51)
        self.assertEqual(s_res["holdback_balance"], 0)
        self.assertEqual(s_res["released_total"], 909 + 50)
        self.assertEqual(s_res["refunded_total"], 51)
        self.assertEqual(s_res["warranty_ends_at"], 300)
        h = s_res["dispute_history"][0]
        self.assertEqual(h["kind"], "holdback")
        self.assertIsNone(h["milestone_id"])
        self.assertEqual(h["holdback_retained"], 0)

    def test_cancel_milestone_and_mixed_terminal_transitions(self) -> None:
        # v2 Q2: RELEASED (hb > 0) + cancel_milestone(m2) -> WARRANTY!
        self._create("e_mw", holdback_bps=1000, warranty_window_seconds=200)
        self.engine.fund_escrow("e_mw", "buyer", 300)
        self.engine.submit_milestone("e_mw", "seller", "m1")
        self.engine.approve_milestone("e_mw", "buyer", "m1")  # hb=10, released=90
        self.clock.now = 50
        sw = self.engine.cancel_milestone("e_mw", "buyer", "m2")
        self._assert_invariants(sw)
        self.assertEqual(sw["status"], "WARRANTY")
        self.assertEqual(sw["warranty_ends_at"], 250)
        self.assertEqual(sw["refunded_total"], 200)
        self.assertEqual(sw["holdback_balance"], 10)
        self.assertEqual(sw["milestones"][1]["status"], "CANCELLED")
        self.assertEqual(sw["milestones"][1]["settled_at"], 50)

        # holdback_bps=0: RELEASED + cancel_milestone(m2) -> COMPLETED.
        self._create("e_mc")
        self.engine.fund_escrow("e_mc", "buyer", 300)
        self.engine.submit_milestone("e_mc", "seller", "m1")
        self.engine.approve_milestone("e_mc", "buyer", "m1")
        sc = self.engine.cancel_milestone("e_mc", "buyer", "m2")
        self._assert_invariants(sc)
        self.assertEqual(sc["status"], "COMPLETED")
        self.assertEqual(sc["completed_at"], 50)

        # REFUNDED + cancel_milestone(m2) -> COMPLETED.
        self._create("e_mr")
        self.engine.fund_escrow("e_mr", "buyer", 300)
        self.engine.submit_milestone("e_mr", "seller", "m1")
        self.engine.raise_dispute("e_mr", "buyer", "m1", "fail")
        self.engine.resolve_dispute("e_mr", "arbiter", "refund")
        sr = self.engine.cancel_milestone("e_mr", "buyer", "m2")
        self._assert_invariants(sr)
        self.assertEqual(sr["status"], "COMPLETED")

        # Reverse order: cancel_milestone(m1) first, then approve m2 with holdback -> WARRANTY.
        self._create("e_rev", holdback_bps=1000, warranty_window_seconds=100)
        self.engine.fund_escrow("e_rev", "buyer", 300)
        self.engine.cancel_milestone("e_rev", "buyer", "m1")
        # Q6 discretion: cancel_escrow after cancel_milestone raises InvalidStateError.
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e_rev", "buyer")
        self.engine.submit_milestone("e_rev", "seller", "m2")
        s_rev = self.engine.approve_milestone("e_rev", "buyer", "m2")
        self._assert_invariants(s_rev)
        self.assertEqual(s_rev["status"], "WARRANTY")
        self.assertEqual(s_rev["holdback_balance"], 20)

        # Cancelling all milestones via cancel_milestone -> CANCELLED (C2.3).
        self._create("e_allc")
        self.engine.fund_escrow("e_allc", "buyer", 300)
        self.engine.cancel_milestone("e_allc", "buyer", "m1")
        s_allc = self.engine.cancel_milestone("e_allc", "buyer", "m2")
        self._assert_invariants(s_allc)
        self.assertEqual(s_allc["status"], "CANCELLED")
        self.assertEqual(s_allc["cancelled_at"], 50)
        self.assertIsNone(s_allc["completed_at"])

        # Cancelling PENDING m2 while m1 is SUBMITTED (even overdue) succeeds; cancelling SUBMITTED fails.
        self._create("e_sub", review_window_seconds=10)
        self.engine.fund_escrow("e_sub", "buyer", 300)
        self.engine.submit_milestone("e_sub", "seller", "m1")
        self.clock.now = 100
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_milestone("e_sub", "buyer", "m1")
        s_sub = self.engine.cancel_milestone("e_sub", "buyer", "m2")
        self.assertEqual(s_sub["status"], "ACTIVE")
        self.assertEqual(s_sub["milestones"][1]["status"], "CANCELLED")

    def test_arbiter_replacement_counterparty_confirm_and_dispute_freeze(self) -> None:
        self._create("e_arb", arbiter_cooling_off_seconds=100, holdback_bps=1000, warranty_window_seconds=500)
        # Allowed in CREATED.
        sp = self.engine.propose_arbiter("e_arb", "buyer", "arb2")
        self.assertEqual(
            sp["pending_arbiter_change"],
            {"new_arbiter": "arb2", "proposed_by": "buyer", "proposed_at": 0, "effective_at": 100},
        )
        # Duplicate proposal (even same new_arbiter) raises ConflictError; invalid raises ValidationError first.
        with self.assertRaises(ConflictError):
            self.engine.propose_arbiter("e_arb", "seller", "arb2")
        with self.assertRaises(ValidationError):
            self.engine.propose_arbiter("e_arb", "seller", "buyer")
        with self.assertRaises(ValidationError):
            self.engine.propose_arbiter("e_arb", "seller", "   ")
        with self.assertRaises(AuthorizationError):
            self.engine.propose_arbiter("e_arb", "arbiter", "arb3")

        # Cancel by counterparty succeeds; cancel when none pending raises InvalidStateError.
        self.engine.cancel_arbiter_change("e_arb", "seller")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_arbiter_change("e_arb", "buyer")

        # Re-propose in ACTIVE; tick does not auto-finalize.
        self.engine.fund_escrow("e_arb", "buyer", 300)
        self.clock.now = 10
        self.engine.propose_arbiter("e_arb", "buyer", "arb2")  # effective_at = 110
        self.clock.now = 109
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("e_arb", "seller")

        # Q3: proposer, current arbiter, proposed new_arbiter, and stranger are all rejected.
        self.clock.now = 110
        self.assertEqual(self.engine.tick("e_arb"), {"now": 110, "released": [], "holdback_releases": []})
        for bad_actor in ("buyer", "arbiter", "arb2", "stranger"):
            with self.assertRaises(AuthorizationError, msg=bad_actor):
                self.engine.finalize_arbiter_change("e_arb", bad_actor)
        self.assertEqual(self.engine.state("e_arb")["arbiter"], "arbiter")
        self.assertIsNotNone(self.engine.state("e_arb")["pending_arbiter_change"])

        # Q4: entering DISPUTED freezes propose, cancel, and finalize (even pre-dispute proposal).
        self.engine.submit_milestone("e_arb", "seller", "m1")
        self.engine.raise_dispute("e_arb", "buyer", "m1", "freeze test")
        with self.assertRaises(InvalidStateError):
            self.engine.propose_arbiter("e_arb", "seller", "arb3")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_arbiter_change("e_arb", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("e_arb", "seller")
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("e_arb", "buyer")

        # Original arbiter resolves m1 -> back to ACTIVE -> counterparty finalizes -> arb2 takes over.
        self.engine.resolve_dispute("e_arb", "arbiter", "release")
        sf = self.engine.finalize_arbiter_change("e_arb", "seller")
        self.assertEqual(sf["arbiter"], "arb2")
        self.assertIsNone(sf["pending_arbiter_change"])
        self.assertEqual(
            sf["arbiter_history"],
            [
                {
                    "previous_arbiter": "arbiter",
                    "new_arbiter": "arb2",
                    "proposed_by": "buyer",
                    "finalized_by": "seller",
                    "proposed_at": 10,
                    "finalized_at": 110,
                }
            ],
        )

        # Previous arbiter loses authorization; new arbiter resolves m2 dispute.
        self.engine.submit_milestone("e_arb", "seller", "m2")
        self.engine.raise_dispute("e_arb", "seller", "m2", "check auth")
        with self.assertRaises(AuthorizationError):
            self.engine.resolve_dispute("e_arb", "arbiter", "refund")
        self.engine.resolve_dispute("e_arb", "arb2", "refund")

        # Allowed in WARRANTY; sequential replacement back to former arbiter (Q5 discretion).
        self.assertEqual(self.engine.state("e_arb")["status"], "WARRANTY")
        self.clock.now = 120
        self.engine.propose_arbiter("e_arb", "seller", "arbiter")  # effective_at = 220
        self.clock.now = 220
        s_back = self.engine.finalize_arbiter_change("e_arb", "buyer")
        self.assertEqual(s_back["arbiter"], "arbiter")
        self.assertEqual(len(s_back["arbiter_history"]), 2)

    def test_v2_idempotency_and_create_default_fingerprint(self) -> None:
        # Q8 discretion: omitted defaults match explicit defaults; mismatched values raise ConflictError.
        s0 = self.engine.create_escrow(
            "e1", "buyer", "seller", "arbiter", [{"milestone_id": "m1", "amount": 100}], 60, idempotency_key="kc"
        )
        s_replay = self.engine.create_escrow(
            "e1",
            "buyer",
            "seller",
            "arbiter",
            [{"milestone_id": "m1", "amount": 100}],
            60,
            holdback_bps=0,
            warranty_window_seconds=0,
            arbiter_cooling_off_seconds=3600,
            idempotency_key="kc",
        )
        self.assertEqual(s_replay, s0)
        with self.assertRaises(ConflictError):
            self.engine.create_escrow(
                "e1",
                "buyer",
                "seller",
                "arbiter",
                [{"milestone_id": "m1", "amount": 100}],
                60,
                holdback_bps=100,
                warranty_window_seconds=60,
                idempotency_key="kc",
            )

        # Idempotency across all new mutating methods (incl. conflict on op/actor/args mismatch).
        self._create("e2", holdback_bps=1000, warranty_window_seconds=100, arbiter_cooling_off_seconds=10)
        self.engine.fund_escrow("e2", "buyer", 300)
        sp = self.engine.propose_arbiter("e2", "buyer", "arb2", idempotency_key="kp")
        self.assertEqual(self.engine.propose_arbiter("e2", "buyer", "arb2", idempotency_key="kp"), sp)
        with self.assertRaises(ConflictError):
            self.engine.propose_arbiter("e2", "buyer", "arb3", idempotency_key="kp")
        with self.assertRaises(ConflictError):
            self.engine.cancel_arbiter_change("e2", "seller", idempotency_key="kp")

        sc = self.engine.cancel_arbiter_change("e2", "seller", idempotency_key="kx")
        self.assertEqual(self.engine.cancel_arbiter_change("e2", "seller", idempotency_key="kx"), sc)
        self.engine.propose_arbiter("e2", "buyer", "arb2")
        self.clock.now = 10
        sf = self.engine.finalize_arbiter_change("e2", "seller", idempotency_key="kf")
        self.assertEqual(self.engine.finalize_arbiter_change("e2", "seller", idempotency_key="kf"), sf)

        scm = self.engine.cancel_milestone("e2", "buyer", "m2", idempotency_key="kcm")
        self.assertEqual(self.engine.cancel_milestone("e2", "buyer", "m2", idempotency_key="kcm"), scm)
        self.engine.submit_milestone("e2", "seller", "m1")
        self.engine.approve_milestone("e2", "buyer", "m1")  # WARRANTY, warranty_ends_at = 110
        shd = self.engine.raise_holdback_dispute("e2", "buyer", "late issue", idempotency_key="khd")
        with self.assertRaises(ConflictError):
            self.engine.raise_holdback_dispute("e2", "seller", "late issue", idempotency_key="khd")
        self.assertEqual(
            self.engine.raise_holdback_dispute("e2", "buyer", "late issue", idempotency_key="khd"),
            shd,
        )
        self.engine.resolve_dispute("e2", "arb2", "release")
        # Replay still returns original WARRANTY->DISPUTED snapshot even after COMPLETED.
        self.assertEqual(
            self.engine.raise_holdback_dispute("e2", "buyer", "late issue", idempotency_key="khd"),
            shd,
        )

    def test_v1_regressions_dispute_freeze_overdue_and_cancel(self) -> None:
        self._create(
            "e_reg",
            milestones=[
                {"milestone_id": "m1", "amount": 10},
                {"milestone_id": "m2", "amount": 10},
                {"milestone_id": "m3", "amount": 10},
            ],
            review_window_seconds=60,
        )
        self.engine.fund_escrow("e_reg", "buyer", 30)
        self.engine.submit_milestone("e_reg", "seller", "m3")  # deadline 60
        self.clock.now = 10
        self.engine.submit_milestone("e_reg", "seller", "m1")  # deadline 70
        self.clock.now = 20
        self.engine.submit_milestone("e_reg", "seller", "m2")  # deadline 80

        # Time finality for raise_dispute (v1 Q2).
        self.clock.now = 60
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e_reg", "buyer", "m3", "too late")

        # Freeze pauses only review_deadline > raised_at (v1 Q3).
        self.engine.raise_dispute("e_reg", "buyer", "m1", "in time")
        self.clock.now = 100
        resolved = self.engine.resolve_dispute("e_reg", "arbiter", "release")
        ms_map = {m["milestone_id"]: m for m in resolved["milestones"]}
        self.assertEqual(ms_map["m2"]["review_deadline"], 120)  # 80 + 40
        self.assertEqual(ms_map["m3"]["review_deadline"], 60)  # not shifted (60 <= 60)

        # cancel_escrow rejected once any milestone settled (v1 Q4/Q5).
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e_reg", "buyer")

        # Deep-copy isolation.
        snap = self.engine.state("e_reg")
        snap["arbiter_history"].append({"x": 1})
        self.assertEqual(self.engine.state("e_reg")["arbiter_history"], [])


if __name__ == "__main__":
    unittest.main()
