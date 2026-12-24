"""Unit tests for the Escrow & Milestone Settlement Engine (v2)."""

from __future__ import annotations

import importlib.util
import inspect
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_SERVICE_PATH = _HERE / "service.py"
_API_V2_PATH = _HERE.parents[2] / "targets" / "escrow" / "api_v2.py"


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    # Deliberately do NOT register in sys.modules to ensure direct file-path import works.
    spec.loader.exec_module(mod)
    return mod


service = _load_module(_SERVICE_PATH, "escrow_service_v2")
api_v2 = _load_module(_API_V2_PATH, "escrow_api_v2")

EscrowEngine = service.EscrowEngine
EscrowError = service.EscrowError
ValidationError = service.ValidationError
AuthorizationError = service.AuthorizationError
NotFoundError = service.NotFoundError
ConflictError = service.ConflictError
InvalidStateError = service.InvalidStateError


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
        if snap["funded_amount"] != 0:
            self.assertEqual(snap["funded_amount"], snap["total_amount"])
        self.assertEqual(
            snap["holdback_balance"],
            snap["holdback_retained"] - snap["holdback_released"] - snap["holdback_refunded"],
        )
        self.assertGreaterEqual(snap["holdback_balance"], 0)
        self.assertLessEqual(snap["holdback_balance"], snap["held_balance"])
        if snap["status"] in ("COMPLETED", "CANCELLED"):
            self.assertEqual(snap["held_balance"], 0)
            self.assertEqual(snap["holdback_balance"], 0)
        if snap["status"] == "WARRANTY":
            self.assertGreater(snap["holdback_balance"], 0)
            self.assertIsNotNone(snap["warranty_ends_at"])
        self.assertEqual(
            sum(m["holdback_retained"] for m in snap["milestones"]),
            snap["holdback_retained"],
        )
        self.assertEqual(
            sum(m["released_amount"] for m in snap["milestones"]) + snap["holdback_released"],
            snap["released_total"],
        )
        self.assertEqual(
            sum(m["refunded_amount"] for m in snap["milestones"]) + snap["holdback_refunded"],
            snap["refunded_total"],
        )
        for m in snap["milestones"]:
            self.assertIn(
                m["released_amount"] + m["refunded_amount"] + m["holdback_retained"],
                (0, m["amount"]),
            )

    def create_default(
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
                {"milestone_id": "m1", "amount": 1000},
                {"milestone_id": "m2", "amount": 2000},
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

    def test_api_v2_signature_and_exception_contract(self) -> None:
        for exc_name in (
            "EscrowError",
            "ValidationError",
            "AuthorizationError",
            "NotFoundError",
            "ConflictError",
            "InvalidStateError",
        ):
            self.assertTrue(hasattr(service, exc_name))
            self.assertTrue(issubclass(getattr(service, exc_name), EscrowError))

        for name, fn in inspect.getmembers(api_v2.EscrowEngine, inspect.isfunction):
            s_api = inspect.signature(fn)
            s_svc = inspect.signature(getattr(EscrowEngine, name))
            self.assertEqual(list(s_api.parameters.keys()), list(s_svc.parameters.keys()), name)
            for param in s_api.parameters:
                self.assertEqual(
                    s_api.parameters[param].default,
                    s_svc.parameters[param].default,
                    f"{name}.{param}",
                )

    def test_create_escrow_defaults_and_new_parameter_validation(self) -> None:
        snap = self.engine.create_escrow(
            "v1_compat",
            "buyer",
            "seller",
            "arbiter",
            [{"milestone_id": "m1", "amount": 100}],
            60,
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

        bad_cases = [
            dict(holdback_bps=-1, warranty_window_seconds=0),
            dict(holdback_bps=5001, warranty_window_seconds=100),
            dict(holdback_bps=True, warranty_window_seconds=100),
            dict(holdback_bps=False, warranty_window_seconds=0),
            dict(holdback_bps=100.0, warranty_window_seconds=100),
            dict(holdback_bps=0, warranty_window_seconds=1),
            dict(holdback_bps=0, warranty_window_seconds=-1),
            dict(holdback_bps=100, warranty_window_seconds=0),
            dict(holdback_bps=100, warranty_window_seconds=-10),
            dict(holdback_bps=100, warranty_window_seconds=True),
            dict(holdback_bps=100, warranty_window_seconds=60.0),
            dict(arbiter_cooling_off_seconds=0),
            dict(arbiter_cooling_off_seconds=-10),
            dict(arbiter_cooling_off_seconds=True),
            dict(arbiter_cooling_off_seconds=3600.0),
        ]
        for idx, overrides in enumerate(bad_cases):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValidationError):
                    self.create_default(f"bad_{idx}", **overrides)

        # Max valid holdback_bps = 5000, min cooling-off = 1
        ok = self.create_default(
            "bounds_ok",
            holdback_bps=5000,
            warranty_window_seconds=1,
            arbiter_cooling_off_seconds=1,
        )
        self.assertEqual(ok["holdback_bps"], 5000)
        self.assertEqual(ok["warranty_window_seconds"], 1)
        self.assertEqual(ok["arbiter_cooling_off_seconds"], 1)

    def test_v1_regression_no_holdback_goes_straight_to_completed(self) -> None:
        self.create_default("e1", holdback_bps=0, warranty_window_seconds=0)
        self.engine.fund_escrow("e1", "buyer", 3000)
        self.engine.submit_milestone("e1", "seller", "m1")
        snap = self.engine.approve_milestone("e1", "buyer", "m1")
        self.assertEqual(snap["released_total"], 1000)
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 0)
        self.engine.submit_milestone("e1", "seller", "m2")
        self.clock.advance(60)
        res = self.engine.tick("e1")
        self.assertEqual(
            res,
            {
                "now": 160,
                "released": [
                    {
                        "escrow_id": "e1",
                        "milestone_id": "m2",
                        "amount": 2000,
                        "holdback_retained": 0,
                    }
                ],
                "holdback_releases": [],
            },
        )
        final = self.engine.state("e1")
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["completed_at"], 160)
        self.assertIsNone(final["warranty_ends_at"])
        self.assert_invariants(final)

    def test_v1_regression_dispute_freeze_pause_shift_and_split_rounding(self) -> None:
        self.clock.now = 0
        self.create_default(
            "e1",
            milestones=[
                {"milestone_id": "m_disp", "amount": 101},
                {"milestone_id": "m_other", "amount": 200},
                {"milestone_id": "m_pend", "amount": 300},
            ],
            review_window_seconds=100,
        )
        self.engine.fund_escrow("e1", "buyer", 601)
        self.clock.now = 10
        self.engine.submit_milestone("e1", "seller", "m_disp")  # deadline 110
        self.clock.now = 20
        self.engine.submit_milestone("e1", "seller", "m_other")  # deadline 120

        # Cannot dispute at exact deadline (v1 Q3)
        self.clock.now = 110
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m_disp", "too late")

        # Dispute m_other before deadline (t=110 < 120)
        snap = self.engine.raise_dispute("e1", "buyer", "m_other", "issue")
        self.assertEqual(snap["status"], "DISPUTED")
        self.assertEqual(snap["active_dispute"]["kind"], "milestone")
        self.assertEqual(snap["active_dispute"]["milestone_id"], "m_other")

        # Whole-escrow freeze blocks submit, cancel, approve, raise_dispute, tick
        with self.assertRaises(InvalidStateError):
            self.engine.submit_milestone("e1", "seller", "m_pend")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_milestone("e1", "buyer", "m_pend")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e1", "buyer")
        self.assertEqual(self.engine.tick("e1")["released"], [])

        # Resolve with floor split at t=200
        self.clock.now = 200
        snap = self.engine.resolve_dispute("e1", "arbiter", "split", 3333)
        m_other = snap["milestones"][1]
        self.assertEqual(m_other["released_amount"], 66)  # (200 * 3333) // 10000
        self.assertEqual(m_other["refunded_amount"], 134)
        self.assertEqual(snap["dispute_history"][0]["kind"], "milestone")
        self.assertEqual(snap["dispute_history"][0]["holdback_retained"], 0)
        self.assert_invariants(snap)

        # Pause shift test (v1 Q2): m_disp deadline was 110 == raised_at 110, so NOT shifted
        self.assertEqual(snap["milestones"][0]["review_deadline"], 110)

        # Second scenario where m2 has deadline > raised_at
        self.clock.now = 0
        self.create_default(
            "e_pause",
            milestones=[{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 100}],
            review_window_seconds=100,
        )
        self.engine.fund_escrow("e_pause", "buyer", 200)
        self.clock.now = 10
        self.engine.submit_milestone("e_pause", "seller", "m1")
        self.clock.now = 20
        self.engine.submit_milestone("e_pause", "seller", "m2")  # deadline 120
        self.clock.now = 50
        self.engine.raise_dispute("e_pause", "buyer", "m1", "check")
        self.clock.now = 150
        snap = self.engine.resolve_dispute("e_pause", "arbiter", "refund")
        self.assertEqual(snap["milestones"][1]["review_deadline"], 220)  # 120 + (150 - 50)
        self.assert_invariants(snap)

    def test_holdback_approve_tick_warranty_and_release_holdback_no_cutoff(self) -> None:
        self.clock.now = 0
        self.create_default(
            "h1",
            milestones=[
                {"milestone_id": "m1", "amount": 1005},
                {"milestone_id": "m2", "amount": 1000},
            ],
            review_window_seconds=50,
            holdback_bps=1000,  # 10%
            warranty_window_seconds=300,
        )
        self.engine.fund_escrow("h1", "buyer", 2005)
        self.engine.submit_milestone("h1", "seller", "m1")
        snap = self.engine.approve_milestone("h1", "buyer", "m1")
        # retained = (1005 * 1000) // 10000 = 100, net = 905
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["released_total"], 905)
        self.assertEqual(snap["holdback_retained"], 100)
        self.assertEqual(snap["holdback_balance"], 100)
        self.assertEqual(snap["held_balance"], 1100)
        self.assertEqual(snap["milestones"][0]["released_amount"], 905)
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 100)
        self.assert_invariants(snap)

        # Auto-release m2 via tick enters WARRANTY
        self.engine.submit_milestone("h1", "seller", "m2")
        self.clock.now = 50
        res = self.engine.tick("h1")
        self.assertEqual(
            res,
            {
                "now": 50,
                "released": [
                    {
                        "escrow_id": "h1",
                        "milestone_id": "m2",
                        "amount": 900,
                        "holdback_retained": 100,
                    }
                ],
                "holdback_releases": [],
            },
        )
        wsnap = self.engine.state("h1")
        self.assertEqual(wsnap["status"], "WARRANTY")
        self.assertEqual(wsnap["warranty_ends_at"], 350)
        self.assertEqual(wsnap["holdback_balance"], 200)
        self.assertEqual(wsnap["held_balance"], 200)
        self.assertIsNone(wsnap["completed_at"])
        self.assert_invariants(wsnap)

        # Before warranty_ends_at, tick skips WARRANTY
        self.clock.now = 349
        self.assertEqual(self.engine.tick("h1")["holdback_releases"], [])

        # release_holdback authorization and state checks (Q7: allowed even at/after warranty_ends_at!)
        with self.assertRaises(AuthorizationError):
            self.engine.release_holdback("h1", "seller")
        self.clock.now = 400
        done = self.engine.release_holdback("h1", "buyer", idempotency_key="rh1")
        self.assertEqual(done["status"], "COMPLETED")
        self.assertEqual(done["completed_at"], 400)
        self.assertEqual(done["holdback_released"], 200)
        self.assertEqual(done["holdback_balance"], 0)
        self.assertEqual(done["released_total"], 2005)
        self.assertEqual(done["held_balance"], 0)
        self.assert_invariants(done)

        # Calling release_holdback outside WARRANTY raises InvalidStateError
        with self.assertRaises(InvalidStateError):
            self.engine.release_holdback("h1", "buyer")
        # Replay still succeeds
        self.assertEqual(self.engine.release_holdback("h1", "buyer", idempotency_key="rh1"), done)

    def test_holdback_zero_rounding_skips_warranty_and_tick_auto_release_order(self) -> None:
        self.clock.now = 0
        # retained = (10 * 100) // 10000 = 0 -> skips WARRANTY directly to COMPLETED
        self.create_default(
            "hb_zero",
            milestones=[{"milestone_id": "m1", "amount": 10}],
            holdback_bps=100,
            warranty_window_seconds=200,
        )
        self.engine.fund_escrow("hb_zero", "buyer", 10)
        self.engine.submit_milestone("hb_zero", "seller", "m1")
        snap = self.engine.approve_milestone("hb_zero", "buyer", "m1")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["holdback_balance"], 0)
        self.assertIsNone(snap["warranty_ends_at"])
        self.assert_invariants(snap)

        # Multiple WARRANTY escrows released by tick in creation order
        for eid in ("w1", "w2"):
            self.create_default(
                eid,
                milestones=[{"milestone_id": "m1", "amount": 100}],
                holdback_bps=1000,
                warranty_window_seconds=50,
            )
            self.engine.fund_escrow(eid, "buyer", 100)
            self.engine.submit_milestone(eid, "seller", "m1")
        self.engine.approve_milestone("w2", "buyer", "m1")
        self.engine.approve_milestone("w1", "buyer", "m1")
        self.clock.now = 50
        res = self.engine.tick()
        self.assertEqual(
            res["holdback_releases"],
            [{"escrow_id": "w1", "amount": 10}, {"escrow_id": "w2", "amount": 10}],
        )
        self.assertEqual(self.engine.state("w1")["status"], "COMPLETED")
        self.assertEqual(self.engine.state("w2")["status"], "COMPLETED")

    def test_milestone_dispute_applies_holdback_retention_q1(self) -> None:
        # outcome='release' with holdback_bps=1000 on 1000 -> released=900, retained=100, WARRANTY
        self.clock.now = 0
        self.create_default(
            "md_rel",
            milestones=[{"milestone_id": "m1", "amount": 1000}],
            holdback_bps=1000,
            warranty_window_seconds=200,
        )
        self.engine.fund_escrow("md_rel", "buyer", 1000)
        self.engine.submit_milestone("md_rel", "seller", "m1")
        self.engine.raise_dispute("md_rel", "buyer", "m1", "check")
        self.clock.now = 20
        snap = self.engine.resolve_dispute("md_rel", "arbiter", "release")
        self.assertEqual(snap["status"], "WARRANTY")
        self.assertEqual(snap["warranty_ends_at"], 220)
        self.assertEqual(snap["released_total"], 900)
        self.assertEqual(snap["holdback_retained"], 100)
        self.assertEqual(snap["holdback_balance"], 100)
        self.assertEqual(snap["held_balance"], 100)
        self.assertEqual(snap["milestones"][0]["released_amount"], 900)
        self.assertEqual(snap["milestones"][0]["holdback_retained"], 100)
        self.assertEqual(snap["dispute_history"][0]["holdback_retained"], 100)
        self.assert_invariants(snap)

        # outcome='split' with odd-cent double rounding:
        # amount=101, seller_share_bps=3333 -> seller_gross=33, refund=68
        # holdback_bps=1000 -> retained=(33*1000)//10000=3, released=30
        self.create_default(
            "md_split",
            milestones=[{"milestone_id": "m1", "amount": 101}],
            holdback_bps=1000,
            warranty_window_seconds=200,
        )
        self.engine.fund_escrow("md_split", "buyer", 101)
        self.engine.submit_milestone("md_split", "seller", "m1")
        self.engine.raise_dispute("md_split", "seller", "m1", "split me")
        snap = self.engine.resolve_dispute("md_split", "arbiter", "split", 3333)
        self.assertEqual(snap["status"], "WARRANTY")
        m = snap["milestones"][0]
        self.assertEqual(m["status"], "SPLIT")
        self.assertEqual(m["released_amount"], 30)
        self.assertEqual(m["refunded_amount"], 68)
        self.assertEqual(m["holdback_retained"], 3)
        self.assertEqual(snap["dispute_history"][0]["released_amount"], 30)
        self.assertEqual(snap["dispute_history"][0]["refunded_amount"], 68)
        self.assertEqual(snap["dispute_history"][0]["holdback_retained"], 3)
        self.assert_invariants(snap)

        # outcome='refund' -> retained=0, refunded=1000, COMPLETED
        self.create_default(
            "md_ref",
            milestones=[{"milestone_id": "m1", "amount": 1000}],
            holdback_bps=1000,
            warranty_window_seconds=200,
        )
        self.engine.fund_escrow("md_ref", "buyer", 1000)
        self.engine.submit_milestone("md_ref", "seller", "m1")
        self.engine.raise_dispute("md_ref", "buyer", "m1", "bad")
        snap = self.engine.resolve_dispute("md_ref", "arbiter", "refund")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["refunded_total"], 1000)
        self.assertEqual(snap["holdback_retained"], 0)
        self.assertEqual(snap["dispute_history"][0]["holdback_retained"], 0)
        self.assert_invariants(snap)

    def test_holdback_dispute_lifecycle_cutoff_and_outcomes(self) -> None:
        for outcome, bps, exp_rel, exp_ref in (
            ("release", None, 101, 0),
            ("refund", None, 0, 101),
            ("split", 3333, 33, 68),
        ):
            self.clock.now = 0
            eid = f"hd_{outcome}"
            self.create_default(
                eid,
                milestones=[{"milestone_id": "m1", "amount": 1010}],
                holdback_bps=1000,
                warranty_window_seconds=200,
            )
            self.engine.fund_escrow(eid, "buyer", 1010)
            self.engine.submit_milestone(eid, "seller", "m1")
            self.engine.approve_milestone(eid, "buyer", "m1")  # holdback=101, ends=200

            with self.assertRaises(ValidationError):
                self.engine.raise_holdback_dispute(eid, "buyer", "  ")
            with self.assertRaises(AuthorizationError):
                self.engine.raise_holdback_dispute(eid, "arbiter", "nope")

            # At exact warranty_ends_at -> InvalidStateError without mutating state
            self.clock.now = 200
            with self.assertRaises(InvalidStateError):
                self.engine.raise_holdback_dispute(eid, "buyer", "expired", idempotency_key="exp")
            self.assertEqual(self.engine.state(eid)["status"], "WARRANTY")

            # Before deadline -> succeeds (key reusable after failure)
            self.clock.now = 199
            dsnap = self.engine.raise_holdback_dispute(
                eid, "seller" if outcome == "release" else "buyer", "defect", idempotency_key="exp"
            )
            self.assertEqual(dsnap["status"], "DISPUTED")
            self.assertEqual(dsnap["active_dispute"]["kind"], "holdback")
            self.assertIsNone(dsnap["active_dispute"]["milestone_id"])

            # tick skips DISPUTED holdback dispute even past warranty_ends_at
            self.clock.now = 500
            self.assertEqual(self.engine.tick(eid)["holdback_releases"], [])
            with self.assertRaises(InvalidStateError):
                self.engine.release_holdback(eid, "buyer")
            with self.assertRaises(InvalidStateError):
                self.engine.raise_holdback_dispute(eid, "buyer", "dup")

            # Resolve settles holdback directly without extra retention -> COMPLETED
            done = self.engine.resolve_dispute(eid, "arbiter", outcome, bps)
            self.assertEqual(done["status"], "COMPLETED")
            self.assertEqual(done["completed_at"], 500)
            self.assertEqual(done["holdback_released"], exp_rel)
            self.assertEqual(done["holdback_refunded"], exp_ref)
            self.assertEqual(done["holdback_balance"], 0)
            self.assertEqual(done["held_balance"], 0)
            self.assertIsNone(done["active_dispute"])
            entry = done["dispute_history"][0]
            self.assertEqual(entry["kind"], "holdback")
            self.assertIsNone(entry["milestone_id"])
            self.assertEqual(entry["released_amount"], exp_rel)
            self.assertEqual(entry["refunded_amount"], exp_ref)
            self.assertEqual(entry["holdback_retained"], 0)
            self.assert_invariants(done)

        # Outside WARRANTY -> InvalidStateError
        self.create_default("hd_created")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_holdback_dispute("hd_created", "buyer", "too early")

    def test_cancel_milestone_and_q2_warranty_transitions(self) -> None:
        # Precedence & state errors
        self.create_default("cm_err")
        with self.assertRaises(NotFoundError):
            self.engine.cancel_milestone("cm_err", "buyer", "missing")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_milestone("cm_err", "buyer", "m1")  # CREATED
        with self.assertRaises(AuthorizationError):
            self.engine.cancel_milestone("cm_err", "seller", "m1")

        # Cancel m2 while m1 is SUBMITTED (allowed per C2.2)
        self.engine.fund_escrow("cm_err", "buyer", 3000)
        self.engine.submit_milestone("cm_err", "seller", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_milestone("cm_err", "buyer", "m1")  # SUBMITTED
        snap = self.engine.cancel_milestone("cm_err", "buyer", "m2")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["milestones"][1]["status"], "CANCELLED")
        self.assertEqual(snap["milestones"][1]["refunded_amount"], 2000)
        self.assertEqual(snap["milestones"][1]["settled_at"], 100)
        self.assertEqual(snap["refunded_total"], 2000)
        self.assertEqual(snap["held_balance"], 1000)
        self.assert_invariants(snap)
        # Re-cancelling CANCELLED milestone -> InvalidStateError
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_milestone("cm_err", "buyer", "m2")
        # Approving m1 with holdback=0 completes escrow
        done = self.engine.approve_milestone("cm_err", "buyer", "m1")
        self.assertEqual(done["status"], "COMPLETED")
        self.assert_invariants(done)

        # Q2: m1 RELEASED with holdback_balance > 0, then cancel_milestone(m2) -> WARRANTY
        self.clock.now = 0
        self.create_default(
            "cm_war",
            holdback_bps=1000,
            warranty_window_seconds=250,
        )
        self.engine.fund_escrow("cm_war", "buyer", 3000)
        self.engine.submit_milestone("cm_war", "seller", "m1")
        self.engine.approve_milestone("cm_war", "buyer", "m1")  # holdback_balance = 100
        self.clock.now = 30
        wsnap = self.engine.cancel_milestone("cm_war", "buyer", "m2")
        self.assertEqual(wsnap["status"], "WARRANTY")
        self.assertEqual(wsnap["warranty_ends_at"], 280)
        self.assertEqual(wsnap["holdback_balance"], 100)
        self.assertEqual(wsnap["held_balance"], 100)
        self.assertEqual(wsnap["refunded_total"], 2000)
        self.assertEqual(wsnap["released_total"], 900)
        self.assert_invariants(wsnap)
        self.clock.now = 280
        res = self.engine.tick("cm_war")
        self.assertEqual(res["holdback_releases"], [{"escrow_id": "cm_war", "amount": 100}])
        self.assertEqual(self.engine.state("cm_war")["status"], "COMPLETED")

        # Reverse order: cancel_milestone(m1) first, then approve m2 with holdback -> WARRANTY
        self.clock.now = 0
        self.create_default("cm_rev", holdback_bps=1000, warranty_window_seconds=100)
        self.engine.fund_escrow("cm_rev", "buyer", 3000)
        self.engine.cancel_milestone("cm_rev", "buyer", "m1")
        # cancel_escrow blocked because m1 is already CANCELLED (v1 Q4)
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("cm_rev", "buyer")
        self.engine.submit_milestone("cm_rev", "seller", "m2")
        wsnap2 = self.engine.approve_milestone("cm_rev", "buyer", "m2")
        self.assertEqual(wsnap2["status"], "WARRANTY")
        self.assertEqual(wsnap2["holdback_balance"], 200)
        self.assert_invariants(wsnap2)

        # All milestones cancelled via cancel_milestone -> CANCELLED (C2.3)
        self.clock.now = 50
        self.create_default("cm_all")
        self.engine.fund_escrow("cm_all", "buyer", 3000)
        self.engine.cancel_milestone("cm_all", "buyer", "m1")
        self.clock.now = 60
        csnap = self.engine.cancel_milestone("cm_all", "buyer", "m2")
        self.assertEqual(csnap["status"], "CANCELLED")
        self.assertEqual(csnap["cancelled_at"], 60)
        self.assertEqual(csnap["refunded_total"], 3000)
        self.assertEqual(csnap["held_balance"], 0)
        self.assert_invariants(csnap)

        # m1 REFUNDED via arbiter, then cancel_milestone(m2) -> COMPLETED (not all CANCELLED)
        self.create_default("cm_ref")
        self.engine.fund_escrow("cm_ref", "buyer", 3000)
        self.engine.submit_milestone("cm_ref", "seller", "m1")
        self.engine.raise_dispute("cm_ref", "buyer", "m1", "defect")
        self.engine.resolve_dispute("cm_ref", "arbiter", "refund")
        rsnap = self.engine.cancel_milestone("cm_ref", "buyer", "m2")
        self.assertEqual(rsnap["status"], "COMPLETED")
        self.assertEqual(rsnap["refunded_total"], 3000)
        self.assert_invariants(rsnap)

    def test_arbiter_replacement_counterparty_confirm_and_dispute_freeze(self) -> None:
        self.clock.now = 0
        self.create_default("a1", arbiter_cooling_off_seconds=100)

        # Validation & authorization on propose_arbiter
        with self.assertRaises(AuthorizationError):
            self.engine.propose_arbiter("a1", "arbiter", "arbiter2")
        for bad_arb in ("buyer", "seller", "arbiter", "", "  "):
            with self.assertRaises(ValidationError):
                self.engine.propose_arbiter("a1", "buyer", bad_arb)

        # Propose in CREATED status
        p = self.engine.propose_arbiter("a1", "buyer", "arbiter2", idempotency_key="prop1")
        self.assertEqual(
            p["pending_arbiter_change"],
            {
                "new_arbiter": "arbiter2",
                "proposed_by": "buyer",
                "proposed_at": 0,
                "effective_at": 100,
            },
        )
        # Mutating returned pending_arbiter_change does not affect engine state
        p["pending_arbiter_change"]["new_arbiter"] = "hacked"
        self.assertEqual(
            self.engine.state("a1")["pending_arbiter_change"]["new_arbiter"], "arbiter2"
        )

        # Second pending proposal -> ConflictError; invalid new_arbiter precedes ConflictError
        with self.assertRaises(ValidationError):
            self.engine.propose_arbiter("a1", "seller", "buyer")
        with self.assertRaises(ConflictError):
            self.engine.propose_arbiter("a1", "seller", "arbiter3")

        # Cancel by counterparty and re-propose
        with self.assertRaises(AuthorizationError):
            self.engine.cancel_arbiter_change("a1", "arbiter")
        c = self.engine.cancel_arbiter_change("a1", "seller")
        self.assertIsNone(c["pending_arbiter_change"])
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_arbiter_change("a1", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("a1", "buyer")

        # Re-propose at t=10 (effective_at = 110), fund, and verify tick never auto-finalizes
        self.clock.now = 10
        self.engine.propose_arbiter("a1", "buyer", "arbiter2", idempotency_key="prop2")
        self.engine.fund_escrow("a1", "buyer", 3000)

        # Q3: Counterparty confirmation; proposer / arbiter / new_arbiter / stranger get AuthorizationError
        self.clock.now = 109
        with self.assertRaises(AuthorizationError):
            self.engine.finalize_arbiter_change("a1", "buyer")
        with self.assertRaises(AuthorizationError):
            self.engine.finalize_arbiter_change("a1", "arbiter")
        with self.assertRaises(AuthorizationError):
            self.engine.finalize_arbiter_change("a1", "arbiter2")
        with self.assertRaises(AuthorizationError):
            self.engine.finalize_arbiter_change("a1", "stranger")
        # Counterparty before effective_at -> InvalidStateError
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("a1", "seller")

        # Q4: Dispute freezes all three arbiter-change operations even for pre-existing proposal
        self.clock.now = 20
        self.engine.submit_milestone("a1", "seller", "m1")
        self.engine.raise_dispute("a1", "buyer", "m1", "hold")
        self.clock.now = 200  # past effective_at=110
        with self.assertRaises(InvalidStateError):
            self.engine.propose_arbiter("a1", "seller", "arbiter3")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_arbiter_change("a1", "seller")
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("a1", "seller")
        with self.assertRaises(AuthorizationError):
            self.engine.finalize_arbiter_change("a1", "buyer")

        # Resolve dispute returning to ACTIVE; tick still never auto-finalizes
        self.engine.resolve_dispute("a1", "arbiter", "release")
        self.engine.tick("a1")
        self.assertEqual(self.engine.state("a1")["arbiter"], "arbiter")
        self.assertIsNotNone(self.engine.state("a1")["pending_arbiter_change"])

        # Finalize succeeds for counterparty ('seller')
        f = self.engine.finalize_arbiter_change("a1", "seller", idempotency_key="fin1")
        self.assertEqual(f["arbiter"], "arbiter2")
        self.assertIsNone(f["pending_arbiter_change"])
        self.assertEqual(
            f["arbiter_history"],
            [
                {
                    "previous_arbiter": "arbiter",
                    "new_arbiter": "arbiter2",
                    "proposed_by": "buyer",
                    "finalized_by": "seller",
                    "proposed_at": 10,
                    "finalized_at": 200,
                }
            ],
        )
        # Replay of propose_arbiter('arbiter2') works even though 'arbiter2' is now current arbiter
        self.assertEqual(
            self.engine.propose_arbiter("a1", "buyer", "arbiter2", idempotency_key="prop2")[
                "pending_arbiter_change"
            ]["new_arbiter"],
            "arbiter2",
        )

        # Mutating arbiter_history does not affect engine state
        f["arbiter_history"][0]["new_arbiter"] = "hacked"
        self.assertEqual(self.engine.state("a1")["arbiter_history"][0]["new_arbiter"], "arbiter2")

        # Old arbiter loses resolve_dispute authorization; new arbiter can resolve
        self.engine.submit_milestone("a1", "seller", "m2")
        self.engine.raise_dispute("a1", "buyer", "m2", "second dispute")
        with self.assertRaises(AuthorizationError):
            self.engine.resolve_dispute("a1", "arbiter", "release")
        self.engine.resolve_dispute("a1", "arbiter2", "refund")
        self.assertEqual(self.engine.state("a1")["status"], "COMPLETED")

    def test_arbiter_replacement_in_warranty_sequential_and_holdback_freeze(self) -> None:
        self.clock.now = 0
        self.create_default(
            "aw",
            milestones=[{"milestone_id": "m1", "amount": 1000}],
            holdback_bps=1000,
            warranty_window_seconds=500,
            arbiter_cooling_off_seconds=50,
        )
        self.engine.fund_escrow("aw", "buyer", 1000)
        self.engine.submit_milestone("aw", "seller", "m1")
        self.engine.approve_milestone("aw", "buyer", "m1")  # WARRANTY until 500

        # Sequential replacement 1: arbiter -> arbiter2
        self.engine.propose_arbiter("aw", "seller", "arbiter2")
        self.clock.now = 50
        self.engine.finalize_arbiter_change("aw", "buyer")
        self.assertEqual(self.engine.state("aw")["arbiter"], "arbiter2")

        # Sequential replacement 2: arbiter2 -> arbiter (re-appointing previous arbiter)
        self.engine.propose_arbiter("aw", "buyer", "arbiter")
        self.clock.now = 100
        self.engine.finalize_arbiter_change("aw", "seller")
        self.assertEqual(self.engine.state("aw")["arbiter"], "arbiter")
        self.assertEqual(len(self.engine.state("aw")["arbiter_history"]), 2)

        # Holdback dispute also freezes arbiter replacement (Q4)
        self.engine.raise_holdback_dispute("aw", "buyer", "warranty issue")
        with self.assertRaises(InvalidStateError):
            self.engine.propose_arbiter("aw", "buyer", "arbiter3")

        # arbiter2 lost authority; re-appointed 'arbiter' resolves holdback dispute
        with self.assertRaises(AuthorizationError):
            self.engine.resolve_dispute("aw", "arbiter2", "release")
        done = self.engine.resolve_dispute("aw", "arbiter", "release")
        self.assertEqual(done["status"], "COMPLETED")
        self.assert_invariants(done)

        # Terminal states reject all new mutating calls
        with self.assertRaises(InvalidStateError):
            self.engine.propose_arbiter("aw", "buyer", "arbiter3")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_arbiter_change("aw", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.finalize_arbiter_change("aw", "seller")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_milestone("aw", "buyer", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.release_holdback("aw", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_holdback_dispute("aw", "buyer", "late")

    def test_v2_idempotency_fingerprints_and_conflicts(self) -> None:
        s0 = self.create_default(
            "idem",
            holdback_bps=1000,
            warranty_window_seconds=100,
            arbiter_cooling_off_seconds=20,
            idempotency_key="k0",
        )
        # Same args replay ok; changed holdback/warranty/cooling_off -> ConflictError
        self.assertEqual(
            self.create_default(
                "idem",
                holdback_bps=1000,
                warranty_window_seconds=100,
                arbiter_cooling_off_seconds=20,
                idempotency_key="k0",
            ),
            s0,
        )
        with self.assertRaises(ConflictError):
            self.create_default(
                "idem",
                holdback_bps=500,
                warranty_window_seconds=100,
                arbiter_cooling_off_seconds=20,
                idempotency_key="k0",
            )
        with self.assertRaises(ConflictError):
            self.create_default(
                "idem",
                holdback_bps=1000,
                warranty_window_seconds=100,
                arbiter_cooling_off_seconds=30,
                idempotency_key="k0",
            )

        self.engine.fund_escrow("idem", "buyer", 3000)
        cm = self.engine.cancel_milestone("idem", "buyer", "m2", idempotency_key="k-cm")
        with self.assertRaises(ConflictError):
            self.engine.cancel_milestone("idem", "buyer", "m1", idempotency_key="k-cm")
        with self.assertRaises(ConflictError):
            self.engine.cancel_milestone("idem", "seller", "m2", idempotency_key="k-cm")

        pa = self.engine.propose_arbiter("idem", "buyer", "a2", idempotency_key="k-pa")
        with self.assertRaises(ConflictError):
            self.engine.propose_arbiter("idem", "buyer", "a3", idempotency_key="k-pa")
        ca = self.engine.cancel_arbiter_change("idem", "seller", idempotency_key="k-ca")
        with self.assertRaises(ConflictError):
            self.engine.cancel_arbiter_change("idem", "buyer", idempotency_key="k-ca")

        self.engine.propose_arbiter("idem", "buyer", "a2")
        self.clock.advance(20)
        fa = self.engine.finalize_arbiter_change("idem", "seller", idempotency_key="k-fa")
        with self.assertRaises(ConflictError):
            self.engine.finalize_arbiter_change("idem", "buyer", idempotency_key="k-fa")

        self.engine.submit_milestone("idem", "seller", "m1")
        self.engine.approve_milestone("idem", "buyer", "m1")
        hd = self.engine.raise_holdback_dispute("idem", "buyer", "chip", idempotency_key="k-hd")
        with self.assertRaises(ConflictError):
            self.engine.raise_holdback_dispute("idem", "buyer", "other", idempotency_key="k-hd")
        self.engine.resolve_dispute("idem", "a2", "release")

        # All historical replays succeed even after COMPLETED
        self.assertEqual(self.engine.cancel_milestone("idem", "buyer", "m2", idempotency_key="k-cm"), cm)
        self.assertEqual(self.engine.propose_arbiter("idem", "buyer", "a2", idempotency_key="k-pa"), pa)
        self.assertEqual(self.engine.cancel_arbiter_change("idem", "seller", idempotency_key="k-ca"), ca)
        self.assertEqual(self.engine.finalize_arbiter_change("idem", "seller", idempotency_key="k-fa"), fa)
        self.assertEqual(self.engine.raise_holdback_dispute("idem", "buyer", "chip", idempotency_key="k-hd"), hd)

        # Cancel_arbiter_change after effective_at (not yet finalized) succeeds
        self.create_default("ca_late", arbiter_cooling_off_seconds=10)
        self.engine.propose_arbiter("ca_late", "buyer", "a2")
        self.clock.advance(100)
        late_cancel = self.engine.cancel_arbiter_change("ca_late", "buyer")
        self.assertIsNone(late_cancel["pending_arbiter_change"])


if __name__ == "__main__":
    unittest.main()
