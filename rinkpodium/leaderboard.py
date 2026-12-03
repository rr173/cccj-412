"""Race evaluation: guaranteed ordering, possible ties, and medal eligibility."""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Mapping, Sequence

from .model import Affine, Calibration, CalibrationVersion, Race, result_expression
from .solver import CalibrationSystem, build_calibration_system

STATUS_CONTRADICTION = "CALIBRATION_CONTRADICTION"
STATUS_A_ALWAYS_FASTER = "A_ALWAYS_FASTER"
STATUS_B_ALWAYS_FASTER = "B_ALWAYS_FASTER"
STATUS_POSSIBLE_TIE = "POSSIBLE_TIE"
STATUS_ORDER_REVERSAL = "ORDER_CAN_REVERSE"
STATUS_TIE_AND_REVERSAL = "TIE_AND_ORDER_CAN_REVERSE"

FLAG_CONTRADICTION = "calibration_contradiction"
FLAG_UNBOUNDED_DECIDABLE = "unbounded_offsets_but_comparison_decidable"
FLAG_POSSIBLE_TIE = "possible_tie"
FLAG_ORDER_REVERSAL = "order_can_reverse"


def fraction_text(value: Fraction | int | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, Fraction):
        return str(value)
    return str(int(value))


def _affine_dict(expression: Affine) -> dict[str, Any]:
    return expression.to_dict()


@dataclass(frozen=True)
class PairReport:
    athlete_a: str
    athlete_b: str
    difference: Affine  # result_a - result_b; negative means A is faster
    status: str
    a_always_faster: bool
    b_always_faster: bool
    a_faster_possible: bool
    b_faster_possible: bool
    tie_possible: bool
    max_difference: Fraction | None
    min_difference: Fraction | None
    max_unbounded: bool
    min_unbounded: bool
    system_unbounded: bool
    free_translation_affects_difference: bool
    tie_search_nodes: int
    explanation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "athlete_a": self.athlete_a,
            "athlete_b": self.athlete_b,
            "difference_a_minus_b": _affine_dict(self.difference),
            "status": self.status,
            "a_always_strictly_faster": self.a_always_faster,
            "b_always_strictly_faster": self.b_always_faster,
            "a_faster_possible": self.a_faster_possible,
            "b_faster_possible": self.b_faster_possible,
            "tie_possible": self.tie_possible,
            "max_difference": fraction_text(self.max_difference),
            "min_difference": fraction_text(self.min_difference),
            "max_difference_unbounded": self.max_unbounded,
            "min_difference_unbounded": self.min_unbounded,
            "offset_space_unbounded": self.system_unbounded,
            "unbounded_translation_affects_pair": self.free_translation_affects_difference,
            "tie_search_nodes": self.tie_search_nodes,
            "explanation": self.explanation,
        }


@dataclass(frozen=True)
class OrderRelation:
    leader: str
    follower: str
    pair_status: str
    difference_leader_minus_follower: Affine
    guaranteed_min_margin: Fraction

    def to_dict(self) -> dict[str, Any]:
        return {
            "leader": self.leader,
            "follower": self.follower,
            "pair_status": self.pair_status,
            "difference_leader_minus_follower": _affine_dict(
                self.difference_leader_minus_follower
            ),
            "guaranteed_min_margin": fraction_text(self.guaranteed_min_margin),
        }


@dataclass(frozen=True)
class RaceReport:
    race_id: str
    race_name: str | None
    calibration_version: int | None
    correction_sign: int
    feasible: bool
    status: str
    system_unbounded: bool
    contradiction: dict[str, Any] | None
    pair_reports: tuple[PairReport, ...]
    relations: tuple[OrderRelation, ...]
    guaranteed_champion: str | None
    medal_allowed: bool
    special_sections: dict[str, list[dict[str, Any]]]
    board: dict[str, Any]

    def pair_between(self, x: str, y: str) -> PairReport | None:
        for report in self.pair_reports:
            if {report.athlete_a, report.athlete_b} == {x, y}:
                return report
        return None

    def x_always_beats_y(self, x: str, y: str) -> bool:
        report = self.pair_between(x, y)
        if report is None:
            return False
        if report.athlete_a == x and report.athlete_b == y:
            return report.a_always_faster
        return report.b_always_faster

    @property
    def unresolved_pairs(self) -> tuple[PairReport, ...]:
        return tuple(
            report
            for report in self.pair_reports
            if not (report.a_always_faster or report.b_always_faster)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "race_id": self.race_id,
            "race_name": self.race_name,
            "calibration_version": self.calibration_version,
            "correction_sign": self.correction_sign,
            "feasible_calibrations": self.feasible,
            "status": self.status,
            "offset_space_unbounded": self.system_unbounded,
            "contradiction": self.contradiction,
            "medal_allowed": self.medal_allowed,
            "guaranteed_champion": self.guaranteed_champion,
            "public_leaderboard": self.board,
            "unresolved_pairs": [p.to_dict() for p in self.unresolved_pairs],
            "special_sections": self.special_sections,
            "pair_reports": [p.to_dict() for p in self.pair_reports],
        }


def _component_uses_free_translation(
    expression: Affine, system: CalibrationSystem
) -> bool:
    """Whether any non-anchor component's unrestricted common shift remains.

    A component's common offset cancels from an expression only when the sum
    of that expression's coefficients over all gates in the component is zero.
    Distinct disconnected components have independent free translations.
    """
    for component in system.unbounded_components:
        coefficient_sum = sum(expression.coefficients.get(gate, 0) for gate in component)
        if coefficient_sum != 0:
            return True
    return False


def _analyze_pair(
    athlete_a: Any,
    athlete_b: Any,
    system: CalibrationSystem,
    correction_sign: int,
) -> PairReport:
    expression_a = result_expression(athlete_a, correction_sign)
    expression_b = result_expression(athlete_b, correction_sign)
    difference = expression_a - expression_b  # A - B

    max_result = system.extreme(difference, "max")
    min_result = system.extreme(difference, "min")
    max_unbounded = max_result.status == "unbounded"
    min_unbounded = min_result.status == "unbounded"
    max_d = None if max_unbounded else max_result.value
    min_d = None if min_unbounded else min_result.value

    tie_possible, _, tie_nodes = system.zero_feasible(difference)

    a_always = max_d is not None and max_d < 0
    b_always = min_d is not None and min_d > 0
    a_possible = min_unbounded or (min_d is not None and min_d < 0)
    b_possible = max_unbounded or (max_d is not None and max_d > 0)

    free_affects = _component_uses_free_translation(difference, system)

    if a_always:
        status = STATUS_A_ALWAYS_FASTER
        explanation = (
            f"在所有有效整数偏移真相下，{athlete_a.id} 的修正成绩都严格小于 "
            f"{athlete_b.id}（差最大为 {fraction_text(max_d)}）。"
        )
    elif b_always:
        status = STATUS_B_ALWAYS_FASTER
        explanation = (
            f"在所有有效整数偏移真相下，{athlete_b.id} 的修正成绩都严格小于 "
            f"{athlete_a.id}（差最小为 {fraction_text(min_d)}）。"
        )
    elif tie_possible and a_possible and b_possible:
        status = STATUS_TIE_AND_REVERSAL
        explanation = "存在可能并列的整数偏移，且胜负也可能随真相反转。"
    elif tie_possible:
        status = STATUS_POSSIBLE_TIE
        explanation = "存在至少一个有效整数偏移使两人成绩相等；因此不能发布严格领先关系。"
    else:
        status = STATUS_ORDER_REVERSAL
        explanation = "不同有效整数偏移会改变两人的严格先后；不存在所有真相下的固定领先者。"

    return PairReport(
        athlete_a=athlete_a.id,
        athlete_b=athlete_b.id,
        difference=difference,
        status=status,
        a_always_faster=a_always,
        b_always_faster=b_always,
        a_faster_possible=a_possible,
        b_faster_possible=b_possible,
        tie_possible=tie_possible,
        max_difference=max_d,
        min_difference=min_d,
        max_unbounded=max_unbounded,
        min_unbounded=min_unbounded,
        system_unbounded=system.unbounded_offsets,
        free_translation_affects_difference=free_affects,
        tie_search_nodes=tie_nodes,
        explanation=explanation,
    )


def evaluate_race(
    race: Race,
    calibrations: Sequence[Calibration] | CalibrationVersion,
    calibration_version: int | None = None,
    correction_sign: int = 1,
) -> RaceReport:
    """Evaluate one race under the currently valid calibration set."""
    if isinstance(calibrations, CalibrationVersion):
        version = calibration_version or calibrations.version
        active = calibrations.active_calibrations
    else:
        version = calibration_version
        active = tuple(c for c in calibrations if c.active)

    system = build_calibration_system(active, extra_gates=race.gates())

    if not system.feasible:
        cycle = [
            {"a": source, "b": target, "weight": weight, "calibration_id": label}
            for source, target, weight, label in system.conflict_cycle
        ]
        contradiction = {
            "message": "当前有效标定构成负权环，偏移约束矛盾，不存在任何真相。",
            "negative_cycle": cycle,
            "calibration_ids": sorted({edge["calibration_id"] for edge in cycle}),
        }
        board = {
            "rule": "Published board contains ONLY strict pairwise relations true for every feasible integer offset.",
            "guaranteed_relations": [],
            "guaranteed_ahead_of": {},
            "guaranteed_behind_by": {},
            "guaranteed_champion": None,
        }
        special = {FLAG_CONTRADICTION: [contradiction]}
        return RaceReport(
            race_id=race.id,
            race_name=race.name,
            calibration_version=version,
            correction_sign=correction_sign,
            feasible=False,
            status=STATUS_CONTRADICTION,
            system_unbounded=system.unbounded_offsets,
            contradiction=contradiction,
            pair_reports=(),
            relations=(),
            guaranteed_champion=None,
            medal_allowed=False,
            special_sections=special,
            board=board,
        )

    pairs: list[PairReport] = []
    athletes = race.athletes
    for i in range(len(athletes)):
        for j in range(i + 1, len(athletes)):
            pairs.append(_analyze_pair(athletes[i], athletes[j], system, correction_sign))

    relations: list[OrderRelation] = []
    possible_ties: list[dict[str, Any]] = []
    reversals: list[dict[str, Any]] = []
    unbounded_decidable: list[dict[str, Any]] = []

    for report in pairs:
        if report.a_always_faster:
            margin = -report.max_difference  # r_b - r_a minimum
            relation = OrderRelation(
                leader=report.athlete_a,
                follower=report.athlete_b,
                pair_status=report.status,
                difference_leader_minus_follower=report.difference,
                guaranteed_min_margin=margin,
            )
            relations.append(relation)
            if report.system_unbounded and not report.free_translation_affects_difference:
                unbounded_decidable.append(report.to_dict())
        elif report.b_always_faster:
            margin = report.min_difference  # r_a - r_b minimum when B is leader
            relation = OrderRelation(
                leader=report.athlete_b,
                follower=report.athlete_a,
                pair_status=report.status,
                difference_leader_minus_follower=Affine(
                    -report.difference.constant,
                    {g: -c for g, c in report.difference.coefficients.items()},
                ),
                guaranteed_min_margin=margin,
            )
            relations.append(relation)
            if report.system_unbounded and not report.free_translation_affects_difference:
                unbounded_decidable.append(report.to_dict())

        if report.tie_possible:
            possible_ties.append(report.to_dict())
        if report.a_faster_possible and report.b_faster_possible and not (
            report.a_always_faster or report.b_always_faster
        ):
            reversals.append(report.to_dict())

    champion: str | None = None
    for candidate in athletes:
        if all(
            candidate.id == other.id or self_x_always_beats_y(
                pairs, candidate.id, other.id
            )
            for other in athletes
        ):
            champion = candidate.id
            break

    guaranteed_ahead: dict[str, list[str]] = {a.id: [] for a in athletes}
    guaranteed_behind: dict[str, list[str]] = {a.id: [] for a in athletes}
    for relation in relations:
        guaranteed_ahead[relation.leader].append(relation.follower)
        guaranteed_behind[relation.follower].append(relation.leader)

    board = {
        "rule": "Published board contains ONLY strict pairwise relations true for every feasible integer offset.",
        "guaranteed_relations": [relation.to_dict() for relation in relations],
        "guaranteed_ahead_of": guaranteed_ahead,
        "guaranteed_behind_by": guaranteed_behind,
        "guaranteed_champion": champion,
    }

    unresolved = [
        report.to_dict()
        for report in pairs
        if not (report.a_always_faster or report.b_always_faster)
    ]

    special_sections: dict[str, list[dict[str, Any]]] = {}
    if system.unbounded_offsets and unbounded_decidable:
        special_sections[FLAG_UNBOUNDED_DECIDABLE] = unbounded_decidable
    if possible_ties:
        special_sections[FLAG_POSSIBLE_TIE] = possible_ties
    if reversals:
        special_sections[FLAG_ORDER_REVERSAL] = reversals

    if champion is not None:
        status = "UNIQUE_GUARANTEED_CHAMPION"
    elif special_sections.get(FLAG_POSSIBLE_TIE):
        status = "POSSIBLE_TIE"
    elif special_sections.get(FLAG_ORDER_REVERSAL):
        status = "ORDER_AMBIGUOUS"
    else:
        status = "NO_GUARANTEED_ORDER"

    return RaceReport(
        race_id=race.id,
        race_name=race.name,
        calibration_version=version,
        correction_sign=correction_sign,
        feasible=True,
        status=status,
        system_unbounded=system.unbounded_offsets,
        contradiction=None,
        pair_reports=tuple(pairs),
        relations=tuple(relations),
        guaranteed_champion=champion,
        medal_allowed=champion is not None,
        special_sections=special_sections,
        board=board,
    )


def self_x_always_beats_y(pairs: Sequence[PairReport], x: str, y: str) -> bool:
    for report in pairs:
        if report.athlete_a == x and report.athlete_b == y:
            return report.a_always_faster
        if report.athlete_a == y and report.athlete_b == x:
            return report.b_always_faster
    return False
