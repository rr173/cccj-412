#!/usr/bin/env bash
# =============================================================================
# 决赛赛程安排（schedule）功能 · 端到端 CLI 调用示例（自带断言）
#
# 场景（校时范围 SCHED-FINAL，统一修正口径 修正时刻 = 本地时刻 + 门偏移）：
#   预赛 P-A 直通 1 名：A1(教练 COACH-LIN) = 10+x2 恒快于 A2(COACH-WANG) = 20+x2
#   预赛 P-B 直通 1 名：B1(COACH-WANG) = 10+x3 恒快于 B2(COACH-LIN) = 13+x3
#   标定 v2：0 <= x2 <= 10、0 <= x3 <= 10（整数门偏移）。
#
# 决赛安排把 direct:P-A:1 分给 FINAL-1、direct:P-B:1 分给 FINAL-2：
#   FINAL-1 时长 10，唯一档期 TRACK-1@0（[0,10)）
#   FINAL-2 时长 10，可选 TRACK-2@0（[0,10)，与 F1 时间重叠、不同赛道）
#                    或 TRACK-2@10（[10,20)，与 F1 首尾相接不重叠）
#
# 关键点：B1 未弃赛时 F2 席位恒为 COACH-WANG 的 B1，与 F1 的 COACH-LIN 不构成
# 同教练冲突，因此预览给出“重叠但不同赛道”的整份档期并可发布。裁判随后登记
# B1 弃赛——检录规则本身允许，但 B2(COACH-LIN) 会递补进入 F2 席位，使已发布
# 的重叠档期出现“同一解释下两场共用 COACH-LIN”，保护命令拒绝该弃赛并回滚，
# 给出两场、教练与门偏移/席位见证；裁判改发错开档期后重试弃赛成功；重启后
# 已发布赛程仍可查询且保护继续生效。
#
# 用法：
#   bash examples/schedule-workflow.sh                 # 使用 ./schedule_demo_data
#   bash examples/schedule-workflow.sh /tmp/my-data    # 指定持久目录
#   KEEP=1 bash examples/schedule-workflow.sh          # 保留已有数据目录
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EX="$ROOT/examples"
DATA="${1:-$ROOT/schedule_demo_data}"
SCOPE="SCHED-FINAL"
ROUND="SCHED-ROUND-1"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

if [[ "${KEEP:-0}" != "1" && -e "$DATA" ]]; then
  rm -rf "$DATA"
fi
mkdir -p "$DATA"

step() { printf '\n========== %s ==========\n' "$*"; }

step "1. 录入两场预赛成绩（检录开办时快照为底稿）"
python3 -m rinkpodium.cli add-race --data-dir "$DATA" --scope "$SCOPE" \
  --file "$EX/schedule-race-a.json"
python3 -m rinkpodium.cli add-race --data-dir "$DATA" --scope "$SCOPE" \
  --file "$EX/schedule-race-b.json"

step "2. 提交标定 C1/C2 -> v1={C1}、v2={C1,C2}：0<=x2,x3<=10"
python3 -m rinkpodium.cli calibration add --data-dir "$DATA" --scope "$SCOPE" \
  --id C1 --a 1 --b 2 --low 0 --high 10 >/dev/null
python3 -m rinkpodium.cli calibration add --data-dir "$DATA" --scope "$SCOPE" \
  --id C2 --a 1 --b 3 --low 0 --high 10 >/dev/null

step "3. 开办检录轮次：两场各 1 个直通席位、无全体递补、采用 v2"
python3 -m rinkpodium.cli checkin open --data-dir "$DATA" --scope "$SCOPE" \
  --id "$ROUND" --version 2 --replacement 0 \
  --session P-A:1 --session P-B:1 --json

step "4. 登记一份决赛安排（教练映射 + 席位归属 + 时长 + 每场可选档期）"
python3 -m rinkpodium.cli schedule register --data-dir "$DATA" \
  --round "$ROUND" --file "$EX/schedule-arrangement.json" --json

step "5. 裁判预览：精确检查全部偏移/同分解释后给出一份完整可用赛程（文本）"
python3 -m rinkpodium.cli schedule preview --data-dir "$DATA" --round "$ROUND"
python3 -m rinkpodium.cli schedule preview --data-dir "$DATA" --round "$ROUND" --json \
  > "$DATA/preview.json"

step "6. 按预览中的整份档期发布（F1=TRACK-1@0，F2=TRACK-2@0；当前事实下无教练冲突）"
python3 -m rinkpodium.cli schedule publish --data-dir "$DATA" \
  --round "$ROUND" --plan-file "$DATA/preview.json" --json

step "7. 查询已发布赛程（新进程即模拟重启后的查询路径）"
python3 -m rinkpodium.cli schedule show --data-dir "$DATA" --round "$ROUND"

step "8. 裁判尝试弃赛 B1：检录规则允许，但会让 F2 改由 COACH-LIN 的 B2 填入，"
echo "   与时间重叠的 F1（A1/COACH-LIN）构成同一解释下的教练冲突 -> 拒绝并回滚"
set +e
python3 -m rinkpodium.cli checkin withdraw --data-dir "$DATA" \
  --round "$ROUND" --athlete B1 --json \
  > "$DATA/withdraw-blocked.json" 2>"$DATA/withdraw-blocked.stderr"
rc=$?
set -e
echo "  checkin withdraw B1 退出码=$rc（期望 2）"
[[ $rc -eq 2 ]]
python3 -m rinkpodium.cli checkin status --data-dir "$DATA" \
  --round "$ROUND" --json > "$DATA/status-after-block.json"

step "9. 断言拒绝载荷：两场、教练 COACH-LIN、门偏移见证与席位结果，且弃赛已回滚"
python3 - "$DATA" <<'PY'
import json, sys
data = sys.argv[1]
blocked = json.load(open(f"{data}/withdraw-blocked.json", encoding="utf-8"))
assert blocked["ok"] is False, blocked
assert blocked["error"] == "SCHEDULE_COACH_CONFLICT", blocked["error"]
d = blocked["details"]
assert d["coach_id"] == "COACH-LIN", d["coach_id"]
assert {d["session_a"]["final_id"], d["session_b"]["final_id"]} == {"FINAL-1", "FINAL-2"}
offs = d["interpretation"]["offsets"]
assert set(offs) >= {"1", "2", "3"}
assert offs["1"] == 0
assert 0 <= offs["2"] - offs["1"] <= 10
assert 0 <= offs["3"] - offs["1"] <= 10
sm = {r["seat_id"]: r for r in d["seat_results"]}
assert sm["direct:P-A:1"]["athlete_id"] == "A1"
assert sm["direct:P-A:1"]["coach_id"] == "COACH-LIN"
assert sm["direct:P-B:1"]["athlete_id"] == "B2", sm["direct:P-B:1"]
assert sm["direct:P-B:1"]["coach_id"] == "COACH-LIN"
print("  冲突见证: 偏移", offs, "| F1 席位 ->", sm["direct:P-A:1"]["athlete_id"],
      "| F2 席位 ->", sm["direct:P-B:1"]["athlete_id"])
status = json.load(open(f"{data}/status-after-block.json", encoding="utf-8"))
b1 = next(a for a in status["athletes"] if a["athlete_id"] == "B1")
assert b1["withdrawn"] is False and b1["status"] == "definitely_in", b1
print("  弃赛已回滚: B1 仍为", b1["status"])
prev = json.load(open(f"{data}/preview.json", encoding="utf-8"))
assert prev["status"] == "PLAN_FOUND"
assert prev["selection"] == {
    "FINAL-1": {"track": "TRACK-1", "start": 0},
    "FINAL-2": {"track": "TRACK-2", "start": 0}}, prev["selection"]
print("  预览档期选择与发布内容一致")
PY

step "10. 裁判先换成可兼容的错开档期：F2 改到 TRACK-2@10（[10,20) 与 F1 不重叠）并替换发布"
python3 -m rinkpodium.cli schedule publish --data-dir "$DATA" \
  --round "$ROUND" \
  --pick FINAL-1:TRACK-1:0 --pick FINAL-2:TRACK-2:10 --json

step "11. 重试弃赛 B1：已发布档期不再时间重叠，保护放行，弃赛提交"
python3 -m rinkpodium.cli checkin withdraw --data-dir "$DATA" \
  --round "$ROUND" --athlete B1

step "12. 重启后复核：新服务实例可查询已发布赛程，当前事实复核兼容，保护语义不变"
python3 - "$DATA" <<'PY'
import sys
from rinkpodium.schedule import ScheduleService
from rinkpodium.checkin import CheckinService
root = sys.argv[1]
sched = ScheduleService(root)
checkin = CheckinService(root)
view = sched.show("SCHED-ROUND-1")
assert view["current_check"]["compatible"] is True, view["current_check"]
sel = view["selection"]
assert sel["FINAL-2"]["start"] == 10 and sel["FINAL-1"]["start"] == 0
b1 = next(a for a in checkin.status("SCHED-ROUND-1")["athletes"]
          if a["athlete_id"] == "B1")
assert b1["status"] == "withdrawn", b1["status"]
print("  重启复核通过: 发布号", view["publication_id"],
      "| 档期", [(r["final_id"], r["track"], f"{r['start']}-{r['end']}")
                for r in view["schedule"]], "| B1 已弃赛")
PY

step "13. 列出全部安排与最终赛程"
python3 -m rinkpodium.cli schedule list --data-dir "$DATA"
python3 -m rinkpodium.cli schedule show --data-dir "$DATA" --round "$ROUND"

echo
echo "全部示例步骤与断言通过。持久数据位于: $DATA"
echo "可继续尝试:"
echo "  python3 -m rinkpodium.cli schedule preview --data-dir \"$DATA\" --round $ROUND"
echo "  python3 -m unittest tests.test_schedule -v"
