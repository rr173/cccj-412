"""Tests for the batch photo attribution / handover feature."""

from __future__ import annotations

import io
import json
import random
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from rinkpodium.attribution import (  # noqa: E402
    FINISH,
    START,
    AttributionError,
    BatchState,
    Calibration,
    Confirmation,
    EntryRecord,
    HandedPair,
    RawPhoto,
    SessionSpec,
    analyze_batch,
)
from rinkpodium.cli import main as cli_main  # noqa: E402
from rinkpodium.handover import AttributionService  # noqa: E402
from rinkpodium.model import Athlete, Photo, Race  # noqa: E402
from rinkpodium.service import TimingService  # noqa: E402
from rinkpodium.solver import LinCon, build_calibration_system, integer_feasible  # noqa: E402

EXAMPLES = REPO_ROOT / "examples"


def demo_batch() -> dict:
    return {
        "batch_id": "B-DEMO",
        "name": "测试批",
        "sessions": [
            {"id": "GROUP-A", "name": "A组"},
            {"id": "GROUP-B", "name": "B组"},
        ],
        "entries": [
            {"id": "A1", "session_id": "GROUP-A", "name": "甲",
             "result_low": 15, "result_high": 15},
            {"id": "A2", "session_id": "GROUP-A", "name": "乙",
             "result_low": 16, "result_high": 16},
            {"id": "B1", "session_id": "GROUP-B", "name": "丙",
             "result_low": 20, "result_high": 30},
            {"id": "B2", "session_id": "GROUP-B", "name": "丁",
             "result_low": 20, "result_high": 30},
        ],
    }


DEMO_PHOTOS = [
    {"id": "P-A1S", "role": "start", "gate": 1, "time": 0, "candidates": ["A1"]},
    {"id": "P-A1F", "role": "finish", "gate": 2, "time": 10, "candidates": ["A1", "A2"]},
    {"id": "P-A2S", "role": "start", "gate": 1, "time": 0, "candidates": ["A2"]},
    {"id": "P-A2F", "role": "finish", "gate": 2, "time": 11, "candidates": ["A1", "A2"]},
    {"id": "P-B1S", "role": "start", "gate": 1, "time": 0, "candidates": ["B1"]},
    {"id": "P-B2S", "role": "start", "gate": 1, "time": 0, "candidates": ["B2"]},
    {"id": "P-BF1", "role": "finish", "gate": 2, "time": 20, "candidates": ["B1", "B2"]},
    {"id": "P-BF2", "role": "finish", "gate": 2, "time": 21, "candidates": ["B1", "B2"]},
]


class AttributionTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.service = AttributionService(self.root, scope_id="SCOPE")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def seed_demo(self, *, calibration: bool = True) -> AttributionService:
        self.service.register_batch(demo_batch(), scope_id="SCOPE")
        for photo in DEMO_PHOTOS:
            self.service.add_photo("B-DEMO", photo)
        if calibration:
            TimingService(self.root, scope_id="SCOPE").submit_calibration(
                "C1", 1, 2, 0, 10)
        return self.service


class RegistrationAndPhotoTests(AttributionTestBase):
    def test_register_view_and_idempotent_reresend(self) -> None:
        result = self.service.register_batch(demo_batch(), scope_id="SCOPE")
        self.assertEqual(result["status"], "registered")
        view = self.service.batch_view("B-DEMO")
        self.assertEqual(view["counts"]["entries"], 4)
        self.assertEqual(len(view["sessions"]), 2)

        again = self.service.register_batch(demo_batch(), scope_id="SCOPE")
        self.assertTrue(again["replayed"])
        self.assertEqual(again["status"], "duplicate_ignored")
        self.assertEqual(self.service.batch_view("B-DEMO")["counts"]["entries"], 4)

        changed = demo_batch()
        changed["entries"][0]["result_high"] = 999
        with self.assertRaises(AttributionError) as ctx:
            self.service.register_batch(changed, scope_id="SCOPE")
        self.assertEqual(ctx.exception.code, "BATCH_EXISTS_DIFFERENT")

    def test_entry_ids_must_be_unique_within_batch(self) -> None:
        data = demo_batch()
        data["entries"].append(dict(data["entries"][0]))
        with self.assertRaises(AttributionError) as ctx:
            self.service.register_batch(data, scope_id="SCOPE")
        self.assertEqual(ctx.exception.code, "ENTRY_ID_DUPLICATE")

    def test_entry_must_reference_known_session(self) -> None:
        data = demo_batch()
        data["entries"][0]["session_id"] = "NO-SUCH-SESSION"
        with self.assertRaises(AttributionError) as ctx:
            self.service.register_batch(data, scope_id="SCOPE")
        self.assertEqual(ctx.exception.code, "ENTRY_UNKNOWN_SESSION")

    def test_batch_max_twelve_entries(self) -> None:
        data = {
            "batch_id": "BIG",
            "sessions": [{"id": "S1"}],
            "entries": [
                {"id": f"E{i}", "session_id": "S1",
                 "result_low": 0, "result_high": 100}
                for i in range(13)
            ],
        }
        with self.assertRaises(AttributionError) as ctx:
            self.service.register_batch(data, scope_id="SCOPE")
        self.assertEqual(ctx.exception.code, "TOO_MANY_ENTRIES")

    def test_photo_same_id_same_content_is_one_changed_is_rejected(self) -> None:
        self.service.register_batch(
            {"batch_id": "B1", "sessions": [{"id": "S1"}],
             "entries": [{"id": "E1", "session_id": "S1",
                          "result_low": 0, "result_high": 10}]},
            scope_id="SCOPE")
        photo = {"id": "P1", "role": "起点", "gate": 1, "time": 5,
                 "candidates": ["E1"]}
        first = self.service.add_photo("B1", photo)
        self.assertEqual(first["status"], "added")
        # Candidate order is irrelevant to content identity.
        photo_reorder = dict(photo, candidates=["E1"], role="start")
        dup = self.service.add_photo("B1", photo_reorder)
        self.assertEqual(dup["status"], "duplicate_ignored")
        self.assertEqual(self.service.batch_view("B1")["counts"]["photos"], 1)

        changed = dict(photo, time=6)
        with self.assertRaises(AttributionError) as ctx:
            self.service.add_photo("B1", changed)
        self.assertEqual(ctx.exception.code, "PHOTO_ID_CONFLICT")

    def test_photo_candidates_must_be_batch_entries(self) -> None:
        self.service.register_batch(
            {"batch_id": "B1", "sessions": [{"id": "S1"}],
             "entries": [{"id": "E1", "session_id": "S1",
                          "result_low": 0, "result_high": 10}]},
            scope_id="SCOPE")
        with self.assertRaises(AttributionError) as ctx:
            self.service.add_photo("B1", {"id": "P1", "role": "start",
                                          "gate": 1, "time": 0,
                                          "candidates": ["GHOST"]})
        self.assertEqual(ctx.exception.code, "PHOTO_CANDIDATE_UNKNOWN")

    def test_photo_limit_48(self) -> None:
        self.service.register_batch(
            {"batch_id": "B48", "sessions": [{"id": "S1"}],
             "entries": [{"id": "E1", "session_id": "S1",
                          "result_low": -5, "result_high": 5}]},
            scope_id="SCOPE")
        for i in range(48):
            result = self.service.add_photo("B48", {
                "id": f"P{i:02d}", "role": "start", "gate": 1, "time": i,
                "candidates": ["E1"]})
            self.assertEqual(result["status"], "added")
        with self.assertRaises(AttributionError) as ctx:
            self.service.add_photo("B48", {
                "id": "P49", "role": "start", "gate": 1, "time": 99,
                "candidates": ["E1"]})
        self.assertEqual(ctx.exception.code, "PHOTO_LIMIT_EXCEEDED")


class ConfirmationRuleTests(AttributionTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.seed_demo(calibration=False)

    def test_confirm_idempotent_and_slot_photo_uniqueness(self) -> None:
        ok = self.service.confirm("B-DEMO", photo_id="P-BF1",
                                  entry_id="B1", role="finish")
        self.assertEqual(ok["status"], "confirmed")
        again = self.service.confirm("B-DEMO", photo_id="P-BF1",
                                      entry_id="B1", role=FINISH)
        self.assertEqual(again["status"], "already_confirmed")

        # Same slot, different photo: must withdraw first.
        with self.assertRaises(AttributionError) as ctx:
            self.service.confirm("B-DEMO", photo_id="P-BF2",
                                 entry_id="B1", role="finish")
        self.assertEqual(ctx.exception.code, "CONFIRM_SLOT_EXISTS")

        # Same photo, different slot: one photo -> one position.
        with self.assertRaises(AttributionError) as ctx:
            self.service.confirm("B-DEMO", photo_id="P-BF1",
                                 entry_id="B2", role="finish")
        self.assertEqual(ctx.exception.code, "PHOTO_ALREADY_CONFIRMED")

        # Role mismatch is rejected.
        with self.assertRaises(AttributionError) as ctx:
            self.service.confirm("B-DEMO", photo_id="P-BF1",
                                 entry_id="B1", role="start")
        self.assertEqual(ctx.exception.code, "PHOTO_ROLE_MISMATCH")

        # Withdraw then the slot can take the other photo.
        withdrawn = self.service.unconfirm("B-DEMO", entry_id="B1", role="finish")
        self.assertTrue(withdrawn["removed"])
        self.assertEqual(
            self.service.confirm("B-DEMO", photo_id="P-BF2",
                                 position="B1:终点")["status"], "confirmed")

    def test_unconfirm_missing_raises(self) -> None:
        with self.assertRaises(AttributionError) as ctx:
            self.service.unconfirm("B-DEMO", entry_id="A1", role="start")
        self.assertEqual(ctx.exception.code, "CONFIRM_NOT_FOUND")

    def test_confirm_and_withdraw_locked_after_handover(self) -> None:
        self.service.handover("B-DEMO", "GROUP-A", "HR-A")
        # A handed slot cannot receive a new manual confirmation.
        with self.assertRaises(AttributionError) as ctx:
            self.service.confirm("B-DEMO", photo_id="P-A1F",
                                 entry_id="A1", role="finish")
        self.assertEqual(ctx.exception.code, "SLOT_ALREADY_HANDED")
        # A handed photo cannot be confirmed to another position whose own
        # slot is not yet handed (use B1 start, still open after GROUP-A).
        with self.assertRaises(AttributionError) as ctx:
            self.service.confirm("B-DEMO", photo_id="P-A1S",
                                 entry_id="B1", role="start")
        self.assertEqual(ctx.exception.code, "PHOTO_ALREADY_HANDED")

        # Confirm a B position then hand B; the confirmation becomes locked.
        self.service.confirm("B-DEMO", photo_id="P-BF1", entry_id="B1", role="finish")
        self.service.handover("B-DEMO", "GROUP-B", "HR-B")
        with self.assertRaises(AttributionError) as ctx:
            self.service.unconfirm("B-DEMO", entry_id="B1", role="finish")
        self.assertEqual(ctx.exception.code, "CONFIRMATION_HANDED_LOCKED")


class InterpretationAndHandoverTests(AttributionTestBase):
    def test_demo_interpretation_splits_stable_and_ambiguous_sessions(self) -> None:
        self.seed_demo()
        data = self.service.interpret("B-DEMO")
        self.assertEqual(data["status"], "PAIRABLE")
        self.assertEqual(data["calibration"]["version"], 1)
        by_session = {s["session_id"]: s for s in data["sessions"]}
        self.assertTrue(by_session["GROUP-A"]["stable"])
        self.assertEqual(
            by_session["GROUP-A"]["resolved"],
            {"A1": {"start": "P-A1S", "finish": "P-A1F"},
             "A2": {"start": "P-A2S", "finish": "P-A2F"}})
        self.assertFalse(by_session["GROUP-B"]["stable"])
        slot_map = {(s["entry_id"], s["role"]): s for s in data["slots"]}
        self.assertEqual(slot_map[("B1", "finish")]["possible_photo_ids"],
                         ["P-BF1", "P-BF2"])
        self.assertEqual(slot_map[("B2", "finish")]["possible_photo_ids"],
                         ["P-BF1", "P-BF2"])
        self.assertEqual(slot_map[("B1", "start")]["possible_photo_ids"], ["P-B1S"])

    def test_stable_session_can_hand_over_while_other_session_ambiguous(self) -> None:
        self.seed_demo()
        receipt = self.service.handover("B-DEMO", "GROUP-A", "HR-A-1")
        self.assertEqual(receipt["status"], "HANDED_OVER")
        self.assertEqual(receipt["calibration_version"], 1)
        self.assertEqual({p["id"] for p in receipt["used_photos"]},
                         {"P-A1S", "P-A1F", "P-A2S", "P-A2F"})

        # The existing board reads the materialized race in the same scope.
        timing = TimingService(self.root, scope_id="SCOPE")
        race = timing.get_race("GROUP-A")
        self.assertEqual({a.id for a in race.athletes}, {"A1", "A2"})
        board = timing.board("GROUP-A")
        self.assertTrue(board.feasible)
        self.assertEqual(board.guaranteed_champion, "A1")

        # B is still ambiguous -> handover rejected with details.
        with self.assertRaises(AttributionError) as ctx:
            self.service.handover("B-DEMO", "GROUP-B", "HR-B-1")
        self.assertEqual(ctx.exception.code, "SESSION_NOT_STABLE")
        ambiguous = ctx.exception.details["ambiguous_positions"]
        self.assertEqual({(d["entry_id"], d["role"]) for d in ambiguous},
                         {("B1", FINISH), ("B2", FINISH)})

        # No half state for the failed B handover.
        self.assertIsNone(self.service.store.get_handover_request("HR-B-1"))
        self.assertEqual(
            len(self.service.store.list_handed_pairs(session_id="GROUP-B")), 0)
        self.assertIsNone(self.service.store.get_race("GROUP-B", "SCOPE"))

        # Referee confirmation resolves B; re-interpretation makes it stable.
        self.service.confirm("B-DEMO", photo_id="P-BF1", entry_id="B1", role="finish")
        data = self.service.interpret("B-DEMO")
        b_session = next(s for s in data["sessions"] if s["session_id"] == "GROUP-B")
        self.assertTrue(b_session["stable"])
        receipt_b = self.service.handover("B-DEMO", "GROUP-B", "HR-B-2")
        self.assertEqual(receipt_b["assignment"]["B2"]["finish"], "P-BF2")
        self.assertEqual(
            len(self.service.store.list_handed_pairs(batch_id="B-DEMO")), 8)

    def test_handover_request_idempotency_and_content_conflict(self) -> None:
        self.seed_demo()
        first = self.service.handover("B-DEMO", "GROUP-A", "HR-DUP")
        second = self.service.handover("B-DEMO", "GROUP-A", "HR-DUP")
        self.assertTrue(second.get("replayed"))
        self.assertEqual(second["receipt_id"], first["receipt_id"])
        # Only GROUP-A has been handed so far: exactly one request row.
        self.assertEqual(
            len(self.service.store.list_handover_requests(batch_id="B-DEMO")), 1)

        with self.assertRaises(AttributionError) as ctx:
            self.service.handover("B-DEMO", "GROUP-B", "HR-DUP")
        self.assertEqual(ctx.exception.code, "REQUEST_ID_CONTENT_CONFLICT")

        # A failed (unstable) request id leaves nothing and can be reused later.
        with self.assertRaises(AttributionError):
            self.service.handover("B-DEMO", "GROUP-B", "HR-RETRY")
        self.assertIsNone(self.service.store.get_handover_request("HR-RETRY"))
        self.service.confirm("B-DEMO", photo_id="P-BF1", entry_id="B1", role="finish")
        receipt = self.service.handover("B-DEMO", "GROUP-B", "HR-RETRY")
        self.assertEqual(receipt["request_id"], "HR-RETRY")

    def test_session_id_already_entered_in_scope_is_rejected(self) -> None:
        self.seed_demo()
        timing = TimingService(self.root, scope_id="SCOPE")
        timing.add_race(Race("GROUP-A", (
            Athlete("A1", Photo(1, 0), Photo(2, 10)),
            Athlete("A2", Photo(1, 0), Photo(2, 11)),
        )))
        with self.assertRaises(AttributionError) as ctx:
            self.service.handover("B-DEMO", "GROUP-A", "HR-X")
        self.assertEqual(ctx.exception.code, "SESSION_ALREADY_ENTERED")
        self.assertIsNone(self.service.store.get_handover_request("HR-X"))

    def test_handed_session_cannot_be_overwritten_by_normal_entry(self) -> None:
        self.seed_demo()
        self.service.handover("B-DEMO", "GROUP-A", "HR-A")
        timing = TimingService(self.root, scope_id="SCOPE")
        with self.assertRaises(AttributionError) as ctx:
            timing.add_race(Race("GROUP-A", (
                Athlete("A1", Photo(1, 0), Photo(2, 999)),
            )))
        self.assertEqual(ctx.exception.code, "RACE_LOCKED_BY_HANDOVER")
        # The handed race data is untouched.
        race = timing.get_race("GROUP-A")
        self.assertEqual(race.athletes[0].finish.time, 10)

        # Calibration continues to work after handover and creates a new version.
        version, _msg = timing.submit_calibration("C2", 1, 3, -2, 2)
        self.assertEqual(version.version, 2)
        data = self.service.interpret("B-DEMO")
        self.assertEqual(data["calibration"]["version"], 2)
        receipt = self.service.get_receipt("HR-A")
        self.assertEqual(receipt["calibration_version"], 1)

    def test_contradictory_calibration_makes_batch_unpairrable(self) -> None:
        self.service.register_batch(demo_batch(), scope_id="SCOPE")
        for photo in DEMO_PHOTOS:
            self.service.add_photo("B-DEMO", photo)
        timing = TimingService(self.root, scope_id="SCOPE")
        timing.submit_calibration("BAD1", 1, 2, 0, 2)
        timing.submit_calibration("BAD2", 1, 2, 3, 4)
        data = self.service.interpret("B-DEMO")
        self.assertEqual(data["status"], "UNPAIRABLE")
        self.assertEqual(data["reason_code"], "CALIBRATION_CONTRADICTION")
        with self.assertRaises(AttributionError) as ctx:
            self.service.handover("B-DEMO", "GROUP-A", "HR-BAD")
        self.assertEqual(ctx.exception.code, "NO_LEGAL_INTERPRETATION")
        self.assertIsNone(self.service.store.get_handover_request("HR-BAD"))
        self.assertEqual(self.service.store.list_handed_pairs(), [])

    def test_interval_cycle_without_calibration_is_unpairrable(self) -> None:
        state = BatchState(
            batch_id="CYCLE",
            sessions=(SessionSpec("S1"),),
            entries=(
                EntryRecord("E1", "S1", 5, 5),
                EntryRecord("E2", "S1", 5, 5),
            ),
            photos=(
                RawPhoto("Q1S", START, 2, 0, ["E1"]),
                RawPhoto("Q1F", FINISH, 3, 0, ["E1"]),
                RawPhoto("Q2S", START, 3, 0, ["E2"]),
                RawPhoto("Q2F", FINISH, 2, 0, ["E2"]),
            ),
        )
        result = analyze_batch(state)
        self.assertEqual(result.status, "UNPAIRABLE")
        self.assertEqual(result.reason_code, "NO_LEGAL_INTERPRETATION")

    def test_shared_photo_pool_enforces_global_no_reuse(self) -> None:
        state = BatchState(
            batch_id="SHARED",
            sessions=(SessionSpec("S1"),),
            entries=(
                EntryRecord("E1", "S1", -100, 100),
                EntryRecord("E2", "S1", -100, 100),
            ),
            photos=(
                RawPhoto("S1P", START, 1, 0, ["E1", "E2"]),
                RawPhoto("S2P", START, 1, 0, ["E1", "E2"]),
                RawPhoto("F1P", FINISH, 1, 0, ["E1", "E2"]),
                RawPhoto("F2P", FINISH, 1, 0, ["E1", "E2"]),
            ),
        )
        result = analyze_batch(state)
        self.assertTrue(result.pairable)
        slot_map = {(s.entry_id, s.role): s for s in result.slots}
        self.assertEqual(set(slot_map[("E1", START)].possible_photo_ids), {"S1P", "S2P"})
        self.assertEqual(set(slot_map[("E2", START)].possible_photo_ids), {"S1P", "S2P"})
        self.assertEqual(set(slot_map[("E1", FINISH)].possible_photo_ids), {"F1P", "F2P"})
        self.assertEqual(set(slot_map[("E2", FINISH)].possible_photo_ids), {"F1P", "F2P"})
        # Every concrete interpretation uses four distinct photos.
        assignment = result.first_assignment
        self.assertEqual(len(set(assignment.values())), 4)

    def test_handed_pair_consumes_photo_in_later_interpretation(self) -> None:
        state = BatchState(
            batch_id="LOCK",
            sessions=(SessionSpec("S1"), SessionSpec("S2")),
            entries=(
                EntryRecord("E1", "S1", -100, 100),
                EntryRecord("E2", "S2", -100, 100),
            ),
            photos=(
                RawPhoto("S1P", START, 1, 0, ["E1"]),
                RawPhoto("S2P", START, 1, 0, ["E2"]),
                RawPhoto("F-LOCK", FINISH, 1, 0, ["E1", "E2"]),
                RawPhoto("F-OTHER", FINISH, 1, 0, ["E2"]),
            ),
            handed=(
                HandedPair("LOCK", "S1", "E1", FINISH, "F-LOCK",
                           "HR1", "RCP1", 1),
            ),
            calibration_version=1,
        )
        result = analyze_batch(state)
        self.assertTrue(result.pairable, result.reason_message)
        slot_map = {(s.entry_id, s.role): s for s in result.slots}
        self.assertEqual(slot_map[("E1", FINISH)].possible_photo_ids, ("F-LOCK",))
        # F-LOCK is consumed by the handed E1 pairing, so E2 finish can only
        # use F-OTHER even though F-LOCK lists E2 as a candidate.
        self.assertEqual(slot_map[("E2", FINISH)].possible_photo_ids, ("F-OTHER",))
        self.assertEqual(slot_map[("E1", FINISH)].forced_by, "handed")

    def test_manual_confirmation_outside_candidates_makes_unpairrable(self) -> None:
        state = BatchState(
            batch_id="BADCONF",
            sessions=(SessionSpec("S1"),),
            entries=(EntryRecord("E1", "S1", 0, 10),),
            photos=(
                RawPhoto("PS", START, 1, 0, ["E1"]),
                RawPhoto("PF", FINISH, 2, 0, ["E1"]),
                RawPhoto("PX", FINISH, 2, 0, []),
            ),
            confirmations=(Confirmation("E1", FINISH, "PX"),),
        )
        result = analyze_batch(state)
        self.assertEqual(result.status, "UNPAIRABLE")
        self.assertEqual(result.reason_code, "FORCED_CONSTRAINT_CONFLICT")


class CliEndToEndTests(AttributionTestBase):
    def run_cli_json(self, argv: list[str]) -> tuple[int, dict]:
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli_main(argv)
        text = output.getvalue().strip()
        try:
            return code, json.loads(text)
        except json.JSONDecodeError:
            return code, {"_raw": text}

    def test_full_cli_workflow_with_example_files(self) -> None:
        data_dir = str(self.root / "cli-data")
        photos_dir = EXAMPLES / "handover-photos"

        code, registered = self.run_cli_json([
            "batch", "register", "--data-dir", data_dir,
            "--scope", "SCOPE", "--file", str(EXAMPLES / "batch-handover.json"), "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(registered["batch_id"], "B-ROLLER-DEMO")

        for photo_file in sorted(photos_dir.glob("*.json")):
            code, added = self.run_cli_json([
                "photo", "add", "--data-dir", data_dir,
                "--batch", "B-ROLLER-DEMO", "--file", str(photo_file), "--json"])
            self.assertEqual(code, 0, added)
            self.assertEqual(added["status"], "added")

        code, cal = self.run_cli_json([
            "calibration", "add", "--data-dir", data_dir, "--scope", "SCOPE",
            "--id", "C1", "--a", "1", "--b", "2", "--low", "0", "--high", "10"])
        self.assertEqual(code, 0, cal)
        self.assertEqual(cal["calibration_version"], 1)

        code, interp = self.run_cli_json([
            "interpret", "--data-dir", data_dir,
            "--batch", "B-ROLLER-DEMO", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(interp["status"], "PAIRABLE")

        code, receipt_a = self.run_cli_json([
            "handover", "--data-dir", data_dir,
            "--batch", "B-ROLLER-DEMO", "--session", "GROUP-A",
            "--request-id", "HR-CLI-A", "--json"])
        self.assertEqual(code, 0, receipt_a)
        self.assertEqual(receipt_a["session_id"], "GROUP-A")

        # Replay returns the same receipt.
        code, replay = self.run_cli_json([
            "handover", "--data-dir", data_dir,
            "--batch", "B-ROLLER-DEMO", "--session", "GROUP-A",
            "--request-id", "HR-CLI-A", "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["receipt_id"], receipt_a["receipt_id"])

        # Same request id, different content -> JSON error and exit 2.
        code, conflict = self.run_cli_json([
            "handover", "--data-dir", data_dir,
            "--batch", "B-ROLLER-DEMO", "--session", "GROUP-B",
            "--request-id", "HR-CLI-A", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(conflict["error"], "REQUEST_ID_CONTENT_CONFLICT")

        # Unstable B handover -> exit 2 with structured details.
        code, unstable = self.run_cli_json([
            "handover", "--data-dir", data_dir,
            "--batch", "B-ROLLER-DEMO", "--session", "GROUP-B",
            "--request-id", "HR-CLI-B", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(unstable["error"], "SESSION_NOT_STABLE")

        # Flag-based photo add and confirm/unconfirm via CLI.
        code, _ = self.run_cli_json([
            "confirm", "--data-dir", data_dir, "--batch", "B-ROLLER-DEMO",
            "--photo", "P-BF1", "--entry", "B1", "--role", "finish", "--json"])
        self.assertEqual(code, 0)
        code, receipt_b = self.run_cli_json([
            "handover", "--data-dir", data_dir,
            "--batch", "B-ROLLER-DEMO", "--session", "GROUP-B",
            "--request-id", "HR-CLI-B2", "--json"])
        self.assertEqual(code, 0, receipt_b)

        code, receipt_query = self.run_cli_json([
            "receipt", "--data-dir", data_dir, "--request-id", "HR-CLI-B2", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(receipt_query["receipt_id"], receipt_b["receipt_id"])

        code, board = self.run_cli_json([
            "board", "--data-dir", data_dir, "--scope", "SCOPE",
            "--race", "GROUP-A", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(board["guaranteed_champion"], "A1")

        code, listings = self.run_cli_json([
            "handovers", "--data-dir", data_dir, "--batch", "B-ROLLER-DEMO", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual({r["session_id"] for r in listings}, {"GROUP-A", "GROUP-B"})

        # batch show works.
        code, view = self.run_cli_json([
            "batch", "show", "--data-dir", data_dir,
            "--batch", "B-ROLLER-DEMO", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(view["counts"]["receipts"], 2)

    def test_cli_photo_add_with_flags(self) -> None:
        data_dir = str(self.root / "flags-data")
        code, registered = self.run_cli_json([
            "batch", "register", "--data-dir", data_dir,
            "--file", str(EXAMPLES / "race-stable.json"), "--json"])
        # race-stable.json is a Race file with an "id" but no sessions/entries.
        self.assertEqual(code, 2)
        self.assertFalse(registered["ok"])
        self.assertEqual(registered["error"], "SESSIONS_REQUIRED")

        batch_file = self.root / "b.json"
        batch_file.write_text(json.dumps({
            "batch_id": "BF", "sessions": [{"id": "S"}],
            "entries": [{"id": "E1", "session_id": "S",
                         "result_low": 0, "result_high": 10}],
        }), encoding="utf-8")
        code, _ = self.run_cli_json([
            "batch", "register", "--data-dir", data_dir, "--file", str(batch_file), "--json"])
        self.assertEqual(code, 0)
        code, added = self.run_cli_json([
            "photo", "add", "--data-dir", data_dir, "--batch", "BF",
            "--id", "PX", "--role", "终点", "--gate", "3", "--time", "7",
            "--candidates", "E1", "--json"])
        self.assertEqual(code, 0, added)
        self.assertEqual(added["photo"]["role"], "finish")
        self.assertEqual(added["photo"]["gate"], 3)


class BruteForceDifferentialTests(unittest.TestCase):
    """Compare exact possible sets against exhaustive assignment enumeration
    with an independent ILP feasibility oracle (the project's simplex/B&B)."""

    def _oracle_feasible(self, state: BatchState, assignment: dict) -> bool:
        gates = sorted({1, *[c.a for c in state.active_calibrations],
                        *[c.b for c in state.active_calibrations],
                        *[p.gate for p in state.photos]})
        gate_index = {g: i for i, g in enumerate(gates)}
        system = build_calibration_system(state.active_calibrations, extra_gates=gates)
        constraints = list(system.constraints)
        photos = {p.id: p for p in state.photos}
        entries = {e.id: e for e in state.entries}
        for entry in state.entries:
            sp = photos[assignment[(entry.id, START)]]
            fp = photos[assignment[(entry.id, FINISH)]]
            edges = entry.interval_edges(sp.gate, fp.gate, sp.time, fp.time)
            # Convert the two difference edges into LinCon inequalities.
            for u, v, w in edges:
                # edge u->v w: x[v] - x[u] <= w
                coeffs = {}
                if v in gate_index:
                    coeffs[gate_index[v]] = coeffs.get(gate_index[v], 0) + 1
                if u in gate_index:
                    coeffs[gate_index[u]] = coeffs.get(gate_index[u], 0) - 1
                constraints.append(LinCon(coeffs, w))
        feasible, _assignment, _nodes = integer_feasible(
            len(gates), constraints, node_limit=50_000)
        return feasible

    def test_possible_sets_match_brute_force_random(self) -> None:
        import itertools

        rng = random.Random(20261203)
        for case in range(60):
            entry_count = rng.randint(1, 3)
            session_count = rng.randint(1, 2)
            sessions = tuple(SessionSpec(f"S{s}") for s in range(session_count))
            entries = []
            for i in range(entry_count):
                sid = f"S{i % session_count}"
                low = rng.randint(-8, 5)
                high = low + rng.randint(0, 12)
                entries.append(EntryRecord(f"E{i}", sid, low, high))

            gate_pool = [1, 2, 3, 4]
            photos = []
            photo_count = rng.randint(4, 10)
            for k in range(photo_count):
                role = START if k % 2 == 0 else FINISH
                gate = rng.choice(gate_pool)
                time = rng.randint(-5, 20)
                cand = [f"E{i}" for i in range(entry_count) if rng.random() < 0.6]
                if not cand and rng.random() < 0.7:
                    cand = [f"E{rng.randrange(entry_count)}"]
                photos.append(RawPhoto(f"P{k}", role, gate, time, cand))

            calibrations = []
            for _ in range(rng.randint(0, 3)):
                a, b = rng.sample(gate_pool, 2)
                low = rng.randint(-4, 4)
                high = low + rng.randint(0, 6)
                calibrations.append(Calibration(f"C{case}-{len(calibrations)}",
                                                 a, b, low, high))
            state = BatchState(
                batch_id=f"RAND{case}", sessions=sessions, entries=tuple(entries),
                photos=tuple(photos), active_calibrations=tuple(calibrations),
                calibration_version=1)

            result = analyze_batch(state)

            # Brute-force oracle over every slot domain.
            slots = [(e.id, role) for e in entries for role in (START, FINISH)]
            domains = []
            for eid, role in slots:
                domains.append([
                    p.id for p in photos
                    if p.role == role and eid in p.candidates
                ])
            oracle_possible = {slot: set() for slot in slots}
            oracle_any = False
            for combo in itertools.product(*domains):
                assignment = dict(zip(slots, combo))
                if len(set(combo)) != len(combo):
                    continue  # global photo no-reuse
                if self._oracle_feasible(state, assignment):
                    oracle_any = True
                    for slot, pid in assignment.items():
                        oracle_possible[slot].add(pid)

            if oracle_any:
                self.assertTrue(result.pairable,
                                f"case {case}: oracle found solution but solver said unpairable")
                solver_map = {(s.entry_id, s.role): set(s.possible_photo_ids)
                              for s in result.slots}
                for slot in slots:
                    self.assertEqual(
                        solver_map[slot], oracle_possible[slot],
                        f"case {case} slot {slot}: solver={solver_map[slot]} "
                        f"oracle={oracle_possible[slot]}")
            else:
                self.assertFalse(result.pairable,
                                  f"case {case}: oracle found no solution but solver said pairable "
                                  f"reason={result.reason_code}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
