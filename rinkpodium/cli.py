"""Command-line interface for the timing calibration and podium simulation."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from .attribution import AttributionError
from .checkin import STATUS_TEXT, CheckinService
from .handover import AttributionService
from .leaderboard import RaceReport
from .model import Race
from .podium import PodiumReceiver
from .scenario import run_demo, write_demo_report
from .schedule import ScheduleService
from .service import TimingService


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def _add_data_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--data-dir", default="rink_data",
                        help="persistent root directory (same timing.db as the other commands)")


def _emit_command_result(args: argparse.Namespace, result: Any, text: str) -> int:
    if getattr(args, "json", False):
        _print_json(result)
    else:
        print(text)
    return 0


def _fail_attribution(error: AttributionError, as_json: bool) -> int:
    if as_json:
        _print_json(error.to_dict())
    else:
        print(f"错误 [{error.code}] {error.message}", file=sys.stderr)
        if error.details:
            print(json.dumps(error.details, ensure_ascii=False, indent=2, sort_keys=True),
                  file=sys.stderr)
    return 2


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


def _photo_label(photo_index: dict[str, Any], photo_id: str) -> str:
    photo = photo_index.get(photo_id)
    if photo is None:
        return photo_id
    role_cn = "起" if photo["role"] == "start" else "终"
    return f"{photo_id}（{role_cn}门{photo['gate']} @{photo['time']}）"


def render_interpret_text(data: dict[str, Any]) -> str:
    lines: list[str] = []
    batch = data.get("batch", {})
    cal = data.get("calibration", {})
    lines.append(f"批次 {data.get('batch_id', batch.get('batch_id'))}"
                 f"（校时范围 {batch.get('scope_id')}）")
    version = cal.get("version")
    lines.append(
        f"判读标定版: v{version if version is not None else '无（空标定集）'} | "
        f"有效标定: {', '.join(cal.get('active_calibration_ids', [])) or '无'} | "
        f"指纹: {str(data.get('fingerprint'))[:12]}"
    )
    counts = data.get("counts", {})
    lines.append(
        f"参赛记录 {counts.get('entries', 0)} 条 | 照片 {counts.get('photos', 0)} 张 | "
        f"人工确认 {counts.get('confirmations', 0)} | 已交接配对 {counts.get('handed_pairs', 0)}"
    )

    if data.get("status") != "PAIRABLE":
        lines.append("")
        lines.append("【不可配对】整批不存在合法解释。")
        lines.append(f"  原因码: {data.get('reason_code')}")
        if data.get("reason_message"):
            lines.append(f"  说明: {data['reason_message']}")
        return "\n".join(lines)

    lines.append("")
    lines.append("【每个起终点在全部合法解释中可能用到的照片】")
    photo_index = data.get("photo_index", {})
    for session in data.get("sessions", []):
        title = f"场次 {session['session_id']}"
        if session.get("name"):
            title += f"（{session['name']}）"
        lines.append("")
        lines.append(title + ("  ✅ 各位置照片在所有解释中唯一，可整场交接"
                              if session.get("stable") else "  ⚠️ 仍有分歧，暂不可整场交接"))
        for slot in session.get("slots", []):
            role_cn = "起点" if slot["role"] == "start" else "终点"
            ids = slot.get("possible_photo_ids", [])
            if len(ids) == 1:
                mark = "唯一"
            else:
                mark = f"{len(ids)} 种可能"
            forced = ""
            if slot.get("forced_by") == "manual":
                forced = " [人工确认]"
            elif slot.get("forced_by") == "handed":
                forced = " [已交接]"
            labels = "、".join(_photo_label(photo_index, pid) for pid in ids) or "（无）"
            lines.append(
                f"  {slot['entry_id']} {role_cn}: {mark}{forced} -> {labels}"
            )
    lines.append("")
    lines.append("提示: 目标场次所有位置均为“唯一”时，可执行 "
                 "`rinkpodium handover --batch <批号> --session <场次号> --request-id <请求编号>`。")
    return "\n".join(lines)


def render_receipt_text(receipt: dict[str, Any]) -> str:
    lines = [
        f"交接回执 {receipt.get('receipt_id')}（请求 {receipt.get('request_id')}）"
        + (" [幂等重放原回执]" if receipt.get("replayed") else ""),
        f"批次 {receipt.get('batch_id')} | 场次 {receipt.get('session_id')}"
        + (f"（{receipt.get('session_name')}）" if receipt.get("session_name") else "")
        + f" | 校时范围 {receipt.get('scope_id')}",
        f"状态: {receipt.get('status')} | 判读标定版: v{receipt.get('calibration_version')}"
        f" | 判读指纹: {str(receipt.get('interpretation_fingerprint'))[:12]}",
        "所用照片与配对:",
    ]
    for used in receipt.get("used_photos", []):
        role_cn = "起点" if used["role"] == "start" else "终点"
        lines.append(
            f"  {used['entry_id']} {role_cn}: {used['id']} "
            f"gate={used['gate']} local_time={used['time']} "
            f"candidates={','.join(used.get('candidates', [])) or '—'}"
        )
    lines.append(f"现有成绩榜场次已生成: board --race {receipt.get('session_id')} "
                 f"--scope {receipt.get('scope_id')}")
    return "\n".join(lines)


def render_batch_view_text(view: dict[str, Any]) -> str:
    lines = [
        f"批次 {view['batch_id']}（校时范围 {view['scope_id']}）"
        + (f" {view['name']}" if view.get("name") else ""),
        f"标定版本: v{view.get('calibration_version') if view.get('calibration_version') is not None else '无'}",
        f"场次 {len(view['sessions'])} 个，参赛记录 {view['counts']['entries']}/12，"
        f"照片 {view['counts']['photos']}/48，人工确认 {view['counts']['confirmations']}，"
        f"已交接回执 {view['counts']['receipts']}",
    ]
    for session in view["sessions"]:
        entries = [e for e in view["entries"] if e["session_id"] == session["session_id"]]
        lines.append(f"  场次 {session['session_id']}"
                     + (f"（{session['name']}）" if session.get("name") else "")
                     + f": {len(entries)} 条记录")
        for entry in entries:
            lines.append(
                f"    - {entry['entry_id']}"
                + (f"（{entry['name']}）" if entry.get("name") else "")
                + f" 成绩区间 [{entry['result_low']}, {entry['result_high']}]"
            )
    if view["photos"]:
        lines.append("照片:")
        for photo in view["photos"]:
            role_cn = "起" if photo["role"] == "start" else "终"
            lines.append(
                f"  {photo['photo_id']} [{role_cn}门{photo['gate']} @{photo['time']}] "
                f"候选={','.join(photo.get('candidates', [])) or '—'}"
            )
    if view["confirmations"]:
        lines.append("人工确认:")
        for conf in view["confirmations"]:
            role_cn = "起点" if conf["role"] == "start" else "终点"
            lines.append(f"  {conf['entry_id']} {role_cn} -> {conf['photo_id']}")
    if view["receipts"]:
        lines.append("交接回执:")
        for receipt in view["receipts"]:
            lines.append(f"  {receipt['receipt_id']} request={receipt['request_id']} "
                         f"session={receipt['session_id']} cal=v{receipt['calibration_version']}")
    return "\n".join(lines)


def _offsets_text(offsets: dict[str, Any]) -> str:
    parts = [f"gate{gate}:{value}" for gate, value in sorted(offsets.items(), key=lambda kv: int(kv[0]))]
    return "{" + ", ".join(parts) + "}"


def _roster_text(roster: list[dict[str, Any]]) -> str:
    labels = []
    for entry in roster:
        channel = "直通" if entry["channel"] == "direct" else "递补"
        labels.append(f"{entry['athlete_id']}({channel} 用时{entry['result']})")
    return "、".join(labels) if labels else "（无人入围）"


def render_checkin_status_text(view: dict[str, Any]) -> str:
    lines: list[str] = []
    title = f"检录轮次 {view['round_id']}（校时范围 {view['scope_id']}）"
    if view.get("name"):
        title += f" {view['name']}"
    lines.append(title)
    lines.append(
        f"当前标定版: v{view['calibration_version']}"
        f"（开办时 v{view['opened_calibration_version']}）"
        f" | 有效标定: {', '.join(view.get('active_calibration_ids', [])) or '无'}"
        f" | 全体递补名额: {view['replacement_slots']}"
    )
    session_bits = [
        f"{s['session_id']} 直通 {s['direct_slots']} 名" for s in view["sessions"]
    ]
    lines.append("预赛场次: " + " | ".join(session_bits))

    order = ["definitely_in", "possibly_in", "never_in", "withdrawn"]
    by_status: dict[str, list[dict[str, Any]]] = {key: [] for key in order}
    for athlete in view["athletes"]:
        by_status[athlete["status"]].append(athlete)

    def arrival_mark(athlete: dict[str, Any]) -> str:
        arrival = athlete.get("arrival")
        if arrival is None:
            return ""
        return f"  ✔已到场 {arrival['arrival_id']}(v{arrival['calibration_version']})"

    for key in order:
        athletes = by_status[key]
        if not athletes:
            continue
        lines.append("")
        lines.append(f"【{STATUS_TEXT[key]}】")
        for athlete in athletes:
            name = f"（{athlete['name']}）" if athlete.get("name") else ""
            lines.append(
                f"  {athlete['athlete_id']}{name} [{athlete['session_id']}]"
                + arrival_mark(athlete)
            )
            examples = athlete.get("examples")
            if examples:
                in_ex = examples["in"]
                lines.append(
                    f"    入围例: 偏移 {_offsets_text(in_ex['offsets'])} -> "
                    f"入围名单 {_roster_text(in_ex['qualified'])}"
                )
                out_ex = examples["out"]
                lines.append(
                    f"    落选例: 偏移 {_offsets_text(out_ex['offsets'])} -> "
                    f"入围名单 {_roster_text(out_ex['qualified'])}"
                )
    if view.get("version_log"):
        lines.append("")
        lines.append("标定启用记录: " + "、".join(
            f"v{item['from_version']}→v{item['to_version']}"
            for item in view["version_log"]
        ))
    return "\n".join(lines)


def _parse_session_slot(text: str) -> dict[str, Any]:
    for sep in (":", "：", "="):
        if sep in text:
            sid, _, slots = text.rpartition(sep)
            sid = sid.strip()
            if not sid:
                break
            try:
                return {"session_id": sid, "direct_slots": int(slots.strip())}
            except ValueError:
                raise AttributionError(
                    f"--session 需要形如 SESSION_ID:SLOTS，得到 {text!r}",
                    code="SLOT_INVALID",
                )
    raise AttributionError(
        f"--session 需要形如 SESSION_ID:SLOTS，得到 {text!r}",
        code="SLOT_INVALID",
    )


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

    # ------------------------------------------------------------------
    # Batch photo attribution and handover
    # ------------------------------------------------------------------

    batch = subparsers.add_parser("batch", help="register and inspect attribution batches")
    batch_sub = batch.add_subparsers(dest="batch_command", required=True)

    batch_register = batch_sub.add_parser(
        "register", help="register a batch: sessions, entries and result intervals from JSON")
    _add_data_arg(batch_register)
    batch_register.add_argument("--scope", default="default",
                                help="calibration scope (same --scope as 'calibration add')")
    batch_register.add_argument("--file", required=True,
                                 help="batch registration JSON file")
    batch_register.add_argument("--json", action="store_true")

    batch_list = batch_sub.add_parser("list", help="list registered batches")
    _add_data_arg(batch_list)
    batch_list.add_argument("--scope", default=None)
    batch_list.add_argument("--json", action="store_true")

    batch_show = batch_sub.add_parser("show", help="show one batch and all its state")
    _add_data_arg(batch_show)
    batch_show.add_argument("--batch", required=True)
    batch_show.add_argument("--json", action="store_true")

    photo = subparsers.add_parser("photo", help="add/list raw batch photos")
    photo_sub = photo.add_subparsers(dest="photo_command", required=True)

    photo_add = photo_sub.add_parser("add", help="add one photo (or a JSON list via --file)")
    _add_data_arg(photo_add)
    photo_add.add_argument("--batch", required=True)
    photo_add.add_argument("--file", default=None,
                           help="JSON file with one photo object or a list of photo objects")
    photo_add.add_argument("--id", dest="photo_id", default=None)
    photo_add.add_argument("--role", default=None, help="start/finish or 起点/终点")
    photo_add.add_argument("--gate", type=int, default=None)
    photo_add.add_argument("--time", type=int, default=None, help="integer local time")
    photo_add.add_argument("--candidates", default=None,
                           help="comma-separated batch entry ids, e.g. E1,E2")
    photo_add.add_argument("--json", action="store_true")

    photo_list = photo_sub.add_parser("list", help="list photos of a batch")
    _add_data_arg(photo_list)
    photo_list.add_argument("--batch", required=True)
    photo_list.add_argument("--json", action="store_true")

    confirm = subparsers.add_parser("confirm",
                                    help="manually confirm a photo belongs to one position")
    _add_data_arg(confirm)
    confirm.add_argument("--batch", required=True)
    confirm.add_argument("--photo", required=True)
    confirm.add_argument("--entry", default=None)
    confirm.add_argument("--role", default=None, help="start/finish or 起点/终点")
    confirm.add_argument("--position", default=None, help="alias ENTRY_ID:start")
    confirm.add_argument("--json", action="store_true")

    unconfirm = subparsers.add_parser("unconfirm",
                                      help="withdraw a manual confirmation not yet handed over")
    _add_data_arg(unconfirm)
    unconfirm.add_argument("--batch", required=True)
    unconfirm.add_argument("--entry", default=None)
    unconfirm.add_argument("--role", default=None)
    unconfirm.add_argument("--photo", default=None,
                           help="withdraw by the confirmed photo id")
    unconfirm.add_argument("--position", default=None, help="alias ENTRY_ID:start")
    unconfirm.add_argument("--json", action="store_true")

    interpret = subparsers.add_parser(
        "interpret", help="re-interpret a batch with its latest calibration version")
    _add_data_arg(interpret)
    interpret.add_argument("--batch", required=True)
    interpret.add_argument("--json", action="store_true")

    handover = subparsers.add_parser(
        "handover", help="hand over a stable session to the existing scoreboard")
    _add_data_arg(handover)
    handover.add_argument("--batch", required=True)
    handover.add_argument("--session", required=True, help="session number within the batch")
    handover.add_argument("--request-id", required=True,
                          help="idempotency request number; same id+content replays the receipt")
    handover.add_argument("--json", action="store_true")

    receipt = subparsers.add_parser("receipt", help="query a handover receipt by request id")
    _add_data_arg(receipt)
    receipt.add_argument("--request-id", required=True)
    receipt.add_argument("--json", action="store_true")

    handovers = subparsers.add_parser("handovers", help="list handover receipts")
    _add_data_arg(handovers)
    handovers.add_argument("--batch", default=None)
    handovers.add_argument("--json", action="store_true")

    # ------------------------------------------------------------------
    # Finals check-in (决赛检录)
    # ------------------------------------------------------------------

    checkin = subparsers.add_parser(
        "checkin", help="finals check-in rounds over recorded preliminary races")
    checkin_sub = checkin.add_subparsers(dest="checkin_command", required=True)

    checkin_open = checkin_sub.add_parser(
        "open", help="open a check-in round: snapshot sessions + slots + one saved version")
    _add_data_arg(checkin_open)
    checkin_open.add_argument("--scope", default="default",
                              help="calibration scope of the preliminary sessions")
    checkin_open.add_argument("--id", dest="round_id", default=None,
                              help="round id (default: generated ROUND-NNNNNN)")
    checkin_open.add_argument("--name", default=None)
    checkin_open.add_argument("--version", type=int, default=None,
                              help="saved calibration version to start the round with")
    checkin_open.add_argument("--replacement", type=int, default=None,
                              help="shared replacement slots for the whole round")
    checkin_open.add_argument("--session", dest="sessions", action="append",
                              default=None, metavar="SESSION_ID:SLOTS",
                              help="preliminary session and its direct slots; repeatable")
    checkin_open.add_argument("--file", default=None,
                              help="JSON file with round_id/name/calibration_version/"
                                   "replacement_slots/sessions")
    checkin_open.add_argument("--json", action="store_true")

    checkin_list = checkin_sub.add_parser("list", help="list check-in rounds")
    _add_data_arg(checkin_list)
    checkin_list.add_argument("--scope", default=None)
    checkin_list.add_argument("--json", action="store_true")

    checkin_status = checkin_sub.add_parser(
        "status", help="per-athlete qualification status under the current version")
    _add_data_arg(checkin_status)
    checkin_status.add_argument("--round", dest="round_id", required=True)
    checkin_status.add_argument("--json", action="store_true")

    checkin_confirm = checkin_sub.add_parser(
        "confirm", help="confirm arrival of an athlete who qualifies under every interpretation")
    _add_data_arg(checkin_confirm)
    checkin_confirm.add_argument("--round", dest="round_id", required=True)
    checkin_confirm.add_argument("--athlete", required=True)
    checkin_confirm.add_argument("--json", action="store_true")

    checkin_withdraw = checkin_sub.add_parser(
        "withdraw", help="declare an athlete withdrawn (releases the slot, keeps records)")
    _add_data_arg(checkin_withdraw)
    checkin_withdraw.add_argument("--round", dest="round_id", required=True)
    checkin_withdraw.add_argument("--athlete", required=True)
    checkin_withdraw.add_argument("--json", action="store_true")

    checkin_activate = checkin_sub.add_parser(
        "activate", help="switch the round to another saved calibration version")
    _add_data_arg(checkin_activate)
    checkin_activate.add_argument("--round", dest="round_id", required=True)
    checkin_activate.add_argument("--version", type=int, required=True)
    checkin_activate.add_argument("--json", action="store_true")

    # ------------------------------------------------------------------
    # Final schedule arrangement (决赛赛程安排)
    # ------------------------------------------------------------------

    schedule = subparsers.add_parser(
        "schedule", help="register/preview/publish the finals schedule arrangement")
    schedule_sub = schedule.add_subparsers(dest="schedule_command", required=True)

    schedule_register = schedule_sub.add_parser(
        "register", help="register the one final arrangement of a check-in round")
    _add_data_arg(schedule_register)
    schedule_register.add_argument("--round", dest="round_id", required=True,
                                   help="check-in round id")
    schedule_register.add_argument("--file", required=True,
                                   help="arrangement JSON: coaches/finals/seats/duration/candidates")
    schedule_register.add_argument("--json", action="store_true")

    schedule_preview = schedule_sub.add_parser(
        "preview", help="find one complete usable slot selection for the registered arrangement")
    _add_data_arg(schedule_preview)
    schedule_preview.add_argument("--round", dest="round_id", required=True)
    schedule_preview.add_argument("--json", action="store_true")

    schedule_publish = schedule_sub.add_parser(
        "publish", help="publish (or replace) the whole slot selection from a preview/picks")
    _add_data_arg(schedule_publish)
    schedule_publish.add_argument("--round", dest="round_id", required=True)
    schedule_publish.add_argument("--plan-file", default=None,
                                  help="preview JSON whose 'selection' (or a raw selection map) is published")
    schedule_publish.add_argument("--pick", dest="picks", action="append", default=None,
                                  metavar="FINAL_ID:TRACK:START",
                                  help="one chosen candidate per final; repeatable")
    schedule_publish.add_argument("--json", action="store_true")

    schedule_show = schedule_sub.add_parser(
        "show", help="show the current published schedule and re-check it against current facts")
    _add_data_arg(schedule_show)
    schedule_show.add_argument("--round", dest="round_id", required=True)
    schedule_show.add_argument("--json", action="store_true")

    schedule_list = schedule_sub.add_parser("list", help="list arrangements and publications")
    _add_data_arg(schedule_list)
    schedule_list.add_argument("--json", action="store_true")

    return parser


def _load_json_file(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _dispatch_attribution(args: argparse.Namespace) -> int:
    service = AttributionService(args.data_dir)
    as_json = bool(getattr(args, "json", False))

    if args.command == "batch":
        if args.batch_command == "register":
            data = _load_json_file(args.file)
            result = service.register_batch(data, scope_id=args.scope)
            if as_json:
                _print_json(result)
            else:
                print(f"批次 {result['batch_id']} 已登记到校时范围 {result['scope_id']}："
                      f"{result.get('session_count', '?')} 个场次、"
                      f"{result['entry_count']} 条参赛记录"
                      + ("（同内容重送，忽略）" if result.get("replayed") else ""))
            return 0

        if args.batch_command == "list":
            batches = service.list_batches(args.scope)
            if as_json:
                _print_json(batches)
            else:
                if not batches:
                    print("（暂无批次）")
                for batch in batches:
                    print(f"{batch['batch_id']} scope={batch['scope_id']} "
                          f"entries={batch['entry_count']}/12 photos={batch['photo_count']}/48"
                          + (f" name={batch['name']}" if batch.get("name") else ""))
            return 0

        if args.batch_command == "show":
            view = service.batch_view(args.batch)
            if as_json:
                _print_json(view)
            else:
                print(render_batch_view_text(view))
            return 0

    if args.command == "photo":
        if args.photo_command == "add":
            if args.file:
                payload = _load_json_file(args.file)
                if isinstance(payload, list):
                    results = [service.add_photo(args.batch, item) for item in payload]
                    result: dict[str, Any] = {"batch_id": args.batch, "results": results}
                    if as_json:
                        _print_json(result)
                    else:
                        for item in results:
                            photo = item["photo"]
                            print(f"{item['status']}: photo {photo['id']} "
                                  f"({photo['role']} gate={photo['gate']} @{photo['time']})")
                        return 0
                result = service.add_photo(args.batch, payload)
            else:
                if not args.photo_id or args.role is None or args.gate is None or args.time is None:
                    raise AttributionError(
                        "photo add requires --file or all of --id/--role/--gate/--time",
                        code="PHOTO_ARGS_REQUIRED")
                candidates = []
                if args.candidates:
                    candidates = [c.strip() for c in args.candidates.replace("，", ",").split(",") if c.strip()]
                photo_data = {
                    "id": args.photo_id,
                    "role": args.role,
                    "gate": args.gate,
                    "time": args.time,
                    "candidates": candidates,
                }
                result = service.add_photo(args.batch, photo_data)
            if as_json:
                _print_json(result)
            else:
                photo = result["photo"]
                print(f"{result['status']}: photo {photo['id']} "
                      f"({photo['role']} gate={photo['gate']} @{photo['time']} "
                      f"candidates={','.join(photo['candidates']) or '—'}) "
                      f"[batch photos={result.get('photo_count')}]")
            return 0

        if args.photo_command == "list":
            view = service.batch_view(args.batch)
            if as_json:
                _print_json(view["photos"])
            else:
                if not view["photos"]:
                    print(f"批次 {args.batch} 暂无照片")
                for photo in view["photos"]:
                    role_cn = "起点" if photo["role"] == "start" else "终点"
                    print(f"{photo['photo_id']} {role_cn} gate={photo['gate']} "
                          f"time={photo['time']} candidates={','.join(photo.get('candidates', [])) or '—'}")
            return 0

    if args.command == "confirm":
        result = service.confirm(
            args.batch,
            photo_id=args.photo,
            entry_id=args.entry,
            role=args.role,
            position=args.position,
        )
        if as_json:
            _print_json(result)
        else:
            conf = result["confirmation"]
            print(f"{result['status']}: {conf['entry_id']} {conf['role']} -> {conf['photo_id']}")
        return 0

    if args.command == "unconfirm":
        result = service.unconfirm(
            args.batch,
            entry_id=args.entry,
            role=args.role,
            photo_id=args.photo,
            position=args.position,
        )
        if as_json:
            _print_json(result)
        else:
            conf = result["confirmation"]
            print(f"withdrawn: {conf['entry_id']} {conf['role']} <- {conf['photo_id']}")
        return 0

    if args.command == "interpret":
        data = service.interpret(args.batch)
        if as_json:
            _print_json(data)
        else:
            print(render_interpret_text(data))
        return 0

    if args.command == "handover":
        receipt = service.handover(args.batch, args.session, args.request_id)
        if as_json:
            _print_json(receipt)
        else:
            print(render_receipt_text(receipt))
        return 0

    if args.command == "receipt":
        receipt = service.get_receipt(args.request_id)
        if as_json:
            _print_json(receipt)
        else:
            print(render_receipt_text(receipt))
        return 0

    if args.command == "handovers":
        receipts = service.list_receipts(args.batch)
        if as_json:
            _print_json(receipts)
        else:
            if not receipts:
                print("（暂无交接回执）")
            for receipt in receipts:
                print(f"{receipt['receipt_id']} request={receipt['request_id']} "
                      f"batch={receipt['batch_id']} session={receipt['session_id']} "
                      f"cal=v{receipt['calibration_version']}")
        return 0

    raise AttributionError(f"unhandled attribution command: {args.command}",
                           code="UNHANDLED_COMMAND")


def _dispatch_checkin(args: argparse.Namespace) -> int:
    service = CheckinService(args.data_dir)
    as_json = bool(getattr(args, "json", False))

    if args.checkin_command == "open":
        if args.file:
            if args.sessions or args.replacement is not None:
                raise AttributionError(
                    "checkin open: --file 与 --session/--replacement 只能二选一",
                    code="OPEN_ARGS_CONFLICT",
                )
            payload = _load_json_file(args.file)
            if args.version is not None:
                payload["calibration_version"] = args.version
            result = service.open_round(
                payload,
                scope_id=args.scope,
                round_id=args.round_id or None,
                name=args.name,
            )
        else:
            if args.version is None or args.replacement is None or not args.sessions:
                raise AttributionError(
                    "checkin open requires --version, --replacement and at least one "
                    "--session SESSION_ID:SLOTS (or --file)",
                    code="OPEN_ARGS_REQUIRED",
                )
            result = service.open_round(
                scope_id=args.scope,
                round_id=args.round_id,
                name=args.name,
                calibration_version=args.version,
                replacement_slots=args.replacement,
                sessions=[_parse_session_slot(item) for item in args.sessions],
            )
        if as_json:
            _print_json(result)
        else:
            print(f"检录轮次 {result['round_id']} 已开办（校时范围 {result['scope_id']}）："
                  f"标定版 v{result['calibration_version']}，递补名额 "
                  f"{result['replacement_slots']}，选手 {result['athlete_count']} 名")
            for session in result["sessions"]:
                print(f"  场次 {session['session_id']} 直通 {session['direct_slots']} 名")
        return 0

    if args.checkin_command == "list":
        rounds = service.list_rounds(args.scope)
        if as_json:
            _print_json(rounds)
        else:
            if not rounds:
                print("（暂无检录轮次）")
            for item in rounds:
                print(f"{item['round_id']} scope={item['scope_id']} "
                      f"cal=v{item['calibration_version']} "
                      f"athletes={item['athlete_count']} "
                      f"arrived={item['arrival_count']} "
                      f"withdrawn={item['withdrawn_count']}")
        return 0

    if args.checkin_command == "status":
        view = service.status(args.round_id)
        if as_json:
            _print_json(view)
        else:
            print(render_checkin_status_text(view))
        return 0

    if args.checkin_command == "confirm":
        result = service.confirm(args.round_id, args.athlete)
        if as_json:
            _print_json(result)
        else:
            arrival = result["arrival"]
            suffix = "（重复确认，返回原到场记录）" if result.get("replayed") else ""
            print(f"{result['status']}: {result['athlete_id']} 到场记录 "
                  f"{arrival['arrival_id']}（标定版 v{arrival['calibration_version']}）{suffix}")
        return 0

    if args.checkin_command == "withdraw":
        result = service.withdraw(args.round_id, args.athlete)
        if as_json:
            _print_json(result)
        else:
            suffix = "（此前已弃赛）" if result.get("replayed") else ""
            released = result.get("released_arrival")
            extra = f"；原到场记录 {released['arrival_id']} 保留可查，名额已释放" if released else ""
            print(f"{result['status']}: {result['athlete_id']} 已弃赛{suffix}{extra}")
        return 0

    if args.checkin_command == "activate":
        result = service.activate(args.round_id, args.version)
        if as_json:
            _print_json(result)
        else:
            if result.get("replayed"):
                print(f"already_active: 轮次 {result['round_id']} 当前就是标定版 "
                      f"v{result['calibration_version']}")
            else:
                print(f"activated: 轮次 {result['round_id']} 标定版 "
                      f"v{result['from_calibration_version']} → "
                      f"v{result['calibration_version']}；"
                      f"已复核未弃赛到场者: {', '.join(result['checked_arrivals']) or '无'}")
        return 0

    raise AttributionError(f"unhandled checkin command: {args.checkin_command}",
                           code="UNHANDLED_COMMAND")


def _schedule_rows_text(rows: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for row in rows:
        title = f"  决赛 {row['final_id']}"
        if row.get("name"):
            title += f"（{row['name']}）"
        lines.append(
            title + f"  赛道 {row['track']} | 开赛 {row['start']} 分 | "
                    f"时长 {row['duration']} 分 | 占用 [{row['start']}, {row['end']})")
        if row["seats"]:
            seat_bits = [f"{seat['seat_id']}（{seat['source']}）" for seat in row["seats"]]
            lines.append("    接收席位: " + "；".join(seat_bits))
        else:
            lines.append("    接收席位: （无）")
    return lines


def render_schedule_preview_text(view: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"决赛赛程预览 · 检录轮次 {view['round_id']}（校时范围 {view.get('scope_id')}）")
    lines.append(
        f"当前标定版 v{view.get('calibration_version')}"
        f"（有效标定: {', '.join(view.get('active_calibration_ids', [])) or '无'}）"
        f" | 已弃赛: {', '.join(view.get('withdrawn', [])) or '无'}"
        f" | 安排指纹: {str(view.get('arrangement_fingerprint'))[:12]}"
    )
    if view["status"] == "NO_USABLE_PLAN":
        lines.append("")
        lines.append("【明确无解】没有一份整份档期选择能同时满足：")
        lines.append("  1. 同一赛道的占用区间互不重叠；")
        lines.append("  2. 对所有允许的整数门偏移与一致同分排序，时间重叠的两场")
        lines.append("     不存在同教练选手同时在场的解释。")
        for risk in view.get("coach_risk_pairs", []):
            lines.append(
                f"  - 教练 {risk['coach_id']} 的风险对: {risk['session_a']} ↔ "
                f"{risk['session_b']}（存在共用解释，必须把两场时间错开）")
            interp = risk["witness"]["interpretation"]
            lines.append(f"    见证偏移 {_offsets_text(interp['offsets'])}")
        return "\n".join(lines)

    lines.append("")
    lines.append("【找到一份完整可用赛程】（每个决赛从可选档期各选一个）")
    lines.extend(_schedule_rows_text(view.get("schedule", [])))
    risk_pairs = view.get("coach_risk_pairs", [])
    if risk_pairs:
        lines.append("")
        lines.append("【教练风险对已通过档期错开规避（在任一共同解释下都不会同时上场）】")
        for risk in risk_pairs:
            sel_a = next((r for r in view["schedule"] if r["final_id"] == risk["session_a"]), None)
            sel_b = next((r for r in view["schedule"] if r["final_id"] == risk["session_b"]), None)
            timing = ""
            if sel_a and sel_b:
                timing = (f"（本场选择 {sel_a['track']}@{sel_a['start']} 与 "
                          f"{sel_b['track']}@{sel_b['start']} 时间不重叠）")
            lines.append(f"  - 教练 {risk['coach_id']}: {risk['session_a']} ↔ "
                         f"{risk['session_b']} {timing}")
    lines.append("")
    lines.append("复核结论: 赛道占用无重叠；对当前标定允许的全部整数偏移与全部一致同分排序，")
    lines.append("所有时间重叠的决赛对均不存在同教练冲突。")
    lines.append("发布: python3 -m rinkpodium.cli schedule publish "
                 f"--data-dir <DIR> --round {view['round_id']} --plan-file <预览JSON>")
    return "\n".join(lines)


def render_schedule_publication_text(view: dict[str, Any]) -> str:
    lines: list[str] = []
    suffix = "（幂等重放，返回原发布）" if view.get("replayed") else ""
    lines.append(
        f"已发布赛程 {view['publication_id']}{suffix} · 轮次 {view['round_id']} "
        f"（标定版 v{view['calibration_version']}）")
    lines.append(f"内容指纹: {view['content_hash'][:16]}")
    lines.extend(_schedule_rows_text(view.get("schedule", [])))
    current = view.get("current_check")
    if current is not None:
        if current.get("compatible"):
            lines.append("当前检录事实复核: 通过（弃赛/标定变动后仍无赛道重叠与教练冲突）")
        else:
            lines.append("当前检录事实复核: 发现冲突！")
            for conflict in current.get("track_conflicts", []):
                lines.append(f"  赛道重叠: {conflict}")
            if current.get("coach_conflict"):
                risk = current["coach_conflict"]
                lines.append(
                    f"  教练冲突: {risk['session_a']} ↔ {risk['session_b']} "
                    f"教练 {risk['coach_id']}")
    return "\n".join(lines)


def _dispatch_schedule(args: argparse.Namespace) -> int:
    service = ScheduleService(args.data_dir)
    as_json = bool(getattr(args, "json", False))

    if args.schedule_command == "register":
        payload = _load_json_file(args.file)
        result = service.register_arrangement(args.round_id, payload)
        if as_json:
            _print_json(result)
        else:
            print(f"决赛安排已登记到轮次 {result['round_id']}：{result['final_count']} 场决赛、"
                  f"{result['seat_count']}/{result['configured_seat_count']} 个席位、"
                  f"有教练选手 {result['coached_athletes']} 名；指纹 {result['fingerprint'][:12]}")
            for fid, count in result["candidate_counts"].items():
                print(f"  决赛 {fid}: {count} 个可选档期")
        return 0

    if args.schedule_command == "preview":
        view = service.preview(args.round_id)
        if as_json:
            _print_json(view)
        else:
            print(render_schedule_preview_text(view))
        return 0

    if args.schedule_command == "publish":
        result = service.publish(
            args.round_id, plan_file=args.plan_file, picks=args.picks)
        if as_json:
            _print_json(result)
        else:
            print(render_schedule_publication_text(result))
        return 0

    if args.schedule_command == "show":
        view = service.show(args.round_id)
        if as_json:
            _print_json(view)
        else:
            print(render_schedule_publication_text(view))
        return 0

    if args.schedule_command == "list":
        arrangements = service.list_arrangements()
        publications = service.list_publications()
        if as_json:
            _print_json({"arrangements": arrangements, "publications": publications})
        else:
            if not arrangements and not publications:
                print("（暂无决赛赛程安排）")
            pub_by_round: dict[str, dict[str, Any]] = {}
            for pub in publications:
                pub_by_round[pub["round_id"]] = pub
            for item in arrangements:
                payload = item["payload"]
                pub = pub_by_round.get(item["round_id"])
                status = (f"已发布 {pub['publication_id']} v{pub['calibration_version']}"
                          if pub else "未发布")
                print(f"轮次 {item['round_id']}: 决赛 {len(payload.get('finals', []))} 场 "
                      f"指纹 {item['content_hash'][:12]} | {status}")
            for pub in publications:
                if pub["round_id"] not in {item["round_id"] for item in arrangements}:
                    print(f"轮次 {pub['round_id']}: 已发布 {pub['publication_id']} "
                          f"（安排载荷未在登记列表中）")
        return 0

    raise AttributionError(f"unhandled schedule command: {args.schedule_command}",
                           code="UNHANDLED_COMMAND")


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
        try:
            service.add_race(race)
        except AttributionError as exc:
            return _fail_attribution(exc, False)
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

    if args.command in {
        "batch", "photo", "confirm", "unconfirm",
        "interpret", "handover", "receipt", "handovers",
    }:
        try:
            return _dispatch_attribution(args)
        except AttributionError as exc:
            return _fail_attribution(exc, bool(getattr(args, "json", False)))

    if args.command == "checkin":
        try:
            return _dispatch_checkin(args)
        except AttributionError as exc:
            return _fail_attribution(exc, bool(getattr(args, "json", False)))

    if args.command == "schedule":
        try:
            return _dispatch_schedule(args)
        except AttributionError as exc:
            return _fail_attribution(exc, bool(getattr(args, "json", False)))

    parser.error("unhandled command")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
