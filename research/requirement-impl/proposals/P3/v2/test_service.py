"""Unit tests for the v2 Escrow & Milestone Settlement Engine."""

from __future__ import annotations

import importlib.util
import inspect
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


service = _load_module("escrow_v2_service", HERE / "service.py")
api_v2 = _load_module(
    "escrow_v2_api_contract",
    HERE.parents[2] / "targets" / "escrow" / "api_v2.py",
)

EscrowEngine = service.EscrowEngine
EscrowError = service.EscrowError
ValidationError = service.ValidationError
AuthorizationError = service.AuthorizationError
NotFoundError = service.NotFoundError
ConflictError = service.ConflictError
InvalidStateError = service.InvalidStateError


class FakeClock:
    def __init__(self, start: int = 100) -> None:
        self.now = start

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


class EscrowV2TestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(100)
        self.engine = EscrowEngine(self.clock)

    def _assert_invariants(self, snap: dict) -> None:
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
        if snap["status"] in ("COMPLETED", "CANCELLED"):
            self.assertEqual(snap["held_balance"], 0)
            self.assertEqual(snap["holdback_balance"], 0)
            self.assertIsNone(snap["pending_arbiter_change"])
        if snap["status"] == "WARRANTY":
            self.assertGreater(snap["holdback_balance"], 0)
            self.assertIsNotNone(snap["warranty_ends_at"])

    def _create_and_fund(
        self,
        escrow_id: str = "e1",
        milestones: list[dict] | None = None,
        review_window_seconds: int = 60,
        holdback_bps: int = 0,
        warranty_window_seconds: int = 0,
        arbiter_cooling_off_seconds: int = 3600,
        arbiter: str = "arbiter",
        idempotency_key: str | None = None,
    ) -> dict:
        if milestones is None:
            milestones = [
                {"milestone_id": "m1", "amount": 400},
                {"milestone_id": "m2", "amount": 600},
            ]
        created = self.engine.create_escrow(
            escrow_id=escrow_id,
            buyer="buyer",
            seller="seller",
            arbiter=arbiter,
            milestones=milestones,
            review_window_seconds=review_window_seconds,
            holdback_bps=holdback_bps,
            warranty_window_seconds=warranty_window_seconds,
            arbiter_cooling_off_seconds=arbiter_cooling_off_seconds,
            idempotency_key=idempotency_key,
        )
        self._assert_invariants(created)
        funded = self.engine.fund_escrow(escrow_id, "buyer", created["total_amount"])
        self._assert_invariants(funded)
        return funded

    def test_api_v2_contract_and_exception_hierarchy(self) -> None:
        for exc_cls in (
            ValidationError,
            AuthorizationError,
            NotFoundError,
            ConflictError,
            InvalidStateError,
        ):
            self.assertTrue(issubclass(exc_cls, EscrowError))

        for name, member in inspect.getmembers(api_v2.EscrowEngine, predicate=inspect.isfunction):
            if name.startswith("_"):
                continue
            expected = inspect.signature(member)
            actual = inspect.signature(getattr(EscrowEngine, name))
            self.assertEqual(
                list(actual.parameters.keys()),
                list(expected.parameters.keys()),
                f"Parameter mismatch on {name}",
            )
            for pname, param in expected.parameters.items():
                self.assertEqual(
                    actual.parameters[pname].default,
                    param.default,
                    f"Default mismatch on {name}.{pname}",
                )

    def test_create_escrow_v2_defaults_and_validation(self) -> None:
        ms = [{"milestone_id": "m1", "amount": 100}]
        # v1 positional call signature still works with default v2 fields.
        snap = self.engine.create_escrow("e_v1", "buyer", "seller", "arbiter", ms, 60)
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
        self._assert_invariants(snap)

        for bad_bps in (-1, 5001, True, False, 100.0, "100"):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("e_bad", "b", "s", "a", ms, 60, holdback_bps=bad_bps)  # type: ignore[arg-type]

        # holdback_bps > 0 requires warranty_window_seconds > 0.
        for bad_war in (0, -10, True, 10.0):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow(
                    "e_bad", "b", "s", "a", ms, 60, holdback_bps=500, warranty_window_seconds=bad_war  # type: ignore[arg-type]
                )

        # holdback_bps == 0 requires warranty_window_seconds == 0.
        for bad_war in (1, -1, False, 0.0):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow(
                    "e_bad", "b", "s", "a", ms, 60, holdback_bps=0, warranty_window_seconds=bad_war  # type: ignore[arg-type]
                )

        for bad_cool in (0, -1, True, 60.0):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow(
                    "e_bad", "b", "s", "a", ms, 60, arbiter_cooling_off_seconds=bad_cool  # type: ignore[arg-type]
                )

        # Default omission matches explicit defaults for idempotency replay.
        c1 = self.engine.create_escrow(
            "e_def", "b", "s", "a", ms, 60, idempotency_key="k1"
        )
        c2 = self.engine.create_escrow(
            "e_def", "b", "s", "a", ms, 60,
            holdback_bps=0,
            warranty_window_seconds=0,
            arbiter_cooling_off_seconds=3600,
            idempotency_key="k1",
        )
        self.assertEqual(c1, c2)
        with self.assertRaises(ConflictError):
            self.engine.create_escrow(
                "e_def", "b", "s", "a", ms, 60,
                holdback_bps=100,
                warranty_window_seconds=60,
                idempotency_key="k1",
            )

    def test_holdback_retention_approve_tick_and_early_release(self) -> None:
        self._create_and_fund(
            "e1",
            [{"milestone_id": "m1", "amount": 1005}, {"milestone_id": "m2", "amount": 500}],
            review_window_seconds=50,
            holdback_bps=1000,
            warranty_window_seconds=300,
        )
        self.engine.submit_milestone("e1", "seller", "m1")
        snap = self.engine.approve_milestone("e1", "buyer", "m1")
        # 1005 * 1000 // 10000 = 100 retained, 905 net.
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["released_total"], 905)
        self.assertEqual(snap["holdback_retained"], 100)
        self.assertEqual(snap["holdback_balance"], 100)
        self.assertEqual(snap["held_balance"], 600)
        self.assertEqual(snap["milestones"][0]["released_amount"], 905)
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 100)
        self._assert_invariants(snap)

        self.engine.submit_milestone("e1", "seller", "m2")
        self.clock.advance(50)  # t=150
        res = self.engine.tick()
        self.assertEqual(
            res,
            {
                "now": 150,
                "released": [
                    {"escrow_id": "e1", "milestone_id": "m2", "amount": 450, "holdback_retained": 50}
                ],
                "holdback_releases": [],
            },
        )
        snap = self.engine.state("e1")
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["warranty_ends_at"], 450)
        self.assertIsNone(snap["completed_at"])
        self.assertEqual(snap["released_total"], 1355)
        self.assertEqual(snap["holdback_retained"], 150)
        self.assertEqual(snap["holdback_balance"], 150)
        self.assertEqual(snap["held_balance"], 150)
        self._assert_invariants(snap)

        # Non-warranty actions blocked during WARRANTY.
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e1", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.submit_milestone("e1", "seller", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "buyer", "m2")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_milestone("e1", "buyer", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m1", "wrong method")
        with self.assertRaises(AuthorizationError):
            self.engine.release_holdback("e1", "seller")

        # Tick before warranty_ends_at does not release holdback.
        self.clock.advance(299)  # t=449
        self.assertEqual(
            self.engine.tick(),
            {"now": 449, "released": [], "holdback_releases": []},
        )

        # Per Q7: release_holdback is allowed even at/after warranty_ends_at before tick().
        self.clock.advance(10)  # t=459
        snap = self.engine.release_holdback("e1", "buyer", idempotency_key="rh1")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 459)
        self.assertEqual(snap["holdback_released"], 150)
        self.assertEqual(snap["holdback_balance"], 0)
        self.assertEqual(snap["released_total"], 1505)
        self.assertEqual(snap["held_balance"], 0)
        # Milestone-level fields remain at original settlement values (Q7).
        self.assertEqual(snap["milestones"][0]["released_amount"], 905)
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 100)
        self.assertEqual(snap["milestones"][1]["released_amount"], 450)
        self.assertEqual(snap["milestones"][1]["holdback_retained"], 50)
        self._assert_invariants(snap)

        # Replay works after COMPLETED; fresh call fails.
        self.assertEqual(self.engine.release_holdback("e1", "buyer", idempotency_key="rh1"), snap)
        with self.assertRaises(InvalidStateError):
            self.engine.release_holdback("e1", "buyer")

    def test_holdback_zero_retained_goes_straight_to_completed(self) -> None:
        self._create_and_fund(
            "e1",
            [{"milestone_id": "m1", "amount": 1}],
            holdback_bps=5000,
            warranty_window_seconds=300,
        )
        self.engine.submit_milestone("e1", "seller", "m1")
        snap = self.engine.approve_milestone("e1", "buyer", "m1")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 100)
        self.assertEqual(snap["holdback_balance"], 0)
        self.assertEqual(snap["milestones"][0]["released_amount"], 1)
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 0)
        self._assert_invariants(snap)

    def test_holdback_tick_auto_release_and_holdback_disputes(self) -> None:
        # Proper monotonic sequence for all three holdback dispute outcomes + auto-release.
        clock = FakeClock(100)
        engine = EscrowEngine(clock)
        for eid in ("auto_rel", "disp_rel", "disp_ref", "disp_split", "disp_one"):
            amt = 10 if eid == "disp_one" else 1000
            hb = 1000  # retained = 1 for disp_one, 100 for others
            engine.create_escrow(
                eid, "buyer", "seller", "arbiter",
                [{"milestone_id": "m1", "amount": amt}],
                review_window_seconds=50,
                holdback_bps=hb,
                warranty_window_seconds=200,
            )
            engine.fund_escrow(eid, "buyer", amt)
            engine.submit_milestone(eid, "seller", "m1")
            engine.approve_milestone(eid, "buyer", "m1")

        # Validate reason and authorization on raise_holdback_dispute.
        with self.assertRaises(ValidationError):
            engine.raise_holdback_dispute("disp_rel", "buyer", "   ")
        with self.assertRaises(AuthorizationError):
            engine.raise_holdback_dispute("disp_rel", "arbiter", "bad actor")

        # Cannot raise holdback dispute outside WARRANTY.
        engine.create_escrow("e_act", "buyer", "seller", "arbiter", [{"milestone_id": "m1", "amount": 100}], 50)
        engine.fund_escrow("e_act", "buyer", 100)
        with self.assertRaises(InvalidStateError):
            engine.raise_holdback_dispute("e_act", "buyer", "not warranty")

        # Raise disputes at t=200 (< warranty_ends_at=300).
        clock.advance(100)  # t=200
        d = engine.raise_holdback_dispute("disp_rel", "buyer", "defect", idempotency_key="hd1")
        self.assertEqual(d["status"], "DISPUTED")
        self.assertEqual(
            d["active_dispute"],
            {
                "kind": "holdback",
                "milestone_id": None,
                "raised_by": "buyer",
                "reason": "defect",
                "raised_at": 200,
            },
        )
        with self.assertRaises(InvalidStateError):
            engine.release_holdback("disp_rel", "buyer")
        with self.assertRaises(InvalidStateError):
            engine.raise_holdback_dispute("disp_rel", "seller", "dup")

        engine.raise_holdback_dispute("disp_ref", "seller", "check")
        engine.raise_holdback_dispute("disp_split", "buyer", "partial defect")
        engine.raise_holdback_dispute("disp_one", "buyer", "tiny")

        # Advance to t=300: auto_rel auto-releases; disputed ones are skipped.
        clock.advance(100)  # t=300
        with self.assertRaises(InvalidStateError):
            engine.raise_holdback_dispute("auto_rel", "buyer", "too late")
        res = engine.tick()
        self.assertEqual(
            res,
            {
                "now": 300,
                "released": [],
                "holdback_releases": [{"escrow_id": "auto_rel", "amount": 100}],
            },
        )
        self.assertEqual(engine.state("auto_rel")["status"], "COMPLETED")
        self.assertEqual(engine.state("auto_rel")["completed_at"], 300)
        self.assertEqual(engine.state("auto_rel")["milestones"][0]["released_amount"], 900)
        self._assert_invariants(engine.state("auto_rel"))

        # Resolve holdback disputes (no additional retention; milestone fields unchanged).
        r_rel = engine.resolve_dispute("disp_rel", "arbiter", "release")
        self.assertEqual(r_rel["status"], "COMPLETED")
        self.assertEqual(r_rel["holdback_released"], 100)
        self.assertEqual(r_rel["holdback_refunded"], 0)
        self.assertEqual(r_rel["released_total"], 1000)
        self.assertEqual(r_rel["milestones"][0]["released_amount"], 900)
        self.assertEqual(r_rel["milestones"][0]["holdback_retained"], 100)
        self.assertEqual(r_rel["dispute_history"][0]["kind"], "holdback")
        self.assertIsNone(r_rel["dispute_history"][0]["milestone_id"])
        self.assertEqual(r_rel["dispute_history"][0]["holdback_retained"], 0)
        self._assert_invariants(r_rel)

        r_ref = engine.resolve_dispute("disp_ref", "arbiter", "refund")
        self.assertEqual(r_ref["status"], "COMPLETED")
        self.assertEqual(r_ref["holdback_released"], 0)
        self.assertEqual(r_ref["holdback_refunded"], 100)
        self.assertEqual(r_ref["released_total"], 900)
        self.assertEqual(r_ref["refunded_total"], 100)
        self.assertEqual(r_ref["milestones"][0]["released_amount"], 900)
        self.assertEqual(r_ref["milestones"][0]["refunded_amount"], 0)
        self._assert_invariants(r_ref)

        r_split = engine.resolve_dispute("disp_split", "arbiter", "split", 3333)
        self.assertEqual(r_split["status"], "COMPLETED")
        self.assertEqual(r_split["holdback_released"], 33)
        self.assertEqual(r_split["holdback_refunded"], 67)
        self.assertEqual(r_split["released_total"], 933)
        self.assertEqual(r_split["refunded_total"], 67)
        self.assertEqual(r_split["dispute_history"][0]["holdback_retained"], 0)
        self._assert_invariants(r_split)

        r_one = engine.resolve_dispute("disp_one", "arbiter", "split", 5000)
        self.assertEqual(r_one["holdback_released"], 0)
        self.assertEqual(r_one["holdback_refunded"], 1)
        self._assert_invariants(r_one)

    def test_milestone_dispute_applies_holdback_to_seller_gross(self) -> None:
        # Q1: release, split, refund on milestone disputes with holdback_bps=1000.
        self._create_and_fund(
            "e_rel", [{"milestone_id": "m1", "amount": 1000}],
            holdback_bps=1000, warranty_window_seconds=200,
        )
        self.engine.submit_milestone("e_rel", "seller", "m1")
        d = self.engine.raise_dispute("e_rel", "buyer", "m1", "check")
        self.assertEqual(d["active_dispute"]["kind"], "milestone")
        self.assertEqual(d["active_dispute"]["milestone_id"], "m1")
        r = self.engine.resolve_dispute("e_rel", "arbiter", "release")
        self.assertEqual(r["status"], "WARRANTY")
        self.assertEqual(r["warranty_ends_at"], 300)
        self.assertEqual(r["released_total"], 900)
        self.assertEqual(r["holdback_retained"], 100)
        self.assertEqual(r["holdback_balance"], 100)
        self.assertEqual(r["held_balance"], 100)
        self.assertEqual(r["milestones"][0]["released_amount"], 900)
        self.assertEqual(r["milestones"][0]["holdback_retained"], 100)
        self.assertEqual(r["dispute_history"][0]["holdback_retained"], 100)
        self._assert_invariants(r)

        # Split: amount=101, seller_share_bps=3333 -> seller_gross=33, refund=68;
        # holdback on 33 at 1000 bps -> retained=3, net=30.
        self._create_and_fund(
            "e_split", [{"milestone_id": "m1", "amount": 101}],
            holdback_bps=1000, warranty_window_seconds=200,
        )
        self.engine.submit_milestone("e_split", "seller", "m1")
        self.engine.raise_dispute("e_split", "buyer", "m1", "partial")
        r = self.engine.resolve_dispute("e_split", "arbiter", "split", 3333)
        self.assertEqual(r["status"], "WARRANTY")
        self.assertEqual(r["released_total"], 30)
        self.assertEqual(r["refunded_total"], 68)
        self.assertEqual(r["holdback_retained"], 3)
        self.assertEqual(r["holdback_balance"], 3)
        self.assertEqual(r["held_balance"], 3)
        self.assertEqual(r["milestones"][0]["released_amount"], 30)
        self.assertEqual(r["milestones"][0]["refunded_amount"], 68)
        self.assertEqual(r["milestones"][0]["holdback_retained"], 3)
        self.assertEqual(r["dispute_history"][0]["released_amount"], 30)
        self.assertEqual(r["dispute_history"][0]["refunded_amount"], 68)
        self.assertEqual(r["dispute_history"][0]["holdback_retained"], 3)
        self._assert_invariants(r)

        # Refund: holdback_retained=0 -> COMPLETED directly.
        self._create_and_fund(
            "e_ref", [{"milestone_id": "m1", "amount": 1000}],
            holdback_bps=1000, warranty_window_seconds=200,
        )
        self.engine.submit_milestone("e_ref", "seller", "m1")
        self.engine.raise_dispute("e_ref", "buyer", "m1", "failed")
        r = self.engine.resolve_dispute("e_ref", "arbiter", "refund")
        self.assertEqual(r["status"], "COMPLETED")
        self.assertEqual(r["holdback_retained"], 0)
        self.assertEqual(r["refunded_total"], 1000)
        self.assertEqual(r["dispute_history"][0]["holdback_retained"], 0)
        self._assert_invariants(r)

    def test_cancel_milestone_and_mixed_terminal_transitions(self) -> None:
        # Cancel all milestones via cancel_milestone -> CANCELLED.
        self._create_and_fund("e_all", [{"milestone_id": "m1", "amount": 400}, {"milestone_id": "m2", "amount": 600}])
        with self.assertRaises(AuthorizationError):
            self.engine.cancel_milestone("e_all", "seller", "m1")
        with self.assertRaises(NotFoundError):
            self.engine.cancel_milestone("e_all", "buyer", "missing")
        snap = self.engine.cancel_milestone("e_all", "buyer", "m1", idempotency_key="cm1")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["refunded_total"], 400)
        self.assertEqual(snap["held_balance"], 600)
        self.assertEqual(snap["milestones"][0]["status"], "CANCELLED")
        self.assertEqual(snap["milestones"][0]["refunded_amount"], 400)
        self.assertEqual(snap["milestones"][0]["settled_at"], 100)
        # cancel_escrow still rejected once a milestone is CANCELLED.
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e_all", "buyer")
        # Cancelling already-cancelled milestone rejected.
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_milestone("e_all", "buyer", "m1")
        self.clock.advance(20)
        snap2 = self.engine.cancel_milestone("e_all", "buyer", "m2")
        self.assertEqual(snap2["status"], "CANCELLED")
        self.assertEqual(snap2["cancelled_at"], 120)
        self.assertEqual(snap2["refunded_total"], 1000)
        self.assertEqual(snap2["held_balance"], 0)
        self._assert_invariants(snap2)
        self.assertEqual(self.engine.cancel_milestone("e_all", "buyer", "m1", idempotency_key="cm1"), snap)

        # Q2: cancel_milestone closes last open milestone while holdback_balance > 0 -> WARRANTY.
        self._create_and_fund(
            "e_hb_last_cancel",
            [{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 500}],
            holdback_bps=1000,
            warranty_window_seconds=250,
        )
        self.engine.submit_milestone("e_hb_last_cancel", "seller", "m1")
        self.engine.approve_milestone("e_hb_last_cancel", "buyer", "m1")
        self.clock.advance(10)  # t=130
        snap = self.engine.cancel_milestone("e_hb_last_cancel", "buyer", "m2")
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["warranty_ends_at"], 380)
        self.assertEqual(snap["released_total"], 900)
        self.assertEqual(snap["refunded_total"], 500)
        self.assertEqual(snap["holdback_balance"], 100)
        self.assertEqual(snap["held_balance"], 100)
        self._assert_invariants(snap)

        # Symmetric order: cancel m2 first, then approve m1 -> WARRANTY.
        self._create_and_fund(
            "e_hb_cancel_first",
            [{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 500}],
            holdback_bps=1000,
            warranty_window_seconds=250,
        )
        self.engine.cancel_milestone("e_hb_cancel_first", "buyer", "m2")
        self.engine.submit_milestone("e_hb_cancel_first", "seller", "m1")
        snap = self.engine.approve_milestone("e_hb_cancel_first", "buyer", "m1")
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["warranty_ends_at"], 380)
        self._assert_invariants(snap)

        # Mixed RELEASED + CANCELLED with holdback_balance == 0 -> COMPLETED.
        self._create_and_fund(
            "e_nohb_mix",
            [{"milestone_id": "m1", "amount": 400}, {"milestone_id": "m2", "amount": 600}],
        )
        self.engine.submit_milestone("e_nohb_mix", "seller", "m1")
        self.engine.approve_milestone("e_nohb_mix", "buyer", "m1")
        snap = self.engine.cancel_milestone("e_nohb_mix", "buyer", "m2")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 130)
        self.assertEqual(snap["released_total"], 400)
        self.assertEqual(snap["refunded_total"], 600)
        self._assert_invariants(snap)

        # Mixed REFUNDED + CANCELLED (released_total==0, holdback_balance==0) -> COMPLETED.
        self._create_and_fund(
            "e_ref_mix",
            [{"milestone_id": "m1", "amount": 400}, {"milestone_id": "m2", "amount": 600}],
        )
        self.engine.submit_milestone("e_ref_mix", "seller", "m1")
        self.engine.raise_dispute("e_ref_mix", "buyer", "m1", "bad")
        self.engine.resolve_dispute("e_ref_mix", "arbiter", "refund")
        snap = self.engine.cancel_milestone("e_ref_mix", "buyer", "m2")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["released_total"], 0)
        self.assertEqual(snap["refunded_total"], 1000)
        self._assert_invariants(snap)

        # Allowed even while another milestone is SUBMITTED; cannot cancel SUBMITTED itself.
        self._create_and_fund(
            "e_sub_other",
            [{"milestone_id": "m1", "amount": 400}, {"milestone_id": "m2", "amount": 600}],
        )
        self.engine.submit_milestone("e_sub_other", "seller", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_milestone("e_sub_other", "buyer", "m1")
        snap = self.engine.cancel_milestone("e_sub_other", "buyer", "m2")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["milestones"][0]["status"], "SUBMITTED")
        self.assertEqual(snap["milestones"][1]["status"], "CANCELLED")
        self._assert_invariants(snap)

    def test_arbiter_replacement_lifecycle_counterparty_and_dispute_freeze(self) -> None:
        self.engine.create_escrow(
            "e1", "buyer", "seller", "a1",
            [{"milestone_id": "m1", "amount": 1000}, {"milestone_id": "m2", "amount": 1000}],
            review_window_seconds=200,
            holdback_bps=1000,
            warranty_window_seconds=500,
            arbiter_cooling_off_seconds=100,
        )
        # Cancel / finalize with no pending proposal -> InvalidStateError.
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_arbiter_change("e1", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("e1", "buyer")

        # Allowed on CREATED; validation & auth checks.
        for bad_new in ("", "   ", "buyer", "seller", "a1", None):
            with self.assertRaises(ValidationError):
                self.engine.propose_arbiter("e1", "buyer", bad_new)  # type: ignore[arg-type]
        with self.assertRaises(AuthorizationError):
            self.engine.propose_arbiter("e1", "a1", "a2")

        p1 = self.engine.propose_arbiter("e1", "buyer", "a2", idempotency_key="p1")
        self.assertEqual(
            p1["pending_arbiter_change"],
            {"new_arbiter": "a2", "proposed_by": "buyer", "proposed_at": 100, "effective_at": 200},
        )
        # Duplicate pending proposal -> ConflictError; bad args/auth take precedence.
        with self.assertRaises(ConflictError):
            self.engine.propose_arbiter("e1", "seller", "a3")
        with self.assertRaises(ValidationError):
            self.engine.propose_arbiter("e1", "seller", "buyer")
        with self.assertRaises(AuthorizationError):
            self.engine.propose_arbiter("e1", "a1", "a3")

        # Cancel allowed by proposer or counterparty, including after effective_at.
        self.clock.advance(100)  # t=200
        with self.assertRaises(AuthorizationError):
            self.engine.cancel_arbiter_change("e1", "a1")
        c1 = self.engine.cancel_arbiter_change("e1", "seller", idempotency_key="ca1")
        self.assertIsNone(c1["pending_arbiter_change"])

        # Fund, propose again at t=200 (effective_at=300), enter DISPUTED.
        self.engine.fund_escrow("e1", "buyer", 2000)
        self.engine.propose_arbiter("e1", "buyer", "a2")
        self.engine.submit_milestone("e1", "seller", "m1")
        self.engine.raise_dispute("e1", "buyer", "m1", "check")

        # Q4: All arbiter replacement ops frozen while DISPUTED (even past effective_at).
        self.clock.advance(150)  # t=350
        with self.assertRaises(InvalidStateError):
            self.engine.propose_arbiter("e1", "seller", "a3")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_arbiter_change("e1", "seller")
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("e1", "seller")
        # Q3: Proposer/arbiter still get AuthorizationError even in DISPUTED.
        with self.assertRaises(AuthorizationError):
            self.engine.finalize_arbiter_change("e1", "buyer")
        with self.assertRaises(AuthorizationError):
            self.engine.finalize_arbiter_change("e1", "a1")

        # Old arbiter can still resolve while proposal is pending.
        self.engine.resolve_dispute("e1", "a1", "release", idempotency_key="res1")

        # Now ACTIVE at t=350 >= effective_at=300. tick() never auto-finalizes.
        self.engine.tick()
        self.assertEqual(self.engine.state("e1")["arbiter"], "a1")

        # Q3: Only counterparty (seller) may finalize.
        with self.assertRaises(AuthorizationError):
            self.engine.finalize_arbiter_change("e1", "buyer")
        with self.assertRaises(AuthorizationError):
            self.engine.finalize_arbiter_change("e1", "a1")
        with self.assertRaises(AuthorizationError):
            self.engine.finalize_arbiter_change("e1", "a2")
        f1 = self.engine.finalize_arbiter_change("e1", "seller", idempotency_key="fin1")
        self.assertEqual(f1["arbiter"], "a2")
        self.assertIsNone(f1["pending_arbiter_change"])
        self.assertEqual(
            f1["arbiter_history"],
            [
                {
                    "previous_arbiter": "a1",
                    "new_arbiter": "a2",
                    "proposed_by": "buyer",
                    "finalized_by": "seller",
                    "proposed_at": 200,
                    "finalized_at": 350,
                }
            ],
        )

        # Cooling-off enforcement and sequential replacement back to former arbiter a1.
        self.engine.propose_arbiter("e1", "seller", "a1")
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("e1", "buyer")
        self.clock.advance(99)  # t=449
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("e1", "buyer")
        self.clock.advance(1)  # t=450
        f2 = self.engine.finalize_arbiter_change("e1", "buyer")
        self.assertEqual(f2["arbiter"], "a1")
        self.assertEqual(len(f2["arbiter_history"]), 2)

        # Replace a1 -> a3 during WARRANTY and confirm a1 loses authority on holdback dispute.
        self.engine.submit_milestone("e1", "seller", "m2")
        self.engine.approve_milestone("e1", "buyer", "m2")  # enters WARRANTY (ends 950)
        self.engine.propose_arbiter("e1", "buyer", "a3")
        self.clock.advance(100)  # t=550
        self.engine.finalize_arbiter_change("e1", "seller")
        self.engine.raise_holdback_dispute("e1", "buyer", "warranty issue")
        with self.assertRaises(AuthorizationError):
            self.engine.resolve_dispute("e1", "a1", "refund")
        # Replay of old resolution by a1 with original key still returns original snapshot.
        replayed = self.engine.resolve_dispute("e1", "a1", "release", idempotency_key="res1")
        self.assertEqual(replayed["dispute_history"][0]["resolved_by"], "a1")
        # New arbiter a3 resolves holdback dispute.
        done = self.engine.resolve_dispute("e1", "a3", "release")
        self.assertEqual(done["status"], "COMPLETED")
        self.assertEqual(done["dispute_history"][-1]["resolved_by"], "a3")
        self._assert_invariants(done)

        # Terminal escrow rejects all new arbiter replacement ops.
        for fn in (
            lambda: self.engine.propose_arbiter("e1", "buyer", "a4"),
            lambda: self.engine.cancel_arbiter_change("e1", "buyer"),
            lambda: self.engine.finalize_arbiter_change("e1", "buyer"),
        ):
            with self.assertRaises(InvalidStateError):
                fn()

        # Replays still work after COMPLETED.
        self.assertEqual(self.engine.propose_arbiter("e1", "buyer", "a2", idempotency_key="p1"), p1)
        self.assertEqual(self.engine.cancel_arbiter_change("e1", "seller", idempotency_key="ca1"), c1)
        self.assertEqual(self.engine.finalize_arbiter_change("e1", "seller", idempotency_key="fin1"), f1)

    def test_pending_arbiter_change_cleared_on_terminal_transition(self) -> None:
        self._create_and_fund("e_done", [{"milestone_id": "m1", "amount": 100}])
        self.engine.propose_arbiter("e_done", "buyer", "a2")
        self.engine.submit_milestone("e_done", "seller", "m1")
        done = self.engine.approve_milestone("e_done", "buyer", "m1")
        self.assertEqual(done["status"], "COMPLETED")
        self.assertIsNone(done["pending_arbiter_change"])
        self._assert_invariants(done)

        self._create_and_fund("e_can", [{"milestone_id": "m1", "amount": 100}])
        self.engine.propose_arbiter("e_can", "buyer", "a2")
        can = self.engine.cancel_escrow("e_can", "buyer")
        self.assertEqual(can["status"], "CANCELLED")
        self.assertIsNone(can["pending_arbiter_change"])
        self._assert_invariants(can)

    def test_v1_regressions_dispute_pause_finality_and_cancel_rules(self) -> None:
        self._create_and_fund(
            "e1",
            [{"milestone_id": "m1", "amount": 101}, {"milestone_id": "m2", "amount": 200}],
            review_window_seconds=100,
        )
        self.engine.submit_milestone("e1", "seller", "m1")  # deadline 200
        self.clock.advance(20)  # t=120
        self.engine.submit_milestone("e1", "seller", "m2")  # deadline 220
        self.clock.advance(30)  # t=150
        self.engine.raise_dispute("e1", "buyer", "m1", "issue")
        # Whole-escrow freeze still blocks submit_milestone and second raise_dispute.
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "seller", "m2", "other")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_milestone("e1", "buyer", "m2")
        self.clock.advance(100)  # t=250 (freeze_duration=100)
        snap = self.engine.resolve_dispute("e1", "arbiter", "split", 3333)
        self.assertEqual(snap["milestones"][0]["released_amount"], 33)
        self.assertEqual(snap["milestones"][0]["refunded_amount"], 68)
        self.assertEqual(snap["milestones"][1]["review_deadline"], 320)
        self._assert_invariants(snap)

        # Time-based finality for raise_dispute at exact review_deadline.
        self.clock.advance(70)  # t=320
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m2", "too late")
        # cancel_escrow blocked while m2 is SUBMITTED.
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e1", "buyer")
        res = self.engine.tick()
        self.assertEqual(
            res,
            {
                "now": 320,
                "released": [
                    {"escrow_id": "e1", "milestone_id": "m2", "amount": 200, "holdback_retained": 0}
                ],
                "holdback_releases": [],
            },
        )
        self.assertEqual(self.engine.state("e1")["status"], "COMPLETED")

    def test_tick_creation_order_mixed_milestone_and_holdback_releases(self) -> None:
        self._create_and_fund(
            "e_hb", [{"milestone_id": "m1", "amount": 1000}],
            review_window_seconds=50, holdback_bps=1000, warranty_window_seconds=100,
        )
        self.engine.submit_milestone("e_hb", "seller", "m1")
        self.engine.approve_milestone("e_hb", "buyer", "m1")  # warranty_ends_at=200

        self._create_and_fund(
            "e_ms",
            [{"milestone_id": "a", "amount": 100}, {"milestone_id": "b", "amount": 200}],
            review_window_seconds=100,
            holdback_bps=500,
            warranty_window_seconds=50,
        )
        self.engine.submit_milestone("e_ms", "seller", "b")  # deadline 200
        self.engine.submit_milestone("e_ms", "seller", "a")  # deadline 200

        self.clock.advance(100)  # t=200
        res = self.engine.tick()
        self.assertEqual(
            res,
            {
                "now": 200,
                "released": [
                    {"escrow_id": "e_ms", "milestone_id": "a", "amount": 95, "holdback_retained": 5},
                    {"escrow_id": "e_ms", "milestone_id": "b", "amount": 190, "holdback_retained": 10},
                ],
                "holdback_releases": [{"escrow_id": "e_hb", "amount": 100}],
            },
        )
        self.assertEqual(self.engine.state("e_hb")["status"], "COMPLETED")
        self.assertEqual(self.engine.state("e_ms")["status"], "WARRANTY")
        self.assertEqual(self.engine.state("e_ms")["warranty_ends_at"], 250)


if __name__ == "__main__":
    unittest.main()
