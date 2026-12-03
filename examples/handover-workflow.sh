#!/usr/bin/env bash
# =============================================================================
# 归属交接功能 · 端到端 CLI 调用示例
#
# 场景：两个组（GROUP-A / GROUP-B）共用 1、2 号计时门，属于同一校时范围
# DEMO-SCOPE（标定 C1：0 <= offset[2] - offset[1] <= 10）。
#   - GROUP-A 两张终点照片的候选虽有交叉，但整数成绩闭区间 + 同一偏移把配对
#     唯一锁死，无需人工确认即可整场交接；
#   - GROUP-B 两张终点照片在宽区间下可互换，判读显示分歧；裁判确认
#     P-BF1 属于 B1 后，GROUP-B 各位置在所有解释中唯一，再整场交接。
#
# 用法：
#   bash examples/handover-workflow.sh                # 使用 ./handover_demo_data
#   bash examples/handover-workflow.sh /tmp/my-data    # 指定持久目录
#   KEEP=1 bash examples/handover-workflow.sh          # 保留已有数据目录（不清理）
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EX="$ROOT/examples"
DATA="${1:-$ROOT/handover_demo_data}"
SCOPE="DEMO-SCOPE"
BATCH="B-ROLLER-DEMO"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
CLI=(python3 -m rinkpodium.cli --data-dir "$DATA")

if [[ "${KEEP:-0}" != "1" && -e "$DATA" ]]; then
  rm -rf "$DATA"
fi
mkdir -p "$DATA"

step() { printf '\n========== %s ==========\n' "$*"; }

step "1. 按批号登记批次（场次 + 参赛记录 + 各人整数成绩闭区间）"
python3 -m rinkpodium.cli batch register \
  --data-dir "$DATA" --scope "$SCOPE" \
  --file "$EX/batch-handover.json" --json

step "2. 陆续补录 8 张原始照片（批内唯一编号、起/终点、门号、本地时刻、候选编号）"
for photo in "$EX"/handover-photos/*.json; do
  python3 -m rinkpodium.cli photo add --data-dir "$DATA" \
    --batch "$BATCH" --file "$photo" --json \
    | python3 -c 'import json,sys; r=json.load(sys.stdin); p=r["photo"]; print("  %s: %s %s gate=%s time=%s candidates=%s" % (r["status"], p["id"], p["role"], p["gate"], p["time"], p["candidates"]))'
done

step "3. 同号原样重送只算一张（幂等）"
python3 -m rinkpodium.cli photo add --data-dir "$DATA" \
  --batch "$BATCH" --file "$EX/handover-photos/photo-a1-finish.json" --json \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print("  status =", r["status"], "| photo_count =", r["photo_count"])'

step "4. 登记本批校时范围的最新标定版（gate2 偏移比 gate1 大 0..10）"
python3 -m rinkpodium.cli calibration add \
  --data-dir "$DATA" --scope "$SCOPE" \
  --id C1 --a 1 --b 2 --low 0 --high 10

step "5. 用最新标定版判读整批（文本）：A 场唯一可交接，B 场终点仍有两种可能"
python3 -m rinkpodium.cli interpret --data-dir "$DATA" --batch "$BATCH"

step "6. 先交接已稳定的 GROUP-A（即使 GROUP-B 仍有分歧，跨场互不影响）"
python3 -m rinkpodium.cli handover --data-dir "$DATA" \
  --batch "$BATCH" --session GROUP-A --request-id HR-DEMO-A-001 --json

step "7. 查询可查询回执"
python3 -m rinkpodium.cli receipt --data-dir "$DATA" --request-id HR-DEMO-A-001 --json \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print("  receipt:", r["receipt_id"], "| cal v"+str(r["calibration_version"]), "| photos:", [p["id"] for p in r["used_photos"]])'

step "8. 同一请求编号+内容重送：取回原回执（replayed=true，不产生新记录）"
python3 -m rinkpodium.cli handover --data-dir "$DATA" \
  --batch "$BATCH" --session GROUP-A --request-id HR-DEMO-A-001 --json \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print("  receipt:", r["receipt_id"], "| replayed =", r.get("replayed"))'

step "9. 同请求编号但不同内容 -> 拒绝"
set +e
python3 -m rinkpodium.cli handover --data-dir "$DATA" \
  --batch "$BATCH" --session GROUP-B --request-id HR-DEMO-A-001 --json >/tmp/handover-req-conflict.json 2>&1
rc=$?
set -e
echo "  exit=$rc"; python3 -c 'import json; r=json.load(open("/tmp/handover-req-conflict.json")); print("  error:", r["error"], "-", r["message"])'
[[ $rc -ne 0 ]]

step "10. 现有成绩榜直接可读已交接场次（原有 board 命令与排序/奖牌判定不变）"
python3 -m rinkpodium.cli board --data-dir "$DATA" --scope "$SCOPE" --race GROUP-A

step "11. 普通录入不能覆盖已交接场次"
set +e
python3 -m rinkpodium.cli add-race --data-dir "$DATA" --scope "$SCOPE" \
  --file "$EX/handover-race-collision.json" >/tmp/handover-overwrite.json 2>&1
rc=$?
set -e
echo "  exit=$rc"; head -3 /tmp/handover-overwrite.json | sed 's/^/  /'
[[ $rc -ne 0 ]]

step "12. 裁判人工确认：P-BF1 确属 B1 的终点照片"
python3 -m rinkpodium.cli confirm --data-dir "$DATA" \
  --batch "$BATCH" --photo P-BF1 --entry B1 --role finish

step "13. 状态变化后重新判读：GROUP-B 各位置在所有解释中相同"
python3 -m rinkpodium.cli interpret --data-dir "$DATA" --batch "$BATCH" \
  | grep -E "批次|场次 GROUP-B|B1|B2|可整场交接" || true

step "14. 整场交接 GROUP-B（新请求编号）"
python3 -m rinkpodium.cli handover --data-dir "$DATA" \
  --batch "$BATCH" --session GROUP-B --request-id HR-DEMO-B-001 --json \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print("  receipt:", r["receipt_id"], "| assignment:", json.dumps(r["assignment"], ensure_ascii=False))'

step "15. 列出全部交接回执，并查看 GROUP-B 成绩榜"
python3 -m rinkpodium.cli handovers --data-dir "$DATA" --batch "$BATCH"
python3 -m rinkpodium.cli board --data-dir "$DATA" --scope "$SCOPE" --race GROUP-B --json \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print("  board status:", r["status"], "| champion:", r["guaranteed_champion"])'

echo
echo "全部示例步骤完成。持久数据位于: $DATA"
echo "可继续尝试: python3 -m rinkpodium.cli batch show --data-dir \"$DATA\" --batch $BATCH"
