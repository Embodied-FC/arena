# 比赛录制与回放

桌面或 `launcher/match.py run` 完赛后，用浏览器打开运行目录中的 `replay.html`。如果只想看刚才的一脚，在直播中选择「即时回放」；该缓存随页面关闭而消失。

| `match/` 下的文件 | 用途 |
| --- | --- |
| `match_result.json` | 本次执行的终态、球队、比分与产物清单。核对 `match_id`、`attempt_id`、`state` 和 `complete` 后再使用结果。 |
| `analysis.json.gz` | 还原三维动作、战术图、比赛钟和已记录的调试信息。可在分析页打开或导出。 |
| `manifest.json` 和 `chunk_*.npz` | 仿真帧索引、MuJoCo 广义坐标和球的位置，用于离线复现。 |
| `events.jsonl`、`commands.jsonl` | 记录器保存的比赛事件与指令回执。硬件比赛的指令统计见 `match.json`；`commands.jsonl` 可以为空。 |
| `physical_events.jsonl` | 连接预热、开赛、物理事件和结束时刻，见[比赛诊断](MATCH_DIAGNOSTICS.md)。 |

## 核对有争议的判罚

按 `events.jsonl` 的 `seq` 读本场记录，用 `data.ruling_id` 关联同一次判罚。`ball_crossing` 给出越线前后的物理样本、末触球（如可确定）和重开证据。`restart_infringement` 记录发球者二次触球的时间、位置与重开点；两类事件的 `data.restart_evidence.recontact` 可查看再次接触的判定依据、部位编号、间隔、采样到的最大间隙和当时的在场人数。`referee_ruling` 给出判定及原因。检查 `gc_action` 的来源、操作、参数、接受状态和返回比分。需要人工介入时再查 `physics_review`、`official_action` 和后续的 `gc_action`。先有物理证据才会作出裁决，比分以 GC 实际接受的结果为准。

越线或犯规时刻可能落在两帧之间。`referee` 事件的顶层 `sim_time_s` 定位已执行裁决的控制帧，`data.sim_time_s` 保留子步中的事件时刻；从裁决后的摆位重开时用前者。操作先后按 `seq` 判断，不能只按仿真秒数排序。

## 按时间读取物理帧

以下示例在 Arena 根目录使用 `.venv/bin/python`，读取[双席实验](zh/quickstart.md)生成的场次。`frame_at_time` 取不晚于指定仿真时刻的帧；超出范围时取首帧或尾帧。

```python
from efc_arena.core.arena.replay import load_bundle

bundle = load_bundle("runs/first-match/match")
frame = bundle.frame_at_time(1.0)
print(len(bundle.frames), frame.sim_time, frame.ball)
```

`apply_frame(scene, frame)` 可将记录写入布局匹配的仿真场景。物理帧、分析页画面和 GC 时钟的采样时刻不一定相同。物理坐标能重现姿态，不能推断机器人程序内部的决策过程。若希望替换控制器再试一次，请[从记录帧启动新场次](zh/match.md#local-debug)。

## 导出分析录像

```bash
.venv/bin/python launcher/export_replay.py runs/first-match/match --html review.html --trajectory tracks.csv
```

请用新的输出文件名。HTML 默认保留比赛事实和本场挂载的分析插件、参数及画像，省略单席观测与[私有调试遥测](DEBUG_TELEMETRY.md)。`--include-debug-telemetry` 才将这些私有数据加入；`--analysis-project` 可用新项目替换插件，使用新项目默认配置，不继承旧参数或画像。分段导出 MP4、定位视角和热图操作见[观战与分析](zh/watch.md)。
