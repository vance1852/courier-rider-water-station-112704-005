# 饮水台的滤芯冲洗证据与并行供水

骑手服务站两台饮水台共享一条净水支路。本项目在本地把模拟流量计、饮水台阀门和排水
探头的原始观测接成一套可查询、可办理、可回查的系统：站员能看到哪些台面已经可以继续
供水，哪些必须等现场确认。

设备能力、时钟和物理证据约定见 [设备资料](protocol.md)。回放端只重放合成资料，
不接管物理设备；判定逻辑全部在 `station/` 包内，与传输方式解耦。

## 事实与证据口径

阀门指令、出水脉冲、排水探头是三类不同事实，系统不互相替代：

| 事实 | 观测 | 能证明什么 | 不能证明什么 |
| --- | --- | --- | --- |
| 阀门回执 | `valve.stage=received` | 指令到达通道 | 出水口位置、是否真的出水 |
| 实际阀位 | `valve.stage=actual` | 当前出水路径（排水/取水口） | 水量、排水是否被核实 |
| 滚动计数 | `counter` | 支路累计脉冲（按 epoch 与模数核算） | 两台同开时的流量归属 |
| 本地分表 | `tap.local_pulses` | 该台面自己的分流 | 其他台面的流量 |
| 排水区间 | `drain_hold.verified=true` | 排水探头核实的实际排放 | `verified=false` 不构成证据 |
| 压力区间 | `pressure` | 低压期间冲洗命令可能无效 | — |

一次冲洗被认可，必须同时落在：**实际排水阀位 ∩ 排水探头已核实 ∩ 压力达标 ∩
连续受控时长达标（policy.flush_continuity_s）** 的时段内。

* 滤芯与计数器可单独更换：`filter.epoch` 变化后旧冲洗会话整轮作废，旧累计值
  不算进新芯；`counter.epoch` 变化后读数重新起算，同 epoch 内按模数处理回卷。
* 两台同开、支路流量无法完全归属时，只承认「支路增量 − 其他台分表」的保守下限
  （guaranteed_l），差额单列为缺证量（ambiguous_l），绝不猜成冲洗量。
* 晚到的阀位报告按 `operation` 归原设备会话；没有关闭事件时，悬挂区间在同台
  下一冲洗会话开始处收口，不会把后续会话的排水拖进旧核算。
* 带合格证书的滤芯台面可独立供水；同支路另一台冲洗缺证只影响对方，不拖垮本台。
* 同一操作重复申请按重复办理处理，不重发开阀，同一次物理动作不会被算两遍。

## 目录

```
bench.py               合成资料回放端（HTTP，仅回环地址）
devices.json           端点与设备能力（支路、分表、模数、排水分区）
policy.json            现场合同（冲洗量、最低压力、连续时长、合格取水路径）
observations.ndjson    主场景：回卷、并发分流、低压、晚到报告、换表、二次冲洗
scene_round2.ndjson    第二个维护轮次：换滤芯、换计数器、分表冲洗、新一轮并发
station/
  engine.py            重放引擎：台面状态、冲洗会话证据核算、站员决策
  model.py             领域模型（台面状态、冲洗结论、办理决定）
  ledger.py            站员办理台账（NDJSON 追加写，重启后可重放）
  client.py            回放端 HTTP 客户端（翻页拉取、指令回执）
  cli.py               站员命令行
tests/                 27 个测试，覆盖每条证据规则与决策分支
```

## 站员操作

```bash
# 各台面现在能不能供水（含冲洗证据与证据 seq）
python3 -m station.cli status

# 按物理时刻历史回查：例如 t=45 时 f1 仍在等现场确认
python3 -m station.cli status --at 45

# 全部冲洗会话的证据核算（可证明量、缺证量、受控窗口）
python3 -m station.cli verdicts

# 申请优先供水 / 申请冲洗（缓办与拒绝返回非零退出码，便于脚本编排）
python3 -m station.cli request --unit f1 --action flush --ref F9 --at 90
python3 -m station.cli request --unit f2 --action serve --ref C9 --until 120

# 受理后顺带把指令送回放通道（回放端只回执 received-only）
python3 -m station.cli request --unit f1 --action flush --ref F9 --url http://127.0.0.1:8765

# 回查办理台账
python3 -m station.cli history
python3 -m station.cli history --unit f1
```

办理结果分四种：`已受理`、`重复办理`、`缓办`（低压、占用、证据不足，可稍后重试）、
`拒绝`/`轮次失效`（引用了已被替换的滤芯轮次）。台账默认写在 `.station/ledger.ndjson`，
已受理的承诺重启后会作为 desk 观测补录回引擎，口径保持一致；该目录已在 .gitignore。

## 与回放端联调

```bash
python3 bench.py --listen 8765                 # 另开终端，仅监听 127.0.0.1
python3 -m station.cli sync --url http://127.0.0.1:8765
```

也可以用 `--observations`、`--devices`、`--policy` 指向任意同格式资料，接入新设备或
新维护轮次不需要改引擎代码；`scene_round2.ndjson` 即是一次完整的轮次切换示例。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

主场景的关键结论（可由测试复算）：

* **F7（f1 第一次冲洗）**：低压使开阀指令在 t=16 才生效；与 f2 取水并发，支路回卷后
  增量扣掉 f2 分表，f1 仅保守证明 2.25L，另有 7.00L 归属缺证，达不到 A 型 12L，
  f1 等待现场确认；
* **F8（f1 二次冲洗）**：换计数器后新 epoch 起算，55–80s 连续受控、无并发，
  246 脉冲 = 12.3L ≥ 12L，冲洗合格，f1 恢复供水；
* 晚到的 seq21 阀位始终归 F7，不改变 F8 的窗口与结论；
* f2 凭合格滤芯证书全程可独立供水。
