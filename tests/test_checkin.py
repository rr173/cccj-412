"""Tests for the finals check-in (决赛检录) feature."""

from __future__ import annotations

import io
import itertools
import json
import random
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from rinkpodium.attribution import AttributionError  # noqa: E402
from rinkpodium.checkin import (  # noqa: E402
    CheckinService,
    QualificationEngine,
    RoundAthlete,
    RoundSession,
    RoundSnapshot,
    simulate_roster,
)
from rinkpodium.cli import main as cli_main  # noqa: E402
from rinkpodium.model import Athlete, Calibration, Photo, Race  # noqa: E402
from rinkpodium.service import TimingService  # noqa: E402
from rinkpodium.solver import build_calibration_system  # noqa: E402

SCOPE = "FINALS"


def make_race(race_id: str, athletes: list[tuple]) -> Race:
    """athletes: (id, start_gate, start_time, finish_gate, finish_time)."""
    return Race(
        race_id,
        tuple(
            Athlete(aid, Photo(sg, st), Photo(fg, ft))
            for aid, sg, st, fg, ft in athletes
        ),
    )


class CheckinTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.timing = TimingService(self.root, scope_id=SCOPE)
        self.service = CheckinService(self.root)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def add_race(self, race_id: str, athletes: list[tuple]) -> None:
        self.timing.add_race(make_race(race_id, athletes))

    def seed_demo(self) -> str:
        """The demo scenario: two sessions, shared replacement slot.

        GROUP-A: A1 = 10+x2, A2 = 11+x2 (direct 1)
        GROUP-B: B1 = 10+x3, B2 = 15+x3, B3 = 25+x3 (direct 1)
        v1 = {C1}, v2 = {C1, C2} with 0 <= x2, x3 <= 10.
        """
        self.add_race("GROUP-A", [("A1", 1, 0, 2, 10), ("A2", 1, 0, 2, 11)])
        self.add_race(
            "GROUP-B",
            [("B1", 1, 0, 3, 10), ("B2", 1, 0, 3, 15), ("B3", 1, 0, 3, 25)],
        )
        self.timing.submit_calibration("C1", 1, 2, 0, 10)  # v1
        self.timing.submit_calibration("C2", 1, 3, 0, 10)  # v2
        opened = self.service.open_round(
            scope_id=SCOPE,
            calibration_version=2,
            replacement_slots=1,
            sessions=[
                {"session_id": "GROUP-A", "direct_slots": 1},
                {"session_id": "GROUP-B", "direct_slots": 1},
            ],
        )
        return opened["round_id"]

    def statuses(self, round_id: str) -> dict[str, str]:
        view = self.service.status(round_id)
        return {a["athlete_id"]: a["status"] for a in view["athletes"]}


class OpenValidationTests(CheckinTestBase):
    def test_open_happy_path_and_generated_id(self) -> None:
        round_id = self.seed_demo()
        self.assertTrue(round_id.startswith("ROUND-"))
        view = self.service.status(round_id)
        self.assertEqual(view["calibration_version"], 2)
        self.assertEqual(view["opened_calibration_version"], 2)
        self.assertEqual(view["replacement_slots"], 1)
        self.assertEqual(len(view["athletes"]), 5)
        self.assertEqual(view["active_calibration_ids"], ["C1", "C2"])

    def test_open_with_explicit_id_and_duplicate_rejected(self) -> None:
        self.add_race("S1", [("X1", 1, 0, 2, 10)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        payload = dict(
            scope_id=SCOPE,
            round_id="FINAL-1",
            calibration_version=1,
            replacement_slots=0,
            sessions=[{"session_id": "S1", "direct_slots": 1}],
        )
        first = self.service.open_round(**payload)
        self.assertEqual(first["round_id"], "FINAL-1")
        with self.assertRaises(AttributionError) as ctx:
            self.service.open_round(**payload)
        self.assertEqual(ctx.exception.code, "ROUND_EXISTS")

    def test_open_unknown_session(self) -> None:
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        with self.assertRaises(AttributionError) as ctx:
            self.service.open_round(
                scope_id=SCOPE, calibration_version=1, replacement_slots=0,
                sessions=[{"session_id": "GHOST", "direct_slots": 1}],
            )
        self.assertEqual(ctx.exception.code, "SESSION_NOT_FOUND")

    def test_open_unknown_version(self) -> None:
        self.add_race("S1", [("X1", 1, 0, 2, 10)])
        with self.assertRaises(AttributionError) as ctx:
            self.service.open_round(
                scope_id=SCOPE, calibration_version=99, replacement_slots=0,
                sessions=[{"session_id": "S1", "direct_slots": 1}],
            )
        self.assertEqual(ctx.exception.code, "CALIBRATION_VERSION_NOT_FOUND")

    def test_open_rejects_contradictory_version(self) -> None:
        self.add_race("S1", [("X1", 1, 0, 2, 10)])
        self.timing.submit_calibration("C1", 1, 2, 0, 1)   # v1: 0<=x2-x1<=1
        self.timing.submit_calibration("C2", 2, 1, 5, 9)   # v2: 5<=x1-x2<=9 -> contradiction
        with self.assertRaises(AttributionError) as ctx:
            self.service.open_round(
                scope_id=SCOPE, calibration_version=2, replacement_slots=0,
                sessions=[{"session_id": "S1", "direct_slots": 1}],
            )
        self.assertEqual(ctx.exception.code, "CALIBRATION_CONTRADICTION")
        self.assertIn("negative_cycle", ctx.exception.details)

    def test_open_rejects_negative_and_non_integer_slots(self) -> None:
        self.add_race("S1", [("X1", 1, 0, 2, 10)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        with self.assertRaises(AttributionError) as ctx:
            self.service.open_round(
                scope_id=SCOPE, calibration_version=1, replacement_slots=-1,
                sessions=[{"session_id": "S1", "direct_slots": 1}],
            )
        self.assertEqual(ctx.exception.code, "SLOT_INVALID")
        with self.assertRaises(AttributionError) as ctx:
            self.service.open_round(
                scope_id=SCOPE, calibration_version=1, replacement_slots=0,
                sessions=[{"session_id": "S1", "direct_slots": "abc"}],
            )
        self.assertEqual(ctx.exception.code, "SLOT_INVALID")

    def test_open_rejects_duplicate_session_and_athlete_ids(self) -> None:
        self.add_race("S1", [("X1", 1, 0, 2, 10)])
        self.add_race("S2", [("X1", 1, 0, 2, 12)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        with self.assertRaises(AttributionError) as ctx:
            self.service.open_round(
                scope_id=SCOPE, calibration_version=1, replacement_slots=0,
                sessions=[{"session_id": "S1", "direct_slots": 1},
                          {"session_id": "S1", "direct_slots": 2}],
            )
        self.assertEqual(ctx.exception.code, "SESSION_ID_DUPLICATE")
        with self.assertRaises(AttributionError) as ctx:
            self.service.open_round(
                scope_id=SCOPE, calibration_version=1, replacement_slots=0,
                sessions=[{"session_id": "S1", "direct_slots": 1},
                          {"session_id": "S2", "direct_slots": 1}],
            )
        self.assertEqual(ctx.exception.code, "ATHLETE_ID_DUPLICATE")

    def test_open_rejects_more_than_twelve_athletes(self) -> None:
        self.add_race("S1", [(f"X{i}", 1, 0, 2, 10 + i) for i in range(13)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        with self.assertRaises(AttributionError) as ctx:
            self.service.open_round(
                scope_id=SCOPE, calibration_version=1, replacement_slots=0,
                sessions=[{"session_id": "S1", "direct_slots": 3}],
            )
        self.assertEqual(ctx.exception.code, "TOO_MANY_ATHLETES")


class ClassificationTests(CheckinTestBase):
    def test_demo_classification(self) -> None:
        round_id = self.seed_demo()
        self.assertEqual(
            self.statuses(round_id),
            {
                "A1": "definitely_in",
                "B1": "definitely_in",
                "A2": "possibly_in",
                "B2": "possibly_in",
                "B3": "never_in",
            },
        )

    def test_possibly_in_examples_are_real(self) -> None:
        round_id = self.seed_demo()
        view = self.service.status(round_id)
        snapshot = _snapshot_of(self.service, round_id)
        for athlete in view["athletes"]:
            if athlete["status"] != "possibly_in":
                continue
            examples = athlete["examples"]
            offsets_in = {int(g): v for g, v in examples["in"]["offsets"].items()}
            offsets_out = {int(g): v for g, v in examples["out"]["offsets"].items()}
            # Offsets satisfy the calibration version.
            for offsets in (offsets_in, offsets_out):
                self.assertEqual(offsets[1], 0)
                self.assertGreaterEqual(offsets[2], 0)
                self.assertLessEqual(offsets[2], 10)
                self.assertGreaterEqual(offsets[3], 0)
                self.assertLessEqual(offsets[3], 10)
            in_ids = {e["athlete_id"] for e in examples["in"]["qualified"]}
            out_ids = {e["athlete_id"] for e in examples["out"]["qualified"]}
            self.assertIn(athlete["athlete_id"], in_ids)
            self.assertNotIn(athlete["athlete_id"], out_ids)
            # Rosters match an independent re-simulation with the same tie order.
            target = athlete["athlete_id"]
            friendly = simulate_roster(
                snapshot, frozenset(), offsets_in,
                lambda a: (0 if a.id == target else 1, a.id))
            self.assertEqual([e["athlete_id"] for e in friendly],
                             [e["athlete_id"] for e in examples["in"]["qualified"]])
            hostile = simulate_roster(
                snapshot, frozenset(), offsets_out,
                lambda a: (1 if a.id == target else 0, a.id))
            self.assertEqual([e["athlete_id"] for e in hostile],
                             [e["athlete_id"] for e in examples["out"]["qualified"]])

    def test_tie_considers_all_orders(self) -> None:
        # Two athletes with identical results, one direct slot, no replacement:
        # each is possibly_in because both tie orders must be considered.
        self.add_race("S1", [("X1", 1, 0, 2, 10), ("X2", 1, 0, 2, 10)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        round_id = self.service.open_round(
            scope_id=SCOPE, calibration_version=1, replacement_slots=0,
            sessions=[{"session_id": "S1", "direct_slots": 1}],
        )["round_id"]
        self.assertEqual(
            self.statuses(round_id),
            {"X1": "possibly_in", "X2": "possibly_in"},
        )
        # The two examples of X1 differ ONLY in the tie order: the friendly
        # order qualifies X1 directly, the hostile one hands the slot to X2.
        view = self.service.status(round_id)
        x1 = next(a for a in view["athletes"] if a["athlete_id"] == "X1")
        in_ex, out_ex = x1["examples"]["in"], x1["examples"]["out"]
        self.assertEqual(in_ex["offsets"], out_ex["offsets"])
        self.assertEqual(in_ex["tie_break"], "target_first")
        self.assertEqual(out_ex["tie_break"], "target_last")
        self.assertEqual([e["athlete_id"] for e in in_ex["qualified"]], ["X1"])
        self.assertEqual([e["athlete_id"] for e in out_ex["qualified"]], ["X2"])

    def test_zero_direct_slots_uses_only_replacement(self) -> None:
        self.add_race("S1", [("X1", 1, 0, 2, 10), ("X2", 1, 0, 2, 11)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        round_id = self.service.open_round(
            scope_id=SCOPE, calibration_version=1, replacement_slots=1,
            sessions=[{"session_id": "S1", "direct_slots": 0}],
        )["round_id"]
        # No direct slots at all: the faster one always takes the only
        # replacement slot, the slower one never qualifies.
        self.assertEqual(
            self.statuses(round_id),
            {"X1": "definitely_in", "X2": "never_in"},
        )

    def test_zero_replacement_and_zero_direct_means_never_in(self) -> None:
        self.add_race("S1", [("X1", 1, 0, 2, 10)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        round_id = self.service.open_round(
            scope_id=SCOPE, calibration_version=1, replacement_slots=0,
            sessions=[{"session_id": "S1", "direct_slots": 0}],
        )["round_id"]
        self.assertEqual(self.statuses(round_id), {"X1": "never_in"})

    def test_slots_covering_everyone_makes_all_definite(self) -> None:
        self.add_race("S1", [("X1", 1, 0, 2, 10), ("X2", 1, 0, 2, 11)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        round_id = self.service.open_round(
            scope_id=SCOPE, calibration_version=1, replacement_slots=0,
            sessions=[{"session_id": "S1", "direct_slots": 5}],
        )["round_id"]
        self.assertEqual(
            self.statuses(round_id),
            {"X1": "definitely_in", "X2": "definitely_in"},
        )

    def test_shared_offsets_apply_across_sessions(self) -> None:
        # One offset vector drives both sessions: X1 (gate 2) and Y1 (gate 3)
        # move together; the replacement race is between them.
        self.add_race("SA", [("X1", 1, 0, 2, 10)])
        self.add_race("SB", [("Y1", 1, 0, 3, 12)])
        self.timing.submit_calibration("C1", 1, 2, 0, 10)
        self.timing.submit_calibration("C2", 1, 3, 0, 10)
        round_id = self.service.open_round(
            scope_id=SCOPE, calibration_version=2, replacement_slots=1,
            sessions=[{"session_id": "SA", "direct_slots": 0},
                      {"session_id": "SB", "direct_slots": 0}],
        )["round_id"]
        # X1 = 10+x2, Y1 = 12+x3; each can be faster under some offsets.
        self.assertEqual(
            self.statuses(round_id),
            {"X1": "possibly_in", "Y1": "possibly_in"},
        )

    def test_unbounded_offsets_still_classify(self) -> None:
        # Gate 3 is not connected to gate 1 by any calibration, so x3 is a
        # free translation: Y1's result is unbounded in both directions and
        # can be fastest or slowest; X1's result is fixed.
        self.add_race("SA", [("X1", 1, 0, 2, 10), ("X2", 1, 0, 2, 20)])
        self.add_race("SB", [("Y1", 1, 0, 3, 12)])
        self.timing.submit_calibration("C1", 1, 2, 0, 10)  # only gates 1-2
        round_id = self.service.open_round(
            scope_id=SCOPE, calibration_version=1, replacement_slots=1,
            sessions=[{"session_id": "SA", "direct_slots": 1},
                      {"session_id": "SB", "direct_slots": 0}],
        )["round_id"]
        statuses = self.statuses(round_id)
        # X1 always direct; X2 can beat or lose the replacement race against
        # Y1 depending on the free x3; Y1 likewise.
        self.assertEqual(statuses["X1"], "definitely_in")
        self.assertEqual(statuses["X2"], "possibly_in")
        self.assertEqual(statuses["Y1"], "possibly_in")
        # The example offsets remain finite integers.
        view = self.service.status(round_id)
        for athlete in view["athletes"]:
            for example in athlete.get("examples", {}).values():
                for value in example["offsets"].values():
                    self.assertIsInstance(value, int)


class ConfirmTests(CheckinTestBase):
    def test_confirm_definitely_in_and_idempotent(self) -> None:
        round_id = self.seed_demo()
        first = self.service.confirm(round_id, "A1")
        self.assertEqual(first["status"], "confirmed")
        self.assertFalse(first["replayed"])
        arrival_id = first["arrival"]["arrival_id"]

        again = self.service.confirm(round_id, "A1")
        self.assertEqual(again["status"], "already_confirmed")
        self.assertTrue(again["replayed"])
        self.assertEqual(again["arrival"]["arrival_id"], arrival_id)

        # Exactly one arrival record exists.
        arrivals = self.service.store.list_checkin_arrivals(round_id)
        self.assertEqual(len(arrivals), 1)
        # The status query marks the arrival.
        view = self.service.status(round_id)
        a1 = next(a for a in view["athletes"] if a["athlete_id"] == "A1")
        self.assertEqual(a1["arrival"]["arrival_id"], arrival_id)

    def test_confirm_possibly_in_rejected_with_counterexample(self) -> None:
        round_id = self.seed_demo()
        with self.assertRaises(AttributionError) as ctx:
            self.service.confirm(round_id, "A2")
        self.assertEqual(ctx.exception.code, "NOT_GUARANTEED_IN")
        self.assertEqual(ctx.exception.details["status"], "possibly_in")
        counter = ctx.exception.details["counterexample"]
        out_ids = {e["athlete_id"] for e in counter["qualified"]}
        self.assertNotIn("A2", out_ids)

    def test_confirm_never_in_rejected(self) -> None:
        round_id = self.seed_demo()
        with self.assertRaises(AttributionError) as ctx:
            self.service.confirm(round_id, "B3")
        self.assertEqual(ctx.exception.code, "NOT_GUARANTEED_IN")
        self.assertEqual(ctx.exception.details["status"], "never_in")

    def test_confirm_unknown_athlete_and_round(self) -> None:
        round_id = self.seed_demo()
        with self.assertRaises(AttributionError) as ctx:
            self.service.confirm(round_id, "GHOST")
        self.assertEqual(ctx.exception.code, "ATHLETE_NOT_FOUND")
        with self.assertRaises(AttributionError) as ctx:
            self.service.confirm("NO-SUCH-ROUND", "A1")
        self.assertEqual(ctx.exception.code, "ROUND_NOT_FOUND")

    def test_confirm_withdrawn_athlete_rejected(self) -> None:
        round_id = self.seed_demo()
        self.service.withdraw(round_id, "A1")
        with self.assertRaises(AttributionError) as ctx:
            self.service.confirm(round_id, "A1")
        self.assertEqual(ctx.exception.code, "ATHLETE_WITHDRAWN")


class WithdrawTests(CheckinTestBase):
    def test_withdraw_releases_slot_and_changes_statuses(self) -> None:
        round_id = self.seed_demo()
        result = self.service.withdraw(round_id, "B2")
        self.assertEqual(result["status"], "withdrawn")
        self.assertIsNone(result["released_arrival"])
        # B2 no longer joins the rankings, so A2 surely wins the pool slot.
        self.assertEqual(self.statuses(round_id)["A2"], "definitely_in")
        self.assertEqual(self.statuses(round_id)["B2"], "withdrawn")

        # Idempotent withdrawal.
        again = self.service.withdraw(round_id, "B2")
        self.assertEqual(again["status"], "already_withdrawn")
        self.assertTrue(again["replayed"])
        withdrawals = self.service.store.list_checkin_withdrawals(round_id)
        self.assertEqual(len(withdrawals), 1)

    def test_arrived_athlete_can_withdraw_and_record_stays(self) -> None:
        round_id = self.seed_demo()
        arrival = self.service.confirm(round_id, "A1")["arrival"]
        result = self.service.withdraw(round_id, "A1")
        self.assertEqual(result["status"], "withdrawn")
        self.assertEqual(
            result["released_arrival"]["arrival_id"], arrival["arrival_id"])

        view = self.service.status(round_id)
        a1 = next(a for a in view["athletes"] if a["athlete_id"] == "A1")
        self.assertEqual(a1["status"], "withdrawn")
        # The original arrival record is still queryable.
        self.assertEqual(a1["arrival"]["arrival_id"], arrival["arrival_id"])
        self.assertIn("A1", [item["athlete_id"] for item in view["arrivals"]])
        self.assertTrue(view["arrivals"][0]["withdrawn"])
        # The freed direct slot reclassifies A2.
        self.assertEqual(self.statuses(round_id)["A2"], "definitely_in")

    def test_withdraw_unknown_athlete(self) -> None:
        round_id = self.seed_demo()
        with self.assertRaises(AttributionError) as ctx:
            self.service.withdraw(round_id, "GHOST")
        self.assertEqual(ctx.exception.code, "ATHLETE_NOT_FOUND")


class ActivateTests(CheckinTestBase):
    def test_activate_changes_classification_and_logs(self) -> None:
        round_id = self.seed_demo()
        # v3: 5 <= x3-x2 <= 10 -> A2 surely beats B2 in the pool race.
        self.timing.submit_calibration("C3", 2, 3, 5, 10)
        result = self.service.activate(round_id, 3)
        self.assertEqual(result["status"], "activated")
        self.assertEqual(result["from_calibration_version"], 2)
        self.assertEqual(
            self.statuses(round_id),
            {
                "A1": "definitely_in",
                "B1": "definitely_in",
                "A2": "definitely_in",
                "B2": "never_in",
                "B3": "never_in",
            },
        )
        view = self.service.status(round_id)
        self.assertEqual(view["calibration_version"], 3)
        self.assertEqual(view["opened_calibration_version"], 2)
        self.assertEqual(
            [(log["from_version"], log["to_version"]) for log in view["version_log"]],
            [(2, 3)],
        )
        # Re-activating the current version is a no-op.
        again = self.service.activate(round_id, 3)
        self.assertEqual(again["status"], "already_active")

    def test_activate_rejects_contradictory_version(self) -> None:
        round_id = self.seed_demo()
        self.timing.submit_calibration("C3", 3, 2, 8, 10)
        self.timing.submit_calibration("C4", 2, 3, 8, 10)  # v4 contradictory
        with self.assertRaises(AttributionError) as ctx:
            self.service.activate(round_id, 4)
        self.assertEqual(ctx.exception.code, "CALIBRATION_CONTRADICTION")
        self.assertEqual(self.service.status(round_id)["calibration_version"], 2)

    def test_activate_unknown_version(self) -> None:
        round_id = self.seed_demo()
        with self.assertRaises(AttributionError) as ctx:
            self.service.activate(round_id, 99)
        self.assertEqual(ctx.exception.code, "CALIBRATION_VERSION_NOT_FOUND")

    def test_activate_blocked_by_confirmed_arrival(self) -> None:
        round_id = self.seed_demo()
        self.service.confirm(round_id, "A1")
        self.service.confirm(round_id, "B1")
        # v3: x2 >= x3 + 5 -> B2 surely beats A2 in the pool, but arrivals are
        # A1/B1 who stay definitely-in, so the switch succeeds.
        self.timing.submit_calibration("C3", 3, 2, 5, 10)
        result = self.service.activate(round_id, 3)
        self.assertEqual(result["status"], "activated")
        self.assertEqual(sorted(result["checked_arrivals"]), ["A1", "B1"])

        # Confirm B2 (definitely-in under v3), then craft v5 that makes B2
        # only possibly-in: the switch must be rejected and v3 kept.
        self.service.confirm(round_id, "B2")
        self.timing.revoke_calibration("C3")  # v4 == v2 content
        with self.assertRaises(AttributionError) as ctx:
            self.service.activate(round_id, 4)
        self.assertEqual(ctx.exception.code, "VERSION_SWITCH_BLOCKED")
        affected = ctx.exception.details["affected_athletes"]
        self.assertEqual([a["athlete_id"] for a in affected], ["B2"])
        self.assertEqual(ctx.exception.details["kept_calibration_version"], 3)
        self.assertEqual(self.service.status(round_id)["calibration_version"], 3)

        # After B2 withdraws, the same switch goes through.
        self.service.withdraw(round_id, "B2")
        result = self.service.activate(round_id, 4)
        self.assertEqual(result["status"], "activated")
        self.assertEqual(self.service.status(round_id)["calibration_version"], 4)
        # B2's arrival record survives the withdrawal and the switch.
        b2 = next(a for a in self.service.status(round_id)["athletes"]
                  if a["athlete_id"] == "B2")
        self.assertEqual(b2["status"], "withdrawn")
        self.assertIsNotNone(b2["arrival"])


class SnapshotIsolationTests(CheckinTestBase):
    def test_later_normal_entry_does_not_change_the_round(self) -> None:
        round_id = self.seed_demo()
        before = self.service.status(round_id)
        # Ordinary re-entry of GROUP-A with completely different photos.
        self.timing.add_race(make_race("GROUP-A", [("A1", 1, 0, 2, 99),
                                                   ("A2", 1, 0, 2, 50)]))
        after = self.service.status(round_id)
        self.assertEqual(before["athletes"], after["athletes"])
        self.assertEqual(
            self.statuses(round_id),
            {
                "A1": "definitely_in",
                "B1": "definitely_in",
                "A2": "possibly_in",
                "B2": "possibly_in",
                "B3": "never_in",
            },
        )


class PersistenceTests(CheckinTestBase):
    def test_restart_continues_checkin(self) -> None:
        round_id = self.seed_demo()
        self.service.confirm(round_id, "A1")
        self.service.withdraw(round_id, "B3")

        # A brand-new service on the same directory sees everything.
        reopened = CheckinService(self.root)
        view = reopened.status(round_id)
        self.assertEqual(view["calibration_version"], 2)
        a1 = next(a for a in view["athletes"] if a["athlete_id"] == "A1")
        b3 = next(a for a in view["athletes"] if a["athlete_id"] == "B3")
        self.assertIsNotNone(a1["arrival"])
        self.assertEqual(b3["status"], "withdrawn")

        # And operations continue: confirm A2 is still rejected, B1 confirms.
        with self.assertRaises(AttributionError):
            reopened.confirm(round_id, "A2")
        result = reopened.confirm(round_id, "B1")
        self.assertEqual(result["status"], "confirmed")

        again = CheckinService(self.root)
        arrivals = [a["athlete_id"] for a in again.status(round_id)["arrivals"]]
        self.assertEqual(sorted(arrivals), ["A1", "B1"])


class ConcurrencyTests(CheckinTestBase):
    def _run_threads(self, *tasks) -> list:
        """Run callables concurrently from a common barrier; return results."""
        barrier = threading.Barrier(len(tasks))
        results: list = [None] * len(tasks)

        def worker(index: int, task) -> None:
            barrier.wait(timeout=10)
            try:
                results[index] = ("ok", task())
            except AttributionError as exc:
                results[index] = ("error", exc)

        threads = [
            threading.Thread(target=worker, args=(i, task))
            for i, task in enumerate(tasks)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive(), "worker thread hung")
        return results

    def test_concurrent_confirm_creates_single_arrival(self) -> None:
        round_id = self.seed_demo()
        services = [CheckinService(self.root) for _ in range(4)]
        results = self._run_threads(
            *[lambda svc=svc: svc.confirm(round_id, "A1") for svc in services]
        )
        self.assertTrue(all(kind == "ok" for kind, _ in results))
        arrivals = self.service.store.list_checkin_arrivals(round_id)
        self.assertEqual(len(arrivals), 1)
        # Every caller got the same single arrival record back.
        for _kind, payload in results:
            self.assertEqual(
                payload["arrival"]["arrival_id"], arrivals[0]["arrival_id"])
        self.assertEqual(
            sum(1 for _k, p in results if not p["replayed"]), 1)

    def test_concurrent_confirm_and_withdraw_is_serializable(self) -> None:
        for _ in range(5):
            self.setUp()
            round_id = self.seed_demo()
            confirm_svc, withdraw_svc = CheckinService(self.root), CheckinService(self.root)
            results = self._run_threads(
                lambda: confirm_svc.confirm(round_id, "A1"),
                lambda: withdraw_svc.withdraw(round_id, "A1"),
            )
            (confirm_kind, confirm_payload), (withdraw_kind, _) = results
            self.assertEqual(withdraw_kind, "ok")
            arrivals = self.service.store.list_checkin_arrivals(round_id)
            if confirm_kind == "ok":
                # Serial order: confirm then withdraw -> record exists, released.
                self.assertEqual(len(arrivals), 1)
                self.assertIsNotNone(confirm_payload["arrival"])
            else:
                # Serial order: withdraw then confirm -> confirm rejected.
                self.assertEqual(confirm_payload.code, "ATHLETE_WITHDRAWN")
                self.assertEqual(len(arrivals), 0)
            self.assertEqual(
                len(self.service.store.list_checkin_withdrawals(round_id)), 1)
            self.tearDown()

    def test_concurrent_confirm_and_activate_is_serializable(self) -> None:
        for _ in range(5):
            self.setUp()
            # A1 is definitely-in under v1 (x3 >= x2 keeps A2 behind) but
            # never-in under v2 (x2 >= x3+2 puts A2 ahead).
            self.add_race("GROUP-A", [("A1", 1, 0, 2, 10), ("A2", 1, 0, 3, 11)])
            self.timing.submit_calibration("C1", 1, 2, 0, 10)   # v1
            self.timing.submit_calibration("C2", 1, 3, 0, 10)   # v2
            self.timing.submit_calibration("C3", 2, 3, 0, 10)   # v3: x3 >= x2
            round_id = self.service.open_round(
                scope_id=SCOPE, calibration_version=3, replacement_slots=0,
                sessions=[{"session_id": "GROUP-A", "direct_slots": 1}],
            )["round_id"]
            self.assertEqual(self.statuses(round_id)["A1"], "definitely_in")
            self.timing.revoke_calibration("C3")                # v4
            self.timing.submit_calibration("C4", 3, 2, 2, 10)   # v5: x2 >= x3+2

            confirm_svc, activate_svc = CheckinService(self.root), CheckinService(self.root)
            results = self._run_threads(
                lambda: confirm_svc.confirm(round_id, "A1"),
                lambda: activate_svc.activate(round_id, 5),
            )
            (confirm_kind, confirm_payload), (activate_kind, activate_payload) = results
            arrivals = self.service.store.list_checkin_arrivals(round_id)
            version = self.service.status(round_id)["calibration_version"]
            if activate_kind == "ok":
                # activate committed first: A1 is never-in under v5, so the
                # confirm must have been rejected.
                self.assertEqual(confirm_kind, "error")
                self.assertEqual(confirm_payload.code, "NOT_GUARANTEED_IN")
                self.assertEqual(len(arrivals), 0)
                self.assertEqual(version, 5)
            else:
                # confirm committed first: the switch is blocked by A1's
                # arrival and the original version is kept.
                self.assertEqual(activate_kind, "error")
                self.assertEqual(activate_payload.code, "VERSION_SWITCH_BLOCKED")
                self.assertEqual(confirm_kind, "ok")
                self.assertEqual(len(arrivals), 1)
                self.assertEqual(version, 3)
            self.tearDown()


class CliTests(CheckinTestBase):
    def run_cli(self, *argv: str) -> tuple[int, str]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = cli_main(list(argv))
        return code, buffer.getvalue()

    def run_cli_json(self, *argv: str):
        code, out = self.run_cli(*argv, "--json")
        self.assertEqual(code, 0, msg=out)
        return json.loads(out)

    def test_cli_end_to_end(self) -> None:
        data = str(self.root)
        self.seed_demo()
        round_id = "CLI-ROUND"

        # open via flags
        code, out = self.run_cli(
            "checkin", "open", "--data-dir", data, "--scope", SCOPE,
            "--id", round_id, "--version", "2", "--replacement", "1",
            "--session", "GROUP-A:1", "--session", "GROUP-B:1")
        self.assertEqual(code, 0, msg=out)
        self.assertIn(round_id, out)

        # duplicate open via JSON file content -> ROUND_EXISTS (exit 2)
        payload = {
            "round_id": round_id,
            "calibration_version": 2,
            "replacement_slots": 1,
            "sessions": [
                {"session_id": "GROUP-A", "direct_slots": 1},
                {"session_id": "GROUP-B", "direct_slots": 1},
            ],
        }
        payload_file = self.root / "open.json"
        payload_file.write_text(json.dumps(payload), encoding="utf-8")
        code, out = self.run_cli(
            "checkin", "open", "--data-dir", data, "--scope", SCOPE,
            "--file", str(payload_file), "--json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["error"], "ROUND_EXISTS")

        # status (json + text)
        view = self.run_cli_json("checkin", "status", "--data-dir", data,
                                 "--round", round_id)
        self.assertEqual(view["calibration_version"], 2)
        statuses = {a["athlete_id"]: a["status"] for a in view["athletes"]}
        self.assertEqual(statuses["A2"], "possibly_in")
        self.assertIn("examples", next(a for a in view["athletes"]
                                       if a["athlete_id"] == "A2"))
        code, text = self.run_cli("checkin", "status", "--data-dir", data,
                                  "--round", round_id)
        self.assertEqual(code, 0)
        for marker in ("必定入围", "可能入围", "不能入围", "入围例", "落选例"):
            self.assertIn(marker, text)

        # confirm possibly-in -> exit 2 with NOT_GUARANTEED_IN
        code, out = self.run_cli("checkin", "confirm", "--data-dir", data,
                                 "--round", round_id, "--athlete", "A2", "--json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["error"], "NOT_GUARANTEED_IN")

        # confirm definitely-in, then repeat (idempotent)
        confirmed = self.run_cli_json("checkin", "confirm", "--data-dir", data,
                                      "--round", round_id, "--athlete", "A1")
        self.assertEqual(confirmed["status"], "confirmed")
        repeated = self.run_cli_json("checkin", "confirm", "--data-dir", data,
                                     "--round", round_id, "--athlete", "A1")
        self.assertTrue(repeated["replayed"])
        self.assertEqual(repeated["arrival"]["arrival_id"],
                         confirmed["arrival"]["arrival_id"])

        # withdraw B2 releases the pool race for A2
        self.run_cli_json("checkin", "withdraw", "--data-dir", data,
                          "--round", round_id, "--athlete", "B2")
        view = self.run_cli_json("checkin", "status", "--data-dir", data,
                                 "--round", round_id)
        statuses = {a["athlete_id"]: a["status"] for a in view["athletes"]}
        self.assertEqual(statuses["A2"], "definitely_in")
        self.assertEqual(statuses["B2"], "withdrawn")

        # activate a contradictory version -> exit 2, version kept
        self.timing.submit_calibration("C3", 3, 2, 8, 10)  # v3
        self.timing.submit_calibration("C4", 2, 3, 8, 10)  # v4 contradictory
        code, out = self.run_cli("checkin", "activate", "--data-dir", data,
                                 "--round", round_id, "--version", "4", "--json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["error"], "CALIBRATION_CONTRADICTION")

        # list rounds (the seeded round plus the CLI-opened one)
        rounds = self.run_cli_json("checkin", "list", "--data-dir", data)
        by_id = {r["round_id"]: r for r in rounds}
        self.assertIn(round_id, by_id)
        self.assertEqual(len(rounds), 2)
        self.assertEqual(by_id[round_id]["withdrawn_count"], 1)
        self.assertEqual(by_id[round_id]["arrival_count"], 1)

    def test_cli_open_with_file_and_version_override(self) -> None:
        data = str(self.root)
        self.add_race("GROUP-A", [("A1", 1, 0, 2, 10)])
        self.timing.submit_calibration("C1", 1, 2, 0, 10)  # v1
        payload_file = self.root / "open.json"
        payload_file.write_text(json.dumps({
            "round_id": "R-FILE",
            "replacement_slots": 0,
            "sessions": [{"session_id": "GROUP-A", "direct_slots": 1}],
        }), encoding="utf-8")
        opened = self.run_cli_json(
            "checkin", "open", "--data-dir", data, "--scope", SCOPE,
            "--file", str(payload_file), "--version", "1")
        self.assertEqual(opened["round_id"], "R-FILE")
        self.assertEqual(opened["calibration_version"], 1)

        # Unknown round -> exit 2 with ROUND_NOT_FOUND.
        code, out = self.run_cli("checkin", "status", "--data-dir", data,
                                 "--round", "NOPE", "--json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["error"], "ROUND_NOT_FOUND")


# ---------------------------------------------------------------------------
# Brute-force differential tests
# ---------------------------------------------------------------------------


def _snapshot_of(service: CheckinService, round_id: str) -> RoundSnapshot:
    row = service.store.get_checkin_round(round_id)
    return service._snapshot(row)


def _oracle_statuses(
    athletes: list[RoundAthlete],
    sessions: list[RoundSession],
    replacement: int,
    withdrawn: frozenset[str],
    calibrations: list[Calibration],
) -> dict[str, str]:
    """Independent oracle: enumerate every integer offset in the (bounded)
    feasible box and every tie-break permutation, and simulate directly."""
    gates = sorted(
        {1}
        | {a.start_gate for a in athletes}
        | {a.finish_gate for a in athletes}
        | {c.a for c in calibrations}
        | {c.b for c in calibrations}
    )
    system = build_calibration_system(calibrations, extra_gates=gates)
    assert system.feasible
    assert not system.unbounded_offsets, "oracle requires bounded offsets"
    ranges = []
    for gate in system.gates:
        ranges.append(range(system.lower_bounds[gate], system.upper_bounds[gate] + 1))

    snapshot = RoundSnapshot(
        round_id="ORACLE",
        scope_id="ORACLE",
        name=None,
        sessions=tuple(sessions),
        athletes=tuple(athletes),
        replacement_slots=replacement,
        calibration_version=1,
        opened_calibration_version=1,
    )
    active = [a for a in athletes if a.id not in withdrawn]
    in_possible = {a.id: False for a in active}
    out_possible = {a.id: False for a in active}

    for offsets_tuple in itertools.product(*ranges):
        offsets = dict(zip(system.gates, offsets_tuple))
        # The per-gate box is tight, but its product contains infeasible
        # combinations; only genuine interpretations may be considered.
        if any(
            not (cal.low <= offsets[cal.b] - offsets[cal.a] <= cal.high)
            for cal in calibrations
        ):
            continue
        results = {a.id: a.result_at(offsets) for a in active}
        for perm in itertools.permutations(active):
            rank = {a.id: i for i, a in enumerate(perm)}
            qualified: set[str] = set()
            pool: list[RoundAthlete] = []
            for session in sessions:
                members = [a for a in active if a.session_id == session.id]
                members.sort(key=lambda a: (results[a.id], rank[a.id]))
                for index, athlete in enumerate(members):
                    if index < session.direct_slots:
                        qualified.add(athlete.id)
                    else:
                        pool.append(athlete)
            pool.sort(key=lambda a: (results[a.id], rank[a.id]))
            for athlete in pool[:replacement]:
                qualified.add(athlete.id)
            for athlete in active:
                if athlete.id in qualified:
                    in_possible[athlete.id] = True
                else:
                    out_possible[athlete.id] = True
        if all(in_possible.values()) and all(out_possible.values()):
            break

    statuses: dict[str, str] = {}
    for athlete in athletes:
        if athlete.id in withdrawn:
            statuses[athlete.id] = "withdrawn"
        elif not out_possible[athlete.id]:
            statuses[athlete.id] = "definitely_in"
        elif not in_possible[athlete.id]:
            statuses[athlete.id] = "never_in"
        else:
            statuses[athlete.id] = "possibly_in"
    return statuses


class DifferentialTests(unittest.TestCase):
    def test_classification_matches_brute_force_random(self) -> None:
        rng = random.Random(20261204)
        for case in range(40):
            gate_pool = [1, 2, 3]
            # Connected, feasible calibrations chaining every gate to gate 1.
            calibrations: list[Calibration] = []
            for gate in gate_pool[1:]:
                low = rng.randint(-2, 1)
                high = low + rng.randint(0, 3)
                other = rng.choice([g for g in gate_pool if g < gate] or [1])
                calibrations.append(
                    Calibration(f"C{case}-{gate}", other, gate, low, high))
            system = build_calibration_system(calibrations, extra_gates=gate_pool)
            if not system.feasible or system.unbounded_offsets:
                continue

            session_count = rng.randint(1, 3)
            sessions = [
                RoundSession(f"S{s}", rng.randint(0, 2)) for s in range(session_count)
            ]
            athlete_count = rng.randint(2, 5)
            athletes = []
            for i in range(athlete_count):
                session = sessions[i % session_count]
                start_gate = 1
                finish_gate = rng.choice(gate_pool[1:])
                athletes.append(
                    RoundAthlete(
                        id=f"E{i}",
                        session_id=session.id,
                        name=None,
                        start_gate=start_gate,
                        start_time=0,
                        finish_gate=finish_gate,
                        finish_time=rng.randint(8, 13),  # small range forces ties
                    )
                )
            replacement = rng.randint(0, 2)
            withdrawn = frozenset(
                a.id for a in athletes if rng.random() < 0.15
            )
            snapshot = RoundSnapshot(
                round_id=f"RAND{case}",
                scope_id="T",
                name=None,
                sessions=tuple(sessions),
                athletes=tuple(athletes),
                replacement_slots=replacement,
                calibration_version=1,
                opened_calibration_version=1,
            )
            engine = QualificationEngine(snapshot, calibrations)
            mine = {
                a.id: ("withdrawn" if a.id in withdrawn
                       else engine.classify_athlete(withdrawn, a.id)["status"])
                for a in athletes
            }
            oracle = _oracle_statuses(
                athletes, sessions, replacement, withdrawn, calibrations)
            self.assertEqual(
                mine, oracle,
                f"case {case}: sessions={[(s.id, s.direct_slots) for s in sessions]} "
                f"replacement={replacement} withdrawn={sorted(withdrawn)} "
                f"calibrations={[c.to_dict() for c in calibrations]} "
                f"athletes={[a.to_dict() for a in athletes]}",
            )

            # Every reported example must be a genuine witness.
            for athlete in athletes:
                if athlete.id in withdrawn:
                    continue
                result = engine.classify_athlete(withdrawn, athlete.id)
                if result["status"] != "possibly_in":
                    continue
                for kind, expect_in in (("in", True), ("out", False)):
                    example = result["examples"][kind]
                    offsets = {int(g): v for g, v in example["offsets"].items()}
                    self.assertEqual(offsets[1], 0)
                    for cal in calibrations:
                        self.assertLessEqual(
                            offsets[cal.b] - offsets[cal.a], cal.high,
                            f"case {case} {kind}-example violates {cal.id}")
                        self.assertGreaterEqual(
                            offsets[cal.b] - offsets[cal.a], cal.low,
                            f"case {case} {kind}-example violates {cal.id}")
                    roster_ids = {e["athlete_id"] for e in example["qualified"]}
                    self.assertEqual(
                        athlete.id in roster_ids, expect_in,
                        f"case {case} {athlete.id} {kind}-example membership")


if __name__ == "__main__":
    unittest.main(verbosity=2)
