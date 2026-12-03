"""End-to-end simulation of the specification's required example sequence.

The simulation uses real persistent SQLite ledgers and the durable file queue.
It can run entirely in a temporary directory or in a caller-provided directory.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from .leaderboard import RaceReport, evaluate_race
from .model import Athlete, Calibration, Photo, Race
from .podium import PodiumReceiver
from .service import TimingService


def stable_example_race() -> Race:
    """10+delta versus 11+delta with delta in [0, 10]."""
    return Race(
        id="EXAMPLE-STABLE",
        name="成绩范围相交但第一人恒快",
        athletes=(
            Athlete("A", Photo(gate=1, time=0), Photo(gate=2, time=10), name="第一人"),
            Athlete("B", Photo(gate=1, time=0), Photo(gate=2, time=11), name="第二人"),
        ),
    )


def crossing_example_race() -> Race:
    """10+delta versus 11-delta with delta in [0, 10]."""
    return Race(
        id="EXAMPLE-CROSSING",
        name="胜负随 delta 反转",
        athletes=(
            Athlete("A", Photo(gate=1, time=0), Photo(gate=2, time=10), name="甲"),
            Athlete("B", Photo(gate=2, time=0), Photo(gate=1, time=11), name="乙"),
        ),
    )


def prompt_examples() -> dict[str, Any]:
    calibration = Calibration("EXAMPLE-DELTA-0-10", 1, 2, 0, 10)
    stable = evaluate_race(stable_example_race(), [calibration], 1)
    crossing = evaluate_race(crossing_example_race(), [calibration], 1)
    return {
        "stable_10_plus_delta_vs_11_plus_delta": stable.to_dict(),
        "crossing_10_plus_delta_vs_11_minus_delta": crossing.to_dict(),
    }


def _medal_outcome(outcomes: list[dict[str, Any]], request_id: str) -> dict[str, Any] | None:
    for outcome in outcomes:
        if outcome.get("request_id") == request_id and outcome.get("status") in {
            "ISSUED",
            "REJECTED_DUPLICATE",
            "REJECTED_NOT_ELIGIBLE",
        }:
            return outcome
    return None


def _report_summary(report: RaceReport) -> dict[str, Any]:
    return {
        "race_id": report.race_id,
        "status": report.status,
        "feasible": report.feasible,
        "calibration_version": report.calibration_version,
        "guaranteed_champion": report.guaranteed_champion,
        "medal_allowed": report.medal_allowed,
        "offset_space_unbounded": report.system_unbounded,
        "special_sections": {
            key: [item.get("status") or item.get("reason") for item in items]
            for key, items in report.special_sections.items()
        },
        "relations": report.board["guaranteed_relations"],
        "pair_statuses": [
            {
                "pair": f"{p.athlete_a} vs {p.athlete_b}",
                "status": p.status,
                "tie_possible": p.tie_possible,
                "a_faster_possible": p.a_faster_possible,
                "b_faster_possible": p.b_faster_possible,
                "max_difference": p.max_difference and str(p.max_difference),
                "min_difference": p.min_difference and str(p.min_difference),
            }
            for p in report.pair_reports
        ],
    }


def run_main_change_case(root: Path) -> dict[str, Any]:
    """Actual issuance before correction; duplicate request after champion change."""
    root.mkdir(parents=True, exist_ok=True)
    timing = TimingService(root, scope_id="main-change")
    podium = PodiumReceiver(root)
    transcript: list[dict[str, Any]] = []

    race = Race(
        id="MAIN-CHAMPION-CHANGE",
        name="更正导致冠军更换：先实发，后请求不执行",
        athletes=(
            Athlete("A", Photo(1, 0), Photo(2, 10), name="旧标定冠军甲"),
            Athlete("B", Photo(2, 0), Photo(1, 20), name="更正后冠军乙"),
        ),
    )
    timing.add_race(race)
    transcript.append({"step": "add_race", "race": race.to_dict()})

    v1, cal_msg_1 = timing.submit_calibration("CAL-MAIN-OLD-0-4", 1, 2, 0, 4,
                                              note="旧标定：delta 在 0..4")
    board_v1 = timing.board(race.id, v1.version)
    transcript.append({
        "step": "submit_old_calibration_v1",
        "message_id": cal_msg_1,
        "calibration_version": v1.version,
        "board": _report_summary(board_v1),
    })

    first_request = timing.request_medal(race.id)
    pending_before_podium = timing.queue.pending_count()
    transcript.append({
        "step": "first_medal_request_queued_while_podium_offline",
        "request_id": first_request.request_id,
        "message_id": first_request.message_id,
        "pending_queue_count": pending_before_podium,
        "board_champion": first_request.report.guaranteed_champion,
    })

    first_outcomes = podium.process_once()
    first_outcome = _medal_outcome(first_outcomes, first_request.request_id)
    timing.sync_podium_outcomes()
    transcript.append({
        "step": "podium_processed_first_request",
        "outcome": first_outcome,
        "all_outcome_statuses": [o.get("status") for o in first_outcomes],
    })

    # A new receiver instance proves the podium ledger is persistent.
    reopened_podium = PodiumReceiver(root)
    ledger_after_first = reopened_podium.list_issuances(race.id)
    transcript.append({
        "step": "reopen_podium_and_read_persistent_ledger",
        "issuance_count": len(ledger_after_first),
        "issuances": ledger_after_first,
    })

    v2, revoke_msg = timing.revoke_calibration("CAL-MAIN-OLD-0-4")
    board_revoked = timing.board(race.id, v2.version)
    transcript.append({
        "step": "revoke_old_calibration_v2",
        "message_id": revoke_msg,
        "calibration_version": v2.version,
        "board": _report_summary(board_revoked),
    })

    v3, new_cal_msg = timing.submit_calibration("CAL-MAIN-NEW-6-10", 1, 2, 6, 10,
                                               note="更正标定：delta 在 6..10")
    board_corrected = timing.board(race.id, v3.version)
    transcript.append({
        "step": "submit_corrected_calibration_v3",
        "message_id": new_cal_msg,
        "calibration_version": v3.version,
        "board": _report_summary(board_corrected),
    })

    second_request = timing.request_medal(race.id)
    transcript.append({
        "step": "second_medal_request_after_champion_change",
        "request_id": second_request.request_id,
        "message_id": second_request.message_id,
        "board_champion": second_request.report.guaranteed_champion,
        "medal_allowed_by_timing": second_request.report.medal_allowed,
    })

    correction_outcomes = reopened_podium.process_once()
    second_outcome = _medal_outcome(correction_outcomes, second_request.request_id)
    timing.sync_podium_outcomes()
    transcript.append({
        "step": "podium_processed_correction_and_duplicate_request",
        "outcome": second_outcome,
        "all_outcome_statuses": [o.get("status") for o in correction_outcomes],
    })

    final_podium = PodiumReceiver(root)
    final_issuances = final_podium.list_issuances(race.id)
    decisions = final_podium.list_decisions(race.id)
    requests = timing.store.list_requests(race_id=race.id, scope_id=timing.scope_id)
    return {
        "case": "main-change",
        "root": str(root),
        "transcript": transcript,
        "final": {
            "issuance_count": len(final_issuances),
            "issuances": final_issuances,
            "decisions": decisions,
            "timing_requests": requests,
            "public_board_after_correction": board_corrected.to_dict(),
        },
        "assertions": {
            "first_request_issued": first_outcome is not None and first_outcome["status"] == "ISSUED",
            "first_issuance_champion_A": bool(final_issuances) and final_issuances[0]["athlete_id"] == "A",
            "first_issuance_uses_version_1": bool(final_issuances) and final_issuances[0]["calibration_version"] == 1,
            "second_request_not_executed": second_outcome is not None and second_outcome["status"] == "REJECTED_DUPLICATE",
            "exactly_one_issuance": len(final_issuances) == 1,
            "corrected_public_champion_B": board_corrected.guaranteed_champion == "B",
            "revocation_leaves_no_guaranteed_champion": (
                board_revoked.guaranteed_champion is None and not board_revoked.medal_allowed
            ),
            "revocation_exposes_possible_tie_or_reversal": (
                bool(board_revoked.special_sections)
            ),
        },
    }


def run_reissue_case(root: Path) -> dict[str, Any]:
    """First request is explicitly rejected; after correction a first medal issues."""
    root.mkdir(parents=True, exist_ok=True)
    timing = TimingService(root, scope_id="reissue-allowed")
    podium = PodiumReceiver(root)
    transcript: list[dict[str, Any]] = []

    race = crossing_example_race()
    race = Race(id="REISSUE-NO-PRIOR-ISSUANCE", name="首次未实发，更正后可改签",
                athletes=race.athletes)
    timing.add_race(race)

    v1, _ = timing.submit_calibration("CAL-REISSUE-0-10", 1, 2, 0, 10)
    board_ambiguous = timing.board(race.id, v1.version)
    transcript.append({"step": "ambiguous_initial_calibration", "board": _report_summary(board_ambiguous)})

    first = timing.request_medal(race.id)
    first_outcomes = podium.process_once()
    first_outcome = _medal_outcome(first_outcomes, first.request_id)
    timing.sync_podium_outcomes()
    issuance_count_after_first = len(podium.list_issuances(race.id))
    transcript.append({
        "step": "first_request_rejected_without_issuance",
        "request_id": first.request_id,
        "outcome": first_outcome,
        "issuance_count": issuance_count_after_first,
    })

    timing.revoke_calibration("CAL-REISSUE-0-10")
    v3, _ = timing.submit_calibration("CAL-REISSUE-FIXED-2-4", 1, 2, 2, 4)
    board_fixed = timing.board(race.id, v3.version)
    transcript.append({"step": "corrected_calibration", "version": v3.version,
                       "board": _report_summary(board_fixed)})

    second = timing.request_medal(race.id)
    second_outcomes = podium.process_once()
    second_outcome = _medal_outcome(second_outcomes, second.request_id)
    timing.sync_podium_outcomes()

    final_podium = PodiumReceiver(root)
    issuances = final_podium.list_issuances(race.id)
    transcript.append({
        "step": "second_request_issued_after_explicit_no_issuance",
        "request_id": second.request_id,
        "outcome": second_outcome,
        "issuances": issuances,
    })
    return {
        "case": "reissue-after-rejection",
        "root": str(root),
        "transcript": transcript,
        "final": {"issuances": issuances,
                  "requests": timing.store.list_requests(race_id=race.id, scope_id=timing.scope_id)},
        "assertions": {
            "first_rejected_not_eligible": first_outcome is not None
            and first_outcome["status"] == "REJECTED_NOT_ELIGIBLE",
            "no_issuance_after_first": issuance_count_after_first == 0,
            "corrected_champion_B": board_fixed.guaranteed_champion == "B",
            "second_issued": second_outcome is not None and second_outcome["status"] == "ISSUED",
            "one_issuance": len(issuances) == 1,
            "issued_champion_B": bool(issuances) and issuances[0]["athlete_id"] == "B",
            "issued_version": bool(issuances) and issuances[0]["calibration_version"] == v3.version,
        },
    }


def run_demo(data_dir: str | Path | None = None) -> dict[str, Any]:
    if data_dir is None:
        base = Path(tempfile.mkdtemp(prefix="rink-podium-demo-"))
        temporary = True
    else:
        base = Path(data_dir)
        base.mkdir(parents=True, exist_ok=True)
        temporary = False

    examples = prompt_examples()
    main_case = run_main_change_case(base / "main-change")
    reissue_case = run_reissue_case(base / "reissue")
    result = {
        "base_dir": str(base),
        "temporary": temporary,
        "prompt_examples": examples,
        "main_change_case": main_case,
        "reissue_case": reissue_case,
        "all_assertions_passed": all(
            all(case["assertions"].values()) for case in (main_case, reissue_case)
        ),
    }
    return result


def write_demo_report(result: dict[str, Any], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
    return path
