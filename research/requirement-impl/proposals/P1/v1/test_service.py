"""Unit tests for the Escrow & Milestone Settlement Engine (v1)."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_SERVICE_PATH = pathlib.Path(__file__).resolve().parent / "service.py"
_SPEC = importlib.util.spec_from_file_location("escrow_service_v1", _SERVICE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
service = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = service
_SPEC.loader.exec_module(service)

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


class EscrowEngineV1Test(unittest.TestCase):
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
        if snap["status"] in ("COMPLETED", "CANCELLED"):
            self.assertEqual(snap["held_balance"], 0)
        self.assertEqual(
            sum(m["released_amount"] for m in snap["milestones"]),
            snap["released_total"],
        )
        self.assertEqual(
            sum(m["refunded_amount"] for m in snap["milestones"]),
            snap["refunded_total"],
        )

    def create_default(
        self,
        escrow_id: str = "e1",
        milestones: list[dict] | None = None,
        review_window_seconds: int = 60,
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
            idempotency_key=idempotency_key,
        )

    def test_exception_hierarchy_and_init_validation(self) -> None:
        for cls in (
            ValidationError,
            AuthorizationError,
            NotFoundError,
            ConflictError,
            InvalidStateError,
        ):
            self.assertTrue(issubclass(cls, EscrowError))
        with self.assertRaises(ValidationError):
            EscrowEngine("not_callable")  # type: ignore[arg-type]

    def test_create_escrow_initial_snapshot_and_clock_reads(self) -> None:
        self.assertEqual(self.clock.calls, 0)
        snap = self.create_default()
        self.assertEqual(self.clock.calls, 1)
        self.assertEqual(
            snap,
            {
                "escrow_id": "e1",
                "status": "CREATED",
                "buyer": "buyer",
                "seller": "seller",
                "arbiter": "arbiter",
                "review_window_seconds": 60,
                "total_amount": 300,
                "funded_amount": 0,
                "released_total": 0,
                "refunded_total": 0,
                "held_balance": 0,
                "created_at": 100,
                "funded_at": None,
                "completed_at": None,
                "cancelled_at": None,
                "milestones": [
                    {
                        "milestone_id": "m1",
                        "amount": 100,
                        "status": "PENDING",
                        "submitted_at": None,
                        "review_deadline": None,
                        "settled_at": None,
                        "released_amount": 0,
                        "refunded_amount": 0,
                    },
                    {
                        "milestone_id": "m2",
                        "amount": 200,
                        "status": "PENDING",
                        "submitted_at": None,
                        "review_deadline": None,
                        "settled_at": None,
                        "released_amount": 0,
                        "refunded_amount": 0,
                    },
                ],
                "active_dispute": None,
                "dispute_history": [],
            },
        )
        # state() must not read the clock
        fetched = self.engine.state("e1")
        self.assertEqual(self.clock.calls, 1)
        self.assertEqual(fetched, snap)

    def test_deep_copy_isolation(self) -> None:
        milestones = [{"milestone_id": "m1", "amount": 500}]
        snap = self.create_default(milestones=milestones, idempotency_key="k-create")
        milestones[0]["amount"] = 9999
        milestones.append({"milestone_id": "m2", "amount": 1})
        snap["total_amount"] = 1
        snap["milestones"][0]["amount"] = 1
        snap["dispute_history"].append({"fake": True})

        fresh = self.engine.state("e1")
        self.assertEqual(fresh["total_amount"], 500)
        self.assertEqual(len(fresh["milestones"]), 1)
        self.assertEqual(fresh["milestones"][0]["amount"], 500)
        self.assertEqual(fresh["dispute_history"], [])

        replay = self.create_default(
            milestones=[{"milestone_id": "m1", "amount": 500}],
            idempotency_key="k-create",
        )
        replay["milestones"][0]["status"] = "MUTATED"
        replay2 = self.create_default(
            milestones=[{"milestone_id": "m1", "amount": 500}],
            idempotency_key="k-create",
        )
        self.assertEqual(replay2["milestones"][0]["status"], "PENDING")

    def test_create_escrow_validation_and_conflicts(self) -> None:
        bad_cases = [
            dict(escrow_id=""),
            dict(escrow_id="   "),
            dict(escrow_id=123),
            dict(buyer=""),
            dict(seller="   "),
            dict(arbiter=None),
            dict(buyer="same", seller="same", arbiter="other"),
            dict(buyer="other", seller="same", arbiter="same"),
            dict(buyer="same", seller="other", arbiter="same"),
            dict(review_window_seconds=0),
            dict(review_window_seconds=-5),
            dict(review_window_seconds=True),
            dict(review_window_seconds=60.0),
            dict(milestones=[]),
            dict(milestones=({"milestone_id": "m1", "amount": 10},)),
            dict(milestones=["bad"]),
            dict(milestones=[{"milestone_id": "m1"}]),
            dict(milestones=[{"milestone_id": "m1", "amount": 10, "extra": 1}]),
            dict(milestones=[{"milestone_id": "", "amount": 10}]),
            dict(milestones=[{"milestone_id": "  ", "amount": 10}]),
            dict(milestones=[{"milestone_id": "m1", "amount": 0}]),
            dict(milestones=[{"milestone_id": "m1", "amount": -10}]),
            dict(milestones=[{"milestone_id": "m1", "amount": True}]),
            dict(milestones=[{"milestone_id": "m1", "amount": 10.5}]),
            dict(idempotency_key=""),
            dict(idempotency_key="   "),
            dict(idempotency_key=42),
        ]
        for idx, overrides in enumerate(bad_cases):
            kwargs = {
                "escrow_id": f"bad_{idx}",
                "buyer": "b",
                "seller": "s",
                "arbiter": "a",
                "milestones": [{"milestone_id": "m1", "amount": 100}],
                "review_window_seconds": 60,
            }
            kwargs.update(overrides)
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValidationError):
                    self.engine.create_escrow(**kwargs)

        # Case-sensitive distinct actors are valid
        snap = self.engine.create_escrow(
            "case_ok",
            "Alice",
            "alice",
            "ALICE",
            [{"milestone_id": "m1", "amount": 1}],
            1,
        )
        self.assertEqual(snap["total_amount"], 1)

        # Duplicate milestone_id -> ConflictError
        with self.assertRaises(ConflictError):
            self.create_default(
                "dup_ms",
                milestones=[
                    {"milestone_id": "m1", "amount": 10},
                    {"milestone_id": "m1", "amount": 20},
                ],
            )
        with self.assertRaises(NotFoundError):
            self.engine.state("dup_ms")

        # Duplicate milestone_id + invalid amount -> ValidationError (all items validated first)
        with self.assertRaises(ValidationError):
            self.create_default(
                "dup_and_bad",
                milestones=[
                    {"milestone_id": "m1", "amount": 10},
                    {"milestone_id": "m1", "amount": 0},
                ],
            )

        # Duplicate escrow_id -> ConflictError
        self.create_default("e1")
        with self.assertRaises(ConflictError):
            self.create_default("e1")

        # Invalid args on existing escrow_id -> ValidationError precedes ConflictError
        with self.assertRaises(ValidationError):
            self.engine.create_escrow(
                "e1", "b", "b", "a", [{"milestone_id": "m1", "amount": 10}], 60
            )
        with self.assertRaises(ValidationError):
            self.engine.create_escrow(
                "e1", "b", "s", "a", [{"milestone_id": "m1", "amount": -1}], 60
            )

    def test_happy_path_submit_approve_and_complete(self) -> None:
        self.create_default()
        self.clock.advance(10)
        snap = self.engine.fund_escrow("e1", "buyer", 300)
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["funded_at"], 110)
        self.assertEqual(snap["funded_amount"], 300)
        self.assertEqual(snap["held_balance"], 300)
        self.assert_invariants(snap)

        self.clock.advance(5)
        snap = self.engine.submit_milestone("e1", "seller", "m1")
        self.assertEqual(snap["milestones"][0]["status"], "SUBMITTED")
        self.assertEqual(snap["milestones"][0]["submitted_at"], 115)
        self.assertEqual(snap["milestones"][0]["review_deadline"], 175)
        self.assertEqual(snap["milestones"][1]["status"], "PENDING")

        self.clock.advance(20)
        snap = self.engine.approve_milestone("e1", "buyer", "m1")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["milestones"][0]["status"], "RELEASED")
        self.assertEqual(snap["milestones"][0]["settled_at"], 135)
        self.assertEqual(snap["milestones"][0]["released_amount"], 100)
        self.assertEqual(snap["released_total"], 100)
        self.assertEqual(snap["held_balance"], 200)
        self.assertIsNone(snap["completed_at"])
        self.assert_invariants(snap)

        self.clock.advance(5)
        self.engine.submit_milestone("e1", "seller", "m2")
        self.clock.advance(10)
        snap = self.engine.approve_milestone("e1", "buyer", "m2")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 150)
        self.assertEqual(snap["released_total"], 300)
        self.assertEqual(snap["held_balance"], 0)
        self.assert_invariants(snap)

        # Terminal state blocks further mutations
        with self.assertRaises(InvalidStateError):
            self.engine.submit_milestone("e1", "seller", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "buyer", "m2")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m2", "late")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e1", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.fund_escrow("e1", "buyer", 300)

    def test_role_matrix_and_case_sensitive_actors(self) -> None:
        self.create_default()
        for actor in ("seller", "arbiter", "Buyer", "stranger"):
            with self.assertRaises(AuthorizationError):
                self.engine.fund_escrow("e1", actor, 300)
            with self.assertRaises(AuthorizationError):
                self.engine.cancel_escrow("e1", actor)

        self.engine.fund_escrow("e1", "buyer", 300)
        for actor in ("buyer", "arbiter", "Seller", "stranger"):
            with self.assertRaises(AuthorizationError):
                self.engine.submit_milestone("e1", actor, "m1")

        self.engine.submit_milestone("e1", "seller", "m1")
        for actor in ("seller", "arbiter", "stranger"):
            with self.assertRaises(AuthorizationError):
                self.engine.approve_milestone("e1", actor, "m1")

        for actor in ("arbiter", "Buyer", "stranger"):
            with self.assertRaises(AuthorizationError):
                self.engine.raise_dispute("e1", actor, "m1", "bad")

        self.engine.raise_dispute("e1", "seller", "m1", "clarify")
        for actor in ("buyer", "seller", "Arbiter", "stranger"):
            with self.assertRaises(AuthorizationError):
                self.engine.resolve_dispute("e1", actor, "release")

    def test_fund_validation_and_error_precedence(self) -> None:
        self.create_default()
        for bad_amount in (0, -100, True, False, 300.0, "300"):
            with self.assertRaises(ValidationError):
                self.engine.fund_escrow("e1", "buyer", bad_amount)  # type: ignore[arg-type]
        # Partial or excess deposit -> ValidationError
        with self.assertRaises(ValidationError):
            self.engine.fund_escrow("e1", "buyer", 299)
        with self.assertRaises(ValidationError):
            self.engine.fund_escrow("e1", "buyer", 301)
        # Missing milestone precedes InvalidStateError on CREATED escrow (R6.7)
        with self.assertRaises(NotFoundError):
            self.engine.submit_milestone("e1", "seller", "no_such")
        with self.assertRaises(NotFoundError):
            self.engine.approve_milestone("e1", "buyer", "no_such")
        # Invalid reason / outcome / bps precede InvalidStateError (R6.7)
        with self.assertRaises(ValidationError):
            self.engine.raise_dispute("e1", "buyer", "m1", "   ")
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "bogus")
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", ["release"])  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "split", None)
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "release", 100)
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "refund", 0)
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "refund", False)

        # Fund then verify amount != total_amount still raises ValidationError on ACTIVE (R6.7)
        self.engine.fund_escrow("e1", "buyer", 300)
        with self.assertRaises(ValidationError):
            self.engine.fund_escrow("e1", "buyer", 150)
        with self.assertRaises(InvalidStateError):
            self.engine.fund_escrow("e1", "buyer", 300)

        # Unknown escrow -> NotFoundError
        with self.assertRaises(NotFoundError):
            self.engine.state("missing")
        with self.assertRaises(NotFoundError):
            self.engine.tick("missing")

    def test_tick_ordering_boundary_completion_and_non_active_targets(self) -> None:
        self.create_default("e_created")
        self.create_default(
            "e1",
            milestones=[{"milestone_id": "a1", "amount": 10}, {"milestone_id": "a2", "amount": 20}],
            review_window_seconds=50,
        )
        self.create_default(
            "e2",
            milestones=[{"milestone_id": "b1", "amount": 30}],
            review_window_seconds=40,
        )
        self.create_default("e_cancelled")
        self.engine.cancel_escrow("e_cancelled", "buyer")

        self.engine.fund_escrow("e1", "buyer", 30)
        self.engine.fund_escrow("e2", "buyer", 30)

        # Submit e1.a1 at 100 (deadline 150), e2.b1 at 105 (deadline 145), e1.a2 at 106 (deadline 156)
        self.engine.submit_milestone("e1", "seller", "a1")
        self.clock.advance(5)
        self.engine.submit_milestone("e2", "seller", "b1")
        self.clock.advance(1)
        self.engine.submit_milestone("e1", "seller", "a2")

        # Just before e2.b1 deadline (144 < 145)
        self.clock.now = 144
        res = self.engine.tick()
        self.assertEqual(res, {"now": 144, "released": []})

        # Exact boundary for e2.b1 (145 == 145)
        self.clock.now = 145
        res = self.engine.tick()
        self.assertEqual(
            res,
            {"now": 145, "released": [{"escrow_id": "e2", "milestone_id": "b1", "amount": 30}]},
        )
        self.assertEqual(self.engine.state("e2")["status"], "COMPLETED")
        self.assertEqual(self.engine.state("e2")["completed_at"], 145)

        # Jump past both e1 deadlines; must release in creation order (a1 then a2)
        self.clock.now = 200
        calls_before = self.clock.calls
        res = self.engine.tick()
        self.assertEqual(self.clock.calls, calls_before + 1)
        self.assertEqual(
            res,
            {
                "now": 200,
                "released": [
                    {"escrow_id": "e1", "milestone_id": "a1", "amount": 10},
                    {"escrow_id": "e1", "milestone_id": "a2", "amount": 20},
                ],
            },
        )
        e1_snap = self.engine.state("e1")
        self.assertEqual(e1_snap["status"], "COMPLETED")
        self.assertEqual(e1_snap["completed_at"], 200)
        self.assertEqual(e1_snap["milestones"][0]["settled_at"], 200)
        self.assertEqual(e1_snap["milestones"][1]["settled_at"], 200)
        self.assert_invariants(e1_snap)

        # Repeated tick is a no-op
        self.assertEqual(self.engine.tick(), {"now": 200, "released": []})

        # Explicit tick on non-ACTIVE escrows returns released=[]
        for eid in ("e_created", "e2", "e_cancelled"):
            self.assertEqual(self.engine.tick(eid), {"now": 200, "released": []})

    def test_tick_creation_order_across_escrows(self) -> None:
        self.create_default("first", milestones=[{"milestone_id": "m1", "amount": 10}], review_window_seconds=10)
        self.create_default("second", milestones=[{"milestone_id": "m1", "amount": 20}], review_window_seconds=10)
        self.engine.fund_escrow("second", "buyer", 20)
        self.engine.fund_escrow("first", "buyer", 10)
        self.engine.submit_milestone("second", "seller", "m1")
        self.engine.submit_milestone("first", "seller", "m1")
        self.clock.advance(10)
        res = self.engine.tick()
        self.assertEqual(
            [r["escrow_id"] for r in res["released"]],
            ["first", "second"],
        )

    def test_dispute_split_floor_rounding_and_bps_validation(self) -> None:
        cases = [
            (101, 3333, 33, 68),
            (1, 5000, 0, 1),
            (3, 5000, 1, 2),
            (10, 100, 0, 10),
            (100, 1, 0, 100),
            (10000, 9999, 9999, 1),
            (1, 9999, 0, 1),
            (10000, 1, 1, 9999),
        ]
        for idx, (amount, bps, exp_rel, exp_ref) in enumerate(cases):
            eid = f"split_{idx}"
            self.create_default(eid, milestones=[{"milestone_id": "m1", "amount": amount}])
            self.engine.fund_escrow(eid, "buyer", amount)
            self.engine.submit_milestone(eid, "seller", "m1")
            self.engine.raise_dispute(eid, "buyer", "m1", "partial work")
            snap = self.engine.resolve_dispute(eid, "arbiter", "split", bps)
            with self.subTest(amount=amount, bps=bps):
                self.assertEqual(snap["status"], "COMPLETED")
                m = snap["milestones"][0]
                self.assertEqual(m["status"], "SPLIT")
                self.assertEqual(m["released_amount"], exp_rel)
                self.assertEqual(m["refunded_amount"], exp_ref)
                self.assertEqual(snap["released_total"], exp_rel)
                self.assertEqual(snap["refunded_total"], exp_ref)
                self.assertEqual(snap["held_balance"], 0)
                self.assertEqual(snap["dispute_history"][0]["seller_share_bps"], bps)
                self.assertEqual(snap["dispute_history"][0]["released_amount"], exp_rel)
                self.assertEqual(snap["dispute_history"][0]["refunded_amount"], exp_ref)
                self.assert_invariants(snap)

        # Invalid bps bounds and types
        self.create_default("bps_bad", milestones=[{"milestone_id": "m1", "amount": 100}])
        self.engine.fund_escrow("bps_bad", "buyer", 100)
        self.engine.submit_milestone("bps_bad", "seller", "m1")
        self.engine.raise_dispute("bps_bad", "buyer", "m1", "quality")
        for bad_bps in (None, 0, 10000, -1, 10001, True, False, 5000.0, "5000"):
            with self.assertRaises(ValidationError):
                self.engine.resolve_dispute("bps_bad", "arbiter", "split", bad_bps)  # type: ignore[arg-type]

    def test_dispute_release_and_refund_outcomes(self) -> None:
        self.create_default("d_rel", milestones=[{"milestone_id": "m1", "amount": 100}])
        self.engine.fund_escrow("d_rel", "buyer", 100)
        self.engine.submit_milestone("d_rel", "seller", "m1")
        self.engine.raise_dispute("d_rel", "buyer", "m1", "dispute 1")
        self.clock.advance(25)
        snap = self.engine.resolve_dispute("d_rel", "arbiter", "release")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 125)
        self.assertEqual(snap["milestones"][0]["status"], "RELEASED")
        self.assertEqual(snap["milestones"][0]["released_amount"], 100)
        self.assertEqual(snap["milestones"][0]["refunded_amount"], 0)
        self.assertIsNone(snap["active_dispute"])
        self.assertEqual(
            snap["dispute_history"],
            [
                {
                    "milestone_id": "m1",
                    "raised_by": "buyer",
                    "reason": "dispute 1",
                    "raised_at": 100,
                    "resolved_at": 125,
                    "resolved_by": "arbiter",
                    "outcome": "release",
                    "seller_share_bps": None,
                    "released_amount": 100,
                    "refunded_amount": 0,
                }
            ],
        )
        self.assert_invariants(snap)

        # All-refunded via arbiter still transitions to COMPLETED (R2.4)
        self.create_default("d_ref", milestones=[{"milestone_id": "m1", "amount": 100}])
        self.engine.fund_escrow("d_ref", "buyer", 100)
        self.engine.submit_milestone("d_ref", "seller", "m1")
        self.engine.raise_dispute("d_ref", "seller", "m1", "mutual defect")
        self.clock.advance(10)
        snap2 = self.engine.resolve_dispute("d_ref", "arbiter", "refund")
        self.assertEqual(snap2["status"], "COMPLETED")
        self.assertEqual(snap2["completed_at"], 135)
        self.assertIsNone(snap2["cancelled_at"])
        self.assertEqual(snap2["milestones"][0]["status"], "REFUNDED")
        self.assertEqual(snap2["refunded_total"], 100)
        self.assertEqual(snap2["released_total"], 0)
        self.assert_invariants(snap2)

    def test_dispute_whole_escrow_freeze_and_review_window_pause_shift(self) -> None:
        # Q2 + Q10 combined scenario:
        # m_overdue: deadline == raised_at (must NOT shift)
        # m_before:  deadline < raised_at  (must NOT shift)
        # m_active:  deadline > raised_at  (MUST shift by resolved_at - raised_at)
        # m_pending: PENDING (cannot be submitted while DISPUTED)
        # m_disp:    disputed milestone
        self.clock.now = 0
        self.create_default(
            "e1",
            milestones=[
                {"milestone_id": "m_before", "amount": 10},
                {"milestone_id": "m_overdue", "amount": 20},
                {"milestone_id": "m_disp", "amount": 30},
                {"milestone_id": "m_active", "amount": 40},
                {"milestone_id": "m_pending", "amount": 50},
            ],
            review_window_seconds=100,
        )
        self.engine.fund_escrow("e1", "buyer", 150)

        self.clock.now = 5
        self.engine.submit_milestone("e1", "seller", "m_before")  # deadline 105
        self.clock.now = 10
        self.engine.submit_milestone("e1", "seller", "m_overdue")  # deadline 110
        self.clock.now = 20
        self.engine.submit_milestone("e1", "seller", "m_disp")  # deadline 120
        self.clock.now = 30
        self.engine.submit_milestone("e1", "seller", "m_active")  # deadline 130

        # Dispute m_disp at t=110 (m_overdue deadline == 110, m_before deadline == 105, m_active == 130)
        self.clock.now = 110
        snap = self.engine.raise_dispute("e1", "buyer", "m_disp", "broken")
        self.assertEqual(snap["status"], "DISPUTED")

        # Whole-escrow freeze (Q10 + R4.2)
        with self.assertRaises(InvalidStateError):
            self.engine.submit_milestone("e1", "seller", "m_pending")
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "buyer", "m_active")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m_active", "second dispute")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e1", "buyer")
        self.clock.now = 200
        self.assertEqual(self.engine.tick("e1"), {"now": 200, "released": []})
        self.assertEqual(self.engine.tick(), {"now": 200, "released": []})

        # Resolve at t=260 (pause duration = 260 - 110 = 150)
        self.clock.now = 260
        snap = self.engine.resolve_dispute("e1", "arbiter", "release")
        self.assertEqual(snap["status"], "ACTIVE")
        by_id = {m["milestone_id"]: m for m in snap["milestones"]}
        self.assertEqual(by_id["m_before"]["review_deadline"], 105)
        self.assertEqual(by_id["m_overdue"]["review_deadline"], 110)
        self.assertEqual(by_id["m_active"]["review_deadline"], 280)  # 130 + 150
        self.assertIsNone(by_id["m_pending"]["review_deadline"])

        # tick at t=260 releases m_before and m_overdue only (not m_active)
        res = self.engine.tick("e1")
        self.assertEqual(
            [r["milestone_id"] for r in res["released"]],
            ["m_before", "m_overdue"],
        )

        # m_active still protected at t=279, auto-releases at t=280
        self.clock.now = 279
        self.assertEqual(self.engine.tick("e1"), {"now": 279, "released": []})
        self.clock.now = 280
        res2 = self.engine.tick("e1")
        self.assertEqual([r["milestone_id"] for r in res2["released"]], ["m_active"])
        self.assert_invariants(self.engine.state("e1"))

    def test_raise_dispute_rejected_at_or_after_review_deadline(self) -> None:
        # Q3: time-based finality
        self.clock.now = 0
        self.create_default("e1", review_window_seconds=100)
        self.engine.fund_escrow("e1", "buyer", 300)
        self.clock.now = 10
        self.engine.submit_milestone("e1", "seller", "m1")  # deadline = 110

        # At exact deadline (110): rejected for both buyer and seller, no state change, key not cached
        self.clock.now = 110
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m1", "too late", idempotency_key="d-late")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "seller", "m1", "too late")
        snap = self.engine.state("e1")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertIsNone(snap["active_dispute"])
        self.assertEqual(snap["milestones"][0]["status"], "SUBMITTED")

        # Key from failed raise_dispute may be reused on another call (R6.3)
        self.clock.now = 120
        snap = self.engine.approve_milestone("e1", "buyer", "m1", idempotency_key="d-late")
        self.assertEqual(snap["milestones"][0]["status"], "RELEASED")

        # Also test past deadline (> review_deadline) left for tick()
        self.engine.submit_milestone("e1", "seller", "m2")  # deadline = 220
        self.clock.now = 300
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m2", "way too late")
        res = self.engine.tick("e1")
        self.assertEqual(res["released"], [{"escrow_id": "e1", "milestone_id": "m2", "amount": 200}])
        self.assertEqual(self.engine.state("e1")["status"], "COMPLETED")

    def test_cancel_escrow_rules_and_q4_restrictions(self) -> None:
        # Cancel CREATED escrow: zero refunds, settled_at stays None
        self.create_default("c_created")
        self.clock.advance(15)
        snap = self.engine.cancel_escrow("c_created", "buyer")
        self.assertEqual(snap["status"], "CANCELLED")
        self.assertEqual(snap["cancelled_at"], 115)
        self.assertIsNone(snap["completed_at"])
        self.assertEqual(snap["funded_amount"], 0)
        self.assertEqual(snap["refunded_total"], 0)
        self.assertEqual(snap["held_balance"], 0)
        for m in snap["milestones"]:
            self.assertEqual(m["status"], "CANCELLED")
            self.assertEqual(m["refunded_amount"], 0)
            self.assertIsNone(m["settled_at"])
        self.assert_invariants(snap)

        # Cancel ACTIVE escrow with all milestones PENDING: full refund, settled_at = now
        self.create_default("c_active")
        self.engine.fund_escrow("c_active", "buyer", 300)
        self.clock.advance(20)
        snap = self.engine.cancel_escrow("c_active", "buyer")
        self.assertEqual(snap["status"], "CANCELLED")
        self.assertEqual(snap["cancelled_at"], 135)
        self.assertEqual(snap["refunded_total"], 300)
        self.assertEqual(snap["held_balance"], 0)
        for m in snap["milestones"]:
            self.assertEqual(m["status"], "CANCELLED")
            self.assertEqual(m["refunded_amount"], m["amount"])
            self.assertEqual(m["settled_at"], 135)
        self.assert_invariants(snap)

        # Already CANCELLED -> InvalidStateError
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("c_active", "buyer")

        # Q4: cannot cancel once any milestone is SUBMITTED
        self.create_default("c_sub")
        self.engine.fund_escrow("c_sub", "buyer", 300)
        self.engine.submit_milestone("c_sub", "seller", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("c_sub", "buyer")

        # Q4: cannot cancel once any milestone is RELEASED
        self.engine.approve_milestone("c_sub", "buyer", "m1")
        self.assertEqual(self.engine.state("c_sub")["status"], "ACTIVE")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("c_sub", "buyer")

        # Q4: cannot cancel after dispute resolved as REFUNDED or SPLIT while escrow returned to ACTIVE
        for outcome, bps in (("refund", None), ("split", 4000)):
            eid = f"c_after_{outcome}"
            self.create_default(eid)
            self.engine.fund_escrow(eid, "buyer", 300)
            self.engine.submit_milestone(eid, "seller", "m1")
            self.engine.raise_dispute(eid, "buyer", "m1", "issue")
            self.engine.resolve_dispute(eid, "arbiter", outcome, bps)
            self.assertEqual(self.engine.state(eid)["status"], "ACTIVE")
            with self.assertRaises(InvalidStateError):
                self.engine.cancel_escrow(eid, "buyer")

    def test_idempotency_fingerprint_conflicts_replay_and_scoping(self) -> None:
        # Same key across two different escrows does not collide (R6.1)
        s1 = self.create_default("e1", idempotency_key="shared")
        s2 = self.create_default("e2", idempotency_key="shared")
        self.assertEqual(s1["escrow_id"], "e1")
        self.assertEqual(s2["escrow_id"], "e2")

        # Exact create_escrow replay returns original snapshot even after funding/completion
        self.clock.advance(10)
        f1 = self.engine.fund_escrow("e1", "buyer", 300, idempotency_key="k-fund")
        self.assertEqual(f1["status"], "ACTIVE")
        replayed_create = self.create_default("e1", idempotency_key="shared")
        self.assertEqual(replayed_create, s1)
        self.assertEqual(replayed_create["status"], "CREATED")

        # Reusing create_escrow key with different payload or milestone order -> ConflictError
        with self.assertRaises(ConflictError):
            self.create_default(
                "e1",
                milestones=[
                    {"milestone_id": "m2", "amount": 200},
                    {"milestone_id": "m1", "amount": 100},
                ],
                idempotency_key="shared",
            )
        with self.assertRaises(ConflictError):
            self.create_default("e1", review_window_seconds=61, idempotency_key="shared")

        # Reusing create_escrow key on a different operation -> ConflictError
        with self.assertRaises(ConflictError):
            self.engine.submit_milestone("e1", "seller", "m1", idempotency_key="shared")

        # Reusing fund_escrow key with wrong actor or different amount -> ConflictError (Q5/Q6)
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "seller", 300, idempotency_key="k-fund")
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "stranger", 300, idempotency_key="k-fund")
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "buyer", 299, idempotency_key="k-fund")
        with self.assertRaises(ConflictError):
            self.engine.submit_milestone("e1", "seller", "m1", idempotency_key="k-fund")

        # Submit m1, then reuse key for m2 -> ConflictError
        sub1 = self.engine.submit_milestone("e1", "seller", "m1", idempotency_key="k-sub")
        with self.assertRaises(ConflictError):
            self.engine.submit_milestone("e1", "seller", "m2", idempotency_key="k-sub")
        with self.assertRaises(ConflictError):
            self.engine.submit_milestone("e1", "buyer", "m1", idempotency_key="k-sub")

        # Raise dispute with buyer, then reuse key with seller or different reason -> ConflictError
        disp1 = self.engine.raise_dispute("e1", "buyer", "m1", "defect A", idempotency_key="k-disp")
        with self.assertRaises(ConflictError):
            self.engine.raise_dispute("e1", "seller", "m1", "defect A", idempotency_key="k-disp")
        with self.assertRaises(ConflictError):
            self.engine.raise_dispute("e1", "buyer", "m1", "defect B", idempotency_key="k-disp")

        # Resolve dispute, then reuse key with different bps or outcome -> ConflictError
        res1 = self.engine.resolve_dispute("e1", "arbiter", "split", 3000, idempotency_key="k-res")
        with self.assertRaises(ConflictError):
            self.engine.resolve_dispute("e1", "arbiter", "split", 7000, idempotency_key="k-res")
        with self.assertRaises(ConflictError):
            self.engine.resolve_dispute("e1", "arbiter", "release", None, idempotency_key="k-res")

        # Complete escrow
        self.engine.submit_milestone("e1", "seller", "m2")
        self.engine.approve_milestone("e1", "buyer", "m2", idempotency_key="k-app")
        self.assertEqual(self.engine.state("e1")["status"], "COMPLETED")

        # Exact replays still return original snapshots after terminal state (R6.2)
        self.assertEqual(self.engine.fund_escrow("e1", "buyer", 300, idempotency_key="k-fund"), f1)
        self.assertEqual(self.engine.submit_milestone("e1", "seller", "m1", idempotency_key="k-sub"), sub1)
        self.assertEqual(
            self.engine.raise_dispute("e1", "buyer", "m1", "defect A", idempotency_key="k-disp"),
            disp1,
        )
        self.assertEqual(
            self.engine.resolve_dispute("e1", "arbiter", "split", 3000, idempotency_key="k-res"),
            res1,
        )

        # Failed calls are not cached (R6.3)
        self.create_default("e3")
        with self.assertRaises(ValidationError):
            self.engine.fund_escrow("e3", "buyer", 10, idempotency_key="retry")
        with self.assertRaises(AuthorizationError):
            self.engine.fund_escrow("e3", "seller", 300, idempotency_key="retry")
        snap3 = self.engine.fund_escrow("e3", "buyer", 300, idempotency_key="retry")
        self.assertEqual(snap3["status"], "ACTIVE")

        # Cancel key replay after CANCELLED
        c3 = self.engine.cancel_escrow("e3", "buyer", idempotency_key="k-cancel")
        self.assertEqual(self.engine.cancel_escrow("e3", "buyer", idempotency_key="k-cancel"), c3)
        with self.assertRaises(ConflictError):
            self.engine.cancel_escrow("e3", "seller", idempotency_key="k-cancel")


if __name__ == "__main__":
    unittest.main()
