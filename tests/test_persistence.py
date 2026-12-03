import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rinkpodium.cli import main as cli_main
from rinkpodium.model import Athlete, Calibration, Photo, Race
from rinkpodium.podium import PodiumReceiver
from rinkpodium.scenario import run_main_change_case, run_reissue_case
from rinkpodium.service import TimingService


class PersistentPodiumFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_main_case_issues_once_and_rejects_later_champion(self) -> None:
        result = run_main_change_case(self.root / "main")
        self.assertTrue(result["all_assertions_passed"] if "all_assertions_passed" in result else all(
            result["assertions"].values()
        ))
        assertions = result["assertions"]
        for name, value in assertions.items():
            self.assertTrue(value, f"{name} failed: {assertions}")

        # The ledger is durable across a new receiver instance.
        reopened = PodiumReceiver(self.root / "main")
        issuances = reopened.list_issuances("MAIN-CHAMPION-CHANGE")
        self.assertEqual(len(issuances), 1)
        self.assertEqual(issuances[0]["athlete_id"], "A")
        self.assertEqual(issuances[0]["calibration_version"], 1)
        decisions = {d["request_id"]: d["status"] for d in reopened.list_decisions()}
        self.assertEqual(decisions["REQ-000002"], "ISSUED")
        self.assertEqual(decisions["REQ-000005"], "REJECTED_DUPLICATE")

    def test_reissue_only_after_explicit_rejection(self) -> None:
        result = run_reissue_case(self.root / "reissue")
        for name, value in result["assertions"].items():
            self.assertTrue(value, f"{name} failed: {result['assertions']}")
        receiver = PodiumReceiver(self.root / "reissue")
        issuances = receiver.list_issuances("REISSUE-NO-PRIOR-ISSUANCE")
        self.assertEqual(len(issuances), 1)
        self.assertEqual(issuances[0]["athlete_id"], "B")
        self.assertEqual(issuances[0]["calibration_version"], 3)

    def test_calibration_update_and_request_are_durable_without_podium_online(self) -> None:
        root = self.root / "offline"
        timing = TimingService(root, scope_id="offline-test")
        race = Race(
            "OFFLINE-RACE",
            (
                Athlete("A", Photo(1, 0), Photo(2, 10)),
                Athlete("B", Photo(1, 0), Photo(2, 11)),
            ),
        )
        timing.add_race(race)
        version, calibration_message = timing.submit_calibration("C1", 1, 2, 0, 10)
        submission = timing.request_medal("OFFLINE-RACE")

        # No PodiumReceiver has processed anything; both messages are queued.
        self.assertEqual(timing.queue.pending_count(), 2)
        self.assertTrue((root / "queue" / "pending" / f"{calibration_message}.json").exists())
        self.assertTrue((root / "queue" / "pending" / f"{submission.message_id}.json").exists())

        receiver = PodiumReceiver(root)
        outcomes = receiver.process_once()
        statuses = [o["status"] for o in outcomes]
        self.assertIn("CALIBRATION_VERSION_STORED", statuses)
        self.assertIn("ISSUED", statuses)
        timing.sync_podium_outcomes()

        request = timing.store.get_request(submission.request_id)
        self.assertEqual(request["status"], "ISSUED")
        mirror = timing.store.connect().execute(
            "SELECT athlete_id, calibration_version FROM issuance_mirrors WHERE race_id=?",
            ("OFFLINE-RACE",),
        ).fetchone()
        self.assertEqual(mirror["athlete_id"], "A")
        self.assertEqual(mirror["calibration_version"], version.version)

        # Restart and process an empty queue; ledger remains.
        restarted = PodiumReceiver(root)
        self.assertEqual(restarted.process_once(), [])
        self.assertEqual(len(restarted.list_issuances("OFFLINE-RACE")), 1)

    def test_processing_messages_are_recovered_after_receiver_restart(self) -> None:
        root = self.root / "recovery"
        timing = TimingService(root, scope_id="recovery")
        race = Race(
            "RECOVERY-RACE",
            (
                Athlete("A", Photo(1, 0), Photo(2, 10)),
                Athlete("B", Photo(1, 0), Photo(2, 11)),
            ),
        )
        timing.add_race(race)
        timing.submit_calibration("C1", 1, 2, 0, 10)
        timing.request_medal("RECOVERY-RACE")

        # Claim both messages but simulate a crash before processing/ack.
        first = timing.queue.claim()
        second = timing.queue.claim()
        self.assertIsNotNone(first and first["kind"] == "CALIBRATION_UPDATE")
        self.assertIsNotNone(second and second["kind"] == "MEDAL_REQUEST")
        self.assertEqual(len(list((root / "queue" / "processing").glob("*.json"))), 2)

        # A new persistent receiver recovers and processes the backlog.
        receiver = PodiumReceiver(root)
        outcomes = receiver.process_once()
        self.assertIn("ISSUED", [o["status"] for o in outcomes])
        self.assertEqual(len(receiver.list_issuances("RECOVERY-RACE")), 1)

    def test_cli_demo_command_passes_in_fresh_directory(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli_main(["demo", "--data-dir", str(self.root / "cli-demo")])
        self.assertEqual(code, 0, output.getvalue())
        self.assertIn("全部关键断言通过: True", output.getvalue())
        report_path = self.root / "cli-report.json"
        with redirect_stdout(io.StringIO()):
            code = cli_main([
                "demo", "--data-dir", str(self.root / "cli-demo-2"),
                "--report-out", str(report_path), "--json",
            ])
        self.assertEqual(code, 0)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertTrue(report["all_assertions_passed"])


if __name__ == "__main__":
    unittest.main()
