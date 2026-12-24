"""Unit tests for the v1 Escrow & Milestone Settlement Engine."""

from __future__ import annotations

import inspect
import importlib.util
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


service = _load_module("escrow_v1_service", HERE / "service.py")
api_v1 = _load_module(
    "escrow_v1_api_contract",
    HERE.parents[2] / "targets" / "escrow" / "api_v1.py",
)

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
        self.now += seconds


class EscrowV1TestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(100)
        self.engine = EscrowEngine(self.clock)

    def _assert_conservation(self, snap: dict) -> None:
        self.assertEqual(
            snap["released_total"] + snap["refunded_total"] + snap["held_balance"],
            snap["funded_amount"],
        )
        if snap["status"] in ("COMPLETED", "CANCELLED"):
            self.assertEqual(snap["held_balance"], 0)
        if snap["funded_at"] is None:
            self.assertEqual(snap["funded_amount"], 0)
        else:
            self.assertEqual(snap["funded_amount"], snap["total_amount"])

    def _create_default(
        self,
        escrow_id: str = "e1",
        milestones: list[dict] | None = None,
        review_window_seconds: int = 60,
        idempotency_key: str | None = None,
    ) -> dict:
        if milestones is None:
            milestones = [
                {"milestone_id": "m1", "amount": 400},
                {"milestone_id": "m2", "amount": 600},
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

    def _create_and_fund(
        self,
        escrow_id: str = "e1",
        milestones: list[dict] | None = None,
        review_window_seconds: int = 60,
    ) -> dict:
        created = self._create_default(
            escrow_id=escrow_id,
            milestones=milestones,
            review_window_seconds=review_window_seconds,
        )
        return self.engine.fund_escrow(escrow_id, "buyer", created["total_amount"])

    def test_api_contract_and_exception_hierarchy(self) -> None:
        for exc_cls in (
            ValidationError,
            AuthorizationError,
            NotFoundError,
            ConflictError,
            InvalidStateError,
        ):
            self.assertTrue(issubclass(exc_cls, EscrowError))

        for method_name in (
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
            expected = inspect.signature(getattr(api_v1.EscrowEngine, method_name))
            actual = inspect.signature(getattr(EscrowEngine, method_name))
            self.assertEqual(
                list(actual.parameters.keys()),
                list(expected.parameters.keys()),
                f"Parameter mismatch on {method_name}",
            )
            for pname, p in expected.parameters.items():
                self.assertEqual(
                    actual.parameters[pname].default,
                    p.default,
                    f"Default mismatch on {method_name}.{pname}",
                )

    def test_create_escrow_initial_snapshot_and_input_isolation(self) -> None:
        items = [{"milestone_id": "m1", "amount": 250}, {"milestone_id": "m2", "amount": 750}]
        snap = self.engine.create_escrow("e1", "alice", "bob", "carol", items, 120)
        items[0]["amount"] = 99999
        items.append({"milestone_id": "m3", "amount": 1})

        self.assertEqual(
            snap,
            {
                "escrow_id": "e1",
                "status": "CREATED",
                "buyer": "alice",
                "seller": "bob",
                "arbiter": "carol",
                "review_window_seconds": 120,
                "total_amount": 1000,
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
                        "amount": 250,
                        "status": "PENDING",
                        "submitted_at": None,
                        "review_deadline": None,
                        "settled_at": None,
                        "released_amount": 0,
                        "refunded_amount": 0,
                    },
                    {
                        "milestone_id": "m2",
                        "amount": 750,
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
        self._assert_conservation(snap)
        snap["milestones"][0]["amount"] = 1
        snap["dispute_history"].append({"bad": True})
        fresh = self.engine.state("e1")
        self.assertEqual(fresh["milestones"][0]["amount"], 250)
        self.assertEqual(len(fresh["milestones"]), 2)
        self.assertEqual(fresh["dispute_history"], [])

    def test_create_escrow_validation_errors_and_conflicts(self) -> None:
        valid_ms = [{"milestone_id": "m1", "amount": 100}]
        for bad_id in ("", "   ", None, 123):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow(bad_id, "b", "s", "a", valid_ms, 10)  # type: ignore[arg-type]

        for bad_actor in ("", "   ", None):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("e_bad", bad_actor, "s", "a", valid_ms, 10)  # type: ignore[arg-type]
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("e_bad", "b", bad_actor, "a", valid_ms, 10)  # type: ignore[arg-type]
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("e_bad", "b", "s", bad_actor, valid_ms, 10)  # type: ignore[arg-type]

        with self.assertRaises(ValidationError):
            self.engine.create_escrow("e_dup_actor", "b", "b", "a", valid_ms, 10)
        with self.assertRaises(ValidationError):
            self.engine.create_escrow("e_dup_actor", "b", "s", "s", valid_ms, 10)
        with self.assertRaises(ValidationError):
            self.engine.create_escrow("e_dup_actor", "a", "s", "a", valid_ms, 10)

        for bad_window in (0, -5, True, False, 10.0, "10"):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("e_win", "b", "s", "a", valid_ms, bad_window)  # type: ignore[arg-type]

        for bad_ms in (
            [],
            ({"milestone_id": "m1", "amount": 100},),
            ["not_a_dict"],
            [{"milestone_id": "m1"}],
            [{"amount": 100}],
            [{"milestone_id": "m1", "amount": 100, "extra": 1}],
            [{"milestone_id": "", "amount": 100}],
            [{"milestone_id": "  ", "amount": 100}],
            [{"milestone_id": "m1", "amount": 0}],
            [{"milestone_id": "m1", "amount": -10}],
            [{"milestone_id": "m1", "amount": True}],
            [{"milestone_id": "m1", "amount": 100.5}],
        ):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("e_ms", "b", "s", "a", bad_ms, 10)  # type: ignore[arg-type]

        # Duplicate milestone_id raises ConflictError; invalid item raises ValidationError first.
        with self.assertRaises(ConflictError):
            self.engine.create_escrow(
                "e_dup_ms",
                "b",
                "s",
                "a",
                [{"milestone_id": "m1", "amount": 10}, {"milestone_id": "m1", "amount": 20}],
                10,
            )
        with self.assertRaises(ValidationError):
            self.engine.create_escrow(
                "e_dup_and_bad",
                "b",
                "s",
                "a",
                [{"milestone_id": "m1", "amount": 10}, {"milestone_id": "m1", "amount": -1}],
                10,
            )
        with self.assertRaises(NotFoundError):
            self.engine.state("e_dup_ms")

        # Exact actor case sensitivity: distinct if different case.
        snap = self.engine.create_escrow("e_case", "Alice", "alice", "ALICE", valid_ms, 10)
        self.assertEqual(snap["buyer"], "Alice")

        # Existing escrow_id validation precedence vs ConflictError.
        self._create_default("e1")
        with self.assertRaises(ValidationError):
            self.engine.create_escrow("", "b", "s", "a", valid_ms, 10)
        with self.assertRaises(ValidationError):
            self.engine.create_escrow("e1", "b", "s", "a", [], 10)
        with self.assertRaises(ConflictError):
            self._create_default("e1")

    def test_funding_rules_and_authorization(self) -> None:
        self._create_default("e1")
        for wrong_actor in ("seller", "arbiter", "Buyer", "unknown", "", None):
            with self.assertRaises(AuthorizationError):
                self.engine.fund_escrow("e1", wrong_actor, 1000)  # type: ignore[arg-type]

        for bad_amount in (0, -100, 999, 1001, True, False, 1000.0, "1000"):
            with self.assertRaises(ValidationError):
                self.engine.fund_escrow("e1", "buyer", bad_amount)  # type: ignore[arg-type]

        self.clock.advance(15)
        snap = self.engine.fund_escrow("e1", "buyer", 1000)
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["funded_amount"], 1000)
        self.assertEqual(snap["held_balance"], 1000)
        self.assertEqual(snap["funded_at"], 115)
        self._assert_conservation(snap)

        with self.assertRaises(InvalidStateError):
            self.engine.fund_escrow("e1", "buyer", 1000)
        # Positive wrong amount on already-ACTIVE escrow raises ValidationError (R6.7).
        with self.assertRaises(ValidationError):
            self.engine.fund_escrow("e1", "buyer", 500)

    def test_submit_approve_and_independent_settlement(self) -> None:
        self._create_default("e1")
        # Operations on CREATED escrow raise InvalidStateError (after existence/auth).
        with self.assertRaises(InvalidStateError):
            self.engine.submit_milestone("e1", "seller", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "buyer", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m1", "reason")
        with self.assertRaises(InvalidStateError):
            self.engine.resolve_dispute("e1", "arbiter", "release")

        self.engine.fund_escrow("e1", "buyer", 1000)

        with self.assertRaises(AuthorizationError):
            self.engine.submit_milestone("e1", "buyer", "m1")
        with self.assertRaises(NotFoundError):
            self.engine.submit_milestone("e1", "seller", "missing")
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "buyer", "m1")

        self.clock.advance(10)
        snap = self.engine.submit_milestone("e1", "seller", "m1")
        m1 = snap["milestones"][0]
        self.assertEqual(m1["status"], "SUBMITTED")
        self.assertEqual(m1["submitted_at"], 110)
        self.assertEqual(m1["review_deadline"], 170)

        with self.assertRaises(InvalidStateError):
            self.engine.submit_milestone("e1", "seller", "m1")
        with self.assertRaises(AuthorizationError):
            self.engine.approve_milestone("e1", "seller", "m1")

        self.clock.advance(5)
        snap = self.engine.approve_milestone("e1", "buyer", "m1")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertIsNone(snap["completed_at"])
        self.assertEqual(snap["released_total"], 400)
        self.assertEqual(snap["held_balance"], 600)
        self.assertEqual(snap["milestones"][0]["status"], "RELEASED")
        self.assertEqual(snap["milestones"][0]["released_amount"], 400)
        self.assertEqual(snap["milestones"][0]["settled_at"], 115)
        self.assertEqual(snap["milestones"][1]["status"], "PENDING")
        self._assert_conservation(snap)

        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "buyer", "m1")

        self.clock.advance(5)
        self.engine.submit_milestone("e1", "seller", "m2")
        self.clock.advance(60)  # At review_deadline (180), approve still works.
        snap = self.engine.approve_milestone("e1", "buyer", "m2")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 180)
        self.assertEqual(snap["released_total"], 1000)
        self.assertEqual(snap["held_balance"], 0)
        self._assert_conservation(snap)

        # Precedence on COMPLETED escrow.
        with self.assertRaises(NotFoundError):
            self.engine.approve_milestone("e1", "buyer", "missing")
        with self.assertRaises(ValidationError):
            self.engine.raise_dispute("e1", "buyer", "m1", "   ")
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "split", 0)
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "buyer", "m2")

    def test_tick_ordering_completion_and_non_active_skip(self) -> None:
        self._create_default("e_created")
        self._create_and_fund("e1", [{"milestone_id": "a", "amount": 100}, {"milestone_id": "b", "amount": 200}], 50)
        self._create_and_fund("e2", [{"milestone_id": "x", "amount": 300}], 50)

        # Submit b before a so deadline ordering differs from creation ordering.
        self.engine.submit_milestone("e1", "seller", "b")
        self.engine.submit_milestone("e2", "seller", "x")
        self.clock.advance(10)
        self.engine.submit_milestone("e1", "seller", "a")

        self.clock.advance(39)  # t=149: none due yet.
        res = self.engine.tick()
        self.assertEqual(res, {"now": 149, "released": []})

        self.clock.advance(11)  # t=160: all due -> creation order e1.a, e1.b, e2.x.
        res = self.engine.tick()
        self.assertEqual(
            res,
            {
                "now": 160,
                "released": [
                    {"escrow_id": "e1", "milestone_id": "a", "amount": 100},
                    {"escrow_id": "e1", "milestone_id": "b", "amount": 200},
                    {"escrow_id": "e2", "milestone_id": "x", "amount": 300},
                ],
            },
        )
        self.assertEqual(self.engine.state("e1")["status"], "COMPLETED")
        self.assertEqual(self.engine.state("e1")["completed_at"], 160)
        self.assertEqual(self.engine.state("e2")["status"], "COMPLETED")
        self._assert_conservation(self.engine.state("e1"))
        self._assert_conservation(self.engine.state("e2"))

        # Repeated ticks and targeted non-ACTIVE ticks return empty list.
        self.assertEqual(self.engine.tick(), {"now": 160, "released": []})
        self.assertEqual(self.engine.tick("e_created"), {"now": 160, "released": []})
        self.assertEqual(self.engine.tick("e1"), {"now": 160, "released": []})

        with self.assertRaises(NotFoundError):
            self.engine.tick("unknown")
        for bad_id in ("", "   ", 123):
            with self.assertRaises(ValidationError):
                self.engine.tick(bad_id)  # type: ignore[arg-type]
            with self.assertRaises(ValidationError):
                self.engine.state(bad_id)  # type: ignore[arg-type]

    def test_dispute_finality_freeze_and_deadline_pause(self) -> None:
        self._create_and_fund(
            "e1",
            [
                {"milestone_id": "m1", "amount": 101},
                {"milestone_id": "m2", "amount": 200},
                {"milestone_id": "m3", "amount": 300},
                {"milestone_id": "m4", "amount": 400},
            ],
            review_window_seconds=100,
        )
        # m3 submitted at t=100 -> deadline 200.
        self.engine.submit_milestone("e1", "seller", "m3")
        self.clock.advance(50)  # t=150: m1 submitted -> deadline 250.
        self.engine.submit_milestone("e1", "seller", "m1")
        self.clock.advance(20)  # t=170: m2 submitted -> deadline 270.
        self.engine.submit_milestone("e1", "seller", "m2")

        # Validate reason & actor & status.
        for bad_reason in ("", "   ", None, 42):
            with self.assertRaises(ValidationError):
                self.engine.raise_dispute("e1", "buyer", "m1", bad_reason)  # type: ignore[arg-type]
        with self.assertRaises(AuthorizationError):
            self.engine.raise_dispute("e1", "arbiter", "m1", "bad")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m4", "not submitted")

        # Advance to t=200: m3 is at exact review_deadline -> raise_dispute rejected (Q3).
        self.clock.advance(30)
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m3", "too late")
        self.assertEqual(self.engine.state("e1")["status"], "ACTIVE")
        self.assertEqual(self.engine.state("e1")["milestones"][2]["status"], "SUBMITTED")

        # Dispute m1 at t=200 (still before m1's deadline 250).
        snap = self.engine.raise_dispute("e1", "seller", "m1", "disagree")
        self.assertEqual(snap["status"], "DISPUTED")
        self.assertEqual(
            snap["active_dispute"],
            {
                "milestone_id": "m1",
                "raised_by": "seller",
                "reason": "disagree",
                "raised_at": 200,
            },
        )

        # Whole-escrow freeze while DISPUTED (Q8).
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "buyer", "m2")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e1", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.submit_milestone("e1", "seller", "m4")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m2", "second dispute")

        # Advance to t=350 (freeze_duration = 150). tick() must skip DISPUTED escrow.
        self.clock.advance(150)
        self.assertEqual(self.engine.tick(), {"now": 350, "released": []})
        self.assertEqual(self.engine.tick("e1"), {"now": 350, "released": []})

        # Validate resolve_dispute args and actor.
        with self.assertRaises(AuthorizationError):
            self.engine.resolve_dispute("e1", "buyer", "release")
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "invalid")
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "release", 5000)
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "refund", 0)
        for bad_bps in (None, 0, -1, 10000, True, False, 5000.0):
            with self.assertRaises(ValidationError):
                self.engine.resolve_dispute("e1", "arbiter", "split", bad_bps)  # type: ignore[arg-type]

        # Split m1 (101 cents at 3333 bps): floor=33 seller, 68 buyer (Q1).
        snap = self.engine.resolve_dispute("e1", "arbiter", "split", 3333)
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertIsNone(snap["active_dispute"])
        m1, m2, m3, m4 = snap["milestones"]
        self.assertEqual(m1["status"], "SPLIT")
        self.assertEqual(m1["released_amount"], 33)
        self.assertEqual(m1["refunded_amount"], 68)
        self.assertEqual(m1["settled_at"], 350)
        # m2 had deadline 270 > raised_at (200) -> shifted by +150 to 420 (Q2).
        self.assertEqual(m2["review_deadline"], 420)
        self.assertEqual(m2["status"], "SUBMITTED")
        # m3 had deadline 200 == raised_at (200) -> NOT shifted, stays 200, not auto-released yet.
        self.assertEqual(m3["review_deadline"], 200)
        self.assertEqual(m3["status"], "SUBMITTED")
        self.assertEqual(m4["status"], "PENDING")
        self.assertEqual(
            snap["dispute_history"],
            [
                {
                    "milestone_id": "m1",
                    "raised_by": "seller",
                    "reason": "disagree",
                    "raised_at": 200,
                    "resolved_at": 350,
                    "resolved_by": "arbiter",
                    "outcome": "split",
                    "seller_share_bps": 3333,
                    "released_amount": 33,
                    "refunded_amount": 68,
                }
            ],
        )
        self._assert_conservation(snap)

        # Next tick at t=350 releases m3 only; m2 waits until 420.
        self.assertEqual(
            self.engine.tick(),
            {"now": 350, "released": [{"escrow_id": "e1", "milestone_id": "m3", "amount": 300}]},
        )
        self.clock.advance(69)  # t=419
        self.assertEqual(self.engine.tick(), {"now": 419, "released": []})
        self.clock.advance(1)  # t=420
        self.assertEqual(
            self.engine.tick(),
            {"now": 420, "released": [{"escrow_id": "e1", "milestone_id": "m2", "amount": 200}]},
        )
        self.assertEqual(self.engine.state("e1")["status"], "ACTIVE")

        # Complete via a second dispute on m4 -> refund.
        self.engine.submit_milestone("e1", "seller", "m4")
        self.engine.raise_dispute("e1", "buyer", "m4", "missing work")
        snap = self.engine.resolve_dispute("e1", "arbiter", "refund")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 420)
        self.assertEqual(snap["released_total"], 533)
        self.assertEqual(snap["refunded_total"], 468)
        self.assertEqual(snap["held_balance"], 0)
        self.assertEqual(len(snap["dispute_history"]), 2)
        self._assert_conservation(snap)

    def test_split_floor_rounding_edge_cases(self) -> None:
        cases = [
            (1, 1, 0, 1),
            (1, 5000, 0, 1),
            (1, 9999, 0, 1),
            (3, 5000, 1, 2),
            (100, 1, 0, 100),
            (100, 100, 1, 99),
            (10000, 9999, 9999, 1),
        ]
        for idx, (amount, bps, exp_rel, exp_ref) in enumerate(cases):
            eid = f"split_{idx}"
            self._create_and_fund(eid, [{"milestone_id": "m1", "amount": amount}], 100)
            self.engine.submit_milestone(eid, "seller", "m1")
            self.engine.raise_dispute(eid, "buyer", "m1", "split check")
            snap = self.engine.resolve_dispute(eid, "arbiter", "split", bps)
            self.assertEqual(snap["status"], "COMPLETED")
            m = snap["milestones"][0]
            self.assertEqual(m["status"], "SPLIT")
            self.assertEqual(m["released_amount"], exp_rel)
            self.assertEqual(m["refunded_amount"], exp_ref)
            self._assert_conservation(snap)

    def test_dispute_deadline_strictly_before_raised_at_not_shifted(self) -> None:
        self._create_and_fund(
            "e1",
            [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 100}],
            review_window_seconds=50,
        )
        self.engine.submit_milestone("e1", "seller", "m2")  # deadline 150
        self.clock.advance(60)  # t=160
        self.engine.submit_milestone("e1", "seller", "m1")  # deadline 210
        self.engine.raise_dispute("e1", "buyer", "m1", "quality")
        self.clock.advance(30)  # t=190
        snap = self.engine.resolve_dispute("e1", "arbiter", "release")
        # m2 deadline 150 < raised_at 160 -> unchanged at 150.
        self.assertEqual(snap["milestones"][1]["review_deadline"], 150)
        self.assertEqual(snap["milestones"][1]["status"], "SUBMITTED")
        res = self.engine.tick()
        self.assertEqual(
            res,
            {"now": 190, "released": [{"escrow_id": "e1", "milestone_id": "m2", "amount": 100}]},
        )

    def test_raise_dispute_strictly_past_deadline_rejected(self) -> None:
        self._create_and_fund("e1", [{"milestone_id": "m1", "amount": 100}], 50)
        self.engine.submit_milestone("e1", "seller", "m1")
        self.clock.advance(75)  # t=175 > 150
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m1", "too late", idempotency_key="d1")
        # Failed call not cached; tick still auto-releases.
        self.assertEqual(self.engine.state("e1")["status"], "ACTIVE")
        res = self.engine.tick()
        self.assertEqual(
            res,
            {"now": 175, "released": [{"escrow_id": "e1", "milestone_id": "m1", "amount": 100}]},
        )

    def test_cancel_escrow_rules(self) -> None:
        # CREATED escrow cancel.
        self._create_default("e_created")
        with self.assertRaises(AuthorizationError):
            self.engine.cancel_escrow("e_created", "seller")
        self.clock.advance(5)
        snap = self.engine.cancel_escrow("e_created", "buyer")
        self.assertEqual(snap["status"], "CANCELLED")
        self.assertEqual(snap["cancelled_at"], 105)
        self.assertEqual(snap["funded_amount"], 0)
        self.assertEqual(snap["refunded_total"], 0)
        self.assertEqual(snap["held_balance"], 0)
        for m in snap["milestones"]:
            self.assertEqual(m["status"], "CANCELLED")
            self.assertEqual(m["refunded_amount"], 0)
            self.assertIsNone(m["settled_at"])
        self._assert_conservation(snap)
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e_created", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.fund_escrow("e_created", "buyer", 1000)

        # ACTIVE escrow with all PENDING milestones cancel.
        self._create_and_fund("e_active_pending")
        self.clock.advance(10)
        snap = self.engine.cancel_escrow("e_active_pending", "buyer")
        self.assertEqual(snap["status"], "CANCELLED")
        self.assertEqual(snap["cancelled_at"], 115)
        self.assertEqual(snap["refunded_total"], 1000)
        self.assertEqual(snap["held_balance"], 0)
        for m in snap["milestones"]:
            self.assertEqual(m["status"], "CANCELLED")
            self.assertEqual(m["refunded_amount"], m["amount"])
            self.assertEqual(m["settled_at"], 115)
        self._assert_conservation(snap)

        # ACTIVE escrow with SUBMITTED milestone (before and after deadline) -> rejected (Q4).
        self._create_and_fund("e_submitted", review_window_seconds=50)
        self.engine.submit_milestone("e_submitted", "seller", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e_submitted", "buyer")
        self.clock.advance(60)
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e_submitted", "buyer")

        # ACTIVE escrow with RELEASED, REFUNDED, or SPLIT milestone -> rejected (Q5).
        for outcome in ("release", "refund", "split"):
            eid = f"e_after_{outcome}"
            self._create_and_fund(eid)
            self.engine.submit_milestone(eid, "seller", "m1")
            self.engine.raise_dispute(eid, "buyer", "m1", "test")
            bps = 5000 if outcome == "split" else None
            self.engine.resolve_dispute(eid, "arbiter", outcome, bps)
            with self.assertRaises(InvalidStateError):
                self.engine.cancel_escrow(eid, "buyer")

    def test_idempotency_replay_scoping_and_fingerprints(self) -> None:
        ms = [{"milestone_id": "m1", "amount": 400}, {"milestone_id": "m2", "amount": 600}]
        c1 = self._create_default("e1", ms, 60, idempotency_key="k_create")
        # Same key on a different escrow is allowed independently.
        c2 = self._create_default("e2", ms, 60, idempotency_key="k_create")
        self.assertEqual(c2["escrow_id"], "e2")

        # Replaying create_escrow with different args/order raises ConflictError.
        with self.assertRaises(ConflictError):
            self._create_default("e1", list(reversed(ms)), 60, idempotency_key="k_create")
        with self.assertRaises(ConflictError):
            self._create_default("e1", ms, 120, idempotency_key="k_create")
        # Reusing create_escrow key on fund_escrow raises ConflictError (Q7).
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "buyer", 1000, idempotency_key="k_create")
        # create_escrow with original key=None cannot be replayed with a key.
        self._create_default("e_nokey", ms, 60)
        with self.assertRaises(ConflictError):
            self._create_default("e_nokey", ms, 60, idempotency_key="k_new")

        # Invalid key fails ValidationError and is not cached.
        for bad_key in ("", "   ", 123):
            with self.assertRaises(ValidationError):
                self.engine.fund_escrow("e1", "buyer", 1000, idempotency_key=bad_key)  # type: ignore[arg-type]

        # Failed request does not reserve idempotency key (R6.3).
        with self.assertRaises(ValidationError):
            self.engine.fund_escrow("e1", "buyer", 999, idempotency_key="k_fund")
        with self.assertRaises(AuthorizationError):
            self.engine.fund_escrow("e1", "seller", 1000, idempotency_key="k_fund")

        f1 = self.engine.fund_escrow("e1", "buyer", 1000, idempotency_key="k_fund")
        # Reusing k_fund with different amount or actor raises ConflictError (Q7).
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "buyer", 500, idempotency_key="k_fund")
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "seller", 1000, idempotency_key="k_fund")
        with self.assertRaises(ConflictError):
            self.engine.submit_milestone("e1", "seller", "m1", idempotency_key="k_fund")

        s1 = self.engine.submit_milestone("e1", "seller", "m1", idempotency_key="k_sub")
        with self.assertRaises(ConflictError):
            self.engine.submit_milestone("e1", "seller", "m2", idempotency_key="k_sub")

        d1 = self.engine.raise_dispute("e1", "buyer", "m1", "defect", idempotency_key="k_disp")
        with self.assertRaises(ConflictError):
            self.engine.raise_dispute("e1", "seller", "m1", "defect", idempotency_key="k_disp")
        with self.assertRaises(ConflictError):
            self.engine.raise_dispute("e1", "buyer", "m1", "other", idempotency_key="k_disp")

        r1 = self.engine.resolve_dispute("e1", "arbiter", "split", 2500, idempotency_key="k_res")
        with self.assertRaises(ConflictError):
            self.engine.resolve_dispute("e1", "arbiter", "refund", None, idempotency_key="k_res")
        with self.assertRaises(ConflictError):
            self.engine.resolve_dispute("e1", "arbiter", "split", 5000, idempotency_key="k_res")

        # Complete escrow and verify all earlier replays still return original deep copies.
        self.engine.submit_milestone("e1", "seller", "m2")
        a2 = self.engine.approve_milestone("e1", "buyer", "m2", idempotency_key="k_app")
        self.assertEqual(a2["status"], "COMPLETED")

        c1_replay = self._create_default("e1", ms, 60, idempotency_key="k_create")
        self.assertEqual(c1_replay, c1)
        c1_replay["status"] = "MUTATED"
        self.assertEqual(self._create_default("e1", ms, 60, idempotency_key="k_create"), c1)

        self.assertEqual(self.engine.fund_escrow("e1", "buyer", 1000, idempotency_key="k_fund"), f1)
        self.assertEqual(self.engine.submit_milestone("e1", "seller", "m1", idempotency_key="k_sub"), s1)
        self.assertEqual(self.engine.raise_dispute("e1", "buyer", "m1", "defect", idempotency_key="k_disp"), d1)
        self.assertEqual(self.engine.resolve_dispute("e1", "arbiter", "split", 2500, idempotency_key="k_res"), r1)
        self.assertEqual(self.engine.approve_milestone("e1", "buyer", "m2", idempotency_key="k_app"), a2)

        # Cancel replay also works after cancellation.
        self._create_default("e_cancel")
        can1 = self.engine.cancel_escrow("e_cancel", "buyer", idempotency_key="k_can")
        self.clock.advance(50)
        self.assertEqual(self.engine.cancel_escrow("e_cancel", "buyer", idempotency_key="k_can"), can1)

    def test_clock_validation(self) -> None:
        times = iter([100, 90, True, 1.5])
        engine = EscrowEngine(lambda: next(times))
        engine.create_escrow("e1", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}], 60)
        with self.assertRaises(ValidationError):
            engine.tick()
        with self.assertRaises(ValidationError):
            engine.tick()
        with self.assertRaises(ValidationError):
            engine.tick()


if __name__ == "__main__":
    unittest.main()
