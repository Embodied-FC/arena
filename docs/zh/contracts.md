# 比赛接入契约：Robot 与 Match

球队程序通过 **Robot** 接口控制一台虚拟机器人，独立接收官方 GameController（GC）的 UDP 裁判报文。**Match** 接口管理本机的一次比赛执行。EFC League Worker 运行 `launcher/match.py run`，由该命令持有控制连接；Worker 从本场 `match/` 目录读取 `match_status.json` 和 `match_result.json`。Arena 推进物理、公开比赛状态并生成结果；GC 决定比赛阶段、比分与处罚；League 分配执行任务并验收结果。

| 接入方 | 接口与发现方式 | 权限 |
| --- | --- | --- |
| 机器人程序 | 本场 `hardware_endpoints.json` 中本席的 TCP 地址；GC UDP 地址由启动方配置 | 读本席传感器、写本席关节目标；裁判报文另走 UDP |
| 裁判 | `view.json` 中的 `referee_url`，手动执裁另有 `official_gc_url` | 按运行模式查看检查数据或调用合法裁判操作 |
| 观众与监控工具 | `view.json` 中的 `watch_url` | [只读全场快照](api.md#watch-api)，与参赛感知分开 |
| 本机比赛启动器或自定义 Worker | Unix 套接字 `control.sock` 或 Windows 本机命名管道 | 控制本次执行、读进度与结果 |

## Robot：席位、虚拟硬件和裁判报文

启动方按 `robot_id` 分发连接端点和球员身份。`hardware_endpoints.json` 的 `team_number` 是官方队号，`player` 是队内球衣号码，`team` 是 Arena 内部的阵营编号。League 的执行快照使用 `team_id` 和 `player_id` 表示同一对队号和号码。端口由进程分配；连接文件应取自本次执行。换半场会改变防守方向，队号与球员号保持不变。[v3 混合阵容](match.md#mixed-bodies)的端点另外公布 `body_id`（机型与版本）和 `joint_names`；每席的关节、相机与电机配置独立，关节命令按当前 `state.joint_names` 排列。

旧版端点和 `match.json` 的机器人记录曾按球衣号提供 `role`，现在已移除。前锋、后卫等战术角色由球队程序管理。规则所用的门将身份仍由官方 GameController 在裁判报文中公布。

| 通道 | 现行契约 |
| --- | --- |
| 席位 TCP | 每台机器人一个端点，同时只接入一个客户端。4 字节大端长度接 MessagePack map；席位消息 `version: 1`。Arena 发布 `state` 及按赛制启用的 `observation`、`camera`；客户端提交 `cmd`。字段、坐标、控制有效期和最小 TCP 测试见[虚拟硬件与机器人接入](hardware.md)。 |
| GC → 机器人 | 官方 `RGme` v20 报文，158 字节，对配置目标的 UDP 3838 发送。报文的心跳可在物理暂停期间继续；时间停止走动不能证明裁判断线。 |
| 机器人 → GC | 可选的官方 `RGrt` v4 回报，发往 GC 的 UDP 3939。GC 为配置的本地队网接口监听回报，并以名单校验队号和球衣号码。回报不改变裁判状态。 |
| 队内通信 | 配置队网接口后，GC 在该接口加入 `239.0.0.1`，监听 UDP `10000 + 官方队号`，按规则统计队报并检查 512 字节限制。发送裁判报文不会自动开启队报计数。队报和裁判包均不经席位 TCP 中转。 |

Arena 配置 v2 和 v3 使用每场每席的 mTLS 授权，消息仍是 `version: 1`。旧 v1 未配置身份目录时没有 TCP 身份验证，只能在可信网络运行。将本席地址和本席凭据单独交给对应程序。TCP 建连只意味着接入：整机赛还要等本体状态、几何观测、所需的 RGB-D 样本及有效命令就绪；采用动态 GC 路由时，路由也要先到位。额外连接会被关闭，坏长度或无法解码的帧会断开该连接。过期或不合规的关节命令不会产生成功回执；断线、命令超时或身体重置后，控制器从当前连接和当前代的 `state` 重新出目标。新连接沿用场上的物理实体；无有效命令时的默认保持不提供主动平衡。

网络配置步骤见[比赛配置与运行](match.md)；报文布局以仓库内官方头文件 `gc/upstream/RoboCupGameControlData.h` 为准，接收策略见 `gc/README.md`。TCP 实现在 `efc_arena/core/hardware/transport.py` 和 `efc_arena/core/hardware/virtual.py`。

<a id="match-control"></a>

## 本机 Match 控制接口

桌面、CLI 和 League 的标准入口都管理自己的控制连接。只有直接托管 `launcher/hardware_match.py` 的程序才需要自行连接。在启动子进程前设置以下四项环境变量：

| 变量 | 约束 |
| --- | --- |
| `EFC_MATCH_CONTROL_DIR` | 已创建的绝对目录，属于比赛子进程的用户，且组和其他用户无访问权限，例如 `mktemp -d /tmp/efc-match.XXXXXX`。Unix 下 `control.sock` 的完整路径上限为 103 字节；Windows 使用当前账户独占的目录和管道。 |
| `EFC_MATCH_ID`、`EFC_MATCH_ATTEMPT_ID` | 逻辑对局与本次执行的标识，各为不超过 128 字符的非空字符串。重试同一对局时换执行标识。 |
| `EFC_MATCH_CONTROL_TOKEN` | 本次执行独有的 16–256 个无空白的可打印 ASCII 字符。 |

Windows 上用 `launcher/match_control_client.py` 的 `MatchControl.open()` 创建私有目录并通过 `environment()` 传递本次执行标识。`call()` 通过仅限本机当前账户的命名管道发送一次 UTF-8 JSON 消息，封装为 `{"authorization":"Bearer <token>","payload":{...}}`（含封装最多 65,536 字节），回复为 `{"status":200,"response":{...}}`。操作、请求标识、状态码和回执语义与 Unix 一致。两种传输都不开放 TCP 控制端口。

Unix 下使用 `POST /match`、`Authorization: Bearer <token>` 和 JSON 请求体（不超过 65,536 字节）。以下例子假定启动时用了 `fixture-42` 和 `run-2`：

```sh
curl -sS --unix-socket "$EFC_MATCH_CONTROL_DIR/control.sock" \
  -H "Authorization: Bearer $EFC_MATCH_CONTROL_TOKEN" \
  -H 'Content-Type: application/json' --data-binary @- http://localhost/match <<'JSON'
{"operation":"status","match_id":"fixture-42","attempt_id":"run-2"}
JSON
```

`status` 和 `result` 只接受上例三个字段。写操作另需 `request_id`（不超过 128 字符的非空字符串），可选 `expected_revision`（非负整数）。例如在 `ready` 且无挂起操作时，把请求体换成：

```json
{"operation":"start","match_id":"fixture-42","attempt_id":"run-2","request_id":"start-1"}
```

| 操作 | 何时可调用 | 生效后的结果 |
| --- | --- | --- |
| `prepare` | 启动器已登记配置，且仍在 `preparing` 或 `ready`。可选 `configuration` 必须与启动器校验的实际配置相同 | 确认已有配置，立即返回 `applied: true`。不会创建或改配比赛，也不会在回执里返回配置。 |
| `status` | 控制通道打开期间 | 返回当前快照。用 `blockers`、`pending` 和 `last_operation` 判断进展。 |
| `start` | `ready` | 启动执行，进入 `running`。执行开赛前复查就绪条件；若使用手动裁判，仍可能等裁判推动 GC 阶段。 |
| `pause` / `resume` | 分别为 `running` / `paused` | 在仿真步边界暂停或恢复执行；恢复若受阻则仍为 `paused`。 |
| `cancel` | 任一非终态，附不超过 800 字符的非空 `reason` | 可取代仍待处理的 `start`、`pause` 或 `resume`；终止执行，释放本场资源，结果为 `cancelled`。 |
| `result` | `finished`、`failed` 或 `cancelled` | 返回已封存的结果；运行中返回 `409 not_terminal`。 |

`start`、`pause`、`resume`、`cancel` 的首个回执含 `accepted: true, applied: false`。继续查 `status`，用 `last_operation.request_id` 关联请求并检查 `applied`；`blockers` 解释未就绪原因，例如 `waiting_for_robot:blue_1`。`preparing → ready → running → finished` 是正常执行顺序，必要连接在开赛前丢失时可从 `ready` 回到 `preparing`。GC 的比赛阶段另行变化，第一次半场结束不会封存两半场赛果。Worker 不能通过该通道改单场比分、罚停、GC 阶段或关节命令。

快照示例（字段节选）：

```json
{
  "match_id": "fixture-42", "attempt_id": "run-2", "revision": 81,
  "state": "running", "generation": 1, "sim_time_s": 39.2, "half": 1,
  "gc": {"phase": "first_half", "state": "playing", "clock_s": 35.0},
  "teams": [{"team_id": 117, "side": "blue", "score": 1}, {"team_id": 118, "side": "red", "score": 0}],
  "robots": [{"robot_id": "blue_2", "team_id": 117, "player_id": 2, "connected": true, "status": "active"}],
  "blockers": [], "pending": null,
  "last_operation": {"operation": "start", "request_id": "start-1", "applied": true}
}
```

`revision` 随快照变化递增，包括仿真时间更新；`generation` 表示竞技场状态代次。`gc` 在裁判状态尚未发布时可为 `null`；`clock_s` 表示当前半场已用的比赛时间（秒）。`robots[].connected` 报告连接状态，硬件席位的 `status` 表示 `connecting`（接入中）、`ready`（已就绪）、`active`（可执行）、`hold`（缺有效输入）、`disconnected`（已断开）。开赛判定还要读取 `blockers` 和 `state`。开赛后的断线或超时会影响该席执行，不使整场比赛失败。

快照和赛果中的 `half` 记录实际进行的半场（`1` 或 `2`，初始化时可为 `null`）。例如上半场因分差提前结束，GC 可报告 `phase: second_half` 和 `state: finished`，但没有发生换边，此时 `half` 仍为 `1`。计算已用总时间时只应按 `half` 累加此前已完成的半场。

### 错误、重试与结果

请求超时后先查 `status`。同一执行内，完全相同的写请求重试返回缓存的原回执或原错误；它可能比当前快照更早。处理状态冲突后若想重新尝试，用新的 `request_id`。回执缓存只在本次执行进程内有效。

| HTTP 状态及错误 | 处理方式 |
| --- | --- |
| `400 invalid_request` | 检查 JSON、字段、取值及 `prepare` 配置。 |
| `403 forbidden` | 检查 Worker 的执行令牌。 |
| `409 stale_attempt` | 检查对局和执行标识；勿向旧执行重发。 |
| `409 request_conflict` | 同一个 `request_id` 已用于不同内容；为新操作生成新的 ID。 |
| `409 stale_revision`、`409 invalid_state` | 查最新状态与 `pending`，确认前置条件再发新请求。 |
| `409 not_terminal` | 继续查 `status`，等结果封存。 |

JSON 错误体含 `error`、`message`，部分错误带 `snapshot`。终态结果含 `match_id`、`attempt_id`、`state`、`complete`、`configuration`、`teams`、`gc`、`half`、`sim_time_s`、`reason`、`artifacts`。`complete` 仅在成功结束（`finished`）为 `true`。每个产物含 `type`、相对结果文件所在目录的 `ref`、`size`（字节）、`sha256`。

直接运行硬件主机时，若没有配置控制通道，则本地就绪后自动发起启动，同样生成状态和结果。比赛子进程结束后从输出目录读取 `match_result.json`；正常退出会关闭控制通道。强制杀进程、早期启动失败或写出错误时可能没有结果文件。Worker 需要核对执行标识和产物完整性；执行租约、上传、排名与重赛由 League 管理。

源码：`efc_arena/server/match_control.py` 实现控制协议，`launcher/match_control_client.py` 实现本机客户端，`launcher/hardware_match.py` 复查就绪并封存赛果。
