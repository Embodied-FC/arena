# 私有调试遥测 v1

调试遥测让机器人程序报告它看到的球位、候选目标或评分。它默认关闭，不发送关节命令，不会进入球员观测、队报或公开观战快照。主机记录的是**程序上报的判断**；验证实际动作仍需查看物理帧和裁判记录。

<a id="native-hardware-sidecar"></a>

## 启用并绑定本席

在 `launcher/match.py run` 的正常启动参数后加 `--debug`，保留本场的 `--identity-dir` 等参数。只需要遥测时，历史 T2 5v5 可用 `./launcher/start_match.sh --debug-telemetry`。桌面启动器和手动裁判台不接受上报。

主机在 `127.0.0.1` 监听，在运行目录创建 `match/debug_telemetry.json`（权限 `0600`），正常退出时删除。文件包含 `version: 1`、`url` 和 `robots`。只把 `url` 与 `robots[robot_id].token` 交给对应的本机程序。以下两次请求都使用 `Authorization: Bearer <本席令牌>`。

1. 硬件连接建立、比赛开球后，对 `url` 发 `GET /api/debug/telemetry`。返回 `robot_id`、比赛代次 `generation`、硬件连接编号 `connection` 和物理仿真秒数 `sim_time`。GET 只返回当前绑定，不返回其他球员的调试数据。
2. 向同一 URL 发送 `POST`，请求头指定 `Content-Type: application/json`。把示例里的两个编号换成 GET 返回的值。令牌决定席位，请求体不传 `robot_id`。

```json
{
  "generation": 1,
  "connection": 1,
  "telemetry": {
    "team/attack/speed": {"type": "scalar", "value": 1.2},
    "team/attack/target": {"type": "arrow", "value": [[0, 0], [1.8, 2.6]]}
  }
}
```

`200` 且 `accepted: true` 表示主机已接收。每次 `telemetry` 替换该席全部通道，`{}` 清空它们。可在顶层给出采样时的 `sim_time`，省略时用主机接收时的仿真时间。不要填墙钟、ROS 时间或比赛钟。建议由后台任务只发送最新样本，避免等待 HTTP 阻塞控制循环。Python 程序可复制 `examples/debug/efc_debug.py`，其 `Publisher` 只使用标准库。

| 响应 | 如何处理 |
| --- | --- |
| `400 invalid_telemetry` | 检查字段名、通道类型和值域。Python 可用 `efc_arena.integrations.debug_telemetry.normalize_channels` 预检通道。 |
| `403 not_telemetry_source` | 换成本场本席的遥测令牌；观战和裁判令牌不能上报。 |
| `404 telemetry_unavailable` | 确认启动时已启用遥测，URL 来自正在运行的场次。 |
| `409 telemetry_robot_inactive` | 等硬件连接和开球；断线时先重连。 |
| `409 stale_telemetry` | 丢弃旧样本，重新 GET。换代、重连、时间倒退、未来时间或超过 0.5 仿真秒均可使样本失效。 |
| `413 telemetry_too_large` | 整个请求体含外层字段最多 8 KiB；降低分辨率或减少通道。 |
| `429 telemetry_rate_limited` | 丢弃本次样本，降低频率；每席遥测最多 10 次/墙钟秒。 |

<a id="studio-f5"></a>

## Studio F5 与调试时钟

Studio F5 用 `--debug` 启动本机场次，策略 Trace 由 Studio 单独收集。调试时钟可接收外部程序上报的 `decision` 和 `outcome`；仅开 `--debug-telemetry` 时不接受这两个字段。程序在实际执行一次决策后可提交 `{"decision":{"seq":42}}`，同时提交决策所用观测的仿真时间；同一代次和连接只按递增的非负安全整数计数。球队若要记录意图、候选或诊断，请使用自己的 `json` 通道；Arena 不调用球队的策略追踪代码或解释通道内容。若将调试信号与通道合并提交，还要检查 `telemetry_accepted`：值为 `false` 表示信号已接收、通道更新被限流。任务完成回执不能证明触球。

<a id="channels-live-view-and-recordings"></a>

## 通道、图层与录像

每席最多 32 个通道。名称最长 64 个字符，至少两段，用 `/` 分隔。第一段以小写字母开头，后续段可以数字开头，段内允许小写字母、数字、`_`、`.` 和 `-`。每项只含 `type` 和 `value`。数字必须有限，整数须在 JavaScript 安全整数范围内；坐标使用 Arena 场地坐标系，单位米，分量绝对值不超过 1,000。

| `type` | `value` |
| --- | --- |
| `scalar`、`text` | 有限数值，或最多 512 个 UTF-8 字节的字符串 |
| `vector`、`arrow` | 2 或 3 个分量的向量；箭头用两个 `[x, y]` 端点 |
| `trajectory` | 按顺序排列的 2 至 128 个 `[x, y]` 点 |
| `marker` | `{"point":[x,y],"label":"目标"}`；标签可省略，最多 64 个 UTF-8 字节，不能含控制字符或 DEL |
| `heatmap` | `{"width":w,"height":h,"values":[…]}`，最多 1,024 个标量 |
| `vector_field` | 同样的网格结构，最多 256 个 `[dx,dy]` 位移向量，以格心为起点 |
| `json` | 嵌套深度最多 8，数组最多 1,024 项，对象最多 64 个键，仍受总大小限制 |

网格两边均为 1–64 的整数，`values` 恰有 `width × height` 项。按行覆盖整场：列从负 x 到正 x，行从负 y 到正 y。

用 `match/view.json` 中 `referee_url` 的令牌请求 `GET /api/referee/telemetry`。可加 `?robot_id=blue_1` 只看一席。响应包含 `generation`、`sim_time`、`paused` 和 `players`。有仍有效的球队调试样本时，`players[robot_id]` 包含该样本的 `generation`、`sim_time` 和 `telemetry`。暂停时按冻结的仿真时间保留样本。球员和观众令牌不能读取这个接口。

在检查页选中球员，在「球场图层」中选择调试通道。即时回放只保留当前标签页实际收到的样本。分析录像按自己的频率采样，短暂上报可能只在直播时可见。`analysis.json.gz`（权限 `0600`）中，`frames[].players[robot_id]` 的 `telemetry` 与 `telemetry_sim_time` 分别保存通道和原始样本时刻，每席每场最多保留 4 MiB 调试数据，不含席位凭据。回放时在球场图层中勾选要叠加的调试通道。导出 HTML 默认移除单席观测与遥测，需要保留时显式加 `--include-debug-telemetry`。

标准硬件赛也通过该裁判接口提供每席实际生成的几何观测，无需启用球队调试遥测。`players[robot_id].observation` 按[硬件观测](zh/hardware.md)的坐标约定给出本席自定位、可见对象和线段、相机标定和地面轮廓。读取 `observation.sim_time`（物理仿真秒）、`observation.generation`（比赛代次）和 `observation.sensor_generation`（硬件重置代次）；这些字段独立于球队调试样本的时间。由同一观测投影得到的 `players[robot_id].vision` 使用全场坐标，是相机视野在地面上的范围。没有采到轮廓时该字段缺席。

`perception: vision` 不生成上述几何观测。几何观测不包含图像、深度图、控制信息或被观察对象的席位 ID。预热样本、断线前的样本和其他代次的样本不会作为当前观测提供。裁判分析录像在 `frames[].players[robot_id]` 中以同样字段保存，每席每场最多保留 4 MiB 几何观测。
