# 旱冰计时标定与持久颁奖台模拟

一个仅依赖 Python 标准库的精确实现，用于处理：

- 多个整数刻度计时门之间的固定整数偏移；
- 形如 `low <= offset[B] - offset[A] <= high` 的可撤回标定；
- 所有可行整数偏移真相下的严格领先关系；
- 标定矛盾、偏移无界但比较仍可判定、整数并列等分类；
- 唯一全能冠军才允许签发的一块奖牌；
- 颁奖台独立持久账本、文件队列和离线异步接收；
- 更正导致冠军更换前后“已实发”与“请求未执行”的端到端模拟；
- 共用计时门下按批次登记候选照片、精确判读每个起终点的可能照片、
  裁判确认与跨场稳定性判定，以及幂等、原子、锁定的场次归属交接
  （见下文“批次照片归属与交接”）。
- 预赛结束后的**决赛检录**：开办检录轮次时快照预赛场次底稿、各场直通名额、
  全体递补名额与一版已存标定；精确判定每名选手“已弃赛 / 必定入围 /
  可能入围 / 不能入围”，为确定入围者确认到场，支持弃赛释放名额与
  受保护的标定版切换（见下文“决赛检录”）。

运行环境：Python 3.10+（开发验证使用 Python 3.11），无第三方依赖。

## 快速运行

```bash
cd /workspace
python3 -m unittest discover -s tests -v
python3 -m rinkpodium.cli demo
```

`demo` 会在临时目录中创建完整的 SQLite 状态和持久队列，并打印题目要求的两个例子、
主场景（先实发 A，更正后冠军变为 B，第二块请求被拒绝）以及“首次明确未实发后才可改签”
场景。使用 `--report-out demo-report.json` 可保存完整 JSON 报告：

```bash
python3 -m rinkpodium.cli demo --report-out demo-report.json
```

也可以指定一个持久目录重复检查模拟数据：

```bash
python3 -m rinkpodium.cli demo --data-dir ./demo-data --report-out ./demo-report.json
```

注意：对同一个非空 `--data-dir` 重复运行固定 ID 的演示，会看到已经存在的签发记录；
默认不传 `--data-dir` 时每次使用新的临时目录。

## 偏移与成绩公式

代码采用明确的修正量约定：

```text
corrected_local_time = local_time + gate_offset[gate]
offset[1] = 0
calibration(A, B, low, high) 表示 low <= offset[B] - offset[A] <= high
result(athlete) =
    (finish.local_time + offset[finish.gate])
  - (start.local_time  + offset[start.gate])
```

因此每个选手的成绩都是偏移向量上的整数仿射表达式：

```text
result_i(x) = constant_i + Σ coefficient[i,g] * x[g]
```

如果现场约定“偏移”是时钟误差、修正公式应为 `local_time - offset`，可在 Python API 中传
`correction_sign=-1`，或在 CLI 计时命令中加 `--correction-sign minus`。核心判定算法与
符号约定无关。

所有时间、端点、系数和求解均使用整数或 `fractions.Fraction`，不使用浮点近似。负成绩
不会被拒绝。

## 判定规则

设当前有效标定允许的整数偏移集合为 `S`。对两名选手 `A/B`，令

```text
D(x) = result_A(x) - result_B(x)
```

- `max D(x) < 0`（对所有 `x ∈ S`）：A 在所有真相下严格更快，发布 `A > B` 的严格关系。
- `min D(x) > 0`：B 在所有真相下严格更快，发布 `B > A`。
- 存在整数 `x ∈ S` 使 `D(x)=0`：标记 `possible_tie`，不发布严格领先。
- 不同整数真相下 `D` 有正有负：标记 `order_can_reverse`。
- 标定系统存在负权环：标记 `CALIBRATION_CONTRADICTION`，不产生排名或奖牌许可。
- 标定图中不包含一号门的连通分量具有自由整体平移，因此偏移空间可能无界；但若该平移在
  两人成绩差中抵消，比较仍可判定，并单独标记
  `unbounded_offsets_but_comparison_decidable`。

只有当某个选手对所有其他选手都满足“在所有可行整数真相下严格更快”时，
`medal_allowed=true` 且 `guaranteed_champion` 非空。

### 精确求解

- 标定矛盾和图连通性/边界由差分约束图与 Bellman–Ford 检测。
- 任意仿射差在差分约束多面体上的最大/最小值由自研理性两阶段单纯形求解。
- “是否存在整数并列”使用带分数 LP 松弛的分支定界整数可行性求解；这样可以正确处理
  `2δ=1` 这类实数有解但整数偏移无解的情况。例如题目中的
  `10+δ` 对 `11-δ`、`δ∈[0,10]`，胜负会反转，但整数 δ 下不会并列。

## 命令行工作流

示例输入见：

- `examples/race-stable.json`：`10+δ` 对 `11+δ`，共同 δ 抵消，A 恒快。
- `examples/race-crossing.json`：`10+δ` 对 `11-δ`，胜负反转。

在一个持久目录中操作：

```bash
DATA=./rink_data

# 录入场次和两名选手的起终点照片
python3 -m rinkpodium.cli add-race --data-dir "$DATA" --file examples/race-stable.json

# 提交可撤回标定：gate 2 的偏移比 gate 1 大 0 到 10（含端点）
python3 -m rinkpodium.cli calibration add \
  --data-dir "$DATA" --id DELTA-0-10 \
  --a 1 --b 2 --low 0 --high 10

# 查看文本榜或机器可读 JSON
python3 -m rinkpodium.cli board --data-dir "$DATA" --race EXAMPLE-ROLLER-RACE
python3 -m rinkpodium.cli board --data-dir "$DATA" --race EXAMPLE-ROLLER-RACE --json

# 排队申请奖牌；即使颁奖台进程未启动也会立即持久化
python3 -m rinkpodium.cli request-medal \
  --data-dir "$DATA" --race EXAMPLE-ROLLER-RACE --json

# 启动独立持久颁奖台接收端处理一次队列；也可用 serve 持续轮询
python3 -m rinkpodium.cli podium process --data-dir "$DATA" --json
python3 -m rinkpodium.cli sync-outcomes --data-dir "$DATA"
python3 -m rinkpodium.cli podium ledger --data-dir "$DATA" --json

# 撤回标定
python3 -m rinkpodium.cli calibration revoke --data-dir "$DATA" --id DELTA-0-10
```

也可以在另一个终端长期运行颁奖台：

```bash
python3 -m rinkpodium.cli podium serve --data-dir ./rink_data
```

校时侧的标定提交/撤回只写自己的 SQLite 和队列消息，不等待颁奖台在线。

## 批次照片归属与交接（共用计时门场景）

多组旱冰比赛共用计时门，赛后部分照片的号码只能读出若干候选。本功能在同一
`timing.db` 上新增**批次（batch）→ 场次（session）→ 参赛记录（entry）→ 起/终点
照片（photo）**的归属判读与交接链路：裁判从原始照片确认配对，系统用本批最新
标定版做整批精确判读，目标场次在所有合法解释中位置唯一时即可整场交接，交接
成功同时把场次写入现有成绩榜读取的 `races` 表并生成可查询回执。

硬约束（与题目一致）：

- 一个批号登记同一校时范围（CLI `--scope`，与 `calibration add --scope` 同一
  范围）内的若干场次、各场参赛记录，以及每人的**整数成绩闭区间**
  `[result_low, result_high]`；批内参赛记录编号唯一；**一批最多 12 条参赛记录、
  48 张照片**。
- 照片可陆续补录，字段为批内唯一编号、`start`/`finish`（也接受 `起点`/`终点`）、
  门号、整数本地时刻、候选参赛记录编号列表。**同号原样重送只算一张**（候选顺序
  无关），**同号不同内容一律拒绝**。
- 裁判可人工确认 `(参赛记录, 起/终点位置) -> 照片`：同一位置至多一张人工确认
  照片，一张照片至多确认到一个位置；确认不得与已交接配对冲突；尚未交接的人工
  确认可撤回，已随场次交接的确认锁定不可撤回。
- 判读始终使用**本批校时范围的最新标定版本**；每次 `interpret`/`handover` 都从
  当前照片、人工确认、已交接配对和最新标定版重新计算（响应中的 `fingerprint`
  是这批输入与标定版的 SHA-256 指纹，输入一变指纹即变）。

### 合法解释的精确含义

一个合法解释为整批**每人各取一张起点照片和一张终点照片**，并且：

1. 选中照片的候选列表包含该参赛记录（候选约束）；
2. 满足全部人工确认与已交接配对的强制相等；
3. 全批照片不重复使用（允许照片闲置）；
4. 所有选中配对在**同一组整数门偏移**下，按 `修正时刻 = 本地时刻 + offset[门]`
   计算的成绩同时落入各自闭区间，且偏移满足最新标定版的全部区间约束
   （`low <= offset[b]-offset[a] <= high`，`offset[1]=0`）。

成绩区间与标定都是整数差分约束：固定一套照片配对后，可行性等价于差分约束图
无负环（Bellman–Ford，整数最短路即给出整数偏移见证）。照片选择用带 MRV、
全局照片互斥和单调性数值剪枝的精确回溯 CSP 求解；“每个起终点可能用到的照片”
通过对每个候选值做一次完整可行性查询得到，因此可能集合是**精确**的而非抽样。
没有任何合法解释时 `interpret` 返回 `status=UNPAIRABLE` 并给出原因码
（`CALIBRATION_CONTRADICTION` / `FORCED_CONSTRAINT_CONFLICT` /
`NO_LEGAL_INTERPRETATION`），文本显示“不可配对”。

**整场交接条件**：目标场次每个参赛位置（每人的起点、终点）的可能照片集合都
恰好只有一张——即使其他场次仍有分歧也可以交接该场。交接时服务端会再次重新
判读并复核稳定性，然后在**一个 SQLite 事务**内同时写入：现有成绩榜可读的
`races` 场次（`Race.id = 场次号`，运动员即该场参赛记录，起终点照片的门号/时刻
固化为 `Photo`）、`attrib_handed_pairs` 锁定配对、`attrib_handover_requests`
回执。任一校验或写入失败都回滚，不留半场。

交接幂等与防覆盖：

- `handover` 必须带 `--request-id`；同一请求编号+同一内容（默认内容为
  `{batch_id, session_id}`）重送直接返回**原回执**（`replayed=true`），不产生
  新配对/场次；同号不同内容返回 `REQUEST_ID_CONTENT_CONFLICT`。
- 同一校时范围内场次号若已在 `races` 中录入（普通 `add-race` 或此前交接），
  交接返回 `SESSION_ALREADY_ENTERED`。
- 交接成功后该场次被锁定：普通 `add-race`/`upsert_race` 再写同号场次返回
  `RACE_LOCKED_BY_HANDOVER`；配对与回执永久保留；标定提交/撤回等原校时功能
  不受影响，后续新版本只影响之后的判读，旧回执仍记录交接时的标定版。

### 输入文件格式

批次登记 JSON（见 `examples/batch-handover.json`）：

```json
{
  "batch_id": "B-ROLLER-DEMO",
  "name": "共用计时门示例批",
  "sessions": [
    { "id": "GROUP-A", "name": "第一组" },
    { "id": "GROUP-B", "name": "第二组" }
  ],
  "entries": [
    { "id": "A1", "session_id": "GROUP-A", "name": "林一",
      "result_low": 15, "result_high": 15 },
    { "id": "B1", "session_id": "GROUP-B", "name": "周三",
      "result_low": 20, "result_high": 30 }
  ]
}
```

也接受 `interval: [low, high]`、`low/high`、`session` 等别名字段。单张照片
JSON（见 `examples/handover-photos/`）：

```json
{
  "id": "P-BF1",
  "role": "finish",
  "gate": 2,
  "time": 20,
  "candidates": ["B1", "B2"]
}
```

`photo add --file` 也接受照片对象组成的 JSON 数组，可一次补录多张。

### CLI 调用示例

完整可运行的端到端脚本：

```bash
bash examples/handover-workflow.sh                 # 数据目录 ./handover_demo_data
bash examples/handover-workflow.sh /tmp/my-data   # 指定持久目录
make handover-demo
```

脚本演示：登记批次 → 逐张补录 8 张照片 → 同号重送幂等 → 提交标定 C1
（`0 <= offset[2]-offset[1] <= 10`）→ 判读（A 场唯一、B 场终点两可）→
交接 A 场 → 查回执 → 同请求重放 → 同号异内容被拒 → `board` 读榜 → 普通录入
覆盖被拒 → 裁判确认 B1 终点 → 重新判读 B 场稳定 → 交接 B 场 → 列回执与榜单。

等价的手工命令：

```bash
DATA=./handover_data
SCOPE=DEMO-SCOPE
BATCH=B-ROLLER-DEMO

# 1) 登记批次（校时范围与 calibration 的 --scope 对应）
python3 -m rinkpodium.cli batch register --data-dir "$DATA" --scope "$SCOPE" \
  --file examples/batch-handover.json --json

# 2) 陆续补录照片（也可用 --id/--role/--gate/--time/--candidates 标志位）
python3 -m rinkpodium.cli photo add --data-dir "$DATA" --batch "$BATCH" \
  --file examples/handover-photos/photo-a1-finish.json --json
python3 -m rinkpodium.cli photo add --data-dir "$DATA" --batch "$BATCH" \
  --id P9 --role finish --gate 3 --time 123 --candidates A1,A2 --json
python3 -m rinkpodium.cli photo list --data-dir "$DATA" --batch "$BATCH"

# 3) 本批校时范围的标定（沿用既有命令，每次提交/撤回生成新版本）
python3 -m rinkpodium.cli calibration add --data-dir "$DATA" --scope "$SCOPE" \
  --id C1 --a 1 --b 2 --low 0 --high 10

# 4) 判读：文本看每个起终点的可能照片；--json 取机器可读完整结果
python3 -m rinkpodium.cli interpret --data-dir "$DATA" --batch "$BATCH"
python3 -m rinkpodium.cli interpret --data-dir "$DATA" --batch "$BATCH" --json

# 5) 裁判确认 / 撤回人工确认（role 可用 start/finish 或 起点/终点，
#    也可用 --position B1:finish）
python3 -m rinkpodium.cli confirm --data-dir "$DATA" --batch "$BATCH" \
  --photo P-BF1 --entry B1 --role finish --json
python3 -m rinkpodium.cli unconfirm --data-dir "$DATA" --batch "$BATCH" \
  --entry B1 --role finish

# 6) 按所见判读结果整场交接（服务端会重新判读；请求号用于幂等）
python3 -m rinkpodium.cli handover --data-dir "$DATA" --batch "$BATCH" \
  --session GROUP-A --request-id HR-DEMO-A-001 --json

# 7) 查询回执 / 列出全部回执 / 查看批次全貌
python3 -m rinkpodium.cli receipt --data-dir "$DATA" --request-id HR-DEMO-A-001 --json
python3 -m rinkpodium.cli handovers --data-dir "$DATA" --batch "$BATCH" --json
python3 -m rinkpodium.cli batch show --data-dir "$DATA" --batch "$BATCH" --json

# 8) 交接场次立即进入现有成绩榜，原 board / request-medal 流程不变
python3 -m rinkpodium.cli board --data-dir "$DATA" --scope "$SCOPE" --race GROUP-A
python3 -m rinkpodium.cli board --data-dir "$DATA" --scope "$SCOPE" --race GROUP-A --json
```

所有新命令在业务拒绝时（如 `SESSION_NOT_STABLE`、`PHOTO_ID_CONFLICT`、
`REQUEST_ID_CONTENT_CONFLICT`、`RACE_LOCKED_BY_HANDOVER`）带 `--json` 输出
`{"ok": false, "error": <代码>, "message": ..., "details": ...}` 并以退出码 2
结束；`interpret` 对 `UNPAIRABLE` 仍正常返回（查询本身成功），状态在 JSON/文本中
体现。

### Python API

```python
from pathlib import Path
from rinkpodium import AttributionService, TimingService

svc = AttributionService("./handover_data", scope_id="DEMO-SCOPE")
svc.register_batch(batch_dict, scope_id="DEMO-SCOPE")
svc.add_photo("B-ROLLER-DEMO", photo_dict)
svc.confirm("B-ROLLER-DEMO", photo_id="P-BF1", entry_id="B1", role="finish")

report = svc.interpret("B-ROLLER-DEMO")   # 精确可能集合 + 每场稳定性
receipt = svc.handover("B-ROLLER-DEMO", "GROUP-A", request_id="HR-1")
print(receipt["receipt_id"], receipt["calibration_version"],
      [p["id"] for p in receipt["used_photos"]])

# 交接后即可用既有服务读榜、申请奖牌
timing = TimingService("./handover_data", scope_id="DEMO-SCOPE")
print(timing.board("GROUP-A").guaranteed_champion)
print(svc.get_receipt("HR-1"))
```

纯判读函数也可直接对 `BatchState` 使用：

```python
from rinkpodium import BatchState, analyze_batch
result = analyze_batch(state)   # result.pairable / result.sessions / result.slots
```

## 决赛检录（预赛成绩 → 决赛入围名单）

预赛结束后，旱冰馆据已录入的成绩给决赛检录。`checkin` 命令组在同一
`timing.db` 上新增**检录轮次（round）**：开办时指定同一校时范围内的若干
预赛场次（须已通过 `add-race` 或交接进入 `races` 表）、各场**直通名额**、
全体共用的**递补名额**和一版**已保存的标定**。名额为非负整数；一轮最多
12 名选手，选手编号在轮内唯一。开办时把各场选手与起终点照片**快照为本轮
底稿**，之后的普通成绩录入（`add-race`/`upsert_race`）不改动本轮数据；
成绩沿用“修正时刻 = 本地时刻 + 门偏移”口径，所有预赛场次共用同一组整数
门偏移。

### 入围规则与精确判定

对每组满足本轮**当前标定版**的整数门偏移，以及用时相同选手的每一种
先后顺序（同一种解释内各处采用一致顺序）：

1. 各场未弃赛选手按用时从短到长取前 `直通名额` 名为直通；
2. 其余未弃赛选手跨场再按用时取前 `递补名额` 名为递补；
3. 弃赛者不参加两轮排序；各场空出的直通名额**不**转为递补名额。

设目标选手为 `A`，`cnt_X`/`cnt'_X` 为场 `X` 中严格快于/不慢于 `A` 的未弃赛
人数（`cnt'` 在 `A` 所在场含 `A` 自身），`s_X` 为各场直通名额、`r` 为递补
名额。由于“各场前 `s_X` 名直通”使每个同成绩组内的非直通人数与并列解释
无关，可得闭式判定条件：

- `A` 在某种解释下入围 ⟺ 存在可行整数偏移使
  `cnt_SA ≤ s_A-1`（直通）或 `Σ_X max(0, cnt_X - s_X) ≤ r-1`（递补池领先人数下限）；
- `A` 在某种解释下落选 ⟺ 存在可行整数偏移使
  `cnt'_SA ≥ s_A+1` 且 `Σ_X max(0, cnt'_X - s_X) ≥ r+1`（递补池领先人数上限）。

实现对其余 ≤11 名选手的快/慢符号模式做带回溯剪枝的精确搜索：内部节点用
有理 LP 可行性剪枝，命中节点用整数分支定界（复用 `solver.py`）判定并给出
**整数门偏移见证**；因此“必定入围 / 可能入围 / 不能入围”是精确结论而非
抽样。查询为每名**可能入围**者分别给出**一例入围和一例落选**的门偏移与
对应入围名单（含直通/递补渠道与用时）。

### 操作语义

- **查询**（`checkin status`）：按选手列出 已弃赛 / 必定入围 / 可能入围 /
  不能入围，标明当前标定版与已确认到场者；可能入围者附两例。
- **确认到场**（`checkin confirm`）：只要在**每种解释**下都入围即可确认
  （入围渠道可随解释变化）；可能入围/不能入围/已弃赛者拒绝
  （`NOT_GUARANTEED_IN` 附落选反例）。重复确认返回原记录，**不会产生第二条
  到场记录**。
- **弃赛**（`checkin withdraw`）：裁判可宣布弃赛；已确认到场者也可弃赛，
  名额随之释放（重新计算排名），**原到场记录保留可查**；重复弃赛幂等。
- **启用标定**（`checkin activate`）：启用同一校时范围内另一版已保存标定。
  开办和启用均**拒绝矛盾标定**（`CALIBRATION_CONTRADICTION`）。拟启用版本
  若让仍未弃赛的已到场者不能保证入围，拒绝并指出受影响选手、保留原版
  （`VERSION_SWITCH_BLOCKED`）；已弃赛的到场者不阻挡切换。
- **并发与持久化**：确认到场、弃赛、启用标定各自在**一个
  `BEGIN IMMEDIATE` SQLite 事务**内完成读-改-写，任何并发交错都等价于某个
  完整的操作先后顺序；全部状态落盘，重启后可继续检录。

### CLI 调用示例

完整可运行脚本（自带断言式负例）：

```bash
bash examples/checkin-workflow.sh                # 数据目录 ./checkin_demo_data
bash examples/checkin-workflow.sh /tmp/my-data   # 指定持久目录
make checkin-demo
```

等价的手工命令：

```bash
DATA=./checkin_data
SCOPE=FINALS

# 1) 预赛成绩与标定（沿用既有命令）
python3 -m rinkpodium.cli add-race --data-dir "$DATA" --scope "$SCOPE" \
  --file examples/checkin-race-a.json
python3 -m rinkpodium.cli add-race --data-dir "$DATA" --scope "$SCOPE" \
  --file examples/checkin-race-b.json
python3 -m rinkpodium.cli calibration add --data-dir "$DATA" --scope "$SCOPE" \
  --id C1 --a 1 --b 2 --low 0 --high 10        # -> v1
python3 -m rinkpodium.cli calibration add --data-dir "$DATA" --scope "$SCOPE" \
  --id C2 --a 1 --b 3 --low 0 --high 10        # -> v2

# 2) 开办检录：两场各直通 1 名、递补 1 名、采用 v2
python3 -m rinkpodium.cli checkin open --data-dir "$DATA" --scope "$SCOPE" \
  --file examples/checkin-open.json --version 2 --json
# 也可全用标志位：
python3 -m rinkpodium.cli checkin open --data-dir "$DATA" --scope "$SCOPE" \
  --id FINAL-2 --version 2 --replacement 1 \
  --session GROUP-A:1 --session GROUP-B:1

# 3) 查询入围判定（文本或 JSON）
python3 -m rinkpodium.cli checkin status --data-dir "$DATA" --round FINAL-CHECKIN-1
python3 -m rinkpodium.cli checkin status --data-dir "$DATA" --round FINAL-CHECKIN-1 --json

# 4) 确认到场 / 弃赛 / 启用另一版标定
python3 -m rinkpodium.cli checkin confirm --data-dir "$DATA" \
  --round FINAL-CHECKIN-1 --athlete A1 --json
python3 -m rinkpodium.cli checkin withdraw --data-dir "$DATA" \
  --round FINAL-CHECKIN-1 --athlete B2 --json
python3 -m rinkpodium.cli checkin activate --data-dir "$DATA" \
  --round FINAL-CHECKIN-1 --version 3 --json

# 5) 列出全部检录轮次
python3 -m rinkpodium.cli checkin list --data-dir "$DATA" --json
```

业务拒绝（`ROUND_NOT_FOUND`、`ATHLETE_NOT_FOUND`、`ATHLETE_WITHDRAWN`、
`NOT_GUARANTEED_IN`、`VERSION_SWITCH_BLOCKED`、`CALIBRATION_CONTRADICTION`、
`CALIBRATION_VERSION_NOT_FOUND`、`SESSION_NOT_FOUND`、`ROUND_EXISTS`、
`SLOT_INVALID`、`TOO_MANY_ATHLETES`、`ATHLETE_ID_DUPLICATE` 等）带 `--json`
输出 `{"ok": false, "error": <代码>, ...}` 并以退出码 2 结束。

### Python API

```python
from rinkpodium import CheckinService, TimingService

timing = TimingService("./checkin_data", scope_id="FINALS")
# ... add_race / submit_calibration 同上 ...
svc = CheckinService("./checkin_data")

opened = svc.open_round(
    scope_id="FINALS", calibration_version=2, replacement_slots=1,
    sessions=[{"session_id": "GROUP-A", "direct_slots": 1},
              {"session_id": "GROUP-B", "direct_slots": 1}])
round_id = opened["round_id"]

view = svc.status(round_id)          # 每名选手的精确状态 + 可能入围者两例
print({a["athlete_id"]: a["status"] for a in view["athletes"]})

svc.confirm(round_id, "A1")          # 仅必定入围者；重复确认幂等
svc.withdraw(round_id, "B2")         # 弃赛释放名额，到场记录保留
svc.activate(round_id, 3)            # 切换标定版；威胁未弃赛到场者则拒绝
```

纯判定引擎也可直接对快照使用：

```python
from rinkpodium.checkin import QualificationEngine, RoundSnapshot
engine = QualificationEngine(snapshot, calibrations)   # snapshot: RoundSnapshot
result = engine.classify_athlete(frozenset(), "A2")
# result["status"] in {"definitely_in", "possibly_in", "never_in"}
# 可能入围时 result["examples"] 含 in/out 两例门偏移与入围名单
```

## 持久化与奖牌状态机

每个数据根目录包含：

```text
<data-dir>/
  timing.db                 # 场次、标定记录、不可变标定版本、奖牌请求
  podium.db                 # 独立颁奖台账本、决定记录、收到的标定版本
  queue/
    pending/                # 已发布但尚未被颁奖台领取的消息
    processing/             # 已原子领取、处理中的消息
    done/                    # 成功处理
    dead/                    # 无法处理的消息
  outcomes/                  # 颁奖台写出的请求结果 JSON
```

关键不变量：

1. 每次标定提交或撤回都会生成新的不可变 `calibration_version`；旧版本快照保留。
2. 奖牌请求消息携带当时的场次、有效标定快照和版本。
3. 颁奖台不盲信校时侧结论，会用快照重新执行精确判定。
4. `issuances.race_id` 有唯一约束；同一场最多一条实际签发记录。
5. 已签发后，即使后续标定撤回或更正导致公开榜冠军改变，旧签发记录及其
   `calibration_version`、标定快照、成绩报告仍保留；新请求只会得到
   `REJECTED_DUPLICATE`，状态为未执行。
6. 如果第一次请求被颁奖台明确拒绝（例如没有唯一全能冠军），则没有 `issuance`；
   标定更正后可以为新的确定冠军签发第一块奖牌。
7. 颁奖台重启后从 `podium.db` 恢复账本；文件队列采用原子 rename 和结果文件，支持
   至少一次投递与请求幂等。

## Python API

```python
from pathlib import Path
from rinkpodium import TimingService, PodiumReceiver, Race
from rinkpodium.scenario import run_demo

# 完整自动模拟（临时目录或指定目录）
result = run_demo(Path("./demo-data"))
assert result["all_assertions_passed"]

# 手动组合
timing = TimingService("./rink_data", scope_id="main")
timing.add_race(race)
version, message_id = timing.submit_calibration("C1", 1, 2, 2, 4)
report = timing.board(race.id)
submission = timing.request_medal(race.id)

podium = PodiumReceiver("./rink_data")
outcomes = podium.process_once()
print(podium.list_issuances(race.id))
```

核心纯函数也可以直接使用：

```python
from rinkpodium.model import Race, Calibration
from rinkpodium.leaderboard import evaluate_race

report = evaluate_race(race, [Calibration("c", 1, 2, 0, 10)], calibration_version=1)
print(report.guaranteed_champion, report.medal_allowed)
print(report.to_dict())
```

## 测试

```bash
python3 -m unittest discover -s tests -v
```

测试覆盖：

- 题目两个示例的分类和整数并列奇偶性；
- 无界偏移但共同平移抵消时仍可发牌；
- 标定矛盾单独显示；
- 负成绩；
- 自研 LP/ILP 求解器与小规模暴力枚举在随机差分约束系统上的一致性；
- 主场景“先实发、更正后重复请求不执行、旧版本记录保留”；
- 首次明确拒绝后更正并首次签发；
- 颁奖台离线队列、重启持久化和 CLI 演示；
- 批次归属交接：12 条记录/48 张照片上限、照片同号幂等与改内容拒绝、
  候选编号校验、人工确认/撤回的位置与照片唯一约束及已交接锁定、
  跨场稳定性（A 场可交接而 B 场分歧）、不可配对（标定矛盾/区间环矛盾/
  强制冲突）、全局照片不重复、已交接配对消耗照片、请求号幂等与同号异内容
  拒绝、校时范围场次号冲突、交接后普通录入锁定、标定新版本与回执版本保留、
  CLI 全流程，以及 60 组随机小批与暴力枚举 + 独立 ILP 预言机的可能集合
  一致性检验（`tests/test_attribution.py`，共 23 个用例）。
- 决赛检录：开办校验（未知场次/版本、矛盾标定、负名额、重复编号、
  超过 12 人）、四态分类（含并列全顺序、零直通/零递补、名额覆盖全员、
  跨场共用偏移）、可能入围双例的真实性复核、确认到场的资格与幂等、
  弃赛释放名额且到场记录可查、启用标定的成功/矛盾/受阻三条路径、
  底稿不受后续录入影响、重启续办、确认/弃赛/启用并发的可串行化、
  CLI 全流程，以及 40 组随机场景与“全偏移盒 × 全并列顺序”暴力预言机的
  分类一致性检验（`tests/test_checkin.py`，共 34 个用例）。

也可以运行端到端示例脚本（自带断言式负例）：

```bash
bash examples/handover-workflow.sh
bash examples/checkin-workflow.sh
make handover-demo checkin-demo
```

## 代码结构

```text
rinkpodium/
  model.py          # 照片、选手、场次、标定、仿射成绩
  solver.py         # 差分约束、理性单纯形、整数分支定界
  leaderboard.py    # 全真相排序、并列/矛盾/无界分类、奖牌资格
  attribution.py    # 批次领域模型、差分约束判读、精确 CSP、可能照片集合
  handover.py       # 归属交接服务：登记/照片/确认/判读/原子交接/回执幂等
  checkin.py        # 决赛检录：轮次快照、精确入围判定、到场/弃赛/启用标定
  queue.py          # 持久文件队列
  timing_store.py   # 校时侧 SQLite 状态（含批次/照片/确认/交接回执/检录表）
  podium.py         # 独立持久颁奖台接收端和账本
  service.py        # 校时服务与消息编排
  scenario.py       # 题目要求的端到端模拟
  cli.py            # 命令行接口与中文文本榜（含 batch/photo/confirm/
                    #   unconfirm/interpret/handover/receipt/handovers/
                    #   checkin open/list/status/confirm/withdraw/activate）
tests/              # unittest 测试（test_core / test_persistence /
                    #   test_attribution / test_checkin）
examples/           # 示例场次 JSON、批次交接 JSON、逐张照片、检录示例与工作流脚本
```
