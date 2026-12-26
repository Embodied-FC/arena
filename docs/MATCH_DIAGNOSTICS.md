# 比赛诊断

先找到 `launcher/match.py run` 输出的 `run_dir`。以下路径相对该目录；例子沿用[双席实验](zh/quickstart.md)的 `runs/first-match`。排查同一场的多次尝试时，用 `match_id` 和 `attempt_id` 配对，不能只看目录名或端口。

## 卡在开赛前

```bash
.venv/bin/python -m json.tool runs/first-match/match/match_status.json
```

`match_status.json` 是本次执行的快照。`state: preparing` 时，主机可以持续发出预热数据，物理和比赛钟仍停在零。按以下顺序定位：

| 现象 | 下一步 |
| --- | --- |
| 未生成状态或端点文件 | 先看终端错误和 `host.log`。用 `./launcher/setup.sh --check` 检查主机，用 `launcher/match.py describe` 编译实际配置。检查身体包、GC 和新的输出目录。 |
| `waiting_for_robot:red_1`，且 `connected: false` | 核对 `match/hardware_endpoints.json` 中 `red_1` 的地址和端口。v2/v3 核对本场 `clients/red_1/` 下的三个 PEM 文件和服务端名 `arena.local`。另一席的证书不能代用。 |
| `connected: true`，但终端的 `seats[].ready` 仍为 `false` | 查看 `match/physical_events.jsonl` 的 `warmup`、`pending_hardware` 和该席统计。确认控制器持续读取 `state` 和本场启用的感知流，并按当前关节顺序返回有效 `cmd`。开启 RGB-D 时还需图像就绪。 |
| 所有席位已连接，比赛仍未开始 | 确认 `blockers` 已空，检查动态 GC 路由是否就绪。标准入口自动请求开赛；自行托管子进程的程序需按 [Match 契约](zh/contracts.md#match-control)发起 `start`。手动模式还需[裁判推进比赛](zh/referee.md)。 |
| 收不到裁判报文 | 检查 `--gc-target` 与接收端 UDP 3838；队报计数另查 `--gc-team-interface`。硬件 TCP 成功不能证明 [GC 网络](zh/hardware.md#gc-network)可达。 |

## 收到了命令，机器人却没动

先看 GC 阶段和该席是否被罚停。比赛进行时看 `match/physical_events.jsonl` 的 `health` 记录。赛后可以直接打印 `match/match.json` 的逐席统计：

```bash
.venv/bin/python - <<'PY'
import json
from pathlib import Path

summary = json.loads(Path("runs/first-match/match/match.json").read_text())
for name, robot in summary["robots"].items():
    print(name, "收到", robot["command_count"],
          "应用步数", robot["applied_command_steps"],
          "受限平衡步数", robot.get("referee_balance_applied_steps", 0),
          "保持原因", robot["hardware_diagnostics"]["hold_steps_by_reason"])
PY
```

1. **有没有有效命令？** `command_count` 与 `invalid_command_count`、`stale_command_count` 一起看。重连、重摆或权限变化后，从当前 `state` 重新生成目标，检查[命令有效期和权限标签](zh/hardware.md#command-lifetime)。
2. **主机做了什么？** `applied_command_steps` 是普通指令实际应用的步数；`referee_balance_applied_steps` 是受限时的平衡步数。`referee_hold_steps` 与 `watchdog_hold_steps` 分别表示裁判限制与命令超时引起的保持。消息数量和物理执行步数没有一一对应关系。
3. **物理结果是什么？** 即使关节目标已应用，也可能只是保持原姿态。核对[录像与物理帧](MATCH_RECORDING.md)中的姿态、球位和接触记录。若要解释程序为什么选了这个动作，还需要程序自己的记录或[调试遥测](DEBUG_TELEMETRY.md)。没有记录时，不能从姿态推断策略的判断依据。

## 完赛和机器人健康

以 `match_result.json` 的 `state`、`complete` 和 GC 比分判断执行结果。`match.json` 中每席的 `warnings` 独立列出断连、预热或比赛中的无效指令、未应用命令、连续至少 1 秒的保护保持。合法的零增益前馈力矩指令不算异常。`physical_events.jsonl` 的 `health` 保留过程快照；CLI 的 `seats[].status` 与 `match_status.json` 使用相同的硬件状态。

## 核对时间

| 想核对的时间 | 从哪里读 |
| --- | --- |
| 物理世界推进了多少秒 | `match_status.json` 和 `match_result.json` 的 `sim_time_s` |
| 当前半场已用比赛时间 | 上述文件的 `gc.clock_s`（未发布时 `gc` 可为空）；`match.json` 与物理事件中叫 `game_clock_s`，观战快照中叫 `clock_s` |
| 机器人用了哪个样本 | [传感器帧](zh/hardware.md#command-lifetime)的 `generation`、`stamp_ns` 和 `sim_time_ns`；预热偏移与网络到达时间要分开看 |

`match.json` 和 `health` 的 `timing.realtime_factor` 用推进物理的时间除以这些步消耗的墙钟时间，剔除预热与冻结。`slowest_window_factor` 记录最慢窗口（约一秒墙钟，末段可更短）。强制源时间戳时，`state_hz × 实时倍率 × 0.2` 不超过 1 的窗口计入 `state_deadline_risk_windows`；这是采样预算风险，不能代替实际指令超时计数。调试按仿真钟过期，不产生墙钟风险。比较两次测试还应记录阵容、采样率、RGB-D 配置和网络条件。

## 观战失败或找不到回放

- **HTTP 403**：从当前 `match/view.json` 读取对应角色的链接。访问[观战 API](zh/api.md#watch-api)时将链接片段放到 Bearer 请求头；观战令牌不能代替裁判令牌。正常退出后服务和 `view.json` 会被清理。
- **比赛已退出**：先查 `match/match_result.json` 的 `state`、`complete` 和 `reason`。启动器回到 `idle` 只能说明启动器空闲。强制结束或启动失败时可能没有赛果文件，此时查终端与 `host.log`。
- **正常完赛却没有 HTML**：查看 `export.log`。若 `match/analysis.json.gz` 已写好，可[重新导出录像](MATCH_RECORDING.md)，无需重赛。
