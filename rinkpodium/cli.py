"""Command-line interface for the timing calibration and podium simulation."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from .leaderboard import RaceReport
from .model import Race
from .podium import PodiumReceiver
from .scenario import run_demo, write_demo_report
from .service import TimingService


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def render_report_text(report: RaceReport) -> str:
    lines: list[str] = []
    title = f"场次 {report.race_id}"
    if report.race_name:
        title += f"（{report.race_name}）"
    lines.append(title)
    lines.append(f"标定版本: {report.calibration_version} | 状态: {report.status}")

    if report.contradiction:
        lines.append("")
        lines.append("【标定矛盾：单独显示，不发布任何排名或奖牌】")
        lines.append(report.contradiction["message"])
        for edge in report.contradiction.get("negative_cycle", []):
            lines.append(
                f"  负环边: gate {edge['a']} -> gate {edge['b']} "
                f"weight={edge['weight']} calibration={edge['calibration_id']}"
            )
        return "\n".join(lines)

    lines.append("")
    lines.append("【所有可行整数偏移真相下都严格成立的领先关系】")
    if report.relations:
        for relation in report.relations:
            lines.append(
                f"  {relation.leader} 严格领先 {relation.follower}；"
                f"最小时间优势 {relation.guaranteed_min_margin}"
            )
    else:
        lines.append("  （没有可发布的严格领先人际关系）")

    lines.append("")
    lines.append(f"确定唯一冠军: {report.guaranteed_champion or '无'}")
    lines.append(f"颁奖台奖牌许可: {'允许签发一块' if report.medal_allowed else '不允许'}")

    special_titles = {
        "unbounded_offsets_but_comparison_decidable": "【偏移无界，但本组比较仍可判定】",
        "possible_tie": "【可能并列：单独显示】",
        "order_can_reverse": "【胜负可能反转：单独显示】",
    }
    for key, title_text in special_titles.items():
        items = report.special_sections.get(key)
        if not items:
            continue
        lines.append("")
        lines.append(title_text)
        for item in items:
            pair = f"{item['athlete_a']} vs {item['athlete_b']}"
            lines.append(f"  - {pair}: {item.get('explanation', item.get('status'))}")

    unresolved = [report.to_dict() for report in report.unresolved_pairs]
    if report.contradiction:
        unresolved = []
    if unresolved:
        lines.append("")
        lines.append("【未达发布标准的配对】")
        for item in unresolved:
            lines.append(
                f"  - {item['athlete_a']} vs {item['athlete_b']}: "
                f"{item['status']}（可能并列={item['tie_possible']}，"
                f"A可能快={item['a_faster_possible']}，B可能快={item['b_faster_possible']}）"
            )
    return "\n".join(lines)


def render_demo_text(result: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("=== 旱冰计时标定与持久颁奖台端到端模拟 ===")
    lines.append(f"数据目录: {result['base_dir']}")
    lines.append(f"全部关键断言通过: {result['all_assertions_passed']}")

    examples = result["prompt_examples"]
    stable = examples["stable_10_plus_delta_vs_11_plus_delta"]
    crossing = examples["crossing_10_plus_delta_vs_11_minus_delta"]
    lines.append("")
    lines.append("【题目例 1】10+δ 对 11+δ，δ∈[0,10]")
    lines.append(
        f"  状态={stable['status']}，冠军={stable['guaranteed_champion']}，"
        f"可发牌={stable['medal_allowed']}；关系="
        f"{[(r['leader'], r['follower'], r['guaranteed_min_margin']) for r in stable['public_leaderboard']['guaranteed_relations']]}"
    )
    lines.append("【题目例 2】10+δ 对 11-δ，δ∈[0,10]")
    pair = crossing["pair_reports"][0]
    lines.append(
        f"  状态={crossing['status']}，冠军={crossing['guaranteed_champion']}，"
        f"可发牌={crossing['medal_allowed']}；配对状态={pair['status']}，"
        f"整数并列可能={pair['tie_possible']}，A/B 各自可能快="
        f"{pair['a_faster_possible']}/{pair['b_faster_possible']}"
    )

    main = result["main_change_case"]
    lines.append("")
    lines.append("【主场景：更正导致冠军更换】")
    lines.append(f"  断言: {json.dumps(main['assertions'], ensure_ascii=False)}")
    for issuance in main["final"]["issuances"]:
        lines.append(
            f"  实发记录: {issuance['id']} 冠军={issuance['athlete_id']} "
            f"所用标定版=v{issuance['calibration_version']} request={issuance['request_id']}"
        )
    for decision in main["final"]["decisions"]:
        lines.append(
            f"  颁奖台决定: request={decision['request_id']} status={decision['status']} "
            f"executed={bool(decision['executed'])}"
        )

    reissue = result["reissue_case"]
    lines.append("")
    lines.append("【改签规则场景：第一次明确未实发，更正后签发】")
    lines.append(f"  断言: {json.dumps(reissue['assertions'], ensure_ascii=False)}")
    for issuance in reissue["final"]["issuances"]:
        lines.append(
            f"  实发记录: {issuance['id']} 冠军={issuance['athlete_id']} "
            f"所用标定版=v{issuance['calibration_version']}"
        )
    return "\n".join(lines)


def _add_timing_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--data-dir", default="rink_data", help="persistent root directory")
    parser.add_argument("--scope", default="default", help="calibration/race scope")
    parser.add_argument(
        "--correction-sign",
        choices=("plus", "minus"),
        default="plus",
        help="plus: corrected=local+offset; minus: corrected=local-offset (clock-error convention)",
    )


def _correction_sign(args: argparse.Namespace) -> int:
    return -1 if getattr(args, "correction_sign", "plus") == "minus" else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m rinkpodium.cli",
                                     description="Exact uncertain timing leaderboard and persistent podium")
    subparsers = parser.add_subparsers(dest="command", required=True)

    demo = subparsers.add_parser("demo", help="run the complete required simulation")
    demo.add_argument("--data-dir", default=None, help="directory for persistent simulation data (default: temporary)")
    demo.add_argument("--report-out", default=None, help="write full JSON result to this path")
    demo.add_argument("--json", action="store_true", help="print full JSON instead of text transcript")

    add_race = subparsers.add_parser("add-race", help="add a race from a JSON file")
    _add_timing_args(add_race)
    add_race.add_argument("--file", required=True)

    calibration = subparsers.add_parser("calibration", help="manage calibrations")
    cal_sub = calibration.add_subparsers(dest="cal_command", required=True)

    cal_add = cal_sub.add_parser("add", help="submit a revocable interval calibration")
    _add_timing_args(cal_add)
    cal_add.add_argument("--id", required=True)
    cal_add.add_argument("--a", type=int, required=True, help="lower-offset gate A")
    cal_add.add_argument("--b", type=int, required=True, help="higher-offset gate B")
    cal_add.add_argument("--low", type=int, required=True)
    cal_add.add_argument("--high", type=int, required=True)
    cal_add.add_argument("--note", default=None)

    cal_revoke = cal_sub.add_parser("revoke", help="revoke a calibration")
    _add_timing_args(cal_revoke)
    cal_revoke.add_argument("--id", required=True)

    board = subparsers.add_parser("board", help="evaluate and print the public board")
    _add_timing_args(board)
    board.add_argument("--race", required=True)
    board.add_argument("--version", type=int, default=None)
    board.add_argument("--json", action="store_true")

    request = subparsers.add_parser("request-medal", help="queue a medal request for the podium")
    _add_timing_args(request)
    request.add_argument("--race", required=True)
    request.add_argument("--json", action="store_true")

    sync = subparsers.add_parser("sync-outcomes", help="import podium outcome files into timing state")
    _add_timing_args(sync)

    podium = subparsers.add_parser("podium", help="independent persistent podium receiver")
    podium_sub = podium.add_subparsers(dest="podium_command", required=True)

    process = podium_sub.add_parser("process", help="process all currently queued messages once")
    process.add_argument("--data-dir", default="rink_data")
    process.add_argument("--json", action="store_true")

    ledger = podium_sub.add_parser("ledger", help="print persistent medal ledger")
    ledger.add_argument("--data-dir", default="rink_data")
    ledger.add_argument("--race", default=None)
    ledger.add_argument("--json", action="store_true")

    serve = podium_sub.add_parser("serve", help="continuously poll and process the queue")
    serve.add_argument("--data-dir", default="rink_data")
    serve.add_argument("--interval", type=float, default=0.1)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        result = run_demo(args.data_dir)
        if args.report_out:
            report_path = write_demo_report(result, args.report_out)
            print(f"Full JSON report written to {report_path}", file=sys.stderr)
        if args.json:
            _print_json(result)
        else:
            print(render_demo_text(result))
        return 0 if result["all_assertions_passed"] else 2

    if args.command == "add-race":
        service = TimingService(
            args.data_dir,
            scope_id=args.scope,
            correction_sign=_correction_sign(args),
        )
        race_data = json.loads(Path(args.file).read_text(encoding="utf-8"))
        race = Race.from_dict(race_data)
        service.add_race(race)
        print(f"added race {race.id} with {len(race.athletes)} athletes to {args.data_dir}")
        return 0

    if args.command == "calibration":
        service = TimingService(
            args.data_dir,
            scope_id=args.scope,
            correction_sign=_correction_sign(args),
        )
        if args.cal_command == "add":
            version, message_id = service.submit_calibration(
                args.id, args.a, args.b, args.low, args.high, args.note
            )
            print(json.dumps({"calibration_version": version.version,
                              "queue_message": message_id,
                              "calibrations": [c.to_dict() for c in version.calibrations]},
                             ensure_ascii=False, indent=2))
            return 0
        if args.cal_command == "revoke":
            version, message_id = service.revoke_calibration(args.id)
            print(json.dumps({"calibration_version": version.version,
                              "queue_message": message_id,
                              "active_calibration_ids": [c.id for c in version.active_calibrations]},
                             ensure_ascii=False, indent=2))
            return 0

    if args.command == "board":
        service = TimingService(
            args.data_dir,
            scope_id=args.scope,
            correction_sign=_correction_sign(args),
        )
        report = service.board(args.race, args.version)
        if args.json:
            _print_json(report.to_dict())
        else:
            print(render_report_text(report))
        return 0 if report.feasible else 1

    if args.command == "request-medal":
        service = TimingService(
            args.data_dir,
            scope_id=args.scope,
            correction_sign=_correction_sign(args),
        )
        submission = service.request_medal(args.race)
        if args.json:
            _print_json(submission.to_dict())
        else:
            print(f"queued {submission.request_id} as {submission.message_id}; "
                  f"timing report champion={submission.report.guaranteed_champion}, "
                  f"medal_allowed={submission.report.medal_allowed}")
        return 0

    if args.command == "sync-outcomes":
        service = TimingService(
            args.data_dir,
            scope_id=args.scope,
            correction_sign=_correction_sign(args),
        )
        outcomes = service.sync_podium_outcomes()
        print(f"synced {len(outcomes)} podium outcome files")
        return 0

    if args.command == "podium":
        receiver = PodiumReceiver(args.data_dir)
        if args.podium_command == "process":
            outcomes = receiver.process_once()
            if args.json:
                _print_json(outcomes)
            else:
                for outcome in outcomes:
                    print(f"{outcome.get('status')}: {outcome.get('request_id') or outcome.get('calibration_version')}")
                print(f"processed {len(outcomes)} message(s)")
            return 0

        if args.podium_command == "ledger":
            issuances = receiver.list_issuances(args.race)
            if args.json:
                _print_json(issuances)
            else:
                if not issuances:
                    print("no medal issuances")
                for issuance in issuances:
                    print(f"{issuance['id']} race={issuance['race_id']} champion={issuance['athlete_id']} "
                          f"calibration_version={issuance['calibration_version']} at={issuance['issued_at']}")
            return 0

        if args.podium_command == "serve":
            print(f"podium receiver serving {args.data_dir} (Ctrl-C to stop)", file=sys.stderr)
            while True:
                outcomes = receiver.process_once()
                if not outcomes:
                    time.sleep(args.interval)
                else:
                    for outcome in outcomes:
                        print(f"{outcome.get('status')}: {outcome.get('request_id') or outcome.get('calibration_version')}",
                              flush=True)
            return 0

    parser.error("unhandled command")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
