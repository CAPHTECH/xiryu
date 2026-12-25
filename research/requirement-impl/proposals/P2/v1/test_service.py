"""Unit tests for Escrow & Milestone Settlement Engine (v1)."""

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


service = _load_module("escrow_v1_service", _HERE / "service.py")
api_v1 = _load_module(
    "escrow_v1_api_ref",
    _HERE.parents[2] / "targets" / "escrow" / "api_v1.py",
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
    "total_amount",
    "funded_amount",
    "released_total",
    "refunded_total",
    "held_balance",
    "created_at",
    "funded_at",
    "completed_at",
    "cancelled_at",
    "milestones",
    "active_dispute",
    "dispute_history",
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
}

EXPECTED_ACTIVE_DISPUTE_KEYS = {"milestone_id", "raised_by", "reason", "raised_at"}
EXPECTED_HISTORY_KEYS = {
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


class ContractAndInvariantMixin:
    def assert_invariants(self, snap: dict[str, Any]) -> None:
        self.assertEqual(set(snap.keys()), EXPECTED_SNAPSHOT_KEYS)
        self.assertEqual(
            snap["released_total"] + snap["refunded_total"] + snap["held_balance"],
            snap["funded_amount"],
        )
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
        self.assertEqual(sum(m["amount"] for m in snap["milestones"]), snap["total_amount"])
        for m in snap["milestones"]:
            self.assertEqual(set(m.keys()), EXPECTED_MILESTONE_KEYS)
            self.assertLessEqual(m["released_amount"] + m["refunded_amount"], m["amount"])
        if snap["active_dispute"] is not None:
            self.assertEqual(set(snap["active_dispute"].keys()), EXPECTED_ACTIVE_DISPUTE_KEYS)
        for entry in snap["dispute_history"]:
            self.assertEqual(set(entry.keys()), EXPECTED_HISTORY_KEYS)


class TestApiContract(unittest.TestCase):
    def test_exception_hierarchy(self) -> None:
        for cls_name in (
            "ValidationError",
            "AuthorizationError",
            "NotFoundError",
            "ConflictError",
            "InvalidStateError",
        ):
            cls = getattr(service, cls_name)
            self.assertTrue(issubclass(cls, EscrowError))

    def test_signatures_match_api_v1(self) -> None:
        ref_cls = api_v1.EscrowEngine
        for name in (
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
            ref_sig = inspect.signature(getattr(ref_cls, name))
            impl_sig = inspect.signature(getattr(EscrowEngine, name))
            self.assertEqual(list(ref_sig.parameters.keys()), list(impl_sig.parameters.keys()), name)
            for pname, ref_param in ref_sig.parameters.items():
                impl_param = impl_sig.parameters[pname]
                self.assertEqual(ref_param.default, impl_param.default, f"{name}.{pname}")
                self.assertEqual(ref_param.kind, impl_param.kind, f"{name}.{pname}")


class TestLifecycleAndRules(ContractAndInvariantMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(100)
        self.engine = EscrowEngine(self.clock)

    def _create_default(
        self,
        escrow_id: str = "e1",
        milestones: list[dict[str, Any]] | None = None,
        review_window: int = 60,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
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
            review_window_seconds=review_window,
            idempotency_key=idempotency_key,
        )

    def test_happy_path_create_fund_submit_approve(self) -> None:
        snap = self._create_default()
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "CREATED")
        self.assertEqual(snap["created_at"], 100)
        self.assertEqual(snap["total_amount"], 3000)
        self.assertIsNone(snap["funded_at"])
        self.assertIsNone(snap["completed_at"])
        self.assertIsNone(snap["cancelled_at"])
        self.assertEqual(snap["active_dispute"], None)
        self.assertEqual(snap["dispute_history"], [])
        self.assertEqual(snap["milestones"][0]["status"], "PENDING")

        self.clock.advance(10)
        snap = self.engine.fund_escrow("e1", "buyer", 3000)
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["funded_at"], 110)
        self.assertEqual(snap["held_balance"], 3000)

        self.clock.advance(5)
        snap = self.engine.submit_milestone("e1", "seller", "m1")
        self.assert_invariants(snap)
        self.assertEqual(snap["milestones"][0]["status"], "SUBMITTED")
        self.assertEqual(snap["milestones"][0]["submitted_at"], 115)
        self.assertEqual(snap["milestones"][0]["review_deadline"], 175)
        self.assertEqual(snap["milestones"][1]["status"], "PENDING")

        self.clock.advance(20)
        snap = self.engine.approve_milestone("e1", "buyer", "m1")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["released_total"], 1000)
        self.assertEqual(snap["held_balance"], 2000)
        self.assertEqual(snap["milestones"][0]["status"], "RELEASED")
        self.assertEqual(snap["milestones"][0]["released_amount"], 1000)
        self.assertEqual(snap["milestones"][0]["settled_at"], 135)
        self.assertIsNone(snap["completed_at"])

        self.clock.advance(5)
        self.engine.submit_milestone("e1", "seller", "m2")
        self.clock.advance(10)
        snap = self.engine.approve_milestone("e1", "buyer", "m2")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 150)
        self.assertEqual(snap["released_total"], 3000)
        self.assertEqual(snap["held_balance"], 0)

    def test_snapshot_deep_copy_and_input_isolation(self) -> None:
        defs = [{"milestone_id": "m1", "amount": 500}]
        snap = self._create_default(milestones=defs)
        defs[0]["amount"] = 99999
        defs.append({"milestone_id": "m2", "amount": 100})
        snap["total_amount"] = 1
        snap["milestones"][0]["status"] = "RELEASED"
        snap["dispute_history"].append({"fake": True})

        fresh = self.engine.state("e1")
        self.assertEqual(fresh["total_amount"], 500)
        self.assertEqual(len(fresh["milestones"]), 1)
        self.assertEqual(fresh["milestones"][0]["status"], "PENDING")
        self.assertEqual(fresh["dispute_history"], [])

        fresh["milestones"][0]["amount"] = 123
        self.assertEqual(self.engine.state("e1")["milestones"][0]["amount"], 500)

    def test_role_matrix_and_case_sensitivity(self) -> None:
        self._create_default()
        for bad_actor in ("Buyer", "seller", "arbiter", "stranger", ""):
            with self.assertRaises(AuthorizationError):
                self.engine.fund_escrow("e1", bad_actor, 3000)
        self.engine.fund_escrow("e1", "buyer", 3000)

        for bad_actor in ("Seller", "buyer", "arbiter", "stranger", ""):
            with self.assertRaises(AuthorizationError):
                self.engine.submit_milestone("e1", bad_actor, "m1")
        self.engine.submit_milestone("e1", "seller", "m1")

        for bad_actor in ("Buyer", "seller", "arbiter", "stranger"):
            with self.assertRaises(AuthorizationError):
                self.engine.approve_milestone("e1", bad_actor, "m1")

        for bad_actor in ("arbiter", "Buyer", "stranger"):
            with self.assertRaises(AuthorizationError):
                self.engine.raise_dispute("e1", bad_actor, "m1", "issue")

        self.engine.raise_dispute("e1", "seller", "m1", "buyer unresponsive")
        for bad_actor in ("buyer", "seller", "Arbiter", "stranger"):
            with self.assertRaises(AuthorizationError):
                self.engine.resolve_dispute("e1", bad_actor, "release")

        for bad_actor in ("seller", "arbiter", "Buyer"):
            with self.assertRaises(AuthorizationError):
                self.engine.cancel_escrow("e1", bad_actor)

    def test_validation_rejects_bools_floats_and_bad_amounts(self) -> None:
        for bad_window in (0, -10, True, False, 60.0, "60", None):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow(
                    "bad_w", "b", "s", "a", [{"milestone_id": "m1", "amount": 10}], bad_window  # type: ignore[arg-type]
                )
        for bad_amount in (0, -1, True, False, 10.5, "10", None):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow(
                    "bad_a", "b", "s", "a", [{"milestone_id": "m1", "amount": bad_amount}], 60
                )
        with self.assertRaises(ValidationError):
            self.engine.create_escrow("empty_ms", "b", "s", "a", [], 60)
        with self.assertRaises(ValidationError):
            self.engine.create_escrow(
                "tuple_ms", "b", "s", "a", ({"milestone_id": "m1", "amount": 10},), 60  # type: ignore[arg-type]
            )
        with self.assertRaises(ValidationError):
            self.engine.create_escrow(
                "extra_key", "b", "s", "a", [{"milestone_id": "m1", "amount": 10, "extra": 1}], 60
            )
        with self.assertRaises(ValidationError):
            self.engine.create_escrow(
                "missing_key", "b", "s", "a", [{"milestone_id": "m1"}], 60
            )
        with self.assertRaises(ConflictError):
            self.engine.create_escrow(
                "dup_ms",
                "b",
                "s",
                "a",
                [{"milestone_id": "m1", "amount": 10}, {"milestone_id": "m1", "amount": 20}],
                60,
            )
        # Malformed item alongside duplicate milestone_id raises ValidationError
        with self.assertRaises(ValidationError):
            self.engine.create_escrow(
                "dup_and_bad",
                "b",
                "s",
                "a",
                [{"milestone_id": "m1", "amount": 10}, {"milestone_id": "m1", "amount": 0}],
                60,
            )
        with self.assertRaises(ValidationError):
            self.engine.create_escrow(
                "same_role", "b", "b", "a", [{"milestone_id": "m1", "amount": 10}], 60
            )
        with self.assertRaises(NotFoundError):
            self.engine.state("dup_ms")

        self._create_default()
        for bad_fund in (0, -1, 2999, 3001, True, False, 3000.0):
            with self.assertRaises(ValidationError):
                self.engine.fund_escrow("e1", "buyer", bad_fund)  # type: ignore[arg-type]

        self.assertEqual(self.engine.state("e1")["status"], "CREATED")

    def test_whitespace_validation_and_exact_preservation(self) -> None:
        for bad in ("", "   ", "\t\n", None, 123):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow(bad, "b", "s", "a", [{"milestone_id": "m1", "amount": 10}], 60)  # type: ignore[arg-type]
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("ws_ok", bad, "s", "a", [{"milestone_id": "m1", "amount": 10}], 60)  # type: ignore[arg-type]
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("ws_ok", "b", "s", "a", [{"milestone_id": bad, "amount": 10}], 60)

        snap = self.engine.create_escrow(
            " e1 ", " buyer ", " seller ", " arbiter ", [{"milestone_id": " m1 ", "amount": 100}], 60
        )
        self.assertEqual(snap["escrow_id"], " e1 ")
        self.assertEqual(snap["buyer"], " buyer ")
        with self.assertRaises(NotFoundError):
            self.engine.state("e1")
        with self.assertRaises(AuthorizationError):
            self.engine.fund_escrow(" e1 ", "buyer", 100)
        self.engine.fund_escrow(" e1 ", " buyer ", 100)
        self.engine.submit_milestone(" e1 ", " seller ", " m1 ")
        snap = self.engine.raise_dispute(" e1 ", " buyer ", " m1 ", "  not matching  ")
        self.assertEqual(snap["active_dispute"]["reason"], "  not matching  ")
        for bad_reason in ("", "   ", None, 42):
            with self.assertRaises(ValidationError):
                self.engine.raise_dispute(" e1 ", " buyer ", " m1 ", bad_reason)  # type: ignore[arg-type]

    def test_tick_deterministic_creation_order_and_idempotence(self) -> None:
        self._create_default("e1", [{"milestone_id": "a1", "amount": 100}, {"milestone_id": "a2", "amount": 200}], 50)
        self._create_default("e2", [{"milestone_id": "b1", "amount": 300}], 50)
        self._create_default("e3", [{"milestone_id": "c1", "amount": 400}], 50)
        self.engine.fund_escrow("e1", "buyer", 300)
        self.engine.fund_escrow("e2", "buyer", 300)
        # Leave e3 CREATED

        # Submit a2 BEFORE a1 and b1 at t=100; submit a1 at t=110
        self.engine.submit_milestone("e1", "seller", "a2")
        self.engine.submit_milestone("e2", "seller", "b1")
        self.clock.advance(10)
        self.engine.submit_milestone("e1", "seller", "a1")

        # At t=150, a2 and b1 are due, a1 is not (deadline=160)
        self.clock.advance(40)
        res = self.engine.tick()
        self.assertEqual(
            res,
            {
                "now": 150,
                "released": [
                    {"escrow_id": "e1", "milestone_id": "a2", "amount": 200},
                    {"escrow_id": "e2", "milestone_id": "b1", "amount": 300},
                ],
            },
        )
        self.assertEqual(self.engine.state("e1")["status"], "ACTIVE")
        self.assertEqual(self.engine.state("e2")["status"], "COMPLETED")
        self.assertEqual(self.engine.state("e2")["completed_at"], 150)

        # Repeated tick releases nothing
        self.assertEqual(self.engine.tick(), {"now": 150, "released": []})

        # Submit and check ordering when both a1 (t=160) and another milestone are due
        self._create_default("e4", [{"milestone_id": "x1", "amount": 10}, {"milestone_id": "x2", "amount": 20}], 10)
        self.engine.fund_escrow("e4", "buyer", 30)
        self.engine.submit_milestone("e4", "seller", "x2")
        self.clock.advance(5)
        self.engine.submit_milestone("e4", "seller", "x1")
        self.clock.advance(50)  # t=205: a1, x1, x2 all overdue
        res = self.engine.tick()
        self.assertEqual(
            res,
            {
                "now": 205,
                "released": [
                    {"escrow_id": "e1", "milestone_id": "a1", "amount": 100},
                    {"escrow_id": "e4", "milestone_id": "x1", "amount": 10},
                    {"escrow_id": "e4", "milestone_id": "x2", "amount": 20},
                ],
            },
        )
        self.assertEqual(self.engine.state("e1")["status"], "COMPLETED")
        self.assertEqual(self.engine.state("e4")["status"], "COMPLETED")

        # Targeted tick on non-ACTIVE existing escrows returns empty
        self.assertEqual(self.engine.tick("e3"), {"now": 205, "released": []})
        self.assertEqual(self.engine.tick("e1"), {"now": 205, "released": []})
        with self.assertRaises(NotFoundError):
            self.engine.tick("missing")
        with self.assertRaises(ValidationError):
            self.engine.tick("")


class TestStakeholderDecisions(ContractAndInvariantMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(0)
        self.engine = EscrowEngine(self.clock)

    # Q1: Floor division favoring buyer
    def test_q1_split_floor_rounding_favors_buyer(self) -> None:
        cases = [
            (101, 5000, 50, 51),
            (103, 5000, 51, 52),
            (100, 666, 6, 94),
            (1, 1, 0, 1),
            (1, 5000, 0, 1),
            (1, 9999, 0, 1),
            (10000, 3333, 3333, 6667),
            (3, 1, 0, 3),
            (3, 9999, 2, 1),
        ]
        for idx, (amount, bps, exp_rel, exp_ref) in enumerate(cases):
            eid = f"split_{idx}"
            self.engine.create_escrow(eid, "b", "s", "a", [{"milestone_id": "m1", "amount": amount}], 100)
            self.engine.fund_escrow(eid, "b", amount)
            self.engine.submit_milestone(eid, "s", "m1")
            self.engine.raise_dispute(eid, "b", "m1", "partial work")
            snap = self.engine.resolve_dispute(eid, "a", "split", seller_share_bps=bps)
            self.assert_invariants(snap)
            self.assertEqual(snap["status"], "COMPLETED")
            self.assertEqual(snap["milestones"][0]["status"], "SPLIT")
            self.assertEqual(snap["milestones"][0]["released_amount"], exp_rel)
            self.assertEqual(snap["milestones"][0]["refunded_amount"], exp_ref)
            self.assertEqual(snap["released_total"], exp_rel)
            self.assertEqual(snap["refunded_total"], exp_ref)
            self.assertEqual(snap["dispute_history"][0]["seller_share_bps"], bps)
            self.assertEqual(snap["dispute_history"][0]["released_amount"], exp_rel)
            self.assertEqual(snap["dispute_history"][0]["refunded_amount"], exp_ref)

    def test_q1_invalid_outcome_and_bps(self) -> None:
        self.engine.create_escrow("e1", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}], 100)
        self.engine.fund_escrow("e1", "b", 100)
        self.engine.submit_milestone("e1", "s", "m1")
        self.engine.raise_dispute("e1", "b", "m1", "bad")

        for bad_bps in (None, 0, -1, 10000, 10001, True, False, 5000.0, "5000"):
            with self.assertRaises(ValidationError):
                self.engine.resolve_dispute("e1", "a", "split", seller_share_bps=bad_bps)  # type: ignore[arg-type]
        for outcome in ("release", "refund"):
            for bad_bps in (0, 10000, 5000, False, True, ""):
                with self.assertRaises(ValidationError):
                    self.engine.resolve_dispute("e1", "a", outcome, seller_share_bps=bad_bps)  # type: ignore[arg-type]
        for bad_outcome in ("RELEASE", "cancel", "", None, 1):
            with self.assertRaises(ValidationError):
                self.engine.resolve_dispute("e1", "a", bad_outcome)  # type: ignore[arg-type]
        self.assertEqual(self.engine.state("e1")["status"], "DISPUTED")

    # Q2: cancel_escrow only on CREATED or ACTIVE with all milestones PENDING
    def test_q2_cancel_created_and_active_all_pending(self) -> None:
        self.engine.create_escrow(
            "c1", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}], 60
        )
        self.clock.advance(10)
        snap = self.engine.cancel_escrow("c1", "b")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "CANCELLED")
        self.assertEqual(snap["cancelled_at"], 10)
        self.assertEqual(snap["funded_amount"], 0)
        self.assertEqual(snap["refunded_total"], 0)
        self.assertEqual(snap["held_balance"], 0)
        for m in snap["milestones"]:
            self.assertEqual(m["status"], "CANCELLED")
            self.assertEqual(m["refunded_amount"], 0)
            self.assertIsNone(m["settled_at"])

        self.engine.create_escrow(
            "c2", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}], 60
        )
        self.engine.fund_escrow("c2", "b", 300)
        self.clock.advance(15)
        snap = self.engine.cancel_escrow("c2", "b")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "CANCELLED")
        self.assertEqual(snap["cancelled_at"], 25)
        self.assertEqual(snap["refunded_total"], 300)
        self.assertEqual(snap["held_balance"], 0)
        for m in snap["milestones"]:
            self.assertEqual(m["status"], "CANCELLED")
            self.assertEqual(m["refunded_amount"], m["amount"])
            self.assertEqual(m["settled_at"], 25)

    def test_q2_cancel_rejected_if_any_milestone_submitted_or_settled(self) -> None:
        # SUBMITTED blocks cancel
        self.engine.create_escrow(
            "s1", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}], 60
        )
        self.engine.fund_escrow("s1", "b", 300)
        self.engine.submit_milestone("s1", "s", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("s1", "b")
        self.assertEqual(self.engine.state("s1")["status"], "ACTIVE")

        # RELEASED blocks cancel
        self.engine.approve_milestone("s1", "b", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("s1", "b")
        self.assertEqual(self.engine.state("s1")["status"], "ACTIVE")

        # REFUNDED blocks cancel
        self.engine.create_escrow(
            "r1", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}], 60
        )
        self.engine.fund_escrow("r1", "b", 300)
        self.engine.submit_milestone("r1", "s", "m1")
        self.engine.raise_dispute("r1", "b", "m1", "bad")
        self.engine.resolve_dispute("r1", "a", "refund")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("r1", "b")

        # SPLIT blocks cancel
        self.engine.create_escrow(
            "sp1", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}], 60
        )
        self.engine.fund_escrow("sp1", "b", 300)
        self.engine.submit_milestone("sp1", "s", "m1")
        self.engine.raise_dispute("sp1", "b", "m1", "partial")
        self.engine.resolve_dispute("sp1", "a", "split", seller_share_bps=4000)
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("sp1", "b")

    # Q3: Dispute pause shifts undisputed SUBMITTED deadlines strictly > raised_at
    def test_q3_dispute_pauses_other_submitted_deadlines(self) -> None:
        self.engine.create_escrow(
            "e1",
            "b",
            "s",
            "a",
            [
                {"milestone_id": "m1", "amount": 100},
                {"milestone_id": "m2", "amount": 200},
                {"milestone_id": "m3", "amount": 300},
                {"milestone_id": "m4", "amount": 400},
            ],
            100,
        )
        self.engine.fund_escrow("e1", "b", 1000)
        # t=0: m3 submitted -> deadline 100 (will equal raised_at=100, NOT shifted)
        self.engine.submit_milestone("e1", "s", "m3")
        # t=20: m2 submitted -> deadline 120 (> raised_at=100, shifted)
        self.clock.value = 20
        self.engine.submit_milestone("e1", "s", "m2")
        # t=50: m1 submitted -> deadline 150 (will be disputed)
        self.clock.value = 50
        self.engine.submit_milestone("e1", "s", "m1")
        # t=100: dispute raised on m1 (m1 deadline=150 > 100; m3 deadline=100 == 100; m2 deadline=120 > 100)
        self.clock.value = 100
        self.engine.raise_dispute("e1", "b", "m1", "defect")

        # While DISPUTED at t=250, tick skips everything
        self.clock.value = 250
        self.assertEqual(self.engine.tick(), {"now": 250, "released": []})

        # Resolve m1 at t=250 -> pause_duration = 150
        snap = self.engine.resolve_dispute("e1", "a", "refund")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "ACTIVE")
        ms = {m["milestone_id"]: m for m in snap["milestones"]}
        self.assertEqual(ms["m1"]["status"], "REFUNDED")
        self.assertEqual(ms["m2"]["review_deadline"], 270)  # 120 + 150
        self.assertEqual(ms["m3"]["review_deadline"], 100)  # NOT shifted (100 not > 100)
        self.assertIsNone(ms["m4"]["review_deadline"])

        # tick at t=250 releases m3 only
        self.assertEqual(
            self.engine.tick(),
            {"now": 250, "released": [{"escrow_id": "e1", "milestone_id": "m3", "amount": 300}]},
        )
        # tick at t=269 releases nothing
        self.clock.value = 269
        self.assertEqual(self.engine.tick(), {"now": 269, "released": []})

        # Second dispute on m4 pauses m2 again: submit m4 at t=269 (deadline 369)
        self.engine.submit_milestone("e1", "s", "m4")
        self.clock.value = 269
        self.engine.raise_dispute("e1", "s", "m4", "second")
        self.clock.value = 319  # pause_duration = 50
        snap = self.engine.resolve_dispute("e1", "a", "release")
        ms = {m["milestone_id"]: m for m in snap["milestones"]}
        self.assertEqual(ms["m2"]["review_deadline"], 320)  # 270 + 50
        self.clock.value = 319
        self.assertEqual(self.engine.tick(), {"now": 319, "released": []})
        self.clock.value = 320
        self.assertEqual(
            self.engine.tick(),
            {"now": 320, "released": [{"escrow_id": "e1", "milestone_id": "m2", "amount": 200}]},
        )
        self.assertEqual(self.engine.state("e1")["status"], "COMPLETED")
        self.assertEqual(len(self.engine.state("e1")["dispute_history"]), 2)

    # Q4: Time-based finality blocks raise_dispute when now >= review_deadline
    def test_q4_raise_dispute_rejected_at_or_after_review_deadline(self) -> None:
        self.engine.create_escrow("e1", "b", "s", "a", [{"milestone_id": "m1", "amount": 500}], 100)
        self.engine.fund_escrow("e1", "b", 500)
        self.engine.submit_milestone("e1", "s", "m1")

        self.clock.value = 100
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "b", "m1", "too late")
        snap = self.engine.state("e1")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertIsNone(snap["active_dispute"])

        self.clock.value = 150
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "s", "m1", "also too late")
        self.assertEqual(self.engine.state("e1")["status"], "ACTIVE")

        res = self.engine.tick("e1")
        self.assertEqual(
            res,
            {"now": 150, "released": [{"escrow_id": "e1", "milestone_id": "m1", "amount": 500}]},
        )
        self.assertEqual(self.engine.state("e1")["status"], "COMPLETED")

    def test_q4_approve_milestone_still_allowed_when_overdue(self) -> None:
        self.engine.create_escrow("e_ov", "b", "s", "a", [{"milestone_id": "m1", "amount": 500}], 100)
        self.engine.fund_escrow("e_ov", "b", 500)
        self.engine.submit_milestone("e_ov", "s", "m1")
        self.clock.value = 150
        snap = self.engine.approve_milestone("e_ov", "b", "m1")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["released_total"], 500)
        self.assertEqual(snap["milestones"][0]["settled_at"], 150)

    def test_q4_raise_dispute_allowed_one_second_before_deadline(self) -> None:
        self.engine.create_escrow("e1", "b", "s", "a", [{"milestone_id": "m1", "amount": 500}], 100)
        self.engine.fund_escrow("e1", "b", 500)
        self.engine.submit_milestone("e1", "s", "m1")
        self.clock.value = 99
        snap = self.engine.raise_dispute("e1", "b", "m1", "just in time")
        self.assertEqual(snap["status"], "DISPUTED")

    # Q5: Canonical request fingerprint on idempotency_key
    def test_q5_idempotency_replay_conflict_and_scoping(self) -> None:
        c_snap = self.engine.create_escrow(
            "e1",
            "b",
            "s",
            "a",
            [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}],
            60,
            idempotency_key="k_create",
        )
        # Same key on a different escrow succeeds
        e2_snap = self.engine.create_escrow(
            "e2", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}], 60, idempotency_key="k_create"
        )
        self.assertEqual(e2_snap["escrow_id"], "e2")

        # Exact replay of create_escrow returns original snapshot (deep copy)
        self.clock.advance(50)
        replayed = self.engine.create_escrow(
            "e1",
            "b",
            "s",
            "a",
            [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}],
            60,
            idempotency_key="k_create",
        )
        self.assertEqual(replayed, c_snap)
        replayed["status"] = "MUTATED"

        # Mismatched create_escrow args / reversed order / different key / missing key -> ConflictError
        with self.assertRaises(ConflictError):
            self.engine.create_escrow(
                "e1",
                "b",
                "s",
                "a",
                [{"milestone_id": "m2", "amount": 200}, {"milestone_id": "m1", "amount": 100}],
                60,
                idempotency_key="k_create",
            )
        with self.assertRaises(ConflictError):
            self.engine.create_escrow(
                "e1",
                "b",
                "s",
                "a",
                [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}],
                90,
                idempotency_key="k_create",
            )
        with self.assertRaises(ConflictError):
            self.engine.create_escrow(
                "e1",
                "b",
                "s",
                "a",
                [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}],
                60,
                idempotency_key="other_key",
            )
        with self.assertRaises(ConflictError):
            self.engine.create_escrow(
                "e1",
                "b",
                "s",
                "a",
                [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}],
                60,
            )
        # Reusing create key in a different operation -> ConflictError
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "b", 300, idempotency_key="k_create")

        # Failed request does not reserve the key
        with self.assertRaises(ValidationError):
            self.engine.fund_escrow("e1", "b", 100, idempotency_key="k_fund")
        f_snap = self.engine.fund_escrow("e1", "b", 300, idempotency_key="k_fund")
        # Different actor or amount with same key -> ConflictError
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "s", 300, idempotency_key="k_fund")
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "b", 200, idempotency_key="k_fund")
        # Different op with same key -> ConflictError
        with self.assertRaises(ConflictError):
            self.engine.submit_milestone("e1", "s", "m1", idempotency_key="k_fund")

        # Submit m1, approve m1, submit m2, dispute m2, resolve m2
        s_snap = self.engine.submit_milestone("e1", "s", "m1", idempotency_key="k_sub")
        with self.assertRaises(ConflictError):
            self.engine.submit_milestone("e1", "s", "m2", idempotency_key="k_sub")
        self.engine.approve_milestone("e1", "b", "m1", idempotency_key="k_app")
        self.engine.submit_milestone("e1", "s", "m2")
        d_snap = self.engine.raise_dispute("e1", "b", "m2", "issue 1", idempotency_key="k_disp")
        with self.assertRaises(ConflictError):
            self.engine.raise_dispute("e1", "b", "m2", "issue 2", idempotency_key="k_disp")
        with self.assertRaises(ConflictError):
            self.engine.raise_dispute("e1", "s", "m2", "issue 1", idempotency_key="k_disp")
        r_snap = self.engine.resolve_dispute("e1", "a", "split", seller_share_bps=5000, idempotency_key="k_res")
        with self.assertRaises(ConflictError):
            self.engine.resolve_dispute("e1", "a", "split", seller_share_bps=6000, idempotency_key="k_res")
        with self.assertRaises(ConflictError):
            self.engine.resolve_dispute("e1", "a", "refund", idempotency_key="k_res")

        # Replays still work after escrow is COMPLETED
        self.clock.advance(500)
        self.assertEqual(self.engine.fund_escrow("e1", "b", 300, idempotency_key="k_fund"), f_snap)
        self.assertEqual(self.engine.submit_milestone("e1", "s", "m1", idempotency_key="k_sub"), s_snap)
        self.assertEqual(self.engine.raise_dispute("e1", "b", "m2", "issue 1", idempotency_key="k_disp"), d_snap)
        self.assertEqual(
            self.engine.resolve_dispute("e1", "a", "split", seller_share_bps=5000, idempotency_key="k_res"),
            r_snap,
        )
        self.assertEqual(
            self.engine.create_escrow(
                "e1",
                "b",
                "s",
                "a",
                [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 200}],
                60,
                idempotency_key="k_create",
            ),
            c_snap,
        )

        # cancel_escrow idempotency replay and conflict
        self.engine.create_escrow("c_idem", "b", "s", "a", [{"milestone_id": "m1", "amount": 50}], 60, idempotency_key="ck")
        with self.assertRaises(ConflictError):
            self.engine.cancel_escrow("c_idem", "b", idempotency_key="ck")
        c_cancel = self.engine.cancel_escrow("c_idem", "b", idempotency_key="k_cancel")
        self.clock.advance(50)
        self.assertEqual(self.engine.cancel_escrow("c_idem", "b", idempotency_key="k_cancel"), c_cancel)
        with self.assertRaises(ConflictError):
            self.engine.cancel_escrow("c_idem", "s", idempotency_key="k_cancel")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("c_idem", "b")

    # Q6: Whole-escrow freeze while DISPUTED
    def test_q6_dispute_freezes_all_mutations_except_resolve(self) -> None:
        self.engine.create_escrow(
            "e1",
            "b",
            "s",
            "a",
            [
                {"milestone_id": "m1", "amount": 100},
                {"milestone_id": "m2", "amount": 200},
                {"milestone_id": "m3", "amount": 300},
            ],
            100,
        )
        self.engine.fund_escrow("e1", "b", 600)
        self.engine.submit_milestone("e1", "s", "m1")
        self.engine.submit_milestone("e1", "s", "m2")
        self.engine.raise_dispute("e1", "b", "m1", "disputed")

        with self.assertRaises(InvalidStateError):
            self.engine.submit_milestone("e1", "s", "m3")
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "b", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "b", "m2")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "b", "m2", "second dispute")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "s", "m1", "re-dispute")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e1", "b")
        with self.assertRaises(InvalidStateError):
            self.engine.fund_escrow("e1", "b", 600)

        # Other ACTIVE escrow is unaffected by tick()
        self.engine.create_escrow("e2", "b", "s", "a", [{"milestone_id": "z1", "amount": 50}], 100)
        self.engine.fund_escrow("e2", "b", 50)
        self.engine.submit_milestone("e2", "s", "z1")
        self.clock.advance(200)
        self.assertEqual(
            self.engine.tick(),
            {"now": 200, "released": [{"escrow_id": "e2", "milestone_id": "z1", "amount": 50}]},
        )
        self.assertEqual(self.engine.state("e1")["status"], "DISPUTED")
        self.assertEqual(self.engine.state("e2")["status"], "COMPLETED")


class TestPrecedenceAndClock(ContractAndInvariantMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(100)
        self.engine = EscrowEngine(self.clock)

    def test_error_precedence_and_clock_validation(self) -> None:
        # Unknown escrow
        with self.assertRaises(NotFoundError):
            self.engine.fund_escrow("nope", "b", 100)
        with self.assertRaises(NotFoundError):
            self.engine.state("nope")
        with self.assertRaises(ValidationError):
            self.engine.state("")
        with self.assertRaises(ValidationError):
            self.engine.state(123)  # type: ignore[arg-type]

        self.engine.create_escrow("e1", "b", "s", "a", [{"milestone_id": "m1", "amount": 100}], 60)

        # Non-str actor raises ValidationError
        with self.assertRaises(ValidationError):
            self.engine.fund_escrow("e1", 123, 100)  # type: ignore[arg-type]

        # Invalid idempotency_key raises ValidationError before state check
        for bad_key in ("", "   ", 123):
            with self.assertRaises(ValidationError):
                self.engine.approve_milestone("e1", "b", "m1", idempotency_key=bad_key)  # type: ignore[arg-type]

        # Unknown milestone raises NotFoundError before InvalidStateError
        with self.assertRaises(NotFoundError):
            self.engine.approve_milestone("e1", "b", "missing_ms")
        with self.assertRaises(NotFoundError):
            self.engine.submit_milestone("e1", "s", "missing_ms")
        with self.assertRaises(NotFoundError):
            self.engine.raise_dispute("e1", "b", "missing_ms", "reason")

        # resolve_dispute validation precedes InvalidStateError
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "a", "release", seller_share_bps=5000)

        # fund_escrow wrong amount precedes InvalidStateError on ACTIVE/COMPLETED
        self.engine.fund_escrow("e1", "b", 100)
        with self.assertRaises(ValidationError):
            self.engine.fund_escrow("e1", "b", 50)
        with self.assertRaises(InvalidStateError):
            self.engine.fund_escrow("e1", "b", 100)

        # Operations on wrong milestone state and terminal escrow
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "b", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "b", "m1", "not submitted")
        self.engine.submit_milestone("e1", "s", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.submit_milestone("e1", "s", "m1")
        self.engine.approve_milestone("e1", "b", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.submit_milestone("e1", "s", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "b", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "b", "m1", "done")
        with self.assertRaises(InvalidStateError):
            self.engine.resolve_dispute("e1", "a", "release")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e1", "b")

        # Non-int / decreasing clock rejected without mutating state
        for bad_t in (True, False, 100.5, None, 99):
            self.clock.value = bad_t
            with self.assertRaises(ValidationError):
                self.engine.tick()
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("bad_t", "b", "s", "a", [{"milestone_id": "m1", "amount": 10}], 60)
        with self.assertRaises(NotFoundError):
            self.engine.state("bad_t")

        # Clock is read once per mutating method and tick()
        self.clock.value = 200
        before = self.clock.calls
        self.engine.create_escrow("clk", "b", "s", "a", [{"milestone_id": "m1", "amount": 10}], 60)
        self.assertEqual(self.clock.calls - before, 1)
        before = self.clock.calls
        self.engine.tick()
        self.assertEqual(self.clock.calls - before, 1)

    def test_multi_step_mixed_settlement_sequence(self) -> None:
        self.engine.create_escrow(
            "mix",
            "b",
            "s",
            "a",
            [
                {"milestone_id": "m1", "amount": 1000},
                {"milestone_id": "m2", "amount": 1001},
                {"milestone_id": "m3", "amount": 500},
                {"milestone_id": "m4", "amount": 750},
            ],
            50,
        )
        self.engine.fund_escrow("mix", "b", 3251)
        self.engine.submit_milestone("mix", "s", "m1")
        self.engine.submit_milestone("mix", "s", "m2")
        self.engine.submit_milestone("mix", "s", "m3")

        # Approve m1
        snap = self.engine.approve_milestone("mix", "b", "m1")
        self.assert_invariants(snap)

        # Dispute m2 -> split 5000 bps (500 seller, 501 buyer)
        self.clock.advance(20)
        self.engine.raise_dispute("mix", "b", "m2", "half delivered")
        self.clock.advance(100)  # m3 paused by 100s (deadline 150 -> 250)
        snap = self.engine.resolve_dispute("mix", "a", "split", seller_share_bps=5000)
        self.assert_invariants(snap)
        self.assertEqual(snap["released_total"], 1500)
        self.assertEqual(snap["refunded_total"], 501)
        self.assertEqual(snap["held_balance"], 1250)

        # Tick at paused deadline auto-releases m3
        self.clock.value = 250
        self.assertEqual(
            self.engine.tick("mix"),
            {"now": 250, "released": [{"escrow_id": "mix", "milestone_id": "m3", "amount": 500}]},
        )

        # Submit m4, dispute, refund -> escrow COMPLETED
        self.engine.submit_milestone("mix", "s", "m4")
        self.engine.raise_dispute("mix", "s", "m4", "scope mismatch")
        self.clock.advance(10)
        snap = self.engine.resolve_dispute("mix", "a", "refund")
        self.assert_invariants(snap)
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 260)
        self.assertEqual(snap["released_total"], 2000)
        self.assertEqual(snap["refunded_total"], 1251)
        self.assertEqual(snap["held_balance"], 0)
        self.assertEqual(len(snap["dispute_history"]), 2)


if __name__ == "__main__":
    unittest.main()
