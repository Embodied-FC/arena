# 比赛录制与回放

原生 T2 比赛通过[虚拟硬件主机](HARDWARE_HOST.md)接入，浏览器玩家通过[工作台](BROWSER_PLAY.md)接管软件席位。
旧 `brain_ros_bridge` 和 Python Pilot SDK 已退役，历史用法保留在 Git 中。

工作台默认将录制写到 `logs/`；`--record PATH` 可指定位置，`--no-record` 可关闭录制。
核心比赛包记录物理帧、比赛事件和指令回执，可以通过 `robocup_core.arena.replay.load_bundle()` 和 `apply_frame()` 加载并逐帧还原。

- `/watch` 的即时回放和精彩片段取自当前比赛的观战姿态缓存。
- 裁判台的[分析回放](CONFIG.md#ai-replay)支持决策录像、选席、全场镜头和空间热力图；带 `analysis.json.gz` 的录制可由 `scripts/export_ai_replay.py` 导出供离线复盘。
- 裁判数据含全场私有观测。观战姿态或实际收到的技能不能还原外部软件的策略记忆、候选或打分。
