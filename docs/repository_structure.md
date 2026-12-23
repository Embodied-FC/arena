# 仓库结构

```text
robocup_mujoco/
├── pyproject.toml          Python 包与 [core]、[workbench]、[onnx]、[dev] extras
├── requirements/          无头依赖与完整工作台依赖
├── robocup_core/           契约、机器人框架、后端、进程内策略、比赛引擎
├── robots/
│   ├── t1/                 注册入口、Profile、技能
│   └── t2/                 注册入口、Profile、运控适配
├── workbench/              比赛组合、玩家界面、观战、裁判台
│   ├── game.py             只读姿态、触球统计、精彩片段
│   ├── ui/                 玩家界面、共用 Three.js 场景、设置、输入与声音
│   └── match/              观战、回放、裁判台及 Three.js / Filament / 战术图入口
├── assets/pitch/           公共球场素材
├── config/                 2v2、5v5 与 11v11 场次 YAML
├── scripts/                启动、测试与示例
├── docs/                   架构、配置和比赛回放
└── logs/                   录制、启动日志和 PID，运行时生成，Git 忽略
```

## 主链入口

| 入口 | 用途 |
|---|---|
| `scripts/play.sh` | 默认 2v2，红队自动踢；蓝队留给浏览器玩家 |
| `scripts/start_match.sh` | 正式 T2 十席虚拟硬件比赛 |
| `scripts/start_core.sh --config config/match.yaml` | 5v5 浏览器研究玩法 |
| `scripts/run_roboverse_hardware_match.py` | 原生 T2 十席虚拟硬件比赛，见[启动说明](index.md#native-t2-match) |
| `scripts/start_core.sh` | 通用启动；`--3d` / `--no-3d` 控制玩家 3D；支持 `--background` 和 `stop` |
| `scripts/test_core.sh` | 无头、插件、分层、网络和比赛回归 |
| `scripts/benchmark_game.cjs` | 采集同一段观战姿态，对比四档 Three.js 画质，见[场次配置](CONFIG.md) |

两套工作台可用不同端口同时启动；若后台运行，分别指定 `ROBOCUP_RUN_DIR` 管理 PID 和启动日志。
生成的场景文件在各 Workbench 自有的临时目录中。`--record PATH` 可显式指定比赛录制目录。
场次预设与 CLI 覆盖见 [场次配置](CONFIG.md)。

## 修改位置

| 需求 | 位置 |
|---|---|
| 新机型、导出策略、机型专属技能 | `robots/<name>/`；T2 运控位于独立的 T2 `src/motion` 包，见[插件指南](CORE_ARCHITECTURE.md) |
| 新通用技能或规则 | `robocup_core/robot/` 或 `robocup_core/arena/` |
| 玩家操作、全场镜头、裁判控件 | `workbench/ui/`、`workbench/match/`、`workbench/match_view.py` |
| 席位编排、autopilot | `workbench/app.py` |
| 浏览器席位观测契约 | `robocup_core/contracts/`、`workbench/_player_payloads.py` |

## 原生接入与比赛录制

原生机器人比赛由 T2 侧提供构建、部署和运控；工作台桥、独立旧桥和 Python Pilot SDK 均已退役。
旧仿真、旧调试台、兼容资源路径、实验工具与旧启动脚本已退出本分支。
比赛录制支持通过 `robocup_core.arena.replay`
程序化读取。`/watch` 的即时回放和精彩片段只针对当前场次，不读取历史录制目录。
