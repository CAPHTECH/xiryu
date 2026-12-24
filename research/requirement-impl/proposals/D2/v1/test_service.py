"""Unit tests for the v1 Escrow & Milestone Settlement Engine."""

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

MILESTONE_KEYS = {
    "milestone_id",
    "amount",
    "status",
    "submitted_at",
    "review_deadline",
    "settled_at",
    "released_amount",
    "refunded_amount",
}

DISPUTE_HISTORY_KEYS = {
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


class EscrowEngineV1Test(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = ManualClock(0)
        self.engine = EscrowEngine(self.clock)

    def _assert_invariants(self, snap: dict) -> None:
        self.assertEqual(set(snap.keys()), SNAPSHOT_KEYS)
        for ms in snap["milestones"]:
            self.assertEqual(set(ms.keys()), MILESTONE_KEYS)
        for entry in snap["dispute_history"]:
            self.assertEqual(set(entry.keys()), DISPUTE_HISTORY_KEYS)
        self.assertEqual(
            snap["released_total"] + snap["refunded_total"] + snap["held_balance"],
            snap["funded_amount"],
        )
        if snap["status"] == "CREATED":
            self.assertEqual(snap["funded_amount"], 0)
        else:
            if snap["status"] != "CANCELLED" or snap["funded_at"] is not None:
                self.assertEqual(snap["funded_amount"], snap["total_amount"])
        if snap["status"] in ("COMPLETED", "CANCELLED"):
            self.assertEqual(snap["held_balance"], 0)

    def _create_default(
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

    def test_exception_hierarchy_and_signatures(self) -> None:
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
                "idempotency_key",
            ],
            "fund_escrow": ["self", "escrow_id", "actor", "amount", "idempotency_key"],
            "submit_milestone": ["self", "escrow_id", "actor", "milestone_id", "idempotency_key"],
            "approve_milestone": ["self", "escrow_id", "actor", "milestone_id", "idempotency_key"],
            "raise_dispute": ["self", "escrow_id", "actor", "milestone_id", "reason", "idempotency_key"],
            "resolve_dispute": [
                "self",
                "escrow_id",
                "actor",
                "outcome",
                "seller_share_bps",
                "idempotency_key",
            ],
            "cancel_escrow": ["self", "escrow_id", "actor", "idempotency_key"],
            "tick": ["self", "escrow_id"],
            "state": ["self", "escrow_id"],
        }
        for name, params in expected.items():
            sig = inspect.signature(getattr(service.EscrowEngine, name))
            self.assertEqual(list(sig.parameters.keys()), params, name)

    def test_happy_path_approve_and_auto_release_with_zero_clock(self) -> None:
        s0 = self._create_default()
        self._assert_invariants(s0)
        self.assertEqual(s0["status"], "CREATED")
        self.assertEqual(s0["created_at"], 0)
        self.assertEqual(s0["total_amount"], 300)
        self.assertIsNone(s0["funded_at"])
        self.assertEqual(s0["milestones"][0]["status"], "PENDING")

        self.clock.advance(10)
        s1 = self.engine.fund_escrow("e1", "buyer", 300)
        self._assert_invariants(s1)
        self.assertEqual(s1["status"], "ACTIVE")
        self.assertEqual(s1["funded_at"], 10)
        self.assertEqual(s1["held_balance"], 300)

        self.clock.advance(5)
        s2 = self.engine.submit_milestone("e1", "seller", "m1")
        self.assertEqual(s2["milestones"][0]["status"], "SUBMITTED")
        self.assertEqual(s2["milestones"][0]["submitted_at"], 15)
        self.assertEqual(s2["milestones"][0]["review_deadline"], 75)

        self.clock.advance(10)
        s3 = self.engine.approve_milestone("e1", "buyer", "m1")
        self._assert_invariants(s3)
        self.assertEqual(s3["status"], "ACTIVE")
        self.assertEqual(s3["released_total"], 100)
        self.assertEqual(s3["held_balance"], 200)
        self.assertEqual(s3["milestones"][0]["status"], "RELEASED")
        self.assertEqual(s3["milestones"][0]["settled_at"], 25)
        self.assertEqual(s3["milestones"][1]["status"], "PENDING")

        self.engine.submit_milestone("e1", "seller", "m2")
        self.clock.advance(59)
        t_early = self.engine.tick()
        self.assertEqual(t_early, {"now": 84, "released": []})

        self.clock.advance(1)
        t_due = self.engine.tick()
        self.assertEqual(
            t_due,
            {"now": 85, "released": [{"escrow_id": "e1", "milestone_id": "m2", "amount": 200}]},
        )
        s4 = self.engine.state("e1")
        self._assert_invariants(s4)
        self.assertEqual(s4["status"], "COMPLETED")
        self.assertEqual(s4["completed_at"], 85)
        self.assertEqual(s4["released_total"], 300)
        self.assertEqual(s4["held_balance"], 0)

        # Repeated tick is a no-op (R6.4).
        self.assertEqual(self.engine.tick(), {"now": 85, "released": []})

    def test_clock_read_once_per_call_and_never_by_state(self) -> None:
        self.clock.calls = 0
        self._create_default()
        self.assertEqual(self.clock.calls, 1)
        self.engine.state("e1")
        self.assertEqual(self.clock.calls, 1)
        self.engine.fund_escrow("e1", "buyer", 300)
        self.assertEqual(self.clock.calls, 2)
        self.engine.tick()
        self.assertEqual(self.clock.calls, 3)

    def test_deep_copy_and_input_mutation_isolation(self) -> None:
        ms_input = [{"milestone_id": "m1", "amount": 100}]
        snap = self._create_default(milestones=ms_input, idempotency_key="k1")
        ms_input[0]["amount"] = 999
        ms_input.append({"milestone_id": "m2", "amount": 500})
        snap["milestones"][0]["amount"] = 1
        snap["dispute_history"].append({"bogus": True})
        fresh = self.engine.state("e1")
        self.assertEqual(len(fresh["milestones"]), 1)
        self.assertEqual(fresh["milestones"][0]["amount"], 100)
        self.assertEqual(fresh["dispute_history"], [])
        replayed = self._create_default(
            milestones=[{"milestone_id": "m1", "amount": 100}],
            idempotency_key="k1",
        )
        replayed["milestones"][0]["status"] = "TAMPERED"
        self.assertEqual(self.engine.state("e1")["milestones"][0]["status"], "PENDING")
        replayed2 = self._create_default(
            milestones=[{"milestone_id": "m1", "amount": 100}],
            idempotency_key="k1",
        )
        self.assertEqual(replayed2["milestones"][0]["status"], "PENDING")

    def test_split_floor_rounding_and_zero_cent_side(self) -> None:
        # Q1: odd-cent remainder goes to buyer (floor division for seller).
        self._create_default(
            "e_odd",
            milestones=[
                {"milestone_id": "m1", "amount": 101},
                {"milestone_id": "m2", "amount": 1},
                {"milestone_id": "m3", "amount": 1},
            ],
        )
        self.engine.fund_escrow("e_odd", "buyer", 103)
        self.engine.submit_milestone("e_odd", "seller", "m1")
        self.engine.raise_dispute("e_odd", "buyer", "m1", "partial work")
        self.clock.advance(5)
        r1 = self.engine.resolve_dispute("e_odd", "arbiter", "split", 5000)
        self._assert_invariants(r1)
        self.assertEqual(r1["status"], "ACTIVE")
        self.assertEqual(r1["milestones"][0]["status"], "SPLIT")
        self.assertEqual(r1["milestones"][0]["released_amount"], 50)
        self.assertEqual(r1["milestones"][0]["refunded_amount"], 51)
        self.assertEqual(r1["dispute_history"][0]["seller_share_bps"], 5000)
        self.assertEqual(r1["dispute_history"][0]["released_amount"], 50)
        self.assertEqual(r1["dispute_history"][0]["refunded_amount"], 51)

        # amount=1, bps=1 -> (0, 1)
        self.engine.submit_milestone("e_odd", "seller", "m2")
        self.engine.raise_dispute("e_odd", "seller", "m2", "tiny share")
        r2 = self.engine.resolve_dispute("e_odd", "arbiter", "split", 1)
        self._assert_invariants(r2)
        self.assertEqual(r2["milestones"][1]["status"], "SPLIT")
        self.assertEqual(r2["milestones"][1]["released_amount"], 0)
        self.assertEqual(r2["milestones"][1]["refunded_amount"], 1)

        # amount=1, bps=9999 -> floor(0.9999) = 0, buyer gets 1
        self.engine.submit_milestone("e_odd", "seller", "m3")
        self.engine.raise_dispute("e_odd", "buyer", "m3", "still floor")
        r3 = self.engine.resolve_dispute("e_odd", "arbiter", "split", 9999)
        self._assert_invariants(r3)
        self.assertEqual(r3["status"], "COMPLETED")
        self.assertEqual(r3["milestones"][2]["status"], "SPLIT")
        self.assertEqual(r3["milestones"][2]["released_amount"], 0)
        self.assertEqual(r3["milestones"][2]["refunded_amount"], 1)
        self.assertEqual(r3["released_total"], 50)
        self.assertEqual(r3["refunded_total"], 53)

    def test_dispute_release_and_refund_outcomes(self) -> None:
        self._create_default()
        self.engine.fund_escrow("e1", "buyer", 300)
        self.engine.submit_milestone("e1", "seller", "m1")
        self.engine.raise_dispute("e1", "buyer", "m1", "missing docs")
        s_rel = self.engine.resolve_dispute("e1", "arbiter", "release")
        self._assert_invariants(s_rel)
        self.assertEqual(s_rel["milestones"][0]["status"], "RELEASED")
        self.assertEqual(s_rel["milestones"][0]["released_amount"], 100)
        self.assertEqual(s_rel["milestones"][0]["refunded_amount"], 0)

        self.engine.submit_milestone("e1", "seller", "m2")
        self.engine.raise_dispute("e1", "seller", "m2", "scope issue")
        s_ref = self.engine.resolve_dispute("e1", "arbiter", "refund")
        self._assert_invariants(s_ref)
        self.assertEqual(s_ref["status"], "COMPLETED")
        self.assertEqual(s_ref["milestones"][1]["status"], "REFUNDED")
        self.assertEqual(s_ref["milestones"][1]["released_amount"], 0)
        self.assertEqual(s_ref["milestones"][1]["refunded_amount"], 200)
        self.assertEqual(len(s_ref["dispute_history"]), 2)
        self.assertIsNone(s_ref["active_dispute"])

    def test_overdue_raise_dispute_rejected_by_time_finality(self) -> None:
        # Q2: once clock() >= review_deadline, raise_dispute raises InvalidStateError.
        self._create_default(review_window_seconds=60)
        self.engine.fund_escrow("e1", "buyer", 300)
        self.engine.submit_milestone("e1", "seller", "m1")  # deadline = 60

        self.clock.now = 60
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m1", "too late at boundary")
        self.assertEqual(self.engine.state("e1")["status"], "ACTIVE")
        self.assertIsNone(self.engine.state("e1")["active_dispute"])

        self.clock.now = 99
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "seller", "m1", "too late after deadline")

        res = self.engine.tick("e1")
        self.assertEqual(
            res,
            {"now": 99, "released": [{"escrow_id": "e1", "milestone_id": "m1", "amount": 100}]},
        )

    def test_raise_dispute_one_second_before_deadline_succeeds(self) -> None:
        self._create_default(review_window_seconds=60)
        self.engine.fund_escrow("e1", "buyer", 300)
        self.engine.submit_milestone("e1", "seller", "m1")  # deadline = 60
        self.clock.now = 59
        snap = self.engine.raise_dispute("e1", "buyer", "m1", "in time")
        self.assertEqual(snap["status"], "DISPUTED")
        self.assertEqual(snap["active_dispute"]["raised_at"], 59)

    def test_dispute_freeze_pauses_only_non_expired_deadlines(self) -> None:
        # Q3: shift review_deadline by (resolved_at - raised_at) iff review_deadline > raised_at.
        self._create_default(
            "e_pause",
            milestones=[
                {"milestone_id": "m1", "amount": 100},
                {"milestone_id": "m2", "amount": 100},
                {"milestone_id": "m3", "amount": 100},
            ],
            review_window_seconds=60,
        )
        self.engine.fund_escrow("e_pause", "buyer", 300)
        self.clock.now = 0
        self.engine.submit_milestone("e_pause", "seller", "m3")  # deadline = 60 (expires at raised_at)
        self.clock.now = 10
        self.engine.submit_milestone("e_pause", "seller", "m1")  # deadline = 70
        self.clock.now = 20
        self.engine.submit_milestone("e_pause", "seller", "m2")  # deadline = 80

        self.clock.now = 60
        self.engine.raise_dispute("e_pause", "buyer", "m1", "defect")  # raised_at = 60

        # While DISPUTED, tick skips even m3 (which was already at deadline).
        self.clock.now = 120
        self.assertEqual(self.engine.tick(), {"now": 120, "released": []})
        self.assertEqual(self.engine.tick("e_pause"), {"now": 120, "released": []})

        # Approve, submit, cancel all raise InvalidStateError while DISPUTED.
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e_pause", "buyer", "m2")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e_pause", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e_pause", "buyer", "m2", "second dispute")

        # Resolve at t=100? Use t=120 -> freeze_duration = 60.
        resolved = self.engine.resolve_dispute("e_pause", "arbiter", "release")
        self.assertEqual(resolved["status"], "ACTIVE")
        ms_map = {m["milestone_id"]: m for m in resolved["milestones"]}
        self.assertEqual(ms_map["m2"]["status"], "SUBMITTED")
        self.assertEqual(ms_map["m2"]["review_deadline"], 140)  # 80 + (120 - 60)
        self.assertEqual(ms_map["m3"]["status"], "SUBMITTED")
        self.assertEqual(ms_map["m3"]["review_deadline"], 60)  # NOT shifted (60 <= 60)

        # Next tick at t=120 releases m3 immediately, leaves m2 pending until t=140.
        t1 = self.engine.tick("e_pause")
        self.assertEqual(
            t1,
            {"now": 120, "released": [{"escrow_id": "e_pause", "milestone_id": "m3", "amount": 100}]},
        )
        self.clock.now = 139
        self.assertEqual(self.engine.tick("e_pause"), {"now": 139, "released": []})
        self.clock.now = 140
        t2 = self.engine.tick("e_pause")
        self.assertEqual(
            t2,
            {"now": 140, "released": [{"escrow_id": "e_pause", "milestone_id": "m2", "amount": 100}]},
        )
        self.assertEqual(self.engine.state("e_pause")["status"], "COMPLETED")

    def test_cancel_rules_created_active_pending_submitted_and_settled(self) -> None:
        # CREATED -> CANCELLED with refunded_amount=0, settled_at=None (Q6 discretion).
        self._create_default("e_cr")
        self.clock.now = 20
        sc = self.engine.cancel_escrow("e_cr", "buyer")
        self._assert_invariants(sc)
        self.assertEqual(sc["status"], "CANCELLED")
        self.assertEqual(sc["cancelled_at"], 20)
        self.assertIsNone(sc["completed_at"])
        self.assertEqual(sc["funded_amount"], 0)
        self.assertEqual(sc["refunded_total"], 0)
        for ms in sc["milestones"]:
            self.assertEqual(ms["status"], "CANCELLED")
            self.assertEqual(ms["refunded_amount"], 0)
            self.assertIsNone(ms["settled_at"])

        # ACTIVE with all PENDING -> CANCELLED with full refund.
        self._create_default("e_ap")
        self.engine.fund_escrow("e_ap", "buyer", 300)
        self.clock.now = 30
        sa = self.engine.cancel_escrow("e_ap", "buyer")
        self._assert_invariants(sa)
        self.assertEqual(sa["status"], "CANCELLED")
        self.assertEqual(sa["cancelled_at"], 30)
        self.assertEqual(sa["refunded_total"], 300)
        self.assertEqual(sa["held_balance"], 0)
        for ms in sa["milestones"]:
            self.assertEqual(ms["status"], "CANCELLED")
            self.assertEqual(ms["refunded_amount"], ms["amount"])
            self.assertEqual(ms["settled_at"], 30)

        # Q4: ACTIVE with a SUBMITTED milestone (before or after deadline) -> InvalidStateError.
        self._create_default("e_sub", review_window_seconds=60)
        self.engine.fund_escrow("e_sub", "buyer", 300)
        self.engine.submit_milestone("e_sub", "seller", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e_sub", "buyer")
        self.clock.now = 200
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e_sub", "buyer")

        # Q5: ACTIVE with a settled milestone (RELEASED / REFUNDED / SPLIT) -> InvalidStateError.
        for outcome in ("approve", "refund", "split"):
            eid = f"e_{outcome}"
            self._create_default(eid)
            self.engine.fund_escrow(eid, "buyer", 300)
            self.engine.submit_milestone(eid, "seller", "m1")
            if outcome == "approve":
                self.engine.approve_milestone(eid, "buyer", "m1")
            else:
                self.engine.raise_dispute(eid, "buyer", "m1", "issue")
                if outcome == "split":
                    self.engine.resolve_dispute(eid, "arbiter", "split", 5000)
                else:
                    self.engine.resolve_dispute(eid, "arbiter", "refund")
            with self.assertRaises(InvalidStateError):
                self.engine.cancel_escrow(eid, "buyer")
            self.assertEqual(self.engine.state(eid)["status"], "ACTIVE")

        # Terminal CANCELLED rejects subsequent mutations.
        with self.assertRaises(InvalidStateError):
            self.engine.fund_escrow("e_cr", "buyer", 300)

    def test_idempotency_replay_conflict_fingerprint_and_failure_non_caching(self) -> None:
        s_create = self._create_default("e1", idempotency_key="k_create")
        # Exact create replay returns original snapshot.
        self.assertEqual(self._create_default("e1", idempotency_key="k_create"), s_create)
        # Missing key or different key raises ConflictError.
        with self.assertRaises(ConflictError):
            self._create_default("e1", idempotency_key=None)
        with self.assertRaises(ConflictError):
            self._create_default("e1", idempotency_key="k_other")
        # Reordered milestones with same key raises ConflictError (Q7).
        with self.assertRaises(ConflictError):
            self._create_default(
                "e1",
                milestones=[
                    {"milestone_id": "m2", "amount": 200},
                    {"milestone_id": "m1", "amount": 100},
                ],
                idempotency_key="k_create",
            )
        # Reusing create key for a different op raises ConflictError (Q7).
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "buyer", 300, idempotency_key="k_create")

        # Failed request does not cache the key (R6.3).
        with self.assertRaises(AuthorizationError):
            self.engine.fund_escrow("e1", "seller", 300, idempotency_key="k_fund")
        s_fund = self.engine.fund_escrow("e1", "buyer", 300, idempotency_key="k_fund")
        self.assertEqual(s_fund["status"], "ACTIVE")

        # Reusing k_fund with different amount or different actor raises ConflictError (Q7, Q8).
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "buyer", 299, idempotency_key="k_fund")
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "seller", 300, idempotency_key="k_fund")
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "stranger", 300, idempotency_key="k_fund")

        # Advance to COMPLETED; exact replays of create and fund still return original snapshots (R6.2).
        self.engine.submit_milestone("e1", "seller", "m1")
        self.engine.approve_milestone("e1", "buyer", "m1")
        self.engine.submit_milestone("e1", "seller", "m2")
        self.engine.approve_milestone("e1", "buyer", "m2")
        self.assertEqual(self.engine.state("e1")["status"], "COMPLETED")
        self.assertEqual(self._create_default("e1", idempotency_key="k_create"), s_create)
        self.assertEqual(self.engine.fund_escrow("e1", "buyer", 300, idempotency_key="k_fund"), s_fund)

        # Same key on a different escrow succeeds independently (R6.1).
        self._create_default("e2", idempotency_key="k_create")
        self.engine.fund_escrow("e2", "buyer", 300, idempotency_key="k_fund")

        # Actor mismatch on shared-role raise_dispute raises ConflictError (Q8).
        self.engine.submit_milestone("e2", "seller", "m1")
        self.engine.raise_dispute("e2", "buyer", "m1", "reason A", idempotency_key="k_disp")
        with self.assertRaises(ConflictError):
            self.engine.raise_dispute("e2", "seller", "m1", "reason A", idempotency_key="k_disp")
        with self.assertRaises(ConflictError):
            self.engine.raise_dispute("e2", "buyer", "m1", "reason B", idempotency_key="k_disp")

        # Outcome / bps mismatch on resolve_dispute raises ConflictError (Q7).
        self.engine.resolve_dispute("e2", "arbiter", "split", 5000, idempotency_key="k_res")
        with self.assertRaises(ConflictError):
            self.engine.resolve_dispute("e2", "arbiter", "split", 4000, idempotency_key="k_res")
        with self.assertRaises(ConflictError):
            self.engine.resolve_dispute("e2", "arbiter", "release", None, idempotency_key="k_res")

    def test_validation_authorization_and_precedence(self) -> None:
        # Bad creation inputs (types, bool, float, whitespace, duplicate actors, extra keys, tuple).
        bad_cases = [
            dict(escrow_id=""),
            dict(escrow_id="   "),
            dict(buyer=""),
            dict(buyer="   "),
            dict(seller="buyer"),
            dict(arbiter="seller"),
            dict(review_window_seconds=0),
            dict(review_window_seconds=-5),
            dict(review_window_seconds=True),
            dict(review_window_seconds=10.0),
            dict(milestones=[]),
            dict(milestones=({"milestone_id": "m1", "amount": 10},)),
            dict(milestones=[{"milestone_id": "m1"}]),
            dict(milestones=[{"milestone_id": "m1", "amount": 10, "extra": 1}]),
            dict(milestones=[{"milestone_id": "   ", "amount": 10}]),
            dict(milestones=[{"milestone_id": "m1", "amount": 0}]),
            dict(milestones=[{"milestone_id": "m1", "amount": True}]),
            dict(milestones=[{"milestone_id": "m1", "amount": 1.5}]),
            dict(idempotency_key=""),
            dict(idempotency_key="  \t "),
            dict(idempotency_key=123),
        ]
        for overrides in bad_cases:
            kwargs = dict(
                escrow_id="valid",
                buyer="buyer",
                seller="seller",
                arbiter="arbiter",
                milestones=[{"milestone_id": "m1", "amount": 100}],
                review_window_seconds=60,
                idempotency_key=None,
            )
            kwargs.update(overrides)
            with self.assertRaises(ValidationError, msg=f"overrides={overrides}"):
                self.engine.create_escrow(**kwargs)

        # Duplicate milestone_id -> ConflictError; invalid second item -> ValidationError first.
        with self.assertRaises(ConflictError):
            self._create_default(
                "dup_ms",
                milestones=[
                    {"milestone_id": "m1", "amount": 10},
                    {"milestone_id": "m1", "amount": 20},
                ],
            )
        with self.assertRaises(ValidationError):
            self._create_default(
                "dup_and_bad",
                milestones=[
                    {"milestone_id": "m1", "amount": 10},
                    {"milestone_id": "m1", "amount": -5},
                ],
            )

        # Case-sensitive exact actor matching.
        self._create_default("e1")
        with self.assertRaises(AuthorizationError):
            self.engine.fund_escrow("e1", "Buyer", 300)
        with self.assertRaises(AuthorizationError):
            self.engine.fund_escrow("e1", " buyer ", 300)
        with self.assertRaises(AuthorizationError):
            self.engine.fund_escrow("e1", "", 300)

        # Validation before state / auth; bool/float rejected on amount & bps.
        for bad_amt in (0, -1, True, False, 300.0, "300"):
            with self.assertRaises(ValidationError):
                self.engine.fund_escrow("e1", "buyer", bad_amt)  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            self.engine.fund_escrow("e1", "buyer", 299)
        self.engine.fund_escrow("e1", "buyer", 300)
        with self.assertRaises(InvalidStateError):
            self.engine.fund_escrow("e1", "buyer", 200)

        # Unknown escrow vs invalid escrow_id.
        with self.assertRaises(NotFoundError):
            self.engine.state("missing")
        with self.assertRaises(ValidationError):
            self.engine.state("")
        with self.assertRaises(NotFoundError):
            self.engine.tick("missing")
        with self.assertRaises(ValidationError):
            self.engine.tick("   ")

        # Unknown milestone -> NotFoundError before InvalidStateError (R6.7).
        with self.assertRaises(NotFoundError):
            self.engine.approve_milestone("e1", "buyer", "nope")
        # Unauthorized actor on existing escrow -> AuthorizationError before milestone NotFoundError.
        with self.assertRaises(AuthorizationError):
            self.engine.approve_milestone("e1", "seller", "nope")

        # Invalid dispute reason / outcome / bps.
        with self.assertRaises(ValidationError):
            self.engine.raise_dispute("e1", "buyer", "m1", "   ")
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "bogus")
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "release", 100)
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "refund", False)
        for bad_bps in (None, 0, 10000, -1, True, 5000.0):
            with self.assertRaises(ValidationError):
                self.engine.resolve_dispute("e1", "arbiter", "split", bad_bps)  # type: ignore[arg-type]
        with self.assertRaises(AuthorizationError):
            self.engine.resolve_dispute("e1", "buyer", "release")
        with self.assertRaises(InvalidStateError):
            self.engine.resolve_dispute("e1", "arbiter", "release")

        # Explicit tick on CREATED escrow returns empty list (Q12 discretion).
        self._create_default("e_created")
        self.assertEqual(self.engine.tick("e_created"), {"now": 0, "released": []})

    def test_double_dispute_freeze_cumulative_shift(self) -> None:
        # Second dispute freeze also shifts m3 forward cumulatively.
        self._create_default(
            "e_dbl_pause",
            milestones=[
                {"milestone_id": "m1", "amount": 10},
                {"milestone_id": "m2", "amount": 10},
                {"milestone_id": "m3", "amount": 10},
            ],
            review_window_seconds=60,
        )
        self.clock.now = 200
        self.engine.fund_escrow("e_dbl_pause", "buyer", 30)
        self.engine.submit_milestone("e_dbl_pause", "seller", "m1")  # deadline 260
        self.engine.submit_milestone("e_dbl_pause", "seller", "m2")  # deadline 260
        self.engine.submit_milestone("e_dbl_pause", "seller", "m3")  # deadline 260
        self.clock.now = 210
        self.engine.raise_dispute("e_dbl_pause", "buyer", "m1", "d1")
        self.clock.now = 230
        self.engine.resolve_dispute("e_dbl_pause", "arbiter", "release")  # +20 -> m2,m3=280
        self.clock.now = 240
        self.engine.raise_dispute("e_dbl_pause", "buyer", "m2", "d2")
        self.clock.now = 270
        res2 = self.engine.resolve_dispute("e_dbl_pause", "arbiter", "refund")  # +30 -> m3=310
        self.assertEqual(res2["milestones"][2]["review_deadline"], 310)

    def test_tick_deterministic_creation_order_across_escrows(self) -> None:
        self._create_default("esc_b", review_window_seconds=10)
        self._create_default("esc_a", review_window_seconds=10)
        self.engine.fund_escrow("esc_b", "buyer", 300)
        self.engine.fund_escrow("esc_a", "buyer", 300)
        self.engine.submit_milestone("esc_b", "seller", "m1")
        self.engine.submit_milestone("esc_b", "seller", "m2")
        self.engine.submit_milestone("esc_a", "seller", "m1")

        self.clock.now = 10
        res = self.engine.tick()
        self.assertEqual(
            res,
            {
                "now": 10,
                "released": [
                    {"escrow_id": "esc_b", "milestone_id": "m1", "amount": 100},
                    {"escrow_id": "esc_b", "milestone_id": "m2", "amount": 200},
                    {"escrow_id": "esc_a", "milestone_id": "m1", "amount": 100},
                ],
            },
        )
        self.assertEqual(self.engine.state("esc_b")["status"], "COMPLETED")
        self.assertEqual(self.engine.state("esc_a")["status"], "ACTIVE")


if __name__ == "__main__":
    unittest.main()
