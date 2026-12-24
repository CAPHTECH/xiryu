"""Unit tests for EscrowEngine (v1)."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_SERVICE_PATH = pathlib.Path(__file__).with_name("service.py")
_SPEC = importlib.util.spec_from_file_location("escrow_v1_service", _SERVICE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _MOD
_SPEC.loader.exec_module(_MOD)

EscrowEngine = _MOD.EscrowEngine
EscrowError = _MOD.EscrowError
ValidationError = _MOD.ValidationError
AuthorizationError = _MOD.AuthorizationError
NotFoundError = _MOD.NotFoundError
ConflictError = _MOD.ConflictError
InvalidStateError = _MOD.InvalidStateError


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

    def assert_conservation(self, snap: dict) -> None:
        self.assertEqual(
            snap["released_total"] + snap["refunded_total"] + snap["held_balance"],
            snap["funded_amount"],
        )
        if snap["status"] == "CREATED":
            self.assertEqual(snap["funded_amount"], 0)
        elif snap["status"] == "CANCELLED":
            self.assertIn(snap["funded_amount"], (0, snap["total_amount"]))
        else:
            self.assertEqual(snap["funded_amount"], snap["total_amount"])
        if snap["status"] in ("COMPLETED", "CANCELLED"):
            self.assertEqual(snap["held_balance"], 0)
        self.assertEqual(
            sum(m["amount"] for m in snap["milestones"]),
            snap["total_amount"],
        )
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
        window: int = 60,
        idempotency_key: str | None = None,
    ) -> dict:
        if milestones is None:
            milestones = [
                {"milestone_id": "m1", "amount": 100},
                {"milestone_id": "m2", "amount": 200},
            ]
        snap = self.engine.create_escrow(
            escrow_id=escrow_id,
            buyer="buyer",
            seller="seller",
            arbiter="arbiter",
            milestones=milestones,
            review_window_seconds=window,
            idempotency_key=idempotency_key,
        )
        self.assert_conservation(snap)
        return snap

    def create_and_fund(
        self,
        escrow_id: str = "e1",
        milestones: list[dict] | None = None,
        window: int = 60,
    ) -> dict:
        created = self.create_default(escrow_id=escrow_id, milestones=milestones, window=window)
        funded = self.engine.fund_escrow(escrow_id, "buyer", created["total_amount"])
        self.assert_conservation(funded)
        return funded

    def test_exception_hierarchy(self) -> None:
        for cls in (
            ValidationError,
            AuthorizationError,
            NotFoundError,
            ConflictError,
            InvalidStateError,
        ):
            self.assertTrue(issubclass(cls, EscrowError))

    def test_create_snapshot_schema_and_deepcopy_isolation(self) -> None:
        ms = [{"milestone_id": "m1", "amount": 100}, {"milestone_id": "m2", "amount": 250}]
        snap = self.create_default(milestones=ms, window=30)
        ms[0]["amount"] = 999
        ms.append({"milestone_id": "m3", "amount": 1})

        self.assertEqual(
            snap,
            {
                "escrow_id": "e1",
                "status": "CREATED",
                "buyer": "buyer",
                "seller": "seller",
                "arbiter": "arbiter",
                "review_window_seconds": 30,
                "total_amount": 350,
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
                        "amount": 250,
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
        snap["status"] = "CANCELLED"
        snap["milestones"][0]["amount"] = 0
        snap["dispute_history"].append({"fake": True})
        fresh = self.engine.state("e1")
        self.assertEqual(fresh["status"], "CREATED")
        self.assertEqual(fresh["milestones"][0]["amount"], 100)
        self.assertEqual(fresh["dispute_history"], [])

    def test_create_validation_and_duplicate_checks(self) -> None:
        # Empty / whitespace / non-string escrow_id
        for bad_id in ("", "   ", 123, None):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow(
                    bad_id, "b", "s", "a", [{"milestone_id": "m1", "amount": 1}], 10  # type: ignore[arg-type]
                )
        # Invalid actors or duplicates
        for b, s, a in (
            ("", "s", "a"),
            ("b", "   ", "a"),
            ("b", "s", 1),
            ("b", "b", "a"),
            ("b", "s", "b"),
            ("b", "s", "s"),
        ):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("e_bad", b, s, a, [{"milestone_id": "m1", "amount": 1}], 10)  # type: ignore[arg-type]
        # Invalid review_window_seconds (incl. bool and float)
        for bad_win in (0, -1, True, False, 10.0, "10"):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("e_bad", "b", "s", "a", [{"milestone_id": "m1", "amount": 1}], bad_win)  # type: ignore[arg-type]
        # Invalid milestones list / items / extra keys
        for bad_ms in (
            [],
            ({"milestone_id": "m1", "amount": 1},),
            ["not-a-dict"],
            [{"milestone_id": "m1"}],
            [{"milestone_id": "m1", "amount": 1, "extra": 2}],
            [{"milestone_id": "", "amount": 1}],
            [{"milestone_id": "   ", "amount": 1}],
            [{"milestone_id": "m1", "amount": 0}],
            [{"milestone_id": "m1", "amount": -5}],
            [{"milestone_id": "m1", "amount": True}],
            [{"milestone_id": "m1", "amount": 1.5}],
        ):
            with self.assertRaises(ValidationError):
                self.engine.create_escrow("e_bad", "b", "s", "a", bad_ms, 10)  # type: ignore[arg-type]
        # Duplicate milestone_id -> ConflictError
        with self.assertRaises(ConflictError):
            self.engine.create_escrow(
                "e_dup_ms",
                "b",
                "s",
                "a",
                [{"milestone_id": "m1", "amount": 1}, {"milestone_id": "m1", "amount": 2}],
                10,
            )
        # Malformed milestone item takes precedence over duplicate milestone_id
        with self.assertRaises(ValidationError):
            self.engine.create_escrow(
                "e_dup_and_bad",
                "b",
                "s",
                "a",
                [
                    {"milestone_id": "m1", "amount": 1},
                    {"milestone_id": "m1", "amount": 2},
                    {"milestone_id": "m2", "amount": 0},
                ],
                10,
            )
        # Confirm no escrow was created by any failed call
        with self.assertRaises(NotFoundError):
            self.engine.state("e_bad")
        with self.assertRaises(NotFoundError):
            self.engine.state("e_dup_ms")

        # Duplicate escrow_id
        self.create_default(escrow_id="e1")
        with self.assertRaises(ConflictError):
            self.create_default(escrow_id="e1")
        # escrow_id validation precedes duplicate check
        with self.assertRaises(ValidationError):
            self.engine.create_escrow("", "b", "s", "a", [{"milestone_id": "m1", "amount": 1}], 10)

    def test_whitespace_preserved_and_case_sensitive_actors(self) -> None:
        self.engine.create_escrow(
            " e1 ", " Buyer ", "seller", "arbiter", [{"milestone_id": " m1 ", "amount": 100}], 10
        )
        with self.assertRaises(NotFoundError):
            self.engine.state("e1")
        with self.assertRaises(AuthorizationError):
            self.engine.fund_escrow(" e1 ", "Buyer", 100)
        with self.assertRaises(AuthorizationError):
            self.engine.fund_escrow(" e1 ", " buyer ", 100)
        snap = self.engine.fund_escrow(" e1 ", " Buyer ", 100)
        self.assertEqual(snap["status"], "ACTIVE")
        with self.assertRaises(NotFoundError):
            self.engine.submit_milestone(" e1 ", "seller", "m1")
        snap = self.engine.submit_milestone(" e1 ", "seller", " m1 ")
        self.assertEqual(snap["milestones"][0]["status"], "SUBMITTED")

    def test_happy_path_submit_approve_complete(self) -> None:
        self.create_default(window=50)
        # Operations on CREATED fail with InvalidStateError
        with self.assertRaises(InvalidStateError):
            self.engine.submit_milestone("e1", "seller", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "buyer", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m1", "early")
        with self.assertRaises(InvalidStateError):
            self.engine.resolve_dispute("e1", "arbiter", "release")

        # Partial / excess / float / bool / wrong actor on fund
        with self.assertRaises(AuthorizationError):
            self.engine.fund_escrow("e1", "seller", 300)
        for bad_amt in (0, 299, 301, 300.0, True):
            with self.assertRaises(ValidationError):
                self.engine.fund_escrow("e1", "buyer", bad_amt)  # type: ignore[arg-type]

        self.clock.advance(10)  # t = 110
        snap = self.engine.fund_escrow("e1", "buyer", 300)
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["funded_at"], 110)
        self.assertEqual(snap["held_balance"], 300)
        self.assert_conservation(snap)

        # Double fund fails
        with self.assertRaises(InvalidStateError):
            self.engine.fund_escrow("e1", "buyer", 300)
        # Validation precedes InvalidStateError on ACTIVE
        with self.assertRaises(ValidationError):
            self.engine.fund_escrow("e1", "buyer", 100)

        self.clock.advance(5)  # t = 115
        snap = self.engine.submit_milestone("e1", "seller", "m1")
        self.assertEqual(snap["milestones"][0]["status"], "SUBMITTED")
        self.assertEqual(snap["milestones"][0]["submitted_at"], 115)
        self.assertEqual(snap["milestones"][0]["review_deadline"], 165)
        with self.assertRaises(InvalidStateError):
            self.engine.submit_milestone("e1", "seller", "m1")

        self.clock.advance(5)  # t = 120
        snap = self.engine.approve_milestone("e1", "buyer", "m1")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertIsNone(snap["completed_at"])
        self.assertEqual(snap["milestones"][0]["status"], "RELEASED")
        self.assertEqual(snap["milestones"][0]["released_amount"], 100)
        self.assertEqual(snap["milestones"][0]["settled_at"], 120)
        self.assertEqual(snap["milestones"][1]["status"], "PENDING")
        self.assert_conservation(snap)

        self.clock.advance(10)  # t = 130
        self.engine.submit_milestone("e1", "seller", "m2")
        self.clock.advance(10)  # t = 140
        snap = self.engine.approve_milestone("e1", "buyer", "m2")
        self.assertEqual(snap["status"], "COMPLETED")
        self.assertEqual(snap["completed_at"], 140)
        self.assertEqual(snap["released_total"], 300)
        self.assertEqual(snap["held_balance"], 0)
        self.assert_conservation(snap)

        # Terminal state rejects subsequent mutations
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "buyer", "m2")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e1", "buyer")

    def test_tick_ordering_completion_and_idempotency(self) -> None:
        self.create_default("e1", [{"milestone_id": "a", "amount": 50}, {"milestone_id": "b", "amount": 75}], window=10)
        self.create_and_fund("e2", [{"milestone_id": "x", "amount": 40}], window=10)
        self.engine.fund_escrow("e1", "buyer", 125)
        self.engine.submit_milestone("e2", "seller", "x")
        self.engine.submit_milestone("e1", "seller", "a")
        self.engine.submit_milestone("e1", "seller", "b")

        self.clock.advance(9)  # t = 109 < 110
        res = self.engine.tick()
        self.assertEqual(res, {"now": 109, "released": []})

        self.clock.advance(1)  # t = 110 == deadline
        res = self.engine.tick()
        # Escrow creation order (e1 before e2), milestone creation order (a before b)
        self.assertEqual(
            res,
            {
                "now": 110,
                "released": [
                    {"escrow_id": "e1", "milestone_id": "a", "amount": 50},
                    {"escrow_id": "e1", "milestone_id": "b", "amount": 75},
                    {"escrow_id": "e2", "milestone_id": "x", "amount": 40},
                ],
            },
        )
        s1 = self.engine.state("e1")
        s2 = self.engine.state("e2")
        self.assertEqual(s1["status"], "COMPLETED")
        self.assertEqual(s1["completed_at"], 110)
        self.assertEqual(s2["status"], "COMPLETED")
        self.assert_conservation(s1)
        self.assert_conservation(s2)

        # Repeated tick and targeted tick on non-ACTIVE escrow
        self.assertEqual(self.engine.tick(), {"now": 110, "released": []})
        self.assertEqual(self.engine.tick("e1"), {"now": 110, "released": []})

        self.create_default("e_created")
        self.assertEqual(self.engine.tick("e_created"), {"now": 110, "released": []})
        with self.assertRaises(NotFoundError):
            self.engine.tick("no_such")

    def test_q3_dispute_rejected_at_or_after_review_deadline(self) -> None:
        self.create_and_fund(window=10)
        self.engine.submit_milestone("e1", "seller", "m1")  # deadline = 110

        self.clock.advance(10)  # t = 110 == review_deadline
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m1", "too late")
        snap = self.engine.state("e1")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertIsNone(snap["active_dispute"])
        self.assertEqual(snap["milestones"][0]["status"], "SUBMITTED")

        # Still auto-released on tick()
        res = self.engine.tick("e1")
        self.assertEqual(res["released"], [{"escrow_id": "e1", "milestone_id": "m1", "amount": 100}])

        # Also check t = review_deadline - 1 succeeds
        self.engine.submit_milestone("e1", "seller", "m2")  # deadline = 120
        self.clock.advance(9)  # t = 119
        snap = self.engine.raise_dispute("e1", "seller", "m2", "on time")
        self.assertEqual(snap["status"], "DISPUTED")
        self.assertEqual(snap["active_dispute"]["raised_by"], "seller")

    def test_q11_whole_escrow_freeze_while_disputed(self) -> None:
        self.create_and_fund(
            milestones=[
                {"milestone_id": "m1", "amount": 100},
                {"milestone_id": "m2", "amount": 100},
                {"milestone_id": "m3", "amount": 100},
            ],
            window=100,
        )
        self.engine.submit_milestone("e1", "seller", "m1")
        self.engine.submit_milestone("e1", "seller", "m3")
        self.engine.raise_dispute("e1", "buyer", "m1", "bad quality")

        with self.assertRaises(InvalidStateError):
            self.engine.submit_milestone("e1", "seller", "m2")
        with self.assertRaises(InvalidStateError):
            self.engine.approve_milestone("e1", "buyer", "m3")
        with self.assertRaises(InvalidStateError):
            self.engine.raise_dispute("e1", "buyer", "m3", "second dispute")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e1", "buyer")
        with self.assertRaises(InvalidStateError):
            self.engine.fund_escrow("e1", "buyer", 300)

        # tick() skips disputed escrow even after deadline
        self.clock.advance(500)
        self.assertEqual(self.engine.tick("e1"), {"now": 600, "released": []})
        self.assertEqual(self.engine.state("e1")["status"], "DISPUTED")

    def test_q4_review_window_pause_during_dispute(self) -> None:
        self.create_and_fund(
            milestones=[
                {"milestone_id": "m1", "amount": 100},
                {"milestone_id": "m2", "amount": 100},
                {"milestone_id": "m3", "amount": 100},
            ],
            window=100,
        )
        # m3 submitted at t=100 -> deadline=200 (equals raised_at=200, NOT strictly greater)
        self.engine.submit_milestone("e1", "seller", "m3")
        self.clock.advance(10)  # t = 110
        # m2 submitted at t=110 -> deadline=210 (strictly greater than raised_at=200)
        self.engine.submit_milestone("e1", "seller", "m2")
        self.clock.advance(10)  # t = 120
        # m1 submitted at t=120 -> deadline=220
        self.engine.submit_milestone("e1", "seller", "m1")

        self.clock.advance(80)  # t = 200 (m3 deadline == 200, m2 deadline == 210 > 200)
        self.engine.raise_dispute("e1", "buyer", "m1", "issue")

        self.clock.advance(150)  # t = 350 (freeze duration = 150)
        snap = self.engine.resolve_dispute("e1", "arbiter", "release")
        self.assertEqual(snap["status"], "ACTIVE")
        # m2 shifted: 210 + 150 = 360; m3 unchanged at 200
        ms = {m["milestone_id"]: m for m in snap["milestones"]}
        self.assertEqual(ms["m2"]["review_deadline"], 360)
        self.assertEqual(ms["m3"]["review_deadline"], 200)

        # Immediate tick releases m3 (200 <= 350) but NOT m2 (350 < 360)
        res = self.engine.tick("e1")
        self.assertEqual(res["released"], [{"escrow_id": "e1", "milestone_id": "m3", "amount": 100}])

        self.clock.advance(9)  # t = 359
        self.assertEqual(self.engine.tick("e1")["released"], [])
        self.clock.advance(1)  # t = 360
        res = self.engine.tick("e1")
        self.assertEqual(res["released"], [{"escrow_id": "e1", "milestone_id": "m2", "amount": 100}])
        self.assertEqual(self.engine.state("e1")["status"], "COMPLETED")
        self.assert_conservation(self.engine.state("e1"))

    def test_q1_split_floor_rounding_and_dispute_history(self) -> None:
        cases = [
            (101, 5000, 50, 51),
            (103, 5000, 51, 52),
            (100, 3333, 33, 67),
            (1, 1, 0, 1),
            (1, 9999, 0, 1),
            (2, 5000, 1, 1),
            (3, 6667, 2, 1),
        ]
        for idx, (amt, bps, exp_rel, exp_ref) in enumerate(cases):
            eid = f"split_{idx}"
            self.create_and_fund(eid, [{"milestone_id": "m1", "amount": amt}], window=50)
            self.engine.submit_milestone(eid, "seller", "m1")
            self.engine.raise_dispute(eid, "buyer", "m1", f"reason_{idx}")
            snap = self.engine.resolve_dispute(eid, "arbiter", "split", seller_share_bps=bps)
            self.assertEqual(snap["status"], "COMPLETED")
            m = snap["milestones"][0]
            self.assertEqual(m["status"], "SPLIT")
            self.assertEqual(m["released_amount"], exp_rel)
            self.assertEqual(m["refunded_amount"], exp_ref)
            self.assertEqual(m["settled_at"], 100)
            self.assertIsNone(snap["active_dispute"])
            self.assertEqual(
                snap["dispute_history"],
                [
                    {
                        "milestone_id": "m1",
                        "raised_by": "buyer",
                        "reason": f"reason_{idx}",
                        "raised_at": 100,
                        "resolved_at": 100,
                        "resolved_by": "arbiter",
                        "outcome": "split",
                        "seller_share_bps": bps,
                        "released_amount": exp_rel,
                        "refunded_amount": exp_ref,
                    }
                ],
            )
            self.assert_conservation(snap)

    def test_resolve_dispute_refund_and_validation(self) -> None:
        self.create_and_fund(window=50)
        self.engine.submit_milestone("e1", "seller", "m1")
        self.engine.raise_dispute("e1", "buyer", "m1", "missing item")

        with self.assertRaises(AuthorizationError):
            self.engine.resolve_dispute("e1", "buyer", "refund")
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "unknown")
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "release", seller_share_bps=0)
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "refund", seller_share_bps=5000)
        for bad_bps in (None, 0, 10000, -1, True, 5000.0):
            with self.assertRaises(ValidationError):
                self.engine.resolve_dispute("e1", "arbiter", "split", seller_share_bps=bad_bps)  # type: ignore[arg-type]

        snap = self.engine.resolve_dispute("e1", "arbiter", "refund")
        self.assertEqual(snap["status"], "ACTIVE")
        self.assertEqual(snap["milestones"][0]["status"], "REFUNDED")
        self.assertEqual(snap["refunded_total"], 100)
        self.assertEqual(snap["held_balance"], 200)
        self.assert_conservation(snap)

    def test_q5_q6_cancel_rules(self) -> None:
        # CREATED cancel -> CANCELLED, refunded=0, settled_at=None
        self.create_default("e_created")
        self.clock.advance(25)  # t = 125
        with self.assertRaises(AuthorizationError):
            self.engine.cancel_escrow("e_created", "seller")
        snap = self.engine.cancel_escrow("e_created", "buyer")
        self.assertEqual(snap["status"], "CANCELLED")
        self.assertEqual(snap["cancelled_at"], 125)
        self.assertEqual(snap["refunded_total"], 0)
        self.assertEqual(snap["held_balance"], 0)
        for m in snap["milestones"]:
            self.assertEqual(m["status"], "CANCELLED")
            self.assertEqual(m["refunded_amount"], 0)
            self.assertIsNone(m["settled_at"])
        self.assert_conservation(snap)

        # ACTIVE cancel with all PENDING -> refunds full deposit
        self.create_and_fund("e_pend")
        snap = self.engine.cancel_escrow("e_pend", "buyer")
        self.assertEqual(snap["status"], "CANCELLED")
        self.assertEqual(snap["cancelled_at"], 125)
        self.assertEqual(snap["refunded_total"], 300)
        self.assertEqual(snap["held_balance"], 0)
        for m in snap["milestones"]:
            self.assertEqual(m["status"], "CANCELLED")
            self.assertEqual(m["refunded_amount"], m["amount"])
            self.assertEqual(m["settled_at"], 125)
        self.assert_conservation(snap)

        # Q5: ACTIVE with SUBMITTED milestone -> InvalidStateError
        self.create_and_fund("e_sub")
        self.engine.submit_milestone("e_sub", "seller", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e_sub", "buyer")

        # Q6: ACTIVE with RELEASED milestone -> InvalidStateError
        self.engine.approve_milestone("e_sub", "buyer", "m1")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e_sub", "buyer")

        # Q6: ACTIVE after resolved dispute (REFUNDED) -> InvalidStateError
        self.create_and_fund("e_ref")
        self.engine.submit_milestone("e_ref", "seller", "m1")
        self.engine.raise_dispute("e_ref", "buyer", "m1", "no delivery")
        self.engine.resolve_dispute("e_ref", "arbiter", "refund")
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e_ref", "buyer")

        # Q6: ACTIVE after resolved dispute (SPLIT) -> InvalidStateError
        self.create_and_fund("e_spl")
        self.engine.submit_milestone("e_spl", "seller", "m1")
        self.engine.raise_dispute("e_spl", "buyer", "m1", "partial delivery")
        self.engine.resolve_dispute("e_spl", "arbiter", "split", seller_share_bps=5000)
        with self.assertRaises(InvalidStateError):
            self.engine.cancel_escrow("e_spl", "buyer")

    def test_q2_idempotency_replay_scoping_and_fingerprint_conflict(self) -> None:
        # Invalid keys rejected
        for bad_key in ("", "   ", 123):
            with self.assertRaises(ValidationError):
                self.create_default("e_badk", idempotency_key=bad_key)  # type: ignore[arg-type]

        # Create with key k1, replay exact, reject mismatched or missing key
        created = self.create_default("e1", idempotency_key="k1")
        self.clock.advance(50)
        replay = self.create_default("e1", idempotency_key="k1")
        self.assertEqual(replay, created)
        replay["status"] = "CANCELLED"
        self.assertEqual(self.create_default("e1", idempotency_key="k1"), created)

        with self.assertRaises(ConflictError):
            self.create_default("e1", window=99, idempotency_key="k1")
        with self.assertRaises(ConflictError):
            self.create_default(
                "e1",
                milestones=[
                    {"milestone_id": "m2", "amount": 200},
                    {"milestone_id": "m1", "amount": 100},
                ],
                idempotency_key="k1",
            )
        with self.assertRaises(ConflictError):
            self.create_default("e1", idempotency_key=None)
        with self.assertRaises(ConflictError):
            self.create_default("e1", idempotency_key="k_other")

        # Same key on different escrow does not collide
        self.create_default("e2", idempotency_key="k1")

        # Failed call does not consume idempotency key
        with self.assertRaises(ValidationError):
            self.engine.fund_escrow("e1", "buyer", 999, idempotency_key="fk")
        funded = self.engine.fund_escrow("e1", "buyer", 300, idempotency_key="fk")

        # Mismatched operation / actor / parameters with same key raise ConflictError
        with self.assertRaises(ConflictError):
            self.engine.cancel_escrow("e1", "buyer", idempotency_key="fk")
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "seller", 300, idempotency_key="fk")
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "buyer", 299, idempotency_key="fk")
        with self.assertRaises(ConflictError):
            self.engine.fund_escrow("e1", "buyer", 300, idempotency_key="k1")

        # Replay holds even after escrow reaches COMPLETED
        self.engine.submit_milestone("e1", "seller", "m1", idempotency_key="s1")
        with self.assertRaises(ConflictError):
            self.engine.submit_milestone("e1", "seller", "m2", idempotency_key="s1")
        self.engine.approve_milestone("e1", "buyer", "m1")
        self.engine.submit_milestone("e1", "seller", "m2")
        self.engine.approve_milestone("e1", "buyer", "m2")
        self.assertEqual(self.engine.state("e1")["status"], "COMPLETED")
        self.assertEqual(self.engine.fund_escrow("e1", "buyer", 300, idempotency_key="fk"), funded)
        self.assertEqual(self.create_default("e1", idempotency_key="k1"), created)

    def test_error_precedence_and_clock_reads(self) -> None:
        self.create_and_fund()
        self.engine.submit_milestone("e1", "seller", "m1")
        self.engine.approve_milestone("e1", "buyer", "m1")
        self.engine.submit_milestone("e1", "seller", "m2")
        self.engine.approve_milestone("e1", "buyer", "m2")
        self.assertEqual(self.engine.state("e1")["status"], "COMPLETED")

        # NotFoundError and ValidationError precede InvalidStateError
        with self.assertRaises(NotFoundError):
            self.engine.approve_milestone("e1", "buyer", "missing_m")
        with self.assertRaises(ValidationError):
            self.engine.raise_dispute("e1", "buyer", "m1", "   ")
        with self.assertRaises(ValidationError):
            self.engine.resolve_dispute("e1", "arbiter", "bogus")
        with self.assertRaises(ValidationError):
            self.engine.approve_milestone("e1", "buyer", "m1", idempotency_key="   ")
        with self.assertRaises(AuthorizationError):
            self.engine.cancel_escrow("e1", "seller")

        # Clock called once per mutating method / tick, never on state()
        before = self.clock.calls
        self.engine.state("e1")
        self.assertEqual(self.clock.calls, before)
        self.engine.tick("e1")
        self.assertEqual(self.clock.calls, before + 1)
        self.create_default("e_clk")
        self.assertEqual(self.clock.calls, before + 2)


if __name__ == "__main__":
    unittest.main()
