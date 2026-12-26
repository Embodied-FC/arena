# 配置并运行比赛

`match.yaml` 描述一场比赛的场地、时长、裁判限制和机器人阵容。Arena 启动物理、逐席虚拟硬件和官方 GameController（GC）；可用独立的[部署计划](fleet.md)让 Arena 启动本场容器，也可接入外部控制器。第一次检出 Arena、还没有安装机体时，请先做[双席接入实验](quickstart.md)。已有机体时，推荐从下面的 v3 配置开始。

| 配置版本 | 阵容 | 启动方式 |
| --- | --- | --- |
| v3 | 每席指定身体，可用同一种身体或混合机型 | Arena 高级启动器或终端；逐席 mTLS |
| v2 | 指定每方人数，全部使用历史 T2 身体 | Arena 终端或导入高级启动器；逐席 mTLS |
| v1 | 固定历史 T2 5v5 | 终端原样运行时无身份目录仅用于可信网络；导入高级启动器后使用逐席 mTLS |

<a id="mixed-bodies"></a>

## v3 混合机体比赛

准备好[比赛主机环境](../HARDWARE_HOST.md)、本场所用的[身体数据包](../ROBOT_BODIES.md)以及与各席身体兼容的控制器。身体包提供模型和硬件参数；控制器提供站立、行走等运控和球队决策。

在 Arena 根目录将下例保存为 `mixed.yaml`。使用不同机体时，替换为已安装的完整 `机型/版本` 标识，并按实际阵容同步下面的签发命令。每方可有 0–5 席，非空的一方从 1 连续编号，整场至少一席；v3 无需 `preset`。

```yaml
version: 3
duration_s: 180
field: beijing2026
referee_balance: true
roster:
  blue_1: booster-t2/1.0.0
  blue_2: booster-t1/1.0.0
  red_1: unitree-g1/1.0.0
  red_2: scout/1.0.0
```

Arena 按以下顺序合并已安装的身体包，同一完整标识取最先匹配的库：

1. 项目资产库：Studio 传入 `.efcmatch` 同级的 `.efc/assets`；直接运行时可设置 `EFC_PROJECT_ROBOT_ASSETS`。
2. 共享资产库：`EFC_ROBOT_ASSETS`。
3. Arena 自己的 `.efc/assets`。

若身体包安装在另一个 Studio 项目中，从 Arena 根目录设置环境变量，例如 `export EFC_PROJECT_ROBOT_ASSETS=/path/to/project/.efc/assets`。将路径替换为已经安装身体包的实际绝对路径。请在同一个 Shell 中执行预检和启动，以便两次都使用这套资产。`booster-t2/1.0.0` 与旧预设的 `t2/v1p2-games-2026` 是不同身体，应按各自的关节顺序、相机和控制器约定接入。

### 预检、签发与启动

从 Arena 根目录运行；为每场选择新的身份目录和输出目录：

```bash
.venv/bin/python launcher/match.py validate mixed.yaml
.venv/bin/python launcher/match.py describe mixed.yaml --check-runtime
.venv/bin/python launcher/seat_identity.py issue .mixed-identities blue_1 blue_2 red_1 red_2
.venv/bin/python launcher/match.py run mixed.yaml \
  --identity-dir .mixed-identities --out runs/four-bodies
```

- `validate` 检查配置字段、v3 身体包的解析和校验，并在配置 RGB-D 时检查浏览器。
- `describe` 编译此阵容的物理模型，输出每席的[硬件描述](hardware.md#seat-descriptor)。`--check-runtime` 额外检查 RGB-D 所需的浏览器。两个预检都不启动 GC、监听硬件端口或验证客户端能否接入。
- `issue` 要求 PATH 中有 `openssl`，签发的席位须与 `roster` 完全一致。`run` 在启动主机时加载[本场凭据](#seat-identity)。

### 接入、确认就绪与停止

1. 保持 `run` 在第一个终端运行。等待输出中的 `endpoints` 非空，或等待 `runs/four-bodies/match/hardware_endpoints.json` 出现。这表示监听已开放。把本席端点和客户端凭据交给各控制程序，从另一个终端或外部主机启动它们，见[虚拟硬件接线](hardware.md#tcp-seat-probe)。
2. `run` 用逐行 JSON 报告进度。`seats[].connected` 是连接状态；`seats[].ready` 表明该席已满足开赛检查。若已连接却未就绪，检查是否收到状态及几何观测、是否启用了 RGB-D、是否在持续提交未过期的有效命令。`match/match_status.json` 的 `blockers` 会列出尚未就绪的席位；`host.log` 和 `match/physical_events.jsonl` 可进一步排查。
3. 所有配置席位就绪后，标准入口自动开赛。打开终端 JSON 中 `url` 提供的本机观战链接；比赛阶段和时钟由官方 GC 决定。需要人工开球或切换半场时，使用[人工执裁入口](../HARDWARE_HOST.md#manual-referee)。
4. 完赛后查看运行目录的 `match.yaml`、`match/match_result.json` 和 `replay.html`。`match_result.json` 的 `complete: true` 表示正常完赛；若回放导出失败，查 `export.log`。省略 `--out` 时，终端入口在调用目录的 `matches/` 下为本场创建子目录。

用 Ctrl+C 停止终端中的 `run`，再停止外部控制程序。桌面场次用比赛面板的停止按钮。关闭观战标签页不会停止比赛。停止或取消后按下文清理凭据，不要用同一个输出目录重跑。

<a id="seat-identity"></a>

## v2 阵容与席位授权

v2 和 v3 强制双向 TLS。客户端用本场 CA 验证服务端名 `arena.local`；TCP 仍连端点给出的 `host` 和 `port`，无需把 `arena.local` 配到 DNS。主机验证客户端证书是否由本场 CA 签发，并核对其指纹是否属于该席。TLS 通道内使用[版本 1 硬件消息帧](hardware.md#seat-protocol)。

身份目录须由 `issue` 新建，父目录要已存在。主机要以签发用户运行，保留签发的私有权限（主机身份目录 `0700`，文件 `0600`）。通过受保护的渠道单独交付本席端点与 `clients/<robot_id>/` 中的 `ca.pem`、`cert.pem` 和 `key.pem`；其他席位的凭据及 `server/` 留在主机。证书有效期一天，签发用 CA 私钥在签发后移除。完赛或取消后清理身份目录和已分发副本。需要提前撤销访问时，停止该场，再签发新的场次身份。运行不可信控制程序时，由部署方隔离进程、凭据及网络。

若已有历史 `t2/v1p2-games-2026` 身体及兼容控制器，可使用 v2 只指定每方人数。在 Arena 根目录将下例保存为 `match-v2.yaml`：

```yaml
version: 2
preset: t2
duration_s: 180
field: beijing2026
referee_balance: true
roster:
  blue: 2
  red: 1
```

每方人数为 0–5，至少一方非零。按人数从 1 生成席位。例如本场为 `blue_1`、`blue_2`、`red_1`：

```bash
.venv/bin/python launcher/match.py validate match-v2.yaml
.venv/bin/python launcher/match.py describe match-v2.yaml
.venv/bin/python launcher/seat_identity.py issue .v2-identities blue_1 blue_2 red_1
.venv/bin/python launcher/match.py run match-v2.yaml --identity-dir .v2-identities --out runs/match-v2
```

## 旧版配置文件

随附的 `config/match.yaml` 是旧版 v1，使用历史 `t2/v1p2-games-2026` 机体和十个兼容控制器。导入高级启动器后会展开为逐席阵容。

从 Arena 根目录运行 v1：

```bash
.venv/bin/python launcher/match.py validate config/match.yaml
.venv/bin/python launcher/match.py run config/match.yaml --out runs/legacy-match
```

已安装 Studio CLI 时，可等效运行 `efc match run config/match.yaml --out runs/legacy-match --arena-root "$PWD"`。同一场只需执行其中一个 `run`。旧版 v1 无身份目录时使用未认证 TCP；终端入口可显式传入 `--identity-dir` 为十席开启 mTLS。

## 比赛字段参考

| 字段 | 用途 |
| --- | --- |
| `version` | 整数 `1`、`2` 或 `3`。 |
| `preset` | v1 须为 `t2-5v5`，v2 须为 `t2`，v3 省略。 |
| `roster` | v2 填每方人数；v3 填逐席身体标识。每方可有 0–5 台，整场至少一台；每方席位从 1 连续编号。v1 固定 5v5，省略此字段。 |
| `duration_s` | 自动比赛的比赛秒数，1–32767 的整数。 |
| `field` | `beijing2026` 或 `stadium`。 |
| `referee_balance` | 布尔值。启用后，受裁判限制时可按[裁判限制契约](hardware.md#command-lifetime)发送原地平衡指令，所有有效命令必须携带来源状态戳和权限标记。 |
| `sensors` | 可选，仅 v2 和 v3 支持，见下文。 |

除注明可选或省略的字段外，均为必填。配置拒绝未知字段和重复键。控制程序绑定、镜像和网络由启动方指定。

## 查看硬件与设置传感器

v2、v3 比赛可在 YAML 顶层添加以下可选配置：

```yaml
sensors:
  state_hz: 80
  observation_hz: 17
  rgbd_hz: 3
```

`state_hz` 和 `observation_hz` 按仿真时间采样，不能高于实际物理步频。省略时分别使用 100 Hz 和 15 Hz。设置 `rgbd_hz` 即启用 RGB-D；这是每台相机按墙钟请求的频率，最低 0.25 Hz，需要主机上的 Chrome 或 Chromium。`validate` 检查频率取值，`describe` 编译机体后还会检查仿真采样率能否由本场物理步频提供。

## 开球、换边和感知赛制

v2/v3 可选项示例（替换原有 `sensors`，不要重复键）：

```yaml
opening_team: red
halves: 2
perception: vision
sensors:
  state_hz: 100
  rgbd_hz: 5
```

- `opening_team`：`blue`（默认）或 `red`。单方实验默认由有球员的一方开球。不能指定空队。
- `halves`：自动默认 1，`run --official-gc` 人工默认 2。`duration_s` 是每半场比赛秒数。两半场需要双方都有球员，第二半场换边、由另一队先开，比分累计。自动比赛直接换半，人工比赛等裁判切换；中场不封存赛果。
- `perception`：全场统一。`geometric`（默认）下发 `state`、几何观测和本队坐标系的自身位姿，可选 RGB-D。`vision` 仅下发本体状态和 RGB-D，要求 `rgbd_hz`，禁止 `observation_hz`，不提供几何检测或自身场地位姿。两种赛制都独立接收 GC 报文。

启用 `referee_balance` 时 `state_hz` 必须大于 5，才能在 1 倍速下为 200 ms 的控制期限留出余量。低实时倍率和传输耗时仍可使指令过期，见[比赛诊断](../MATCH_DIAGNOSTICS.md)。

## 在 Studio 调试控制程序

Studio 复用 Arena 的编排界面，并可将席位绑定到本地控制项目。需要调试这些项目时，使用 Studio 打开 `.efcmatch`，或在 `.efcmatch` v2 的 `robots[]` 中设置 `body`。至少一席指定 `body` 时，Studio 向 Arena 交付 v3 YAML，将省略 `body` 的席位补为 `t2/v1p2-games-2026`；使用这个默认值时也须安装该身体。`.efcmatch` 支持同样的 `sensors` 字段。运行 `efc match describe NAME.efcmatch` 查看逐席描述；`efc match validate NAME.efcmatch` 检查控制项目声明的要求；`efc match run NAME.efcmatch` 启动比赛和绑定的控制器。

<a id="network"></a>

## 在比赛网络中接入

默认硬件监听和 GC 发送目标都是 `127.0.0.1`。跨主机部署时，用 `--hardware-bind` 指定 Arena 主机上可达的本地 IPv4 地址，按需重复 `--gc-target` 指定 GC 发送目标。以下地址仅作示例，替换为比赛网实际地址。为这次执行重新签发 `mixed.yaml` 中的全部席位到 `.network-identities`：

```bash
.venv/bin/python launcher/seat_identity.py issue .network-identities blue_1 blue_2 red_1 red_2
.venv/bin/python launcher/match.py run mixed.yaml --out runs/network-match \
  --identity-dir .network-identities \
  --hardware-bind 192.0.2.1 --gc-target 192.0.2.10 --gc-target 192.0.2.11
```

外接模式下，`--hardware-bind` 和 `--gc-target` 也可传给 `efc match run` 或 `./launcher/arena-server launcher`。桌面网络参数在启动实例时生效；更改前先停止该实例。GC 向所列目标的 UDP 3838 发包；同一台主机上有多个控制器时，可由外部接收器统一收包后分发。若要接收 UDP 3939 回报并统计队报，按 [GC 网络指南](hardware.md#gc-network)配置 `--gc-team-interface TEAM_ID=IPv4`。

分别交付每席需要的地址与凭据。`match/view.json`、裁判链接、全场真值、回放和 Match 控制凭据须按各自用途分发。浏览器接口见[接口索引与观战 HTTP](api.md)，执行控制见 [Robot 与 Match 契约](contracts.md)。

<a id="local-debug"></a>

## 本机调试与从回放重跑

用 `--debug` 开启私有时钟与遥测。比赛仍通过标准逐席连接和官方 GC 自动执裁；用 v2 或 v3 配置时，控制器按上文使用本场的 mTLS 证书自行连接。调试场次只接受本机回环的硬件和 GC 连接。比赛输出 `match/view.json` 中的 `clock_url` 和裁判链接令牌用于[本机时钟控制](api.md#debug-api)。

例如，用上面的 2 对 1 v2 配置重跑录制于 `runs/match-v2/match` 的物理场景。先为同一阵容签发新场次身份；`--replay-time` 是源录制中以秒为单位的仿真时间：

```bash
.venv/bin/python launcher/seat_identity.py issue .rerun-identities blue_1 blue_2 red_1
.venv/bin/python launcher/match.py run match-v2.yaml \
  --identity-dir .rerun-identities --out runs/rerun --debug \
  --replay-from runs/match-v2/match --replay-time 1.5
```

两个回放参数须连用。源录制目录需包含所选时刻的物理帧，场地、机器人阵容和身体须匹配。Arena 从选定帧恢复球和机器人的位姿，并在相邻帧有效时估算速度；比分、裁判状态、计时和机器人程序从新场次重新开始。无需回放时只传 `--debug`。Studio F5 可代为启动比赛和机器人进程，并收集程序 Trace。

## 由 League 执行比赛

一个 Worker 同时监督一个 Arena 实例。Worker 领取任务，向 `launcher/match.py run` 提交比赛配置和[部署计划](fleet.md)，转交独立主机的本席分配，核对终态后上传回放并结算。Arena 负责本场的容器、路由、凭据和网络；Docker 安装在 Arena 宿主机。租约失效时，Worker 请求结束这一 Arena 执行，Arena 回收本场资源，独立主机停止本席程序。

按 [League 整机赛指南](https://github.com/Embodied-FC/league#readme)设置 Worker。直接嵌入 Arena、需要自行持有单场执行信道时，使用[本机 Match 控制接口](contracts.md#match-control)。
