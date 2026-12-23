# Arena HTTP 与 WebSocket 参考

Arena 按运行模式开启不同的服务。外部工具可以读取比赛观测；机器人参赛走 RoboVerse 虚拟硬件接口。浏览器控制、裁判、训练挑战和本地房间等接口随工作台一起演进，不是旧 Pilot SDK 的替代品。

| 用途 | 从哪里连接 | 权限 | 兼容性 |
| --- | --- | --- | --- |
| 软件比赛的自定义观战与监控 | `scripts/pilot_console.py` 打印的 `spectator` 地址 | 独立回环端口，无令牌，包含全场真值 | 对外只读，按 `schema_version` 解析 |
| 软件或虚拟硬件比赛的自定义观战 | 工作台 HTTP 的 `/api/match/state` | 软件工作台通常无需令牌；硬件比赛的只读页面需要观战令牌 | 可读取公开快照；渲染与调试扩展字段随 UI 变化 |
| 机器人参加虚拟硬件比赛 | 本场 `hardware_endpoints.json` | 每个席位独立的虚拟硬件端点 | RoboVerse v2；详见[虚拟硬件与机器人接入](hardware.md)，不使用此页的 HTTP 或 WebSocket |
| 裁判、浏览器玩家、Playtest、房间和 Academy | 对应模式的工作台 HTTP；玩家 WebSocket 从 `/api/config` 获取 | 依接口使用裁判、观战或本席令牌，部分接口还要求本机同源 | 工作台内部协议，本页供调试，不承诺跨版本兼容 |

`--truth` 另开供 Studio 使用的私有全场真值服务；`spectator.json` 是该服务的连接描述，与下面的软件观战 HTTP 无关。旧 HTTP / WebSocket Pilot SDK 和 ROS 桥已退役；浏览器玩家用的是工作台自己的席位协议，正式机器人不依赖它。

## 地址、权限与响应

- 工作台 HTTP 地址例如 `http://127.0.0.1:8798`，请使用该场实际打印的地址。独立观战 HTTP 和玩家 WebSocket 各用自己的端口。
- `view.json` 中的硬件观战地址和裁判地址把令牌放在 URL 的 `#` 后。浏览器页面把令牌放入 `Authorization: Bearer …` 请求头。自定义工具也用此请求头；不要把令牌转成查询参数或写到日志、文档或截图里。观战令牌不授予裁判或球员权限；给观众只分发观战链接。
- 要求「本机同源」的操作使用回环地址和本场端口。浏览器会为写操作带上对应 `Origin`，命令行复现则需显式提供。例如工作台地址为 `http://127.0.0.1:8798` 时，`Origin` 取同一个值；`localhost` 与 `127.0.0.1` 是不同的源。
- 普通响应体是 JSON。有 JSON 请求体时使用 `Content-Type: application/json`。常见错误格式为 `{"error":"not_found"}`；`400` 表示请求不合法，`403` 表示权限或来源不符，`404` 可能是资源不存在或当前模式未提供该接口。部分写操作在 `409` 返回 `{reason,state}`，表示规则拒绝并附上最新状态。`503` 表示服务不可用或比赛线程没及时确认；重试写操作前先读取状态。

## 对外观战：读状态和健康检查

| 方法与路径 | 服务 | 结果与错误 |
| --- | --- | --- |
| `GET /api/spectator/health` | 独立观战 HTTP；软件模式启动且未禁用时可用 | `200 {"ok":true}`，只说明 HTTP 正在响应，不表示已开赛或机器人就绪 |
| `GET /api/spectator/state` | 同一独立观战端口 | `200`，全场最近一次发布的完整快照；默认最多附最近 5 条 `referee_calls` |
| `GET /api/match/state` | 工作台 HTTP；需要比赛视图 | `200`，全场快照；硬件只读模式缺有效令牌返回 `403 not_spectator`。裁判令牌额外返回 `inspection` 和 `referee_controls`，分析可用时另有 `analysis_available` |

独立观战 HTTP 是轮询快照，没有增量订阅。它默认由 `scripts/pilot_console.py` 启动，可用 `--no-spectator` 禁用。硬件比赛使用授权的 `/api/match/state`，没有独立观战 HTTP。快照含所有机器人和球的真值；在比赛集成中请将它与参赛球员的感知输入分开。

```sh
# 用终端 spectator 行给出的端口替换示例端口。
SPECTATOR=http://127.0.0.1:8765
curl -fsS "$SPECTATOR/api/spectator/health"
curl -fsS "$SPECTATOR/api/spectator/state"
```

硬件只读场次可在授权的主机上从 `view.json` 读观战地址。以下示例只打印比分，不打印令牌：

```sh
python3 - /path/to/match/view.json <<'PY'
import json
import sys
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

with open(sys.argv[1], encoding="utf-8") as file:
    watch = urlsplit(json.load(file)["watch_url"])
url = urljoin(watch._replace(fragment="").geturl(), "/api/match/state")
request = Request(url, headers={"Authorization": f"Bearer {watch.fragment}"})
with urlopen(request, timeout=3) as response:
    print(json.load(response)["score"])
PY
```

`schema_version: 1` 的公开快照可用字段：

| 字段 | 含义 |
| --- | --- |
| `sim_time_s`, `clock_s` | 仿真时间和比赛时钟，单位秒；暂停、重开或半场切换时二者不一定同步 |
| `phase`, `paused`, `generation` | 阶段为 `initial`、`ready`、`set`、`play`、`finished`；暂停由独立布尔值表示。`generation` 标记比赛状态代次，重开等操作可能使它推进 |
| `score`, `half`, `blue_defends` | `[蓝队进球, 红队进球]`、半场编号、蓝队防守方向（未提供时为 `null`） |
| `field`, `ball_radius`, `ball` | 场地尺寸、球半径、球的全场 `[x,y,z]`（米，可为 `null`） |
| `robots`, `teams`, `player_numbers` | 都以席位名为键；每台机器人有 `x`、`y`（米）、`yaw`（弧度）、`upright_cos`、`can_act`；另两个映射给出队号、球衣号码 |
| `set_play`, `set_play_team`, `restrict_set_play`, `penalties` | 当前重开球类型、归属和限制，以及罚停记录 |
| `referee_calls`, `referee_notices`, `events` | 裁判判罚、公开通知和比赛事件；为快照附带的记录，不保证能替代完整录像或事件日志 |

例如 `{"schema_version":1,"generation":3,"phase":"play","paused":false,"score":[1,0],"sim_time_s":24.2,"clock_s":18.5}` 是有效快照的字段节选。用 `generation` 和时间字段识别新局、停表和重复快照；解析时容许新增字段。工作台可再返回 `game`、`stats`、`playtest_clock`、`quick_game_round`、`trial`、`match_only` 等模式扩展。

## 工作台内部：裁判与分析

| 方法与路径 | 权限与可用模式 | 请求和响应 |
| --- | --- | --- |
| `GET /api/referee/access` | 有比赛视图即可请求 | `200 {"authorized":true}` 或 `false`；检查提供的裁判令牌，不签发新令牌 |
| `POST /api/referee/action` | 裁判令牌且允许工作台裁判操作 | JSON `{"action":"pause","generation":3}`；执行结果为 `200` 或 `409`，体为 `{reason,state}`。错误：`400 invalid_action`、`403 not_referee` / `referee_read_only`、`503 no_match_acknowledgment` |
| `GET /api/referee/analysis` | 裁判令牌且实例启用分析 | `200`，JSON 回放分析；提供 `Accept-Encoding: gzip` 时可返回 gzip。无权限为 `403 not_referee`，未启用为 `404 analysis_unavailable` |
| `GET /api/gc/state` | 启用了官方 GameController；本机和裁判令牌，带 `Origin` 时必须同源 | `200 {state,actions,events,automatic_calls,pending_out,ready_positions}` |
| `POST /api/gc/action` | 官方 GameController；本机、同源及裁判令牌 | 发送 `{"action":"pause"}` 或带参数的动作；`200` 返回官方裁判状态。错误：`400 invalid_action`、`403 same_origin_required` / `not_referee`、`409 gc_rejected`（带 `message`）、`503 gc_unavailable` |

工作台裁判动作是 `start`、`pause`、`resume`、`restart`、`new_match`、`penalize`、`unpenalize`。仅罚停与解除罚停传 `seat`，如 `{"action":"penalize","seat":"blue_1","generation":3}`。`generation` 可省略；界面应使用刚读到的值，避免比赛变化后误操作。启用官方 GameController 时，普通裁判动作只读，应改用 `/gc/` 页面。该页列出当前合法动作；`/api/gc/state` 的 `actions` 项以 `op` 表示动作名，提交时改成 `action` 并携带动作参数，例如 `{"action":"goal","team":1}`。是否接受由官方裁判的当前状态决定。

官方裁判的操作流程见[官方裁判台操作指南](referee.md)。

裁判快照的 `inspection` 以席位为键，分开记录席位观测、请求命令、实际执行命令、步态和执行回执；硬件席位可能只有 `external_status`，没有工作台执行帧和 Pilot。分析响应是带 `version:1`、`field`、`teams`、`numbers`、`scene`、`frames` 的对象。每个分析样本含时间 `t`、代次、比分、球位置和逐席数据；密集姿态在 `motion` 中以 Base64 封装小端 `float32` 数据，`gait_updates` 记录样本之间的步态变化。热力图由浏览器计算，没有单独的热力图 API。详见[观战、回放与战术分析](watch.md)和[比赛录制与回放](../BRAIN_BRIDGE.md)。

## 工作台内部：浏览器玩家 WebSocket

先 `GET /api/config`。主要字段有 `ws_url`、`watch_url`、`session_mode`、`field`、`teams`、`player_numbers`、`match_phase`、`player_3d`、`seats`；每席列出 `seat`、`robot_id`、技能名、当前 Pilot 和是否由默认程序驾驶。Quick Game 和房间会增加各自的配置字段。硬件只读模式不提供此接口，Playtest 的 `ws_url` 为 `null`。

连接返回的完整 `ws_url`，不向 HTTP 端口发送 WebSocket 升级。用 JSON 文本帧；Quick Game 和房间用本机页面的 `Origin`，仅接受 `kind:"human"`。常规软件工作台还接受 `behavior_tree`、`llm_agent`、`rl_policy`、`scripted` 等 Pilot 类型。

```json
{"type":"claim","seat":"blue_1","pilot_id":"human:web:example","kind":"human","force":false}
```

第一帧必须在连接后的 10 秒内提交 `claim`，席位名以配置为准。可选 `display_name`；普通工作台中 `force:true` 请求接管已被控制的席位；房间不能用它踢掉另一位玩家，但允许玩家替换该席默认 AI。成功后收到 `hello`：包含 `token`、`seat`、`robot_id`、`pilot_id`、`capabilities` 和当前 `observation`（可能为 `null`）。`token` 供本席 HTTP 视图使用；同一连接后续消息不重复带令牌。旧连接断开、放弃或失去席位时，旧令牌失效；重连重新申请。

| 客户端消息 | 服务端结果 |
| --- | --- |
| `{"type":"ping","id":1}` | `{"type":"result","id":1,"data":{"alive":true}}`，其中 `alive` 是席位心跳结果 |
| `{"type":"command","id":7,"command":{"skill":"hold","seq":1,"params":{}}}` | `{"type":"result","id":7,"data":{"accepted":true,"seq":1,"skill":"hold"}}`，表示请求进入席位队列 |
| `{"type":"release","id":8}` | `{"type":"result","id":8,"data":{"released":true}}`，然后结束会话；可附 `reason` |

`id` 用来匹配请求和回复，可省略；`seq` 是会话内严格递增的非负整数，用来识别旧命令。技能与参数以 `hello.capabilities.skills` 为准；`command.params` 可省，`timeout_s` 可选。命令入队不代表技能开始、触球或得分。按 `skill` 和 `seq` 关联执行回执，并以比赛状态判断实际结果。

服务端还会交错推送这些消息：

- `observation`：`data` 包括 `api_version`、`seat`、`sim_time_s`、`generation`、`match`、`self`、`ball`、`players`、`team_radio`、`head_target`。球的 `x/y` 是相对机器人坐标，须结合 `visible`、`source`、`age_s` 判断可用性；`self` 中的世界位姿可能为空。接收频率默认目标 20 Hz，客户端要能处理重复或跳过的状态。
- `receipt`：`data` 为 `{skill,seq,phase,reason,sim_time_s,metrics}`。`phase` 可能为 `idle`、`accepted`、`running`、`succeeded`、`failed`、`rejected`、`preempted`、`expired`；推送按技能、序号、阶段变化触发。例：`{"type":"receipt","data":{"skill":"hold","seq":1,"phase":"running","reason":"","sim_time_s":12.34,"metrics":{}}}`。
- `error`：例如 `{"type":"error","id":7,"error":{"code":"stale_seq","message":"seq 1 is not newer than the accepted one"}}`。`claim_timeout`、`expected_claim`、`invalid_claim`、`unknown_seat`、`seat_controlled`、`human_only` 指示申请没有完成；`invalid_json` 指示消息不是有效 JSON 对象；`unknown_message_type`、`invalid_command`、`stale_seq`、`rate_limited` 是请求错误；`unauthorized` 或 `not_authority` 表示会话已失效或失去席位，应停止发送指令。连接级错误不一定有 `id`。

## 工作台内部：渲染、Quick Game 与 Playtest

| 方法与路径 | 权限与可用模式 | 内容 |
| --- | --- | --- |
| `POST /api/player-ready` | 有玩家渲染器且持有人类席位令牌 | 通知 3D 首帧就绪，`200 {"ready":true}`；无席位权限为 `403 not_authority` |
| `GET /api/game/player` | Three.js 玩家渲染且持有人类席位令牌 | `application/x-ndjson` 流，每行一个该席的可见姿态样本；失去席位时流结束。无席位权限为 `403 not_authority` |
| `GET /api/game/watch` | Three.js 观战渲染；本机软件模式开放 | 同样是 NDJSON，全场姿态、时间和比分。在硬件只读模式使用授权的比赛快照 |
| `GET /api/game/attract` | 启用了本地 Hub 的工作台首页；本机访问，带 `Origin` 时要求同源 | 首页演示对局的观战 NDJSON，允许空行保活。这场演示独立于玩家正在踢的比赛。错误：`403 same_origin_required`、`503 attract_unavailable` |
| `GET /api/game/clip/{id}` | 启用 Three.js 比赛渲染 | 返回当前场次保存的进球或角球片段 `{id,kind,team,clock,score,frames}`；不存在或已清理为 `404 clip_unavailable` |
| `GET /render/spectator/…`, `GET /render/player/{token}/…` | Filament 模式；观战和人类本席分别走对应路径 | 渲染页面及资源；`state` / `ui` 属于内部 WebSocket 转发，供 Filament 使用。玩家路径内的 `token` 来自 `hello`，完整渲染 URL 也应当作凭据处理 |
| `GET /api/obs/gamepad`, `POST /api/obs/gamepad` | 本机 OBS 叠层，写入须同源 | GET 为 `text/event-stream`，`data:` 为手柄状态或 `null`；POST 接受 `null` 或 `{"axes":[0,0],"buttons":[{"pressed":false,"value":0}]}`，返回 `{"ok":true}`。状态约 1.5 秒无更新后过期；错误 `400 invalid_gamepad` 或 `403 not_same_origin` |

Three.js 一行示例：`{"seq":42,"sim_time":2.54,"generation":1,"poses":{},"ball":null,"ground_polygon":[],"touches":0}`。`poses` 以席位为键，数组为 `xyz`、`wxyz` 四元数、骨架关节序列；`ball` 为球的位置与四元数或 `null`。观战增加 `clock`、`score`、`half`、`blue_defends`、`can_act`，Playtest 可增加 `recorded`。消费者应按换行解析并允许中间帧丢失；播放器或会话结束时会断开。集锦是当前场次内存资源；想保留片段可用本地社区功能或正式录像。

**Quick Game** 只接受本机同源请求且须带默认玩家席位的人类令牌。JSON `generation` 来自比赛快照，必须是非负整数。启动后轮询快照读进度：

| 方法与路径 | 请求体 |
| --- | --- |
| `POST /api/game/play` | `{"generation":3}`，开球或下一局 |
| `POST /api/game/trial` | `{"id":"shooting","generation":3}`；也支持 `dribbling`、`goalkeeping` 和 `custom_shooting` |
| `POST /api/game/trial/exit` | `{"generation":3}`，退出挑战 |

`custom_shooting` 须带 `setup`，包含 `robot_x`、`robot_y`、`robot_heading_deg`、`ball_x`、`ball_y`、`attempts`。数值范围从 `/api/config` 的 `trials` 项读取。写操作成功 `200 {reason,state}`；代次变化或当前状态不允许时为 `409 {reason,state}`（例如 `stale_generation`、`trial_in_progress`）；也可能为 `400 invalid_action`、`403 same_origin_required` / `not_authority` 或 `503 no_match_acknowledgment`。

**Playtest** 提供本机时钟控制，不启动浏览器玩家 WebSocket。`GET /api/playtest/clock` 读取快照，`POST /api/playtest/clock` 接受 `{"action":"pause"}`、`{"action":"resume"}` 或 `{"action":"step","unit":"decision"}`。请求须来自本机并携带该场裁判令牌。`physics`、`control`、`decision`、`event` 分别推进到物理、控制、决策或事件边界；只能在暂停时发单步。`200` 的单步响应只确认开始，随后读 `mode`（`running`、`stepping`、`paused`）和 `stop_reason` 等待结束。快照还含 `step_unit`、`sim_time_s`、`match_time_s`、各类计数、`last_event`、`recorded`。决策或事件超过搜索时间会停下，`recorded` 表示当前姿态已对应录像帧。错误包括 `400 invalid_clock_action`、`403 not_playtest_authority`、`404 not_found`、`409`（例如 `reason:"clock_not_paused"`）、`503 no_match_acknowledgment`。

## 工作台内部：本地房间、社区与 Academy

下表只适用于提供相应功能的本机工作台。带 `Origin` 的读请求，以及所有写请求，都必须与本地页面同源。房间与社区写请求为 `application/json`；无需 Pilot 令牌。

| 方法与路径 | 请求或响应 |
| --- | --- |
| `GET /api/rooms`, `GET /api/rooms/{id}` | `200 {rooms:[…]}` 或 `{room:{…}}`。房间含 `id`、`name`、`state`、`url`、`watch_url`、`match` 和席位状态 |
| `POST /api/rooms` | `{"name":"练习场","match":{"players_per_team":2,"duration_s":120,"opening_team":1,"pitch":"stadium"}}`，成功 `201 {room:{…}}`，用 `room.url` 进入对应实例 |
| `GET /api/community`, `GET /api/community/{id}` | `200 {items:[…]}` 或 `{item:{…}}`；详情附 `data`，摘要含 `id`、`kind`、`name`、`created_at` |
| `POST /api/community` | 保存本机社区项目：`{"kind":"club","data":{"name":"练习队","crest":"shield","primary":"#3366ff","secondary":"#ffffff"}}` 或 `{"kind":"replay","clip_id":"42"}`；成功 `201 {item:{…}}`。录像引用须是当前场次已有集锦，服务器复制到本机社区存储 |
| `GET /api/academy` | `200`，返回 `available`、`message`、`project`、`studio`、`busy`、`active`、`last`、`run`、`history` |
| `POST /api/academy/{action}` | `Content-Type: application/json`，请求体只接受 `{}`。`action` 为 `train`、`evaluate`、`adopt`、`tryout` 或 `open-studio`；接受后 `202` 附最新快照，继续查询 `GET /api/academy`，用 `last.state` 查看成功或失败 |

房间 `match` 可省略；`players_per_team` 接受 1–11，`duration_s` 接受 60–900 的整数秒，`opening_team` 是 1（蓝）或 2（红）。场地 `pitch` 可用 `compact`、`stadium`、`beijing2026`、`fifa`、`custom`。仅 `custom` 附 `field_length`（8–105 米）和 `field_width`（5–68 米）。房间摘要里的席位状态为 `open`、`human` 或 `ai`；房间状态为 `waiting`、`playing` 或 `finished`。社区项目只保存在本机，不向任何远端发布。

房间和社区常见错误包括 `400 invalid_payload` / `invalid_room` / `invalid_match` / `invalid_item` / `invalid_club` / `invalid_clip`，`403 same_origin_required`，`404 room_not_found` / `item_not_found` / `clip_unavailable`，`409 rooms_full` / `community_full`，`413 clip_too_large` 和 `503 hub_unavailable`。Academy 的 `error` 是可直接展示的中文消息：`403` 为来源不满足要求，`404` 为未知操作，`422` 为请求体错误，`409` 为忙或不满足前置条件，`503` 为本地依赖或服务不可用。训练、评估、采用、试训是依次解锁的工作流；`open-studio` 是独立动作。
