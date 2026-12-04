"""Tests for the final schedule arrangement (决赛赛程安排) feature.

Covers validation envelopes, source-seat filling, the exact joint
coach-conflict engine (including the "different interpretations" subtlety),
plan search, publish/replace persistence, the withdraw/activate protection
hooks, concurrency serializability, the CLI and randomized differential
checks against a brute-force offset-box x tie-permutation oracle.
"""

from __future__ import annotations

import io
import itertools
import json
import math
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
)
from rinkpodium.cli import main as cli_main  # noqa: E402
from rinkpodium.model import Athlete, Calibration, Photo, Race  # noqa: E402
from rinkpodium.schedule import (  # noqa: E402
    MAX_CANDIDATES_PER_FINAL,
    MAX_FINALS,
    MAX_SEATS,
    ScheduleCoachConflict,
    ScheduleService,
    SlotChoice,
    configured_seats,
    fill_seats,
    intervals_overlap,
    normalize_arrangement,
    pair_risk_witness,
    solve_plan,
)
from rinkpodium.service import TimingService  # noqa: E402
from rinkpodium.solver import build_calibration_system  # noqa: E402

SCOPE = "SCHED-TEST"


def make_race(race_id: str, athletes: list[tuple]) -> Race:
    """athletes: (id, start_gate, start_time, finish_gate, finish_time)."""
    return Race(
        race_id,
        tuple(Athlete(aid, Photo(sg, st), Photo(fg, ft))
              for aid, sg, st, fg, ft in athletes),
    )


def arrangement_payload(
    round_id: str,
    coaches: dict[str, str | None],
    finals: list[dict],
    *,
    name: str | None = "测试赛程",
) -> dict:
    return {"round_id": round_id, "name": name, "coaches": coaches, "finals": finals}


class ScheduleTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.timing = TimingService(self.root, scope_id=SCOPE)
        self.checkin = CheckinService(self.root)
        self.sched = ScheduleService(self.root)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def add_race(self, race_id: str, athletes: list[tuple]) -> None:
        self.timing.add_race(make_race(race_id, athletes))

    def open_round(self, *, replacement: int = 0, sessions=None, version: int = 1,
                   round_id: str = "R1") -> str:
        if sessions is None:
            sessions = [{"session_id": "PA", "direct_slots": 1}]
        return self.checkin.open_round(
            scope_id=SCOPE, round_id=round_id, calibration_version=version,
            replacement_slots=replacement, sessions=sessions)["round_id"]

    def snapshot(self, round_id: str = "R1"):
        row = self.checkin.store.get_checkin_round(round_id)
        return self.checkin._snapshot(row)

    def engine(self, round_id: str = "R1", version: int | None = None):
        row = self.checkin.store.get_checkin_round(round_id)
        snapshot = self.checkin._snapshot(row)
        number = row["calibration_version"] if version is None else version
        ver = self.timing.store.get_version(number, SCOPE)
        return QualificationEngine(snapshot, ver.active_calibrations), snapshot, ver

    def register(self, payload: dict, round_id: str = "R1") -> ScheduleService:
        return self.sched.register_arrangement(round_id, payload)

    def run_cli(self, *argv: str) -> tuple[int, str]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = cli_main(list(argv))
        return code, buffer.getvalue()

    def run_cli_json(self, *argv: str):
        code, out = self.run_cli(*argv, "--json")
        self.assertEqual(code, 0, msg=out)
        return json.loads(out)

    def run_cli_error_json(self, *argv: str) -> tuple[int, dict]:
        code, out = self.run_cli(*argv, "--json")
        self.assertEqual(code, 2, msg=out)
        return code, json.loads(out)


# ---------------------------------------------------------------------------
# Validation and envelope tests
# ---------------------------------------------------------------------------


class ValidationTests(ScheduleTestBase):
    def _simple_round(self):
        self.add_race("PA", [("A1", 1, 0, 2, 10), ("A2", 1, 0, 2, 11)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)  # v1
        return self.open_round()

    def test_configured_seat_ids(self):
        self.add_race("PA", [("A1", 1, 0, 2, 10)])
        self.add_race("PB", [("B1", 1, 0, 3, 10), ("B2", 1, 0, 3, 12)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        rid = self.open_round(replacement=2, sessions=[
            {"session_id": "PA", "direct_slots": 2},
            {"session_id": "PB", "direct_slots": 1}])
        snap = self.snapshot(rid)
        ids = [r.seat_id for r in configured_seats(snap)]
        self.assertEqual(ids, [
            "direct:PA:1", "direct:PA:2", "direct:PB:1",
            "replacement:1", "replacement:2"])

    def test_register_happy_path_and_fingerprint(self):
        self.add_race("PA", [("A1", 1, 0, 2, 10), ("A2", 1, 0, 2, 11)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)  # v1
        self.open_round(sessions=[{"session_id": "PA", "direct_slots": 2}])
        payload = arrangement_payload("R1", {"A1": "C1", "A2": None}, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}]},
            {"id": "F2", "duration": 20, "seats": ["direct:PA:2"],
             "candidates": [{"track": "T2", "start": 5}, {"track": "T1", "start": 30}]}])
        result = self.register(payload)
        self.assertEqual(result["status"], "registered")
        self.assertEqual(result["seat_count"], 2)
        self.assertEqual(result["configured_seat_count"], 2)
        self.assertEqual(result["candidate_counts"], {"F1": 1, "F2": 2})
        # Persisted and reloadable.
        loaded = self.sched.get_arrangement("R1")
        self.assertEqual([f.id for f in loaded.finals], ["F1", "F2"])
        self.assertEqual(loaded.coaches["A1"], "C1")
        self.assertIsNone(loaded.coaches["A2"])

    def test_coaches_must_cover_every_athlete(self):
        self._simple_round()
        payload = arrangement_payload("R1", {"A1": "C1"}, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1", "direct:PA:2"],
             "candidates": [{"track": "T1", "start": 0}]}])
        with self.assertRaises(AttributionError) as ctx:
            self.register(payload)
        self.assertEqual(ctx.exception.code, "SCHEDULE_INVALID")
        self.assertIn("A2", ctx.exception.details["missing_athlete_ids"])

    def test_coach_unknown_athlete_rejected(self):
        self._simple_round()
        payload = arrangement_payload("R1", {"A1": "C1", "A2": "C2", "GHOST": "C9"}, [
            {"id": "F1", "duration": 10,
             "seats": ["direct:PA:1", "direct:PA:2"],
             "candidates": [{"track": "T1", "start": 0}]}])
        with self.assertRaises(AttributionError) as ctx:
            self.register(payload)
        self.assertEqual(ctx.exception.code, "SCHEDULE_INVALID")

    def test_seats_must_partition_all_configured(self):
        self._simple_round()  # PA direct 1 only -> one configured seat
        base_coaches = {"A1": "C1", "A2": "C2"}
        # Missing the configured seat entirely.
        payload = arrangement_payload("R1", base_coaches, [
            {"id": "F1", "duration": 10, "seats": [],
             "candidates": [{"track": "T1", "start": 0}]}])
        with self.assertRaises(AttributionError) as ctx:
            self.register(payload)
        self.assertEqual(ctx.exception.code, "SCHEDULE_SEAT_INVALID")
        self.assertEqual(ctx.exception.details["missing_seat_ids"], ["direct:PA:1"])

        # Unknown seat reference.
        payload = arrangement_payload("R1", base_coaches, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:9"],
             "candidates": [{"track": "T1", "start": 0}]}])
        with self.assertRaises(AttributionError) as ctx:
            self.register(payload)
        self.assertEqual(ctx.exception.code, "SCHEDULE_SEAT_INVALID")

        # Duplicate assignment across finals.
        payload = arrangement_payload("R1", base_coaches, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}]},
            {"id": "F2", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T2", "start": 0}]}])
        with self.assertRaises(AttributionError) as ctx:
            self.register(payload)
        self.assertEqual(ctx.exception.code, "SCHEDULE_SEAT_INVALID")
        self.assertIn("both final", ctx.exception.message)

    def test_limit_twelve_seats_eight_finals_eight_slots(self):
        # (a) Round configures 13 seats -> envelope rejection before parsing
        #     the finals' seat partition.
        self.add_race("PA", [("A1", 1, 0, 2, 10)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        rid_seats = self.open_round(
            round_id="R-SEATS", sessions=[{"session_id": "PA", "direct_slots": 13}])
        payload = arrangement_payload(
            rid_seats, {"A1": None}, [
                {"id": "F1", "duration": 10,
                 "seats": [f"direct:PA:{i}" for i in range(1, 14)],
                 "candidates": [{"track": "T1", "start": 0}]}])
        with self.assertRaises(AttributionError) as ctx:
            self.sched.register_arrangement(rid_seats, payload)
        self.assertEqual(ctx.exception.code, "SCHEDULE_LIMIT")
        self.assertEqual(ctx.exception.details["limit"], MAX_SEATS)

        # (b) Nine finals on a valid two-seat round -> final count limit.
        self.add_race("PB", [("B1", 1, 0, 3, 10)])
        self.timing.submit_calibration("C2", 1, 3, 0, 5)  # v2
        rid_fin = self.open_round(
            round_id="R-FIN", version=2, sessions=[
                {"session_id": "PA", "direct_slots": 1},
                {"session_id": "PB", "direct_slots": 1}])
        coaches2 = {"A1": None, "B1": None}
        finals = [
            {"id": f"F{i}", "duration": 10,
             "seats": (["direct:PA:1"] if i == 0
                       else ["direct:PB:1"] if i == 1 else []),
             "candidates": [{"track": "T1", "start": 0}]}
            for i in range(9)]
        with self.assertRaises(AttributionError) as ctx:
            self.sched.register_arrangement(
                rid_fin, arrangement_payload(rid_fin, coaches2, finals))
        self.assertEqual(ctx.exception.code, "SCHEDULE_LIMIT")
        self.assertEqual(ctx.exception.details["limit"], MAX_FINALS)

        # (c) Nine candidate slots on a valid one-seat round -> slot limit.
        rid_slot = self.open_round(
            round_id="R-SLOT", sessions=[{"session_id": "PA", "direct_slots": 1}])
        payload = arrangement_payload("R-SLOT", {"A1": None}, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": f"T{i}", "start": i} for i in range(9)]}])
        with self.assertRaises(AttributionError) as ctx:
            self.sched.register_arrangement("R-SLOT", payload)
        self.assertEqual(ctx.exception.code, "SCHEDULE_LIMIT")
        self.assertEqual(ctx.exception.details["limit"], MAX_CANDIDATES_PER_FINAL)

    def test_slot_and_duration_validation(self):
        self._simple_round()  # PA direct 1, athletes A1/A2
        one_seat = ["direct:PA:1"]
        with self.assertRaises(AttributionError) as ctx:
            self.register(arrangement_payload("R1", {"A1": None, "A2": None}, [
                {"id": "F1", "duration": 0, "seats": one_seat,
                 "candidates": [{"track": "T1", "start": 0}]}]))
        self.assertEqual(ctx.exception.code, "SCHEDULE_INVALID")
        with self.assertRaises(AttributionError) as ctx:
            self.register(arrangement_payload("R1", {"A1": None, "A2": None}, [
                {"id": "F1", "duration": 10, "seats": one_seat,
                 "candidates": [{"track": "T1", "start": -1}]}]))
        self.assertEqual(ctx.exception.code, "SCHEDULE_CANDIDATE_INVALID")
        with self.assertRaises(AttributionError) as ctx:
            self.register(arrangement_payload("R1", {"A1": None, "A2": None}, [
                {"id": "F1", "duration": 10, "seats": one_seat,
                 "candidates": []}]))
        self.assertEqual(ctx.exception.code, "SCHEDULE_CANDIDATE_INVALID")
        with self.assertRaises(AttributionError) as ctx:
            self.register(arrangement_payload("R1", {"A1": None, "A2": None}, [
                {"id": "F1", "duration": "abc", "seats": one_seat,
                 "candidates": [{"track": "T1", "start": 0}]}]))
        self.assertEqual(ctx.exception.code, "SCHEDULE_INVALID")

    def test_register_unknown_round(self):
        with self.assertRaises(AttributionError) as ctx:
            self.sched.register_arrangement("NOPE", arrangement_payload("NOPE", {}, []))
        self.assertEqual(ctx.exception.code, "ROUND_NOT_FOUND")

    def test_preview_without_registration(self):
        self._simple_round()
        with self.assertRaises(AttributionError) as ctx:
            self.sched.preview("R1")
        self.assertEqual(ctx.exception.code, "SCHEDULE_NOT_REGISTERED")


# ---------------------------------------------------------------------------
# Seat filling unit tests
# ---------------------------------------------------------------------------


class FillTests(ScheduleTestBase):
    def _round(self):
        # PA: X1/X2 tied expressions on gate 2 (identical), direct 1.
        self.add_race("PA", [("X1", 1, 0, 2, 10), ("X2", 1, 0, 2, 10)])
        # PB: Y1 fast fixed, Y2 slow; replacement pool across sessions.
        self.add_race("PB", [("Y1", 1, 0, 3, 10), ("Y2", 1, 0, 3, 20)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        self.timing.submit_calibration("C2", 1, 3, 0, 5)
        return self.open_round(replacement=1, sessions=[
            {"session_id": "PA", "direct_slots": 1},
            {"session_id": "PB", "direct_slots": 1}])

    def test_direct_seat_follows_tie_order_and_replacement_pool(self):
        rid = self._round()
        snap = self.snapshot(rid)
        owner = {"direct:PA:1": "F1", "direct:PB:1": "F2", "replacement:1": "F3"}
        offsets = {1: 0, 2: 3, 3: 0}
        # Tie order favours X2 over X1 in the tied PA group.
        outcome = fill_seats(snap, frozenset(), offsets,
                             ["Y1", "X2", "X1", "Y2"], owner)
        self.assertEqual(outcome.occupancy["direct:PA:1"], "X2")
        self.assertEqual(outcome.occupancy["direct:PB:1"], "Y1")
        # Pool = X1 (PA non-direct) and Y2 (PB non-direct); X1 result 13,
        # Y2 result 20 -> X1 takes replacement:1.
        self.assertEqual(outcome.occupancy["replacement:1"], "X1")
        by_seat = {e["seat_id"]: e for e in outcome.entries}
        self.assertEqual(by_seat["replacement:1"]["channel"], "replacement")
        self.assertEqual(by_seat["direct:PA:1"]["final_id"], "F1")

        # Friendly opposite tie order puts X1 in the direct seat.
        outcome2 = fill_seats(snap, frozenset(), offsets,
                              ["X1", "X2", "Y1", "Y2"], owner)
        self.assertEqual(outcome2.occupancy["direct:PA:1"], "X1")
        # X2 now enters the pool and is faster than Y2 -> replacement -> X2.
        self.assertEqual(outcome2.occupancy["replacement:1"], "X2")

    def test_unfilled_seats_stay_empty_but_others_fill(self):
        # One athlete, one direct slot + one replacement slot configured; the
        # replacement seat can never be filled (no pool members).
        self.add_race("SA", [("Z1", 1, 0, 2, 10)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        rid = self.open_round(round_id="R2", replacement=1,
                              sessions=[{"session_id": "SA", "direct_slots": 1}])
        snap = self.snapshot(rid)
        outcome = fill_seats(snap, frozenset(), {1: 0, 2: 0}, ["Z1"])
        self.assertEqual(outcome.occupancy["direct:SA:1"], "Z1")
        self.assertIsNone(outcome.occupancy["replacement:1"])

    def test_withdrawn_athlete_skips_ranking_and_releases_seat(self):
        rid = self._round()
        snap = self.snapshot(rid)
        # Withdraw Y1 (PB direct favourite): Y2 now fills direct:PB:1;
        # the pool then contains X1/X2 and Y2 is direct, so replacement is X.
        outcome = fill_seats(snap, frozenset({"Y1"}), {1: 0, 2: 0, 3: 0},
                             ["X1", "X2", "Y2"])
        self.assertEqual(outcome.occupancy["direct:PB:1"], "Y2")
        self.assertIn(outcome.occupancy["replacement:1"], {"X1", "X2"})
        self.assertNotIn("Y1", outcome.results)


# ---------------------------------------------------------------------------
# Semantics: coach conflicts under uncertainty
# ---------------------------------------------------------------------------


class SemanticsTests(ScheduleTestBase):
    def _fixed_shared_coach_round(self):
        """Both direct seats are always the same coach LIN (overlap unsafe)."""
        self.add_race("PA", [("A1", 1, 0, 2, 10), ("A2", 1, 0, 2, 20)])
        self.add_race("PB", [("B1", 1, 0, 3, 10), ("B2", 1, 0, 3, 15)])
        self.timing.submit_calibration("C1", 1, 2, 0, 10)  # v1
        self.timing.submit_calibration("C2", 1, 3, 0, 10)  # v2
        rid = self.open_round(version=2, sessions=[
            {"session_id": "PA", "direct_slots": 1},
            {"session_id": "PB", "direct_slots": 1}])
        coaches = {"A1": "LIN", "A2": "WANG", "B1": "LIN", "B2": "ZHAO"}
        return rid, coaches

    def test_fixed_shared_coach_forces_time_separation(self):
        rid, coaches = self._fixed_shared_coach_round()
        payload = arrangement_payload(rid, coaches, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}]},
            {"id": "F2", "duration": 10, "seats": ["direct:PB:1"],
             "candidates": [{"track": "T2", "start": 0},
                            {"track": "T2", "start": 10}]}])
        self.register(payload, rid)
        view = self.sched.preview(rid)
        self.assertEqual(view["status"], "PLAN_FOUND")
        # DFS takes the disjoint back-to-back choice for F2.
        self.assertEqual(view["selection"], {
            "F1": {"track": "T1", "start": 0},
            "F2": {"track": "T2", "start": 10}})
        self.assertEqual(view["coach_risk_pairs"][0]["coach_id"], "LIN")
        # Publishing the overlapping choice on different tracks is rejected
        # with a full interpretation witness.
        with self.assertRaises(ScheduleCoachConflict) as ctx:
            self.sched.publish(rid, {"F1": {"track": "T1", "start": 0},
                                     "F2": {"track": "T2", "start": 0}})
        details = ctx.exception.details
        self.assertEqual({details["session_a"]["final_id"],
                          details["session_b"]["final_id"]}, {"F1", "F2"})
        self.assertEqual(details["coach_id"], "LIN")
        self.assertIn("1", details["interpretation"]["offsets"])
        seat_map = {r["seat_id"]: r for r in details["seat_results"]}
        self.assertEqual(seat_map["direct:PA:1"]["athlete_id"], "A1")
        self.assertEqual(seat_map["direct:PB:1"]["athlete_id"], "B1")
        # Nothing was published: no current publication.
        self.assertIsNone(self.sched.store.get_schedule_publication(rid))

    def test_no_solution_when_all_candidate_slots_overlap_risky_pair(self):
        rid, coaches = self._fixed_shared_coach_round()
        payload = arrangement_payload(rid, coaches, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}]},
            {"id": "F2", "duration": 10, "seats": ["direct:PB:1"],
             "candidates": [{"track": "T2", "start": 0}]}])
        self.register(payload, rid)
        view = self.sched.preview(rid)
        self.assertEqual(view["status"], "NO_USABLE_PLAN")
        self.assertEqual(view["reason_code"], "NO_USABLE_PLAN")
        self.assertTrue(view["coach_risk_pairs"])

    def test_same_coach_within_one_final_is_allowed(self):
        # F1 owns BOTH PA direct seats; both athletes share LIN. F2's PB seat
        # is WANG. A coach may supervise several athletes in one session.
        self.add_race("PA", [("A1", 1, 0, 2, 10), ("A2", 1, 0, 2, 11)])
        self.add_race("PB", [("B1", 1, 0, 3, 10)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        self.timing.submit_calibration("C2", 1, 3, 0, 5)
        rid = self.open_round(version=2, sessions=[
            {"session_id": "PA", "direct_slots": 2},
            {"session_id": "PB", "direct_slots": 1}])
        payload = arrangement_payload(rid, {
            "A1": "LIN", "A2": "LIN", "B1": "WANG"}, [
            {"id": "F1", "duration": 10,
             "seats": ["direct:PA:1", "direct:PA:2"],
             "candidates": [{"track": "T1", "start": 0}]},
            {"id": "F2", "duration": 10, "seats": ["direct:PB:1"],
             "candidates": [{"track": "T2", "start": 0}]}])
        self.register(payload, rid)
        view = self.sched.preview(rid)
        self.assertEqual(view["status"], "PLAN_FOUND", msg=json.dumps(view, ensure_ascii=False))
        self.assertEqual(view["coach_risk_pairs"], [])
        pub = self.sched.publish(rid, {"F1": {"track": "T1", "start": 0},
                                        "F2": {"track": "T2", "start": 0}})
        self.assertEqual(pub["status"], "published")

    def test_different_interpretations_do_not_jointly_conflict(self):
        """The headline subtlety: C appears in F1 under x2=0 and in F2 under
        x2>=1, but never in both seats in the SAME interpretation."""
        self.add_race("PA", [("A1", 1, 0, 2, 10),      # A1 = 10 + x2 (coach C)
                             ("A2", 2, 0, 1, 11)])      # A2 = 11 - x2 (coach D)
        self.add_race("PB", [("B1", 2, 0, 1, 11),      # B1 = 11 - x2 (coach C)
                             ("B2", 1, 0, 2, 10)])      # B2 = 10 + x2 (coach E)
        self.timing.submit_calibration("C1", 1, 2, 0, 10)  # v1: 0 <= x2 <= 10
        rid = self.open_round(sessions=[
            {"session_id": "PA", "direct_slots": 1},
            {"session_id": "PB", "direct_slots": 1}])
        coaches = {"A1": "C", "A2": "D", "B1": "C", "B2": "E"}
        payload = arrangement_payload(rid, coaches, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}]},
            {"id": "F2", "duration": 10, "seats": ["direct:PB:1"],
             "candidates": [{"track": "T2", "start": 0}]}])
        self.register(payload, rid)
        engine, snapshot, _ver = self.engine(rid)
        arrangement = self.sched.get_arrangement(rid)
        self.assertIsNone(pair_risk_witness(
            arrangement, "F1", "F2", snapshot, frozenset(), engine))
        # The overlapping-on-different-tracks schedule is therefore publishable.
        view = self.sched.preview(rid)
        self.assertEqual(view["status"], "PLAN_FOUND")
        pub = self.sched.publish(rid, {"F1": {"track": "T1", "start": 0},
                                        "F2": {"track": "T2", "start": 0}})
        self.assertEqual(pub["status"], "published")
        self.assertTrue(pub["schedule"][0]["track"] == "T1")

    def test_track_overlap_is_hard_constraint_even_without_coach_risk(self):
        self.add_race("PA", [("A1", 1, 0, 2, 10)])
        self.add_race("PB", [("B1", 1, 0, 3, 10)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        self.timing.submit_calibration("C2", 1, 3, 0, 5)
        rid = self.open_round(version=2, sessions=[
            {"session_id": "PA", "direct_slots": 1},
            {"session_id": "PB", "direct_slots": 1}])
        payload = arrangement_payload(rid, {"A1": None, "B1": None}, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}]},
            {"id": "F2", "duration": 10, "seats": ["direct:PB:1"],
             "candidates": [{"track": "T1", "start": 0},
                            {"track": "T2", "start": 0}]}])
        self.register(payload, rid)
        view = self.sched.preview(rid)
        # DFS picks F2's T2 candidate (same-track T1@0 would overlap).
        self.assertEqual(view["selection"]["F2"], {"track": "T2", "start": 0})
        # Explicit same-track overlap publish -> SCHEDULE_TRACK_OVERLAP.
        with self.assertRaises(AttributionError) as ctx:
            self.sched.publish(rid, {"F1": {"track": "T1", "start": 0},
                                     "F2": {"track": "T1", "start": 0}})
        self.assertEqual(ctx.exception.code, "SCHEDULE_TRACK_OVERLAP")
        self.assertIsNone(self.sched.store.get_schedule_publication(rid))

    def test_back_to_back_same_track_allowed(self):
        self.add_race("PA", [("A1", 1, 0, 2, 10)])
        self.add_race("PB", [("B1", 1, 0, 3, 10)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        self.timing.submit_calibration("C2", 1, 3, 0, 5)
        rid = self.open_round(version=2, sessions=[
            {"session_id": "PA", "direct_slots": 1},
            {"session_id": "PB", "direct_slots": 1}])
        payload = arrangement_payload(rid, {"A1": "C", "B1": "C"}, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}]},
            {"id": "F2", "duration": 10, "seats": ["direct:PB:1"],
             "candidates": [{"track": "T1", "start": 10}]}])
        self.register(payload, rid)
        pub = self.sched.publish(rid, {"F1": {"track": "T1", "start": 0},
                                        "F2": {"track": "T1", "start": 10}})
        self.assertEqual(pub["status"], "published")
        self.assertEqual([r["end"] for r in pub["schedule"]], [10, 20])

    def test_chosen_slot_must_be_registered_candidate(self):
        self.add_race("PA", [("A1", 1, 0, 2, 10)])
        self.timing.submit_calibration("C1", 1, 2, 0, 5)
        rid = self.open_round()
        self.register(arrangement_payload(rid, {"A1": None}, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}]}]), rid)
        with self.assertRaises(AttributionError) as ctx:
            self.sched.publish(rid, {"F1": {"track": "T9", "start": 0}})
        self.assertEqual(ctx.exception.code, "SCHEDULE_PLAN_INVALID")
        with self.assertRaises(AttributionError) as ctx:
            self.sched.publish(rid, {})
        self.assertEqual(ctx.exception.code, "SCHEDULE_PLAN_INVALID")


# ---------------------------------------------------------------------------
# Service flow, persistence and replacement
# ---------------------------------------------------------------------------


class ServiceFlowTests(ScheduleTestBase):
    def _seed(self):
        self.add_race("PA", [("A1", 1, 0, 2, 10), ("A2", 1, 0, 2, 20)])
        self.add_race("PB", [("B1", 1, 0, 3, 10), ("B2", 1, 0, 3, 13)])
        self.timing.submit_calibration("C1", 1, 2, 0, 10)
        self.timing.submit_calibration("C2", 1, 3, 0, 10)
        rid = self.open_round(version=2, sessions=[
            {"session_id": "PA", "direct_slots": 1},
            {"session_id": "PB", "direct_slots": 1}])
        payload = arrangement_payload(rid, {
            "A1": "LIN", "A2": "WANG", "B1": "WANG", "B2": "LIN"}, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}]},
            {"id": "F2", "duration": 10, "seats": ["direct:PB:1"],
             "candidates": [{"track": "T2", "start": 0},
                            {"track": "T2", "start": 10}]}])
        self.sched.register_arrangement(rid, payload)
        return rid, payload

    def test_preview_publish_show_restart_and_replay(self):
        rid, _payload = self._seed()
        view = self.sched.preview(rid)
        self.assertEqual(view["status"], "PLAN_FOUND")
        plan = view["publish_plan"]
        self.assertEqual(plan["round_id"], rid)

        pub = self.sched.publish(rid, plan["selection"])
        self.assertEqual(pub["status"], "published")
        pub_id = pub["publication_id"]
        self.assertEqual(pub["calibration_version"], 2)

        # Identical re-publish is idempotent and returns the same record.
        again = self.sched.publish(rid, plan["selection"])
        self.assertTrue(again["replayed"])
        self.assertEqual(again["publication_id"], pub_id)
        self.assertEqual(len(self.sched.store.list_schedule_publications(rid)), 1)

        # A new selection replaces the current publication and keeps history.
        replaced = self.sched.publish(rid, {"F1": {"track": "T1", "start": 0},
                                            "F2": {"track": "T2", "start": 10}})
        self.assertFalse(replaced["replayed"])
        self.assertNotEqual(replaced["publication_id"], pub_id)
        history = self.sched.store.list_schedule_publications(rid)
        self.assertEqual(len(history), 2)
        self.assertEqual(history[-1]["publication_id"], replaced["publication_id"])

        # Restart: a brand-new service on the same directory queries the
        # published schedule and re-runs the protection check.
        restarted = ScheduleService(self.root)
        show = restarted.show(rid)
        self.assertEqual(show["publication_id"], replaced["publication_id"])
        self.assertTrue(show["current_check"]["compatible"])
        self.assertEqual([r["final_id"] for r in show["schedule"]], ["F1", "F2"])
        self.assertEqual([(r["track"], r["start"], r["end"]) for r in show["schedule"]],
                         [("T1", 0, 10), ("T2", 10, 20)])

    def test_failed_republish_keeps_previous_publication(self):
        rid, _ = self._seed()
        good = {"F1": {"track": "T1", "start": 0}, "F2": {"track": "T2", "start": 10}}
        first = self.sched.publish(rid, good)
        # Overlapping risky choice (F2@0 on T2 overlaps F1@0 on T1 and the
        # pair is coach-clean at W0 in this seed? Actually at W0 F2=B1 WANG,
        # F1=A1 LIN -> clean; use the coach-conflicting choice after a
        # withdrawal instead. Here just assert invalid plan keeps first.
        with self.assertRaises(AttributionError):
            self.sched.publish(rid, {"F1": {"track": "T1", "start": 0},
                                     "F2": {"track": "T2", "start": 99}})
        current = self.sched.show(rid)
        self.assertEqual(current["publication_id"], first["publication_id"])
        self.assertEqual(current["selection"]["F2"]["start"], 10)

    def test_list_command_data(self):
        rid, _ = self._seed()
        self.sched.publish(rid, {"F1": {"track": "T1", "start": 0},
                                 "F2": {"track": "T2", "start": 10}})
        arr_rows = self.sched.list_arrangements()
        pub_rows = self.sched.list_publications()
        self.assertEqual([a["round_id"] for a in arr_rows], [rid])
        self.assertEqual(len(pub_rows), 1)


# ---------------------------------------------------------------------------
# Post-publication protection hooks in withdraw / activate
# ---------------------------------------------------------------------------


class GuardTests(ScheduleTestBase):
    def _withdraw_setup(self):
        """W0 overlapping plan is coach-clean; withdrawing B1 promotes B2
        (LIN) into F2's seat, clashing with F1's fixed A1 (LIN)."""
        self.add_race("PA", [("A1", 1, 0, 2, 10), ("A2", 1, 0, 2, 20)])
        self.add_race("PB", [("B1", 1, 0, 3, 10), ("B2", 1, 0, 3, 13)])
        self.timing.submit_calibration("C1", 1, 2, 0, 10)
        self.timing.submit_calibration("C2", 1, 3, 0, 10)
        rid = self.open_round(version=2, sessions=[
            {"session_id": "PA", "direct_slots": 1},
            {"session_id": "PB", "direct_slots": 1}])
        payload = arrangement_payload(rid, {
            "A1": "LIN", "A2": "WANG", "B1": "WANG", "B2": "LIN"}, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}]},
            {"id": "F2", "duration": 10, "seats": ["direct:PB:1"],
             "candidates": [{"track": "T2", "start": 0},
                            {"track": "T2", "start": 10}]}])
        self.sched.register_arrangement(rid, payload)
        self.sched.publish(rid, {"F1": {"track": "T1", "start": 0},
                                  "F2": {"track": "T2", "start": 0}})
        return rid

    def test_withdraw_creating_conflict_is_rejected_and_rolled_back(self):
        rid = self._withdraw_setup()
        with self.assertRaises(ScheduleCoachConflict) as ctx:
            self.checkin.withdraw(rid, "B1")
        details = ctx.exception.details
        self.assertEqual(details["coach_id"], "LIN")
        self.assertEqual(details["session_a"]["final_id"], "F1")
        self.assertEqual(details["session_b"]["final_id"], "F2")
        # The witness carries concrete integer offsets and seat results.
        offsets = details["interpretation"]["offsets"]
        self.assertEqual(offsets["1"], 0)
        for cal in self.timing.store.list_calibrations(SCOPE, active_only=True):
            self.assertLessEqual(offsets[str(cal.b)] if str(cal.b) in offsets
                                 else offsets[cal.b], cal.high)
        seat_map = {r["seat_id"]: r for r in details["seat_results"]}
        self.assertEqual(seat_map["direct:PA:1"]["athlete_id"], "A1")
        self.assertEqual(seat_map["direct:PA:1"]["coach_id"], "LIN")
        self.assertEqual(seat_map["direct:PB:1"]["athlete_id"], "B2")
        self.assertEqual(seat_map["direct:PB:1"]["coach_id"], "LIN")
        # The withdrawal was rolled back: no withdrawal row, B1 still active.
        self.assertEqual(self.checkin.store.list_checkin_withdrawals(rid), [])
        status = self.checkin.status(rid)
        b1 = next(a for a in status["athletes"] if a["athlete_id"] == "B1")
        self.assertEqual(b1["status"], "definitely_in")
        # The published schedule is untouched and still compatible with the
        # unchanged current facts (the conflict existed only prospectively).
        show = self.sched.show(rid)
        self.assertEqual(show["selection"]["F2"]["start"], 0)
        self.assertTrue(show["current_check"]["compatible"])

    def test_withdraw_unrelated_athlete_still_succeeds(self):
        rid = self._withdraw_setup()
        # A2 is the slow PA non-direct athlete; withdrawing them cannot change
        # F1's seat (A1 stays the PA direct winner).
        result = self.checkin.withdraw(rid, "A2")
        self.assertEqual(result["status"], "withdrawn")
        self.assertTrue(self.sched.show(rid)["current_check"]["compatible"])

    def test_switch_slots_then_withdraw_retry_succeeds(self):
        rid = self._withdraw_setup()
        with self.assertRaises(ScheduleCoachConflict):
            self.checkin.withdraw(rid, "B1")
        # Referee moves F2 to [10,20), disjoint from F1's [0,10).
        self.sched.publish(rid, {"F1": {"track": "T1", "start": 0},
                                  "F2": {"track": "T2", "start": 10}})
        result = self.checkin.withdraw(rid, "B1")
        self.assertEqual(result["status"], "withdrawn")
        # A repeated withdrawal is idempotent and returns the original result.
        replay = self.checkin.withdraw(rid, "B1")
        self.assertTrue(replay["replayed"])
        # Protection remains queryable through a freshly constructed service
        # (restart semantics) and the switched schedule stays compatible.
        restarted_sched = ScheduleService(self.root)
        show = restarted_sched.show(rid)
        self.assertTrue(show["current_check"]["compatible"])

    def _activate_setup(self):
        """v2 pins x3=0 so PB direct is B1(WANG); a later v4 lets B2(LIN)
        win under x3>=1, which would clash with F1's fixed A1(LIN)."""
        self.add_race("PA", [("A1", 1, 0, 2, 10), ("A2", 1, 0, 2, 20)])
        self.add_race("PB", [("B1", 1, 0, 3, 10), ("B2", 3, 0, 1, 11)])
        self.timing.submit_calibration("C1", 1, 2, 0, 10)  # v1
        self.timing.submit_calibration("C2", 1, 3, 0, 0)  # v2: x3 = 0
        rid = self.open_round(version=2, sessions=[
            {"session_id": "PA", "direct_slots": 1},
            {"session_id": "PB", "direct_slots": 1}])
        payload = arrangement_payload(rid, {
            "A1": "LIN", "A2": "WANG", "B1": "WANG", "B2": "LIN"}, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}]},
            {"id": "F2", "duration": 10, "seats": ["direct:PB:1"],
             "candidates": [{"track": "T2", "start": 0},
                            {"track": "T2", "start": 10}]}])
        self.sched.register_arrangement(rid, payload)
        self.sched.publish(rid, {"F1": {"track": "T1", "start": 0},
                                  "F2": {"track": "T2", "start": 0}})
        # v3 removes C2; v4 adds 0 <= x3 <= 10.
        self.timing.revoke_calibration("C2")
        self.timing.submit_calibration("C3", 1, 3, 0, 10)  # v4
        return rid

    def test_activate_blocked_by_schedule_conflict_and_version_kept(self):
        rid = self._activate_setup()
        with self.assertRaises(ScheduleCoachConflict) as ctx:
            self.checkin.activate(rid, 4)
        details = ctx.exception.details
        self.assertEqual(details["coach_id"], "LIN")
        self.assertEqual(details["interpretation"]["offsets"]["3"], 1)
        collision_athletes = {row["athlete_id"] for row in details["collision"]}
        self.assertEqual(collision_athletes, {"A1", "B2"})
        # Version stays v2.
        self.assertEqual(self.checkin.status(rid)["calibration_version"], 2)
        # Compatible slots then allow the switch.
        self.sched.publish(rid, {"F1": {"track": "T1", "start": 0},
                                  "F2": {"track": "T2", "start": 10}})
        result = self.checkin.activate(rid, 4)
        self.assertEqual(result["status"], "activated")
        self.assertEqual(result["calibration_version"], 4)
        self.assertTrue(self.sched.show(rid)["current_check"]["compatible"])


# ---------------------------------------------------------------------------
# Concurrency / serializability
# ---------------------------------------------------------------------------


class ConcurrencyTests(ScheduleTestBase):
    def _build_race_world(self, root: Path):
        timing = TimingService(root, scope_id=SCOPE)
        checkin = CheckinService(root)
        sched = ScheduleService(root)
        timing.add_race(make_race("PA", [("A1", 1, 0, 2, 10), ("A2", 1, 0, 2, 20)]))
        timing.add_race(make_race("PB", [("B1", 1, 0, 3, 10), ("B2", 1, 0, 3, 13)]))
        timing.submit_calibration("C1", 1, 2, 0, 10)
        timing.submit_calibration("C2", 1, 3, 0, 10)
        rid = checkin.open_round(
            scope_id=SCOPE, calibration_version=2, replacement_slots=0, round_id="R1",
            sessions=[{"session_id": "PA", "direct_slots": 1},
                       {"session_id": "PB", "direct_slots": 1}])["round_id"]
        payload = arrangement_payload(rid, {
            "A1": "LIN", "A2": "WANG", "B1": "WANG", "B2": "LIN"}, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}]},
            {"id": "F2", "duration": 10, "seats": ["direct:PB:1"],
             "candidates": [{"track": "T2", "start": 0},
                            {"track": "T2", "start": 10}]}])
        sched.register_arrangement(rid, payload)
        sched.publish(rid, {"F1": {"track": "T1", "start": 0},
                            "F2": {"track": "T2", "start": 0}})
        return timing, checkin, sched, rid

    def _run_threads(self, tasks):
        barrier = threading.Barrier(len(tasks))
        results = [None] * len(tasks)

        def worker(i, task):
            barrier.wait(timeout=10)
            try:
                results[i] = ("ok", task())
            except AttributionError as exc:
                results[i] = ("error", exc)

        threads = [threading.Thread(target=worker, args=(i, t)) for i, t in enumerate(tasks)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
            self.assertFalse(t.is_alive(), "worker hung")
        return results

    def test_concurrent_withdraw_and_publish_is_serializable(self):
        for iteration in range(6):
            temp = tempfile.TemporaryDirectory()
            root = Path(temp.name)
            try:
                _t, checkin, sched, rid = self._build_race_world(root)
                w_svc = CheckinService(root)
                p_svc = ScheduleService(root)
                compatible = {"F1": {"track": "T1", "start": 0},
                              "F2": {"track": "T2", "start": 10}}
                results = self._run_threads([
                    lambda: w_svc.withdraw(rid, "B1"),
                    lambda: p_svc.publish(rid, compatible),
                ])
                (w_kind, w_payload), (p_kind, p_payload) = results
                self.assertEqual(p_kind, "ok", msg=p_payload)
                self.assertEqual(p_payload["selection"]["F2"]["start"], 10)
                withdrawals = CheckinService(root).store.list_checkin_withdrawals(rid)
                current = ScheduleService(root).show(rid)
                self.assertEqual(current["selection"]["F2"]["start"], 10)
                if w_kind == "error":
                    # Serial order withdraw-first: the old overlapping
                    # publication guarded the withdrawal and rolled it back;
                    # the concurrent replacement then committed.
                    self.assertEqual(w_payload.code, "SCHEDULE_COACH_CONFLICT")
                    self.assertEqual(withdrawals, [])
                else:
                    # Serial order publish-first: the compatible slots make the
                    # withdrawal legal and it commits.
                    self.assertEqual(w_payload["status"], "withdrawn")
                    self.assertEqual([w["athlete_id"] for w in withdrawals], ["B1"])
                # Persisted state is queryable through a fresh service.
                fresh = ScheduleService(root)
                self.assertEqual(fresh.show(rid)["publication_id"],
                                 current["publication_id"])
            finally:
                temp.cleanup()

    def test_concurrent_conflicting_withdrawals_all_rejected(self):
        _t, checkin, sched, rid = self._build_race_world(self.root)
        services = [CheckinService(self.root) for _ in range(4)]
        results = self._run_threads(
            [lambda svc=svc: svc.withdraw(rid, "B1") for svc in services])
        for kind, payload in results:
            self.assertEqual(kind, "error")
            self.assertEqual(payload.code, "SCHEDULE_COACH_CONFLICT")
        self.assertEqual(checkin.store.list_checkin_withdrawals(rid), [])
        # The published schedule is still the original overlapping one.
        self.assertEqual(sched.show(rid)["selection"]["F2"]["start"], 0)


# ---------------------------------------------------------------------------
# CLI end-to-end
# ---------------------------------------------------------------------------


class CliTests(ScheduleTestBase):
    def _seed_world(self):
        self.add_race("PA", [("A1", 1, 0, 2, 10), ("A2", 1, 0, 2, 11)])
        self.add_race("PB", [("B1", 1, 0, 3, 10), ("B2", 1, 0, 3, 15)])
        self.timing.submit_calibration("C1", 1, 2, 0, 10)
        self.timing.submit_calibration("C2", 1, 3, 0, 10)
        self.checkin.open_round(
            scope_id=SCOPE, round_id="CLI-R", calibration_version=2,
            replacement_slots=0,
            sessions=[{"session_id": "PA", "direct_slots": 1},
                       {"session_id": "PB", "direct_slots": 1}])
        arrangement = arrangement_payload("CLI-R", {
            "A1": "LIN", "A2": "WANG", "B1": "LIN", "B2": "ZHAO"}, [
            {"id": "F1", "name": "决赛一", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}, {"track": "T2", "start": 20}]},
            {"id": "F2", "name": "决赛二", "duration": 10, "seats": ["direct:PB:1"],
             "candidates": [{"track": "T1", "start": 10}, {"track": "T2", "start": 0}]}])
        path = self.root / "arrangement.json"
        path.write_text(json.dumps(arrangement, ensure_ascii=False), encoding="utf-8")
        return path

    def test_cli_register_preview_publish_show_and_error(self):
        data = str(self.root)
        path = self._seed_world()

        registered = self.run_cli_json(
            "schedule", "register", "--data-dir", data, "--round", "CLI-R",
            "--file", str(path))
        self.assertEqual(registered["final_count"], 2)

        # Text preview contains the Chinese schedule markers.
        code, text = self.run_cli("schedule", "preview", "--data-dir", data,
                                  "--round", "CLI-R")
        self.assertEqual(code, 0, msg=text)
        for marker in ("决赛赛程预览", "完整可用赛程", "赛道", "开赛", "教练"):
            self.assertIn(marker, text)

        preview = self.run_cli_json(
            "schedule", "preview", "--data-dir", data, "--round", "CLI-R")
        self.assertEqual(preview["status"], "PLAN_FOUND")
        preview_file = self.root / "preview.json"
        preview_file.write_text(json.dumps(preview, ensure_ascii=False), encoding="utf-8")

        published = self.run_cli_json(
            "schedule", "publish", "--data-dir", data, "--round", "CLI-R",
            "--plan-file", str(preview_file))
        self.assertEqual(published["status"], "published")
        pub_id = published["publication_id"]

        shown = self.run_cli_json("schedule", "show", "--data-dir", data,
                                  "--round", "CLI-R")
        self.assertEqual(shown["publication_id"], pub_id)
        self.assertTrue(shown["current_check"]["compatible"])
        code, text = self.run_cli("schedule", "show", "--data-dir", data,
                                  "--round", "CLI-R")
        self.assertEqual(code, 0)
        self.assertIn("已发布赛程", text)

        listing = self.run_cli_json("schedule", "list", "--data-dir", data)
        self.assertEqual([a["round_id"] for a in listing["arrangements"]], ["CLI-R"])

        # Publishing the fixed-conflict overlapping choice via --pick exits 2
        # with the structured SCHEDULE_COACH_CONFLICT error.  F1=T1@0 and
        # F2=T2@0 are both registered candidates, overlap in time on
        # different tracks and share coach LIN under every interpretation.
        code, payload = self.run_cli_error_json(
            "schedule", "publish", "--data-dir", data, "--round", "CLI-R",
            "--pick", "F1:T1:0", "--pick", "F2:T2:0")
        self.assertEqual(payload["error"], "SCHEDULE_COACH_CONFLICT")
        self.assertEqual(payload["details"]["coach_id"], "LIN")
        # The previous publication is retained.
        shown2 = self.run_cli_json("schedule", "show", "--data-dir", data,
                                   "--round", "CLI-R")
        self.assertEqual(shown2["publication_id"], pub_id)

    def test_cli_withdraw_guard_payload(self):
        data = str(self.root)
        # Build the guard scenario through the service layer, then exercise
        # the existing CLI withdraw command's error envelope.
        self.add_race("PA", [("A1", 1, 0, 2, 10), ("A2", 1, 0, 2, 20)])
        self.add_race("PB", [("B1", 1, 0, 3, 10), ("B2", 1, 0, 3, 13)])
        self.timing.submit_calibration("C1", 1, 2, 0, 10)
        self.timing.submit_calibration("C2", 1, 3, 0, 10)
        self.checkin.open_round(
            scope_id=SCOPE, round_id="G-R", calibration_version=2,
            replacement_slots=0,
            sessions=[{"session_id": "PA", "direct_slots": 1},
                      {"session_id": "PB", "direct_slots": 1}])
        arr = arrangement_payload("G-R", {
            "A1": "LIN", "A2": "WANG", "B1": "WANG", "B2": "LIN"}, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}]},
            {"id": "F2", "duration": 10, "seats": ["direct:PB:1"],
             "candidates": [{"track": "T2", "start": 0}, {"track": "T2", "start": 10}]}])
        self.sched.register_arrangement("G-R", arr)
        self.sched.publish("G-R", {"F1": {"track": "T1", "start": 0},
                                   "F2": {"track": "T2", "start": 0}})
        code, payload = self.run_cli_error_json(
            "checkin", "withdraw", "--data-dir", data,
            "--round", "G-R", "--athlete", "B1")
        self.assertEqual(payload["error"], "SCHEDULE_COACH_CONFLICT")
        details = payload["details"]
        self.assertEqual(details["coach_id"], "LIN")
        self.assertEqual(details["session_a"]["final_id"], "F1")
        self.assertEqual(details["session_b"]["final_id"], "F2")
        self.assertTrue(details["interpretation"]["offsets"])
        self.assertTrue(details["seat_results"])
        # Text mode also renders the rejection to stderr with exit 2.
        code, out = self.run_cli(
            "checkin", "withdraw", "--data-dir", data,
            "--round", "G-R", "--athlete", "B1")
        self.assertEqual(code, 2)

    def test_cli_activate_guard_payload(self):
        data = str(self.root)
        # v2 pins x3=0 (PB direct = B1 WANG); v4 allows 0<=x3<=10 so B2
        # (LIN) can win and clash with F1's fixed A1 (LIN) in the published
        # overlapping schedule.
        self.add_race("PA", [("A1", 1, 0, 2, 10), ("A2", 1, 0, 2, 20)])
        self.add_race("PB", [("B1", 1, 0, 3, 10), ("B2", 3, 0, 1, 11)])
        self.timing.submit_calibration("C1", 1, 2, 0, 10)   # v1
        self.timing.submit_calibration("C2", 1, 3, 0, 0)   # v2 x3=0
        self.checkin.open_round(
            scope_id=SCOPE, round_id="A-R", calibration_version=2,
            replacement_slots=0,
            sessions=[{"session_id": "PA", "direct_slots": 1},
                      {"session_id": "PB", "direct_slots": 1}])
        arr = arrangement_payload("A-R", {
            "A1": "LIN", "A2": "WANG", "B1": "WANG", "B2": "LIN"}, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}]},
            {"id": "F2", "duration": 10, "seats": ["direct:PB:1"],
             "candidates": [{"track": "T2", "start": 0},
                            {"track": "T2", "start": 10}]}])
        self.sched.register_arrangement("A-R", arr)
        self.sched.publish("A-R", {"F1": {"track": "T1", "start": 0},
                                    "F2": {"track": "T2", "start": 0}})
        self.timing.revoke_calibration("C2")               # v3
        self.timing.submit_calibration("C3", 1, 3, 0, 10)  # v4
        code, payload = self.run_cli_error_json(
            "checkin", "activate", "--data-dir", data,
            "--round", "A-R", "--version", "4")
        self.assertEqual(payload["error"], "SCHEDULE_COACH_CONFLICT")
        details = payload["details"]
        self.assertEqual(details["coach_id"], "LIN")
        self.assertEqual(details["interpretation"]["offsets"]["3"], 1)
        self.assertEqual(
            {row["athlete_id"] for row in details["collision"]}, {"A1", "B2"})
        # Version kept at v2 through the CLI as well.
        view = self.run_cli_json("checkin", "status", "--data-dir", data,
                                 "--round", "A-R")
        self.assertEqual(view["calibration_version"], 2)

    def test_cli_preview_no_plan_text_shows_reason_and_witness(self):
        data = str(self.root)
        # Fixed shared-coach pair with only overlapping candidate slots.
        self.add_race("PA", [("A1", 1, 0, 2, 10), ("A2", 1, 0, 2, 20)])
        self.add_race("PB", [("B1", 1, 0, 3, 10), ("B2", 1, 0, 3, 15)])
        self.timing.submit_calibration("C1", 1, 2, 0, 10)
        self.timing.submit_calibration("C2", 1, 3, 0, 10)
        self.checkin.open_round(
            scope_id=SCOPE, round_id="NP-R", calibration_version=2,
            replacement_slots=0,
            sessions=[{"session_id": "PA", "direct_slots": 1},
                      {"session_id": "PB", "direct_slots": 1}])
        arr = arrangement_payload("NP-R", {
            "A1": "LIN", "A2": "WANG", "B1": "LIN", "B2": "ZHAO"}, [
            {"id": "F1", "duration": 10, "seats": ["direct:PA:1"],
             "candidates": [{"track": "T1", "start": 0}]},
            {"id": "F2", "duration": 10, "seats": ["direct:PB:1"],
             "candidates": [{"track": "T2", "start": 0}]}])
        payload_file = self.root / "no-plan.json"
        payload_file.write_text(json.dumps(arr, ensure_ascii=False), encoding="utf-8")
        self.run_cli_json("schedule", "register", "--data-dir", data,
                          "--round", "NP-R", "--file", str(payload_file))
        code, text = self.run_cli("schedule", "preview", "--data-dir", data,
                                  "--round", "NP-R")
        self.assertEqual(code, 0)
        for marker in ("明确无解", "教练", "LIN", "见证偏移"):
            self.assertIn(marker, text, msg=text)
        view = self.run_cli_json("schedule", "preview", "--data-dir", data,
                                 "--round", "NP-R")
        self.assertEqual(view["status"], "NO_USABLE_PLAN")
        self.assertTrue(view["coach_risk_pairs"])


# ---------------------------------------------------------------------------
# Independent brute-force differential oracle
# ---------------------------------------------------------------------------


def _oracle_fill(snapshot, withdrawn, offsets, tie_ids, seat_to_final):
    """Independent re-implementation of the seat fill for oracle checking."""
    rank = {aid: i for i, aid in enumerate(tie_ids)}
    active = [a for a in snapshot.athletes if a.id not in withdrawn]
    results = {a.id: a.result_at(offsets) for a in active}
    occupancy = {ref.seat_id: None for ref in configured_seats(snapshot)}
    pool = []
    for session in snapshot.sessions:
        members = [a for a in active if a.session_id == session.id]
        members.sort(key=lambda a: (results[a.id], rank.get(a.id, 10**9)))
        for i, athlete in enumerate(members):
            if i < session.direct_slots:
                occupancy[f"direct:{session.id}:{i + 1}"] = athlete.id
            else:
                pool.append(athlete)
    pool.sort(key=lambda a: (results[a.id], rank.get(a.id, 10**9)))
    for i, athlete in enumerate(pool[:snapshot.replacement_slots]):
        occupancy[f"replacement:{i + 1}"] = athlete.id
    return occupancy, results


def _oracle_pair_risk(snapshot, calibrations, withdrawn, arrangement, fa, fb):
    gates = sorted({1}
                   | {a.start_gate for a in snapshot.athletes}
                   | {a.finish_gate for a in snapshot.athletes}
                   | {c.a for c in calibrations} | {c.b for c in calibrations})
    system = build_calibration_system(calibrations, extra_gates=gates)
    if not system.feasible or system.unbounded_offsets:
        return None  # oracle only runs on bounded systems
    widths = [system.upper_bounds[g] - system.lower_bounds[g] + 1 for g in system.gates]
    if any(w > 12 for w in widths) or math.prod(widths) > 20000:
        return None
    ranges = [range(system.lower_bounds[g], system.upper_bounds[g] + 1)
              for g in system.gates]
    spec_a = arrangement.final_map()[fa]
    spec_b = arrangement.final_map()[fb]
    active = [a for a in snapshot.athletes if a.id not in withdrawn]
    for values in itertools.product(*ranges):
        offsets = dict(zip(system.gates, values))
        if any(not (c.low <= offsets[c.b] - offsets[c.a] <= c.high)
               for c in calibrations if c.active):
            continue
        for perm in itertools.permutations(active):
            occupancy, _ = _oracle_fill(
                snapshot, withdrawn, offsets, list(perm), arrangement.seat_owner())
            for sa in spec_a.seat_ids:
                aa = occupancy.get(sa)
                ca = arrangement.coaches.get(aa) if aa else None
                if not ca:
                    continue
                for sb in spec_b.seat_ids:
                    ab = occupancy.get(sb)
                    if ab and ab != aa and arrangement.coaches.get(ab) == ca:
                        return True
    return False


class DifferentialTests(unittest.TestCase):
    def test_pair_risk_matches_brute_force_oracle_random(self):
        rng = random.Random(20261205)
        checked = 0
        for case in range(45):
            gate_pool = [1, 2, 3]
            calibrations = []
            for g in gate_pool[1:]:
                low = rng.randint(-1, 0)
                high = low + rng.randint(0, 2)
                calibrations.append(Calibration(f"C{case}-{g}", 1, g, low, high))
            system = build_calibration_system(calibrations, extra_gates=gate_pool)
            if not system.feasible or system.unbounded_offsets:
                continue

            session_count = rng.randint(1, 3)
            sessions = tuple(
                RoundSession(
                    f"S{s}", rng.randint(0, 2))
                for s in range(session_count))
            athlete_count = rng.randint(2, 5)
            athletes = []
            for i in range(athlete_count):
                session = sessions[i % session_count]
                sg = 1 if rng.random() < 0.7 else rng.choice(gate_pool[1:])
                fg = rng.choice(gate_pool[1:])
                if rng.random() < 0.3:
                    sg, fg = fg, sg
                athletes.append(RoundAthlete(
                    id=f"E{i}", session_id=session.id, name=None,
                    start_gate=sg, start_time=0, finish_gate=fg,
                    finish_time=rng.randint(8, 13)))
            replacement = rng.randint(0, 2)
            snapshot = RoundSnapshot(
                round_id=f"R{case}", scope_id="T", name=None, sessions=sessions,
                athletes=tuple(athletes), replacement_slots=replacement,
                calibration_version=1, opened_calibration_version=1)
            withdrawn = frozenset(a.id for a in athletes if rng.random() < 0.15)
            seats = configured_seats(snapshot)
            if len(seats) > MAX_SEATS:
                continue

            coaches = {a.id: rng.choice([None, "K1", "K2", "K3"]) for a in athletes}
            final_count = rng.randint(1, min(3, max(1, len(seats))))
            fin_ids = [f"F{i}" for i in range(final_count)]
            buckets: dict[str, list[str]] = {fid: [] for fid in fin_ids}
            shuffled = list(seats)
            rng.shuffle(shuffled)
            for idx, ref in enumerate(shuffled):
                buckets[fin_ids[idx % final_count]].append(ref.seat_id)
            finals_payload = [{
                "id": fid, "duration": rng.randint(5, 12), "seats": buckets[fid],
                "candidates": [{"track": f"TR{rng.randint(0, 2)}",
                                 "start": rng.randint(0, 8)}]}
                for fid in fin_ids]
            payload = {"round_id": snapshot.round_id, "coaches": coaches,
                       "finals": finals_payload}
            arrangement = normalize_arrangement(payload, snapshot)
            engine = QualificationEngine(snapshot, calibrations)

            pairs = [(arrangement.finals[i].id, arrangement.finals[j].id)
                     for i in range(final_count) for j in range(i + 1, final_count)
                     if arrangement.finals[i].seat_ids and arrangement.finals[j].seat_ids]
            if not pairs:
                continue
            fa, fb = rng.choice(pairs)
            oracle = _oracle_pair_risk(
                snapshot, calibrations, withdrawn, arrangement, fa, fb)
            if oracle is None:
                continue  # box too large for the oracle in this random case
            mine = pair_risk_witness(
                arrangement, fa, fb, snapshot, withdrawn, engine)
            self.assertEqual(
                mine is not None, oracle,
                f"case {case} pair {fa}/{fb}: engine={mine is not None} oracle={oracle} "
                f"cals={[c.to_dict() for c in calibrations]} "
                f"athletes={[a.to_dict() for a in athletes]} coaches={coaches} "
                f"seats={[(f.id, f.seat_ids) for f in arrangement.finals]}")
            checked += 1
            if mine is not None:
                # The reported witness must be a genuine interpretation.
                offsets = {int(g): v for g, v in mine["interpretation"]["offsets"].items()}
                self.assertEqual(offsets[1], 0)
                for cal in calibrations:
                    self.assertGreaterEqual(offsets[cal.b] - offsets[cal.a], cal.low)
                    self.assertLessEqual(offsets[cal.b] - offsets[cal.a], cal.high)
                outcome = fill_seats(
                    snapshot, withdrawn, offsets,
                    mine["interpretation"]["tie_order"], arrangement.seat_owner())
                hit = mine["collision"][0]
                self.assertEqual(outcome.occupancy[hit["seat_id"]], hit["athlete_id"])
                other = mine["collision"][1]
                self.assertEqual(outcome.occupancy[other["seat_id"]], other["athlete_id"])
        self.assertGreaterEqual(checked, 15, "differential oracle should cover many cases")

    def test_plan_search_matches_brute_force_candidate_product(self):
        rng = random.Random(20261206)
        matched = 0
        for case in range(25):
            gate_pool = [1, 2]
            calibrations = [Calibration(f"C{case}", 1, 2, rng.randint(-1, 0),
                                         rng.randint(1, 3))]
            system = build_calibration_system(calibrations, extra_gates=gate_pool)
            if not system.feasible or system.unbounded_offsets:
                continue
            sessions = (RoundSession("S0", 1),)
            athletes = [
                RoundAthlete(
                    id=f"E{i}", session_id="S0", name=None, start_gate=1, start_time=0,
                    finish_gate=2, finish_time=rng.randint(9, 13))
                for i in range(rng.randint(2, 4))]
            snapshot = RoundSnapshot(
                round_id=f"P{case}", scope_id="T", name=None, sessions=sessions,
                athletes=tuple(athletes), replacement_slots=0,
                calibration_version=1, opened_calibration_version=1)
            seats = configured_seats(snapshot)  # one direct seat
            coaches = {a.id: rng.choice([None, "K1", "K2"]) for a in athletes}
            # Two finals both wanting the same single seat is impossible by
            # partition, so use two configured direct sessions instead.
            sessions = (RoundSession("SA", 1), RoundSession("SB", 1))
            athletes = [
                RoundAthlete(
                    id="A", session_id="SA", name=None, start_gate=1, start_time=0,
                    finish_gate=2, finish_time=rng.randint(9, 13)),
                RoundAthlete(
                    id="B", session_id="SB", name=None, start_gate=1, start_time=0,
                    finish_gate=2, finish_time=rng.randint(9, 13)),
            ]
            snapshot = RoundSnapshot(
                round_id=f"P{case}", scope_id="T", name=None, sessions=sessions,
                athletes=tuple(athletes), replacement_slots=0,
                calibration_version=1, opened_calibration_version=1)
            coaches = {"A": rng.choice([None, "K1"]), "B": rng.choice([None, "K1"])}
            candidates_a = [{"track": f"T{rng.randint(0, 2)}", "start": rng.randint(0, 6)}
                            for _ in range(rng.randint(1, 2))]
            candidates_b = [{"track": f"T{rng.randint(0, 2)}", "start": rng.randint(0, 6)}
                            for _ in range(rng.randint(1, 2))]
            payload = {"round_id": snapshot.round_id, "coaches": coaches, "finals": [
                {"id": "F1", "duration": 8, "seats": ["direct:SA:1"],
                 "candidates": candidates_a},
                {"id": "F2", "duration": 8, "seats": ["direct:SB:1"],
                 "candidates": candidates_b}]}
            arrangement = normalize_arrangement(payload, snapshot)
            engine = QualificationEngine(snapshot, calibrations)
            solved = solve_plan(arrangement, snapshot, frozenset(), engine)

            # Independent brute force over the candidate product.
            brute_found = None
            for ca in candidates_a:
                for cb in candidates_b:
                    sa, sb = SlotChoice.from_dict(ca), SlotChoice.from_dict(cb)
                    track_bad = (sa.track == sb.track and
                                 intervals_overlap(
                                     sa.start, 8, sb.start, 8))
                    if track_bad:
                        continue
                    overlap = __import__("rinkpodium.schedule",
                                         fromlist=["intervals_overlap"]).intervals_overlap(
                        sa.start, 8, sb.start, 8)
                    risk = False
                    if overlap:
                        oracle = _oracle_pair_risk(
                            snapshot, calibrations, frozenset(), arrangement, "F1", "F2")
                        risk = bool(oracle)
                    if not risk:
                        brute_found = {"F1": ca, "F2": cb}
                        break
                if brute_found:
                    break
            if brute_found is None:
                self.assertEqual(solved["status"], "NO_USABLE_PLAN",
                                 msg=f"case {case}: solver found a plan but brute force did not")
            else:
                self.assertEqual(solved["status"], "PLAN_FOUND",
                                 msg=f"case {case}: solver found no plan but brute force did")
                # The returned selection must itself be a valid candidate combo.
                sel = solved["selection"]
                self.assertIn(sel["F1"], candidates_a)
                self.assertIn(sel["F2"], candidates_b)
            matched += 1
        self.assertGreaterEqual(matched, 15)


if __name__ == "__main__":
    unittest.main(verbosity=2)
