"""Unit tests for Escrow & Milestone Settlement Engine (v2)."""

from __future__ import annotations

import importlib.util
import inspect
import sys
import unittest
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


service = _load_module("escrow_v2_service", _HERE / "service.py")
api_v2 = _load_module(
    "escrow_v2_api_ref",
    _HERE.parents[2] / "targets" / "escrow" / "api_v2.py",
)

EscrowEngine = service.EscrowEngine
EscrowError = service.EscrowError
ValidationError = service.ValidationError
AuthorizationError = service.AuthorizationError
NotFoundError = service.NotFoundError
ConflictError = service.ConflictError
InvalidStateError = service.InvalidStateError

EXPECTED_SNAPSHOT_KEYS = {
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

EXPECTED_MILESTONE_KEYS = {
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

EXPECTED_ACTIVE_DISPUTE_KEYS = {"kind", "milestone_id", "raised_by", "reason", "raised_at"}
EXPECTED_HISTORY_KEYS = {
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
EXPECTED_PENDING_ARBITER_KEYS = {"new_arbiter", "proposed_by", "proposed_at", "effective_at"}
EXPECTED_ARBITER_HISTORY_KEYS = {
    "previous_arbiter",
    "new_arbiter",
    "proposed_by",
    "finalized_by",
    "proposed_at",
    "finalized_at",
}


class FakeClock:
    def __init__(self, initial: int = 0) -> None:
        self.value: Any = initial
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        return self.value

    def advance(self, seconds: int) -> None:
        self.value += seconds


class InvariantMixin:
    def assert_invariants(self, snap: dict[str, Any]) -> None:
        self.assertEqual(set(snap.keys()), EXPECTED_SNAPSHOT_KEYS)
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
        if snap["status"] == "CREATED":
            self.assertEqual(snap["funded_amount"], 0)
        elif snap["status"] == "CANCELLED":
            if snap["funded_at"] is None:
                self.assertEqual(snap["funded_amount"], 0)
            else:
                self.assertEqual(snap["funded_amount"], snap["total_amount"])
        else:
            self.assertEqual(snap["funded_amount"], snap["total_amount"])
        if snap["status"] in {"COMPLETED", "CANCELLED"}:
            self.assertEqual(snap["held_balance"], 0)
            self.assertEqual(snap["holdback_balance"], 0)
        if snap["status"] == "WARRANTY":
            self.assertGreater(snap["holdback_balance"], 0)
            self.assertIsNotNone(snap["warranty_ends_at"])
        self.assertEqual(sum(m["amount"] for m in snap["milestones"]), snap["total_amount"])
        for m in snap["milestones"]:
            self.assertEqual(set(m.keys()), EXPECTED_MILESTONE_KEYS)
            self.assertEqual(
                m["released_amount"] + m["refunded_amount"] + m["holdback_retained"] <= m["amount"],
                True,
            )
            if m["status"] in {"RELEASED", "REFUNDED", "SPLIT", "CANCELLED"} and snap["funded_at"] is not None:
                self.assertEqual(
                    m["released_amount"] + m["refunded_amount"] + m["holdback_retained"],
                    m["amount"],
                )
        if snap["active_dispute"] is not None:
            self.assertEqual(set(snap["active_dispute"].keys()), EXPECTED_ACTIVE_DISPUTE_KEYS)
            if snap["active_dispute"]["kind"] == "holdback":
                self.assertIsNone(snap["active_dispute"]["milestone_id"])
            else:
                self.assertEqual(snap["active_dispute"]["kind"], "milestone")
                self.assertIsNotNone(snap["active_dispute"]["milestone_id"])
        for entry in snap["dispute_history"]:
            self.assertEqual(set(entry.keys()), EXPECTED_HISTORY_KEYS)
        if snap["pending_arbiter_change"] is not None:
            self.assertEqual(set(snap["pending_arbiter_change"].keys()), EXPECTED_PENDING_ARBITER_KEYS)
        for entry in snap["arbiter_history"]:
            self.assertEqual(set(entry.keys()), EXPECTED_ARBITER_HISTORY_KEYS)


class TestApiV2Contract(unittest.TestCase):
    def test_exception_hierarchy(self) -> None:
        for cls_name in (
            "ValidationError",
            "AuthorizationError",
            "NotFoundError",
            "ConflictError",
            "InvalidStateError",
        ):
            self.assertTrue(issubclass(getattr(service, cls_name), EscrowError))

    def test_signatures_match_api_v2(self) -> None:
        ref_cls = api_v2.EscrowEngine
        for name in (
            "__init__",
            "create_escrow",
            "fund_escrow",
            "submit_milestone",
            "approve_milestone",
            "raise_dispute",
            "raise_holdback_dispute",
            "resolve_dispute",
            "release_holdback",
            "cancel_milestone",
            "cancel_escrow",
            "propose_arbiter",
            "cancel_arbiter_change",
            "finalize_arbiter_change",
            "tick",
            "state",
        ):
            ref_sig = inspect.signature(getattr(ref_cls, name))
            impl_sig = inspect.signature(getattr(EscrowEngine, name))
            self.assertEqual(list(ref_sig.parameters.keys()), list(impl_sig.parameters.keys()), name)
            for pname, ref_param in ref_sig.parameters.items():
                impl_param = impl_sig.parameters[pname]
                self.assertEqual(ref_param.default, impl_param.default, f"{name}.{pname}")
                self.assertEqual(ref_param.kind, impl_param.kind, f"{name}.{pname}")


class TestV1Regressions(InvariantMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(100)
        self.engine = EscrowEngine(self.clock)

    def test_zero_holdback_defaults_and_backward_compatibility(self) -> None:
        snap = self.engine.create_escrow(
            "e1",
            "b",
            "s",
            "a",
            [{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 500}],
            60,
        )
        self.assert_invariants(snap)
        self.assertEqual(snap["holdback_bps"], 0)
        self.assertEqual(snap["warranty_window_seconds"], 0)
        self.assertEqual(snap["arbiter_cooling_off_seconds"], 3600)
        self.assertIsNone(snap["warranty_ends_at"])
        self.assertIsNone(snap["pending_arbiter_change"])
        self.assertEqual(snap["arbiter_history"], [])

        self.engine.fund_escrow("e1", "b", 1500)
        self.engine.submit_milestone("e1", "s", "m1")
        snap = self.engine.approve_milestone("e1", "b", "m1")
        self.assert_invariants(snap)
        self.assertEqual(snap["released_total"], 1000)
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 0)

        self.engine.submit_milestone("e1", "s", "m2")
        self.clock.advance(60)
        res = self.engine.tick()
        self.assertEqual(
            res,
            {
                "now": 160,
                "released": [
                    {"escrow_id": "e1", "milestone_id": "m2", "amount": 500, "holdback_retained": 0}
                ],
                "holdback_releases": [],
            },
        )
        final = self.engine.state("e1")
        self.assert_invariants(final)
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["completed_at"], 160)
        self.assertIsNone(final["warranty_ends_at"])

    def test_v1_dispute_pause_split_rounding_finality_and_cancel_rules(self) -> None:
        self.engine.create_escrow(
            "e1",
            "b",
            "s",
            "a",
            [
                {"milestone_id": "m1", "amount": 101},
                {"milestone_id": "m2", "amount": 200},
                {"milestone_id": "m3", "amount": 300},
            ],
            100,
        )
        self.engine.fund_escrow("e1", "b", 601)
        self.engine.submit_milestone("e1", "s", "m1")  # deadline 200
        self.clock.value = 120
        self.engine.submit_milestone("e1", "s", "m2")  # deadline 220

        # Cancel escrow rejected once any milestone submitted
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e1", "b")

        # Dispute m1 at t=150; whole-escrow freeze applies
        self.clock.value = 150
        self.engine.raise_dispute("e1", "b", "m1", "quality")
        with self.assertRaises(InvalidStateError):
            self.engine.submit_milestone("e1", "s", "m3")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "b", "m2", "another")

        # Resolve at t=250 (pause=100): split 5000 bps favors buyer (50 seller, 51 buyer)
        self.clock.value = 250
        snap = self.engine.resolve_dispute("e1", "a", "split", seller_share_bps=5000)
        self.assert_invariants(snap)
        ms = {m["milestone_id"]: m for m in snap["milestones"]}
        self.assertEqual(ms["m1"]["released_amount"], 50)
        self.assertEqual(ms["m1"]["refunded_amount"], 51)
        self.assertEqual(ms["m2"]["review_deadline"], 320)  # 220 + 100
        self.assertEqual(snap["dispute_history"][0]["kind"], "milestone")
        self.assertEqual(snap["dispute_history"][0]["holdback_retained"], 0)

        # Time-based finality blocks raise_dispute at deadline
        self.clock.value = 320
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "b", "m2", "too late")


class TestHoldbackAndWarranty(InvariantMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(0)
        self.engine = EscrowEngine(self.clock)

    def test_create_escrow_holdback_and_cooling_off_validation(self) -> None:
        for bad_hb in (-1, 5001, True, False, 100.0, "100", None):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow(
                    "bad", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}], 60, holdback_bps=bad_hb  # type: ignore[arg-type]
                )
        # holdback_bps == 0 requires warranty_window_seconds == 0
        for bad_ww in (1, -1, True, False, 0.0):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow(
                    "bad", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}], 60, 0, bad_ww  # type: ignore[arg-type]
                )
        # holdback_bps > 0 requires warranty_window_seconds > 0
        for bad_ww in (0, -10, True, False, 10.0):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow(
                    "bad", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}], 60, 1000, bad_ww  # type: ignore[arg-type]
                )
        # arbiter_cooling_off_seconds must be strictly positive int
        for bad_co in (0, -1, True, False, 3600.0, "3600"):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow(
                    "bad",
                    "b",
                    "s",
                    "a",
                    [{"milestone_id": "m1", "amount": 100}],
                    60,
                    arbiter_cooling_off_seconds=bad_co,  # type: ignore[arg-type]
                )
        # Boundary values succeed
        snap = self.engine.create_escrow(
            "max_hb", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}], 60, 5000, 1, 1
        )
        self.assert_invariants(snap)
        self.assertEqual(snap["holdback_bps"], 5000)

    def test_approve_and_tick_retention_and_early_release(self) -> None:
        self.engine.create_escrow(
            "h1",
            "b",
            "s",
            "a",
            [{"milestone_id": "m1", "amount": 1005}, {"milestone_id": "m2", "amount": 333}],
            50,
            holdback_bps=1000,
            warranty_window_seconds=200,
        )
        self.engine.fund_escrow("h1", "b", 1338)
        self.engine.submit_milestone("h1", "s", "m1")
        snap = self.engine.approve_milestone("h1", "b", "m1")
        self.assert_invariants(snap)
        # retained = (1005 * 1000) // 10000 = 100, net = 905
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["released_total"], 905)
        self.assertEqual(snap["holdback_retained"], 100)
        self.assertEqual(snap["holdback_balance"], 100)
        self.assertEqual(snap["held_balance"], 433)  # 333 + 100
        self.assertEqual(snap["milestones"][0]["released_amount"], 905)
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 100)

        # release_holdback rejected while ACTIVE
        with self.assertRaises(InvalidStateError):
            self.engine.release_holdback("h1", "b")

        # tick releases m2: retained = (333 * 1000) // 10000 = 33, net = 300
        self.engine.submit_milestone("h1", "s", "m2")
        self.clock.advance(50)
        res = self.engine.tick()
        self.assertEqual(
            res,
            {
                "now": 50,
                "released": [
                    {"escrow_id": "h1", "milestone_id": "m2", "amount": 300, "holdback_retained": 33}
                ],
                "holdback_releases": [],
            },
        )
        snap = self.engine.state("h1")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["warranty_ends_at"], 250)
        self.assertEqual(snap["holdback_retained"], 133)
        self.assertEqual(snap["holdback_balance"], 133)
        self.assertEqual(snap["held_balance"], 133)
        self.assertIsNone(snap["completed_at"])

        # tick before warranty_ends_at does nothing
        self.clock.value = 249
        self.assertEqual(self.engine.tick(), {"now": 249, "released": [], "holdback_releases": []})

        # Unauthorized actors cannot release holdback
        for bad in ("s", "a", "stranger"):
            with self.assertRaises(AuthorizationError):
                self.engine.release_holdback("h1", bad)

        # Buyer releases holdback early
        snap = self.engine.release_holdback("h1", "b", idempotency_key="rh1")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 249)
        self.assertEqual(snap["holdback_released"], 133)
        self.assertEqual(snap["holdback_balance"], 0)
        self.assertEqual(snap["released_total"], 1338)
        self.assertEqual(snap["held_balance"], 0)
        self.assertEqual(snap["warranty_ends_at"], 250)

        # Replay works; new key raises InvalidStateError
        self.clock.advance(100)
        self.assertEqual(self.engine.release_holdback("h1", "b", idempotency_key="rh1"), snap)
        with self.assertRaises(ConflictError):
            self.engine.release_holdback("h1", "s", idempotency_key="rh1")
        with self.assertRaises(InvalidStateError):
            self.engine.release_holdback("h1", "b")

    def test_warranty_tick_expiry_and_zero_cent_holdback(self) -> None:
        # amount=1 with holdback_bps=1000 yields retained=0 -> straight to COMPLETED
        self.engine.create_escrow(
            "tiny", "b", "s", "a", [{"milestone_id": "m1", "amount": 1}], 10, 1000, 100
        )
        self.engine.fund_escrow("tiny", "b", 1)
        self.engine.submit_milestone("tiny", "s", "m1")
        snap = self.engine.approve_milestone("tiny", "b", "m1")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["holdback_retained"], 0)
        self.assertEqual(snap["released_total"], 1)

        # Standard warranty auto-release on tick at exact warranty_ends_at
        self.engine.create_escrow(
            "w1", "b", "s", "a", [{"milestone_id": "m1", "amount": 1000}], 10, 2000, 100
        )
        self.engine.fund_escrow("w1", "b", 1000)
        self.engine.submit_milestone("w1", "s", "m1")
        self.engine.approve_milestone("w1", "b", "m1")
        self.assertEqual(self.engine.state("w1")["warranty_ends_at"], 100)

        self.clock.value = 100
        res = self.engine.tick("w1")
        self.assertEqual(
            res,
            {"now": 100, "released": [], "holdback_releases": [{"escrow_id": "w1", "amount": 200}]},
        )
        snap = self.engine.state("w1")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 100)
        self.assertEqual(snap["released_total"], 1000)
        self.assertEqual(snap["holdback_released"], 200)
        self.assertEqual(self.engine.tick("w1"), {"now": 100, "released": [], "holdback_releases": []})

    def test_v2_q1_holdback_applies_to_milestone_dispute_rulings_and_holdback_disputes(self) -> None:
        # Milestone dispute with split: amount=1001, seller_share_bps=5000, holdback_bps=1000
        # seller_gross = 500, buyer_refund = 501, retained = 50, net_release = 450
        self.engine.create_escrow(
            "d1", "b", "s", "a", [{"milestone_id": "m1", "amount": 1001}], 50, 1000, 100
        )
        self.engine.fund_escrow("d1", "b", 1001)
        self.engine.submit_milestone("d1", "s", "m1")
        self.engine.raise_dispute("d1", "b", "m1", "partial")
        snap = self.engine.resolve_dispute("d1", "a", "split", seller_share_bps=5000)
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["warranty_ends_at"], 100)
        self.assertEqual(snap["milestones"][0]["status"], "SPLIT")
        self.assertEqual(snap["milestones"][0]["released_amount"], 450)
        self.assertEqual(snap["milestones"][0]["refunded_amount"], 501)
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 50)
        self.assertEqual(snap["released_total"], 450)
        self.assertEqual(snap["refunded_total"], 501)
        self.assertEqual(snap["holdback_retained"], 50)
        self.assertEqual(snap["holdback_balance"], 50)
        self.assertEqual(snap["held_balance"], 50)
        self.assertEqual(snap["dispute_history"][0]["kind"], "milestone")
        self.assertEqual(snap["dispute_history"][0]["holdback_retained"], 50)

        # Holdback dispute rejected at warranty_ends_at
        self.clock.value = 100
        with self.assertRaises(InvalidStateError):
            self.engine.raise_holdback_dispute("d1", "b", "too late")
        self.assertEqual(self.engine.state("d1")["status"], "WARRANTY")

        # Holdback dispute accepted before warranty_ends_at (test on fresh escrow)
        self.clock.value = 0
        self.engine.create_escrow(
            "d2", "b", "s", "a", [{"milestone_id": "m1", "amount": 1000}], 50, 1000, 100
        )
        self.engine.fund_escrow("d2", "b", 1000)
        self.engine.submit_milestone("d2", "s", "m1")
        self.engine.raise_dispute("d2", "s", "m1", "full delivery")
        # outcome='release' retains (1000 * 1000) // 10000 = 100
        snap = self.engine.resolve_dispute("d2", "a", "release")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["released_total"], 900)
        self.assertEqual(snap["holdback_retained"], 100)
        self.assertEqual(snap["dispute_history"][0]["holdback_retained"], 100)

        # Validation precedes InvalidStateError on raise_holdback_dispute
        with self.assertRaises(ValidationError):
            self.engine.raise_holdback_dispute("d2", "b", "   ")
        with self.assertRaises(AuthorizationError):
            self.engine.raise_holdback_dispute("d2", "a", "bad actor")

        self.clock.value = 99
        snap = self.engine.raise_holdback_dispute("d2", "b", "defect found", idempotency_key="hd1")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "DISPUTED")
        self.assertEqual(snap["active_dispute"]["kind"], "holdback")
        self.assertIsNone(snap["active_dispute"]["milestone_id"])
        with self.assertRaises(InvalidStateError):
            self.engine.release_holdback("d2", "b")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_holdback_dispute("d2", "s", "dup")

        # Tick skips DISPUTED holdback even past warranty_ends_at
        self.clock.value = 150
        self.assertEqual(self.engine.tick("d2"), {"now": 150, "released": [], "holdback_releases": []})

        # Resolve holdback dispute with split 3333 bps -> 33 seller, 67 buyer; no double retention
        snap = self.engine.resolve_dispute("d2", "a", "split", seller_share_bps=3333)
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 150)
        self.assertEqual(snap["holdback_retained"], 100)
        self.assertEqual(snap["holdback_released"], 33)
        self.assertEqual(snap["holdback_refunded"], 67)
        self.assertEqual(snap["holdback_balance"], 0)
        self.assertEqual(snap["released_total"], 933)
        self.assertEqual(snap["refunded_total"], 67)
        self.assertEqual(snap["held_balance"], 0)
        self.assertIsNone(snap["active_dispute"])
        hb_entry = snap["dispute_history"][1]
        self.assertEqual(hb_entry["kind"], "holdback")
        self.assertIsNone(hb_entry["milestone_id"])
        self.assertEqual(hb_entry["released_amount"], 33)
        self.assertEqual(hb_entry["refunded_amount"], 67)
        self.assertEqual(hb_entry["holdback_retained"], 0)


class TestPartialCancellation(InvariantMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(10)
        self.engine = EscrowEngine(self.clock)

    def test_cancel_milestone_eligibility_and_errors(self) -> None:
        self.engine.create_escrow(
            "p1",
            "b",
            "s",
            "a",
            [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}],
            60,
        )
        # Rejected in CREATED
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_milestone("p1", "b", "m1")
        with self.assertRaises(NotFoundError):
            self.engine.cancel_milestone("p1", "b", "missing")
        with self.assertRaises(AuthorizationError):
            self.engine.cancel_milestone("p1", "s", "m1")

        self.engine.fund_escrow("p1", "b", 300)
        self.engine.submit_milestone("p1", "s", "m1")
        # Rejected on SUBMITTED milestone
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_milestone("p1", "b", "m1")

        # Allowed on m2 (PENDING) even while m1 is SUBMITTED
        self.clock.advance(5)
        snap = self.engine.cancel_milestone("p1", "b", "m2", idempotency_key="cm1")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["refunded_total"], 200)
        self.assertEqual(snap["held_balance"], 100)
        self.assertEqual(snap["milestones"][1]["status"], "CANCELLED")
        self.assertEqual(snap["milestones"][1]["refunded_amount"], 200)
        self.assertEqual(snap["milestones"][1]["settled_at"], 15)

        # Replay works; cancelling already cancelled raises InvalidStateError
        self.clock.advance(10)
        self.assertEqual(self.engine.cancel_milestone("p1", "b", "m2", idempotency_key="cm1"), snap)
        with self.assertRaises(ConflictError):
            self.engine.cancel_milestone("p1", "s", "m2", idempotency_key="cm1")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_milestone("p1", "b", "m2")

        # Approving m1 transitions to COMPLETED
        snap = self.engine.approve_milestone("p1", "b", "m1")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["released_total"], 100)
        self.assertEqual(snap["refunded_total"], 200)

    def test_v2_q2_cancel_milestone_triggers_warranty_completed_or_cancelled(self) -> None:
        # Case A: m1 RELEASED with holdback > 0, cancel m2 -> WARRANTY
        self.engine.create_escrow(
            "qa",
            "b",
            "s",
            "a",
            [{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 500}],
            60,
            holdback_bps=1000,
            warranty_window_seconds=120,
        )
        self.engine.fund_escrow("qa", "b", 1500)
        self.engine.submit_milestone("qa", "s", "m1")
        self.engine.approve_milestone("qa", "b", "m1")
        self.clock.value = 50
        snap = self.engine.cancel_milestone("qa", "b", "m2")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["warranty_ends_at"], 170)
        self.assertEqual(snap["holdback_balance"], 100)
        self.assertEqual(snap["refunded_total"], 500)

        # Case B: m1 REFUNDED (released_total=0, holdback_balance=0), cancel m2 -> COMPLETED
        self.engine.create_escrow(
            "qb",
            "b",
            "s",
            "a",
            [{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 500}],
            60,
            holdback_bps=1000,
            warranty_window_seconds=120,
        )
        self.engine.fund_escrow("qb", "b", 1500)
        self.engine.submit_milestone("qb", "s", "m1")
        self.engine.raise_dispute("qb", "b", "m1", "failed")
        self.engine.resolve_dispute("qb", "a", "refund")
        snap = self.engine.cancel_milestone("qb", "b", "m2")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 50)
        self.assertEqual(snap["released_total"], 0)
        self.assertEqual(snap["refunded_total"], 1500)

        # Case C: all milestones cancelled via cancel_milestone -> CANCELLED; Q7 cancel_escrow blocked after first
        self.engine.create_escrow(
            "qc",
            "b",
            "s",
            "a",
            [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}],
            60,
            holdback_bps=1000,
            warranty_window_seconds=120,
        )
        self.engine.fund_escrow("qc", "b", 300)
        self.engine.cancel_milestone("qc", "b", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("qc", "b")
        snap = self.engine.cancel_milestone("qc", "b", "m2")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "CANCELLED")
        self.assertEqual(snap["cancelled_at"], 50)
        self.assertEqual(snap["refunded_total"], 300)
        self.assertEqual(snap["held_balance"], 0)


class TestArbiterReplacement(InvariantMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(0)
        self.engine = EscrowEngine(self.clock)

    def test_propose_cancel_finalize_counterparty_and_history(self) -> None:
        self.engine.create_escrow(
            "a1",
            "buyer",
            "seller",
            "arb1",
            [{"milestone_id": "m1", "amount": 1000}],
            60,
            holdback_bps=1000,
            warranty_window_seconds=500,
            arbiter_cooling_off_seconds=300,
        )
        # Validation checks
        for bad in ("buyer", "seller", "arb1", "", "   ", None, 123):
            with self.assertRaises(ValidationError):
                self.engine.propose_arbiter("a1", "buyer", bad)  # type: ignore[arg-type]
        for bad_actor in ("arb1", "arb2", "stranger"):
            with self.assertRaises(AuthorizationError):
                self.engine.propose_arbiter("a1", bad_actor, "arb2")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_arbiter_change("a1", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("a1", "seller")

        # Allowed in CREATED
        snap = self.engine.propose_arbiter("a1", "buyer", "arb2", idempotency_key="pa1")
        self.assert_invariants(snap)
        self.assertEqual(
            snap["pending_arbiter_change"],
            {"new_arbiter": "arb2", "proposed_by": "buyer", "proposed_at": 0, "effective_at": 300},
        )
        # Only one proposal pending at a time
        with self.assertRaises(ConflictError):
            self.engine.propose_arbiter("a1", "seller", "arb3")
        # Validation precedes ConflictError
        with self.assertRaises(ValidationError):
            self.engine.propose_arbiter("a1", "seller", "buyer")

        # Q6: cancel_arbiter_change still permitted at/after effective_at; tick never auto-finalizes
        self.clock.value = 400
        self.assertEqual(self.engine.tick(), {"now": 400, "released": [], "holdback_releases": []})
        self.assertEqual(self.engine.state("a1")["arbiter"], "arb1")
        snap = self.engine.cancel_arbiter_change("a1", "seller", idempotency_key="ca1")
        self.assertIsNone(snap["pending_arbiter_change"])
        self.assertEqual(snap["arbiter"], "arb1")

        # Re-propose in ACTIVE; test Q4 counterparty confirmation
        self.engine.fund_escrow("a1", "buyer", 1000)
        self.clock.value = 500
        self.engine.propose_arbiter("a1", "seller", "arb2")

        # Too early for counterparty
        self.clock.value = 799
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("a1", "buyer")

        # At effective_at=800, proposer, old arbiter, new arbiter, stranger get AuthorizationError
        self.clock.value = 800
        for bad in ("seller", "arb1", "arb2", "stranger"):
            with self.assertRaises(AuthorizationError):
                self.engine.finalize_arbiter_change("a1", bad)
        self.assertEqual(self.engine.state("a1")["arbiter"], "arb1")
        self.assertIsNotNone(self.engine.state("a1")["pending_arbiter_change"])

        # Non-proposing party (buyer) finalizes
        snap = self.engine.finalize_arbiter_change("a1", "buyer", idempotency_key="fa1")
        self.assert_invariants(snap)
        self.assertEqual(snap["arbiter"], "arb2")
        self.assertIsNone(snap["pending_arbiter_change"])
        self.assertEqual(
            snap["arbiter_history"],
            [
                {
                    "previous_arbiter": "arb1",
                    "new_arbiter": "arb2",
                    "proposed_by": "seller",
                    "finalized_by": "buyer",
                    "proposed_at": 500,
                    "finalized_at": 800,
                }
            ],
        )

        # Sequential replacement back to arb1 allowed in WARRANTY
        self.engine.submit_milestone("a1", "seller", "m1")
        self.engine.approve_milestone("a1", "buyer", "m1")
        self.assertEqual(self.engine.state("a1")["status"], "WARRANTY")
        self.engine.propose_arbiter("a1", "buyer", "arb1")
        self.clock.value = 1100
        snap = self.engine.finalize_arbiter_change("a1", "seller")
        self.assertEqual(snap["arbiter"], "arb1")
        self.assertEqual(len(snap["arbiter_history"]), 2)

        # Idempotent replay of create/propose/cancel/finalize still works
        self.assertEqual(self.engine.finalize_arbiter_change("a1", "buyer", idempotency_key="fa1")["arbiter"], "arb2")
        self.assertEqual(self.engine.cancel_arbiter_change("a1", "seller", idempotency_key="ca1")["pending_arbiter_change"], None)
        with self.assertRaises(ConflictError):
            self.engine.propose_arbiter("a1", "buyer", "arb3", idempotency_key="pa1")

    def test_v2_q3_arbiter_replacement_frozen_during_dispute_and_pending_preserved(self) -> None:
        self.engine.create_escrow(
            "d1",
            "buyer",
            "seller",
            "arb1",
            [{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 500}],
            100,
            holdback_bps=1000,
            warranty_window_seconds=200,
            arbiter_cooling_off_seconds=100,
        )
        self.engine.fund_escrow("d1", "buyer", 1500)
        # Propose arb2 BEFORE dispute begins
        self.engine.propose_arbiter("d1", "buyer", "arb2")
        self.engine.submit_milestone("d1", "seller", "m1")
        self.engine.raise_dispute("d1", "buyer", "m1", "issue")

        # Even after effective_at=100, all arbiter-change calls raise InvalidStateError during DISPUTED
        self.clock.value = 200
        with self.assertRaises(InvalidStateError):
            self.engine.propose_arbiter("d1", "seller", "arb3")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_arbiter_change("d1", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("d1", "seller")

        # Q6: arb1 retains authority; arb2 rejected
        with self.assertRaises(AuthorizationError):
            self.engine.resolve_dispute("d1", "arb2", "release")
        snap = self.engine.resolve_dispute("d1", "arb1", "release")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertIsNotNone(snap["pending_arbiter_change"])

        # After dispute resolves, seller can finalize pending proposal immediately
        snap = self.engine.finalize_arbiter_change("d1", "seller")
        self.assertEqual(snap["arbiter"], "arb2")

        # New arbiter resolves holdback dispute; old arbiter rejected
        self.engine.submit_milestone("d1", "seller", "m2")
        self.engine.approve_milestone("d1", "buyer", "m2")
        self.assertEqual(self.engine.state("d1")["status"], "WARRANTY")
        self.engine.raise_holdback_dispute("d1", "buyer", "warranty issue")
        with self.assertRaises(InvalidStateError):
            self.engine.propose_arbiter("d1", "buyer", "arb3")
        with self.assertRaises(AuthorizationError):
            self.engine.resolve_dispute("d1", "arb1", "refund")
        snap = self.engine.resolve_dispute("d1", "arb2", "refund")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "COMPLETED")

        # Terminal escrow rejects all arbiter-change calls
        with self.assertRaises(InvalidStateError):
            self.engine.propose_arbiter("d1", "buyer", "arb3")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_arbiter_change("d1", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("d1", "seller")

    def test_v2_q5_pending_proposal_preserved_on_terminal_escrow(self) -> None:
        self.engine.create_escrow("t1", "buyer", "seller", "arb1", [{"milestone_id": "m1", "amount": 100}], 60)
        self.engine.propose_arbiter("t1", "buyer", "arb2")
        snap = self.engine.cancel_escrow("t1", "buyer")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "CANCELLED")
        self.assertIsNotNone(snap["pending_arbiter_change"])
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_arbiter_change("t1", "seller")
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("t1", "seller")

    def test_create_escrow_idempotency_includes_v2_params(self) -> None:
        c1 = self.engine.create_escrow(
            "ci", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}], 60, idempotency_key="ck"
        )
        # Explicit defaults match omitted defaults
        self.assertEqual(
            self.engine.create_escrow(
                "ci",
                "b",
                "s",
                "a",
                [{"milestone_id": "m1", "amount": 100}],
                60,
                holdback_bps=0,
                warranty_window_seconds=0,
                arbiter_cooling_off_seconds=3600,
                idempotency_key="ck",
            ),
            c1,
        )
        # Changed v2 params raise ConflictError
        with self.assertRaises(ConflictError):
            self.engine.create_escrow(
                "ci",
                "b",
                "s",
                "a",
                [{"milestone_id": "m1", "amount": 100}],
                60,
                holdback_bps=100,
                warranty_window_seconds=60,
                idempotency_key="ck",
            )
        with self.assertRaises(ConflictError):
            self.engine.create_escrow(
                "ci",
                "b",
                "s",
                "a",
                [{"milestone_id": "m1", "amount": 100}],
                60,
                arbiter_cooling_off_seconds=120,
                idempotency_key="ck",
            )


if __name__ == "__main__":
    unittest.main()
