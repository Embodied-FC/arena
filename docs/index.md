# EFC Arena 文档

Arena 在一个共享的 MuJoCo 球场上运行一场机器人足球比赛。每台机器人都有自己的传感器和关节接口。官方 GameController（GC）管理比赛阶段、时钟、比分和处罚；Arena 将判定落实到物理场景，提供观战、裁判台和离线回放。

[设计哲学](design-philosophy.md) · 不同的机器人，共同的物理世界，公平的比赛。

<a id="browser-play"></a>

## 第一次使用

- **只有 Arena 源码**：做一次[双席接入实验](zh/quickstart.md)。用两个本地客户端观察等待、开赛和完赛，打开独立的 HTML 回放。
- **已有机体和控制器**：按[比赛配置](zh/match.md)创建逐席阵容，签发身份，再按[虚拟硬件协议](zh/hardware.md)接入。
- **想用键鼠或手柄上场**：先看[玩家手册](zh/play.md)，选择浏览器练习或本地 Human Player 项目。
- **只看比赛**：拿到 `watch_url` 或 `replay.html` 后直接用浏览器[观战或复盘](zh/watch.md)，无需安装主机。

## 按任务查阅

| 任务 | 指南或参考 |
| --- | --- |
| 在单机或比赛网部署 | [主机安装与打包](HARDWARE_HOST.md) · [本地启动器](zh/index.md#local-server) · [比赛网络](zh/match.md#network) |
| 排查开球、动作和完赛问题 | [比赛诊断](MATCH_DIAGNOSTICS.md) · [命令有效期](zh/hardware.md#command-lifetime) · [调试遥测](DEBUG_TELEMETRY.md) |
| 人工执裁或检查一次判罚 | [官方裁判台](zh/referee.md) · [自动判罚范围](AUTOMATIC_REFEREE.md) · [HSL 2026 规则对照](HSL_RULES_2026.md) |
| 接入机器人、赛事系统或观战工具 | [接口索引](zh/api.md) · [Robot 与 Match 契约](zh/contracts.md) · [身体包格式](ROBOT_BODIES.md) |
| 分析一场已结束的比赛 | [读取物理帧](MATCH_RECORDING.md) · [导出录像与轨迹](zh/watch.md) · [从记录帧开新局](zh/match.md#local-debug) |
| 修改 Arena | [运行时架构](CORE_ARCHITECTURE.md) · [仓库结构](repository_structure.md) · [贡献指南](https://github.com/embodied-fc/arena/blob/HEAD/CONTRIBUTING.md) |
