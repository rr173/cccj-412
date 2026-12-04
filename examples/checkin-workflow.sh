#!/usr/bin/env bash
# =============================================================================
# 决赛检录功能 · 端到端 CLI 调用示例
#
# 场景：预赛两场（GROUP-A / GROUP-B）共用校时范围 FINALS。
#   成绩口径：修正时刻 = 本地时刻 + 门偏移；所有场次共用同一组整数门偏移。
#   GROUP-A: A1 = 10+x2, A2 = 11+x2（直通 1 名）
#   GROUP-B: B1 = 10+x3, B2 = 15+x3, B3 = 25+x3（直通 1 名）
#   全体递补名额 1 名。
#
# 流程：开办检录 -> 查询必定/可能/不能入围 -> 确认到场（含拒绝与幂等）
#       -> 启用新标定版 -> 矛盾版被拒 -> 威胁已到场者的版本被拒并指出选手
#       -> 弃赛释放名额后启用成功，原到场记录仍可查。
#
# 用法：
#   bash examples/checkin-workflow.sh                # 使用 ./checkin_demo_data
#   bash examples/checkin-workflow.sh /tmp/my-data   # 指定持久目录
#   KEEP=1 bash examples/checkin-workflow.sh         # 保留已有数据目录（不清理）
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EX="$ROOT/examples"
DATA="${1:-$ROOT/checkin_demo_data}"
SCOPE="FINALS"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

if [[ "${KEEP:-0}" != "1" && -e "$DATA" ]]; then
  rm -rf "$DATA"
fi
mkdir -p "$DATA"

step() { printf '\n========== %s ==========\n' "$*"; }
jqget() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }

step "1. 录入两场预赛成绩（普通成绩录入，检录开办时将快照为底稿）"
python3 -m rinkpodium.cli add-race --data-dir "$DATA" --scope "$SCOPE" \
  --file "$EX/checkin-race-a.json"
python3 -m rinkpodium.cli add-race --data-dir "$DATA" --scope "$SCOPE" \
  --file "$EX/checkin-race-b.json"

step "2. 提交标定：C1: 0<=x2-x1<=10 (v1)，C2: 0<=x3-x1<=10 (v2)"
python3 -m rinkpodium.cli calibration add --data-dir "$DATA" --scope "$SCOPE" \
  --id C1 --a 1 --b 2 --low 0 --high 10 >/dev/null
python3 -m rinkpodium.cli calibration add --data-dir "$DATA" --scope "$SCOPE" \
  --id C2 --a 1 --b 3 --low 0 --high 10 >/dev/null
echo "  已保存标定版 v1={C1} v2={C1,C2}"

step "3. 开办一轮检录：两场预赛、各场直通 1 名、全体递补 1 名、采用 v2 标定"
python3 -m rinkpodium.cli checkin open --data-dir "$DATA" --scope "$SCOPE" \
  --file "$EX/checkin-open.json" --version 2 --json

step "4. 查询：A1/B1 必定入围，A2/B2 可能入围（附入围/落选例），B3 不能入围"
python3 -m rinkpodium.cli checkin status --data-dir "$DATA" --round FINAL-CHECKIN-1

step "5. 确认到场：必定入围的 A1 成功；可能入围的 A2 被拒（附落选反例）"
python3 -m rinkpodium.cli checkin confirm --data-dir "$DATA" \
  --round FINAL-CHECKIN-1 --athlete A1
set +e
python3 -m rinkpodium.cli checkin confirm --data-dir "$DATA" \
  --round FINAL-CHECKIN-1 --athlete A2 --json >/tmp/checkin-confirm-a2.json 2>&1
rc=$?
set -e
echo "  confirm A2 exit=$rc: $(jqget '["error"]' </tmp/checkin-confirm-a2.json) - $(jqget '["message"]' </tmp/checkin-confirm-a2.json)"
[[ $rc -eq 2 ]]

step "6. 启用新标定 C3: 5<=x3-x2<=10 (v3)：A1 仍必定入围，放行；A2 在新版下变为必定入围"
python3 -m rinkpodium.cli calibration add --data-dir "$DATA" --scope "$SCOPE" \
  --id C3 --a 2 --b 3 --low 5 --high 10 >/dev/null
python3 -m rinkpodium.cli checkin activate --data-dir "$DATA" \
  --round FINAL-CHECKIN-1 --version 3
python3 -m rinkpodium.cli checkin status --data-dir "$DATA" --round FINAL-CHECKIN-1 --json \
  | python3 -c 'import json,sys; v=json.load(sys.stdin); print("  状态:", {a["athlete_id"]: a["status_text"] for a in v["athletes"]})'

step "7. A2 现在必定入围，确认到场；重复确认返回同一条记录（幂等）"
python3 -m rinkpodium.cli checkin confirm --data-dir "$DATA" \
  --round FINAL-CHECKIN-1 --athlete A2
python3 -m rinkpodium.cli checkin confirm --data-dir "$DATA" \
  --round FINAL-CHECKIN-1 --athlete A2 --json \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); a=r["arrival"]; print("  重复确认:", r["status"], "| 仍是同一条到场记录", a["arrival_id"])'

step "8. C4: 8<=x2-x3<=10 与 C3 矛盾 (v4)：启用矛盾标定被拒，保留 v3"
python3 -m rinkpodium.cli calibration add --data-dir "$DATA" --scope "$SCOPE" \
  --id C4 --a 3 --b 2 --low 8 --high 10 >/dev/null
set +e
python3 -m rinkpodium.cli checkin activate --data-dir "$DATA" \
  --round FINAL-CHECKIN-1 --version 4 --json >/tmp/checkin-act4.json 2>&1
rc=$?
set -e
echo "  activate v4 exit=$rc: $(jqget '["error"]' </tmp/checkin-act4.json)"
[[ $rc -eq 2 ]]

step "9. 撤回 C4、C3 后提交 C5: 5<=x2-x3<=10 (v7)：A2 在新版下不能入围，"
echo "   因 A2 已确认到场且未弃赛，启用被拒并指出受影响选手，保留原版"
python3 -m rinkpodium.cli calibration revoke --data-dir "$DATA" --scope "$SCOPE" --id C4 >/dev/null
python3 -m rinkpodium.cli calibration revoke --data-dir "$DATA" --scope "$SCOPE" --id C3 >/dev/null
python3 -m rinkpodium.cli calibration add --data-dir "$DATA" --scope "$SCOPE" \
  --id C5 --a 3 --b 2 --low 5 --high 10 >/dev/null
set +e
python3 -m rinkpodium.cli checkin activate --data-dir "$DATA" \
  --round FINAL-CHECKIN-1 --version 7 --json >/tmp/checkin-act7.json 2>&1
rc=$?
set -e
echo "  activate v7 exit=$rc: $(jqget '["error"]' </tmp/checkin-act7.json)"
jqget '["details"]["affected_athletes"]' </tmp/checkin-act7.json | sed 's/^/  受影响: /'
[[ $rc -eq 2 ]]
python3 -m rinkpodium.cli checkin status --data-dir "$DATA" --round FINAL-CHECKIN-1 --json \
  | jqget '["calibration_version"]' | sed 's/^/  当前标定版仍为: v/'

step "10. A2 弃赛（已确认到场也可弃赛，释放名额、记录保留），v7 即可启用"
python3 -m rinkpodium.cli checkin withdraw --data-dir "$DATA" \
  --round FINAL-CHECKIN-1 --athlete A2
python3 -m rinkpodium.cli checkin activate --data-dir "$DATA" \
  --round FINAL-CHECKIN-1 --version 7

step "11. 弃赛再释放名额：B2 弃赛后 B3 递补为必定入围，确认 B3 到场"
python3 -m rinkpodium.cli checkin withdraw --data-dir "$DATA" \
  --round FINAL-CHECKIN-1 --athlete B2
python3 -m rinkpodium.cli checkin status --data-dir "$DATA" --round FINAL-CHECKIN-1 --json \
  | python3 -c 'import json,sys; v=json.load(sys.stdin); print("  状态:", {a["athlete_id"]: a["status_text"] for a in v["athletes"]})'
python3 -m rinkpodium.cli checkin confirm --data-dir "$DATA" \
  --round FINAL-CHECKIN-1 --athlete B3

step "12. 最终名单：A2/B2 已弃赛但原到场记录仍可查；当前标定版 v7"
python3 -m rinkpodium.cli checkin status --data-dir "$DATA" --round FINAL-CHECKIN-1
python3 -m rinkpodium.cli checkin list --data-dir "$DATA"

echo
echo "全部示例步骤完成。持久数据位于: $DATA"
echo "可继续尝试: python3 -m rinkpodium.cli checkin status --data-dir \"$DATA\" --round FINAL-CHECKIN-1 --json"
