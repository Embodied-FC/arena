# Arena 接口索引与观战 HTTP

接入前先确定程序代表谁。控制机器人、管理一次执行、读全场状态是三种不同权限。下表中的 JSON 文件由本场主机写在 `<运行目录>/match/`；每次启动重新读取，不要复用上一场的端口和凭据。

| 要完成的任务 | 使用的入口 | 连接信息与权限 |
| --- | --- | --- |
| 运行比赛、接入自己的机器人 | [比赛入口](match.md)；控制协议见[虚拟硬件与机器人接入](hardware.md) | 用本场 `hardware_endpoints.json` 的本席 TCP 地址；官方 GC 和队报走独立 UDP |
| 启动比赛、跟踪结果 | [本机 Match 控制](contracts.md#match-control) | 启动方通过 `launcher/match.py run` 收取状态和结果；自行托管比赛子进程时才需管理私有 Unix 套接字和令牌 |
| 写观战或监控工具 | [观战 HTTP](#watch-api) | 用本场 `view.json` 的观战链接，只读全场快照 |
| 手动执裁 | [官方裁判台](referee.md) | 选择手动执裁的硬件赛，用本场 `view.json` 的 `official_gc_url`；默认比赛自动执裁 |
| 单步调试本机比赛 | [本机调试](match.md#local-debug)，也可在 EFC Studio 中按 F5 | 用本场私有裁判令牌控制仿真时钟；机器人仍走逐席硬件连接 |
| 离线复盘或读取赛果 | [比赛录制](../MATCH_RECORDING.md) | 检查 `match_result.json`；`analysis.json.gz` 可能含单席私有数据；HTML 默认仅含比赛事实和本场分析插件配置，显式选择时才包含私有数据 |

主机内的 Python 钩子、页面专用路由和 RGB-D 渲染进程的接口供实现方使用。需要嵌入主机时，先了解[运行时架构](../CORE_ARCHITECTURE.md)中的依赖和调用顺序。

<a id="watch-api"></a>

## 观战 HTTP

在比赛输出中找 `view.json`（例如 `<运行目录>/match/view.json`），取 `watch_url` 所在的 HTTP 地址，向该地址请求 `GET /api/match/state`。默认比赛启动观战服务；直接运行底层硬件主机时可加 `--view`。观战链接的令牌位于 URL 的 `#` 后，API 客户端应从中取出令牌写入 `Authorization: Bearer <token>` 请求头。

- `200`：最近一次发布的全场 JSON 快照。轮询即可获取新状态；接口没有增量订阅。
- `403 {"error":"not_spectator"}`：缺有效观战令牌或裁判令牌。只向观众分发 `watch_url`；裁判链接含读取检查数据或执裁所需的凭据。
- `404 {"error":"not_found"}`：通常表示请求了其他服务的端口，或当前实例没有比赛视图。正常退出会清理 `view.json` 并关闭观战服务；赛后从[录像和分析文件](watch.md)复盘。

进程内开发赛也使用同一端点。调用 `match.start()` 后，从 `match.console.watch_access_url` 取得观战链接；旧的独立 `SpectatorServer` 和 `/api/spectator/` 端点已移除。

在[双席实验](quickstart.md)的两个客户端都进入 `warmup=False` 后，从 Arena 根目录的另一个终端运行以下示例。正常会打印蓝红比分，例如 `[0, 0]`。其他场次请替换文件路径。

```sh
python3 - runs/first-match/match/view.json <<'PY'
import json
import sys
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

with open(sys.argv[1], encoding="utf-8") as file:
    watch = urlsplit(json.load(file)["watch_url"])
url = urljoin(watch._replace(fragment="").geturl(), "/api/match/state")
request = Request(url, headers={"Authorization": f"Bearer {watch.fragment}"})
with urlopen(request, timeout=3) as response:
    snapshot = json.load(response)
if snapshot["schema_version"] != 1:
    raise SystemExit("Unsupported spectator schema")
print(snapshot["score"])
PY
```

`schema_version: 1` 的快照包含下列字段。解析时允许新增字段和重复快照：

| 字段 | 含义 |
| --- | --- |
| `sim_time_s`, `clock_s` | 仿真时间、当前半场已用比赛时间，均为秒；暂停或换半场时二者可不同步 |
| `phase`, `paused`, `generation` | Arena 阶段为 `initial`、`ready`、`set`、`play`、`finished`，另有裁判暂停标记和比赛状态代次。League 执行状态请查 Match 控制接口 |
| `score`, `half`, `blue_defends` | `[蓝队进球, 红队进球]`、半场编号、蓝队防守方向（未提供时为 `null`） |
| `field`, `ball_radius`, `ball` | 场地尺寸、球半径、球的全场 `[x,y,z]`（米，可为 `null`） |
| `robots`, `teams`, `player_numbers` | 均以 `robot_id` 为键。`robots` 每项含 `body_id`（机体标识）、`team_id`（官方队号）、`player_id`、`x`/`y`（米）、`yaw`（弧度）、`upright_cos`、`can_act`；`teams` 的值是 Arena 阵营编号（蓝 1、红 2），`player_numbers` 的值是队内号码 |
| `set_play`, `set_play_team`, `restrict_set_play`, `penalties` | 当前重开球类型、归属阵营、限制，以及罚停记录 |
| `referee_calls`, `referee_notices`, `events` | 快照附带的裁判和比赛记录。判罚最多附最近 5 条，完整事件请查比赛记录 |

全场球员及球的位置是真值，参赛程序应使用自己的席位感知。源码：`efc_arena/server/spectator.py` 的 `capture_match` 生成快照，`efc_arena/server/console.py` 校验 HTTP 权限。

<a id="debug-api"></a>

## 比赛、调试与离线数据

正式比赛的配置、端口、就绪和清理由[比赛入口](match.md)管理。League 可以读取独立的[执行状态和赛果](contracts.md#match-control)。裁判通过[本场裁判台](referee.md)处理比赛阶段、比分和处罚。

标准入口加 `--debug` 后，`match/view.json` 的 `clock_url` 提供本机调试时钟；请求使用 `referee_url` 片段中的令牌。`GET` 读取时钟状态；`POST` 使用 `Content-Type: application/json`，传入 `{"action":"pause"}`、`{"action":"resume"}`，或在暂停时传入 `{"action":"step","unit":"physics"}`。还可按 `control`、`decision` 或 `event` 推进。决策步依赖外部程序上报，Arena 无法暂停或逐指令执行机器人的程序。

Studio F5 使用同一比赛入口和硬件连接，并在 Studio 中处理策略 Trace、断点与程序生命周期。Arena 的[比赛记录与回放](../MATCH_RECORDING.md)可离线读取。

F5 中由 Studio 控制的 3D 嵌入页使用 `/watch?studio=1&embed=1&timeline=studio#<本场裁判令牌>`。
内嵌页与同源或 VS Code Webview 父窗口以 `postMessage` 通信。父窗口用 `source: "efc-studio"` 发送
`type: "set-cursor", mode: "history", simTime`（绝对仿真秒），可附 `generation` 核对比赛状态代次；
旧记录没有仿真时间时显式发送 `simTime: null`，不附 `generation`。此时只遮住球场，保留选人和比赛时钟控件，回报 `unavailable`、`missing-time`。
发送 `mode: "live"` 恢复实时。双向选人仍使用 `select-player` 和 `robot_id`。Arena 以
`source: "efc-arena", type: "timeline-status"` 回应 `mode` 与 `status`（`live`、`waiting`、`shown`、`unavailable`）；
历史画面完成渲染后附 `frameTime` 和 `frameGeneration`。

切换画面不会操作比赛时钟。浏览器最多保留从当前嵌入页连接后收到的 3,000 个姿态样本和最近 60 个仿真秒。
同代相邻姿态可在短间隔内插值；超出缓存、跨代或采样中断时会提示对应的姿态不可用。
未给出 `generation` 且同一时刻命中多个代次时，回复 `unavailable`，原因为 `ambiguous-generation`。
