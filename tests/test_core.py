import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rinkpodium.leaderboard import (
    FLAG_POSSIBLE_TIE,
    FLAG_UNBOUNDED_DECIDABLE,
    STATUS_ORDER_REVERSAL,
    evaluate_race,
)
from rinkpodium.model import Athlete, Calibration, Photo, Race
from rinkpodium.scenario import crossing_example_race, stable_example_race


def delta_calibration(low: int = 0, high: int = 10, cid: str = "delta") -> Calibration:
    return Calibration(cid, 1, 2, low, high)


class LeaderboardSemanticsTests(unittest.TestCase):
    def test_stable_overlapping_ranges_still_has_constant_winner(self) -> None:
        report = evaluate_race(stable_example_race(), [delta_calibration()], 1)
        self.assertTrue(report.feasible)
        self.assertEqual(report.guaranteed_champion, "A")
        self.assertTrue(report.medal_allowed)
        pair = report.pair_reports[0]
        self.assertTrue(pair.a_always_faster)
        self.assertFalse(pair.b_always_faster)
        self.assertFalse(pair.tie_possible)
        self.assertEqual(str(pair.max_difference), "-1")
        self.assertEqual(str(pair.min_difference), "-1")
        self.assertEqual(report.relations[0].guaranteed_min_margin.numerator, 1)

    def test_crossing_expressions_cannot_award_and_integer_tie_is_absent(self) -> None:
        report = evaluate_race(crossing_example_race(), [delta_calibration()], 1)
        self.assertIsNone(report.guaranteed_champion)
        self.assertFalse(report.medal_allowed)
        pair = report.pair_reports[0]
        self.assertEqual(pair.status, STATUS_ORDER_REVERSAL)
        self.assertFalse(pair.tie_possible)  # equality would require delta = 1/2
        self.assertTrue(pair.a_faster_possible)
        self.assertTrue(pair.b_faster_possible)
        self.assertIn("order_can_reverse", report.special_sections)

    def test_integer_tie_is_detected_when_parity_allows_it(self) -> None:
        race = Race(
            "TIE-PARITY",
            (
                Athlete("A", Photo(1, 0), Photo(2, 10)),   # 10 + delta
                Athlete("B", Photo(2, 0), Photo(1, 12)),   # 12 - delta
            ),
        )
        report = evaluate_race(race, [delta_calibration(0, 2, "delta-0-2")], 1)
        pair = report.pair_reports[0]
        self.assertTrue(pair.tie_possible)  # delta = 1
        self.assertTrue(pair.a_faster_possible and pair.b_faster_possible)
        self.assertIn(FLAG_POSSIBLE_TIE, report.special_sections)
        self.assertFalse(report.medal_allowed)

    def test_unbounded_offsets_do_not_block_comparison_when_shift_cancels(self) -> None:
        # Gate 2 has no calibration at all: its common offset is unbounded.
        report = evaluate_race(stable_example_race(), [], None)
        self.assertTrue(report.system_unbounded)
        self.assertEqual(report.guaranteed_champion, "A")
        self.assertTrue(report.medal_allowed)
        self.assertIn(FLAG_UNBOUNDED_DECIDABLE, report.special_sections)
        pair = report.pair_reports[0]
        self.assertTrue(pair.a_always_faster)
        self.assertFalse(pair.free_translation_affects_difference)

    def test_unique_champion_can_exist_when_other_pairs_are_ambiguous(self) -> None:
        race = Race(
            "THREE-PARTIAL",
            (
                Athlete("A", Photo(1, 10), Photo(1, 10)),       # exact 0
                Athlete("B", Photo(1, 0), Photo(2, 1)),          # 1 + delta
                Athlete("C", Photo(2, 0), Photo(1, 11)),         # 11 - delta
            ),
        )
        report = evaluate_race(race, [delta_calibration(0, 10)], 1)
        self.assertEqual(report.guaranteed_champion, "A")
        self.assertTrue(report.medal_allowed)
        leaders = {(r.leader, r.follower) for r in report.relations}
        self.assertIn(("A", "B"), leaders)
        self.assertIn(("A", "C"), leaders)
        self.assertNotIn(("B", "C"), leaders)
        self.assertEqual(len(report.unresolved_pairs), 1)

    def test_multiple_unbounded_components_are_independent(self) -> None:
        race = Race(
            "MULTI-FREE",
            (
                Athlete("A", Photo(2, 0), Photo(3, 0)),   # offset[3] - offset[2]
                Athlete("B", Photo(1, 0), Photo(1, 0)),   # exact zero
            ),
        )
        report = evaluate_race(race, [], None)
        pair = report.pair_reports[0]
        self.assertTrue(report.system_unbounded)
        self.assertTrue(pair.free_translation_affects_difference)
        self.assertTrue(pair.tie_possible)  # choose the two free translations equal
        self.assertFalse(report.medal_allowed)
        self.assertEqual(pair.status, "TIE_AND_ORDER_CAN_REVERSE")

    def test_contradictory_calibrations_are_separate(self) -> None:
        bad = [
            Calibration("c1", 1, 2, 0, 2),
            Calibration("c2", 1, 2, 3, 4),
        ]
        report = evaluate_race(stable_example_race(), bad, 1)
        self.assertFalse(report.feasible)
        self.assertEqual(report.status, "CALIBRATION_CONTRADICTION")
        self.assertFalse(report.medal_allowed)
        self.assertIsNotNone(report.contradiction)
        self.assertIn("calibration_contradiction", report.special_sections)
        self.assertEqual(report.board["guaranteed_relations"], [])

    def test_negative_integer_results_are_supported(self) -> None:
        race = Race(
            "NEGATIVE",
            (
                Athlete("NEG", Photo(1, 10), Photo(1, -5)),  # -15
                Athlete("ZERO", Photo(1, 0), Photo(1, -3)),   # -3
            ),
        )
        report = evaluate_race(race, [], None)
        self.assertEqual(report.guaranteed_champion, "NEG")
        self.assertTrue(report.medal_allowed)
        self.assertEqual(str(report.relations[0].guaranteed_min_margin), "12")

    def test_solver_matches_brute_force_on_random_bounded_systems(self) -> None:
        import itertools
        import random

        from rinkpodium.model import Affine
        from rinkpodium.solver import build_calibration_system

        rng = random.Random(424242)
        for case in range(80):
            gate_count = rng.randint(2, 4)
            gates = list(range(1, gate_count + 1))
            truth = {g: rng.randint(-3, 3) for g in gates}
            truth[1] = 0
            calibrations = []
            cid = 0
            for gate in gates[1:]:
                source = rng.choice(gates[:gate - 1] or [1])
                target = gate
                diff = truth[target] - truth[source]
                low = diff - rng.randint(0, 2)
                high = diff + rng.randint(0, 2)
                cid += 1
                calibrations.append(Calibration(f"tree-{cid}", source, target, low, high))
            for _ in range(rng.randint(0, 2)):
                source, target = rng.sample(gates, 2)
                diff = truth[target] - truth[source]
                low = diff - rng.randint(0, 1)
                high = diff + rng.randint(0, 1)
                cid += 1
                calibrations.append(Calibration(f"extra-{cid}", source, target, low, high))

            system = build_calibration_system(calibrations, extra_gates=gates)
            if not system.feasible:
                continue
            ranges = []
            for gate in gates:
                low = system.lower_bounds[gate]
                high = system.upper_bounds[gate]
                self.assertLessEqual(high - low, 40)
                ranges.append(range(low, high + 1))
            points = []
            for values in itertools.product(*ranges):
                offsets = dict(zip(gates, values))
                if all(c.low <= offsets[c.b] - offsets[c.a] <= c.high for c in calibrations):
                    points.append(values)
            self.assertTrue(points)
            expression = Affine(
                rng.randint(-5, 5),
                {g: rng.randint(-2, 2) for g in gates if rng.random() < 0.7},
            )
            values = [expression.evaluate(dict(zip(gates, point))) for point in points]
            self.assertEqual(int(system.extreme(expression, "max").value), max(values))
            self.assertEqual(int(system.extreme(expression, "min").value), min(values))
            zero, _, _ = system.zero_feasible(expression)
            self.assertEqual(zero, any(value == 0 for value in values))


if __name__ == "__main__":
    unittest.main()
