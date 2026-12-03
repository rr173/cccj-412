# 旱冰计时标定与持久颁奖台模拟

一个仅依赖 Python 标准库的精确实现，用于处理：

- 多个整数刻度计时门之间的固定整数偏移；
- 形如 `low <= offset[B] - offset[A] <= high` 的可撤回标定；
- 所有可行整数偏移真相下的严格领先关系；
- 标定矛盾、偏移无界但比较仍可判定、整数并列等分类；
- 唯一全能冠军才允许签发的一块奖牌；
- 颁奖台独立持久账本、文件队列和离线异步接收；
- 更正导致冠军更换前后“已实发”与“请求未执行”的端到端模拟。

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
- 颁奖台离线队列、重启持久化和 CLI 演示。

## 代码结构

```text
rinkpodium/
  model.py          # 照片、选手、场次、标定、仿射成绩
  solver.py         # 差分约束、理性单纯形、整数分支定界
  leaderboard.py    # 全真相排序、并列/矛盾/无界分类、奖牌资格
  queue.py          # 持久文件队列
  timing_store.py   # 校时侧 SQLite 状态
  podium.py         # 独立持久颁奖台接收端和账本
  service.py        # 校时服务与消息编排
  scenario.py       # 题目要求的端到端模拟
  cli.py            # 命令行接口与中文文本榜
tests/              # unittest 测试
examples/           # 示例场次 JSON
```
