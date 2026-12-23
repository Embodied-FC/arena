# EFC Arena

[![Physics: MuJoCo](https://img.shields.io/badge/Physics-MuJoCo-264b72?style=flat-square)](https://mujoco.org/)
[![Robot: Booster T2](https://img.shields.io/badge/Robot-Booster%20T2-544ee8?style=flat-square)](https://www.booster.tech/)
[![Middleware: ROS 2](https://img.shields.io/badge/Middleware-ROS%202-22314e?style=flat-square)](https://www.ros.org/)

**操控人形机器人踢一场球，再从全场视角回看这一脚是怎么创造出来的。**

EFC Arena 是基于 MuJoCo 的具身足球游戏与比赛平台。你可以在浏览器接管球员、练习传射，或切到观战席回看动作和分析进攻空间。裁判有独立操作台；机器人开发者可以把独立的 T2 应用接进同一块虚拟球场。

| 你想做什么 | 从这里开始 |
| --- | --- |
| 接管球员、打快速赛或练射门 | [玩家手册](docs/zh/play.md) |
| 看直播、回放和战术热图 | [观战与分析](docs/zh/watch.md) |
| 管理比赛阶段、罚时与开球站位 | [官方裁判指南](docs/zh/referee.md) |
| 读取比赛状态、联调工作台 | [HTTP 与 WebSocket 参考](docs/zh/api.md) |
| 部署机器人大脑与运控、调试单席位 | [虚拟硬件与机器人接入](docs/zh/hardware.md) |

系统分为三层：`robocup_core/` 运行物理与比赛，`robots/` 提供机型和运行时插件，`workbench/` 组装比赛并提供浏览器与渲染。正式 T2 5v5 由十个独立的外部机器人应用通过虚拟硬件接入。见[产品概览与系统图](docs/zh/index.md)。

## 本地快速比赛

首次运行先按[运行依赖](docs/HARDWARE_HOST.md#运行依赖)放置机器人模型与球场资源，再安装[浏览器玩法所需的运控](docs/BROWSER_PLAY.md)。只检查代码时可直接运行[源码回归](#源码回归)。

在已配置 Python 环境、模型和外部运控的 macOS 工作区运行一次 `./scripts/install_macos_app.sh`，之后双击 `~/Applications/EFC Arena.app`。启动器依赖当前源码目录，默认打开 `http://127.0.0.1:8799/`。

选择「快速比赛」进入 3 分钟 2v2，开球后控制蓝方 1 号。主菜单的热身使用真实仿真姿态在本机渲染。俱乐部档案和挑战成绩保存在浏览器中。本地房间限同一台电脑，最多同时开 3 间；无人 5 分钟或终场 30 秒后关闭。社区仅在本机共享。

训练基地使用同级 `studio/lab` 和 `Walk-Starter`，在现有步态上训练残差；采用技能时另存球队，原项目不变。战术编辑入口使用同级 `starter-team` 和本机 VS Code。

「自定义比赛」可选每队 1–11 人、60–900 秒、开球方，以及预设或自定义球场。通过「挑战模式 → 自定义射门」设置机器人位置与朝向、球位和练习次数。

## 战术视图

在本地房间选择「观赛」，或进入 Studio Playtest，点击「战术视图」。选择场控、接应、线路、球转移、射门或无球机会，可调节透明度；与进攻方向有关的图层可切换红蓝方。直播用「定格查分」在二维快照上点选，比赛继续。暂停即时回放或 Playtest 后也可以直接点选三维草坪。

`workbench/tactics/` 使用观战数据做启发式估算，不代表真实进球概率或球队内部决策。客户端 Worker 每 125 毫秒至多启动一次计算，繁忙时只保留最新待算帧。离线录像复用同一模型，不要求连接比赛服务。

## 官方裁判模式

在 macOS 上先运行 `cargo build --release --locked --manifest-path gc/Cargo.toml`，再运行 `./scripts/install_macos_referee_app.sh`，打开 `~/Applications/EFC Referee.app` 进入独立的本机 2v2 裁判台。也可按 [GC 构建说明](gc/README.md) 编译，再运行 `python scripts/pilot_console.py --official-gc --pitch stadium --3d --seats 2`。

Web 裁判台通过 Arena 连接官方 GC 内核。两侧球队按实际防守方向排列，换边后跟随球场。

- 判罚：先在中央选择犯规，再点对应球队的球员。再次点击同一犯规取消选择。SET 阶段移动可连续点选多名球员。
- 罚时：未选犯规时，点击受罚球员开始计时；计时中再次点击会停止罚时，归零后点击解除处罚。按住 Shift 点击可提前解除允许解除的处罚。
- 停赛：按空格停止比赛，用恢复按钮继续。停赛遵循 GC 时钟规则，主计时可能继续。

READY 时拖动球员和朝向，分别保存蓝方与红方开球预设。应用当前预设才会移动球员。官方 GC 管理状态与计时，Arena 只自动处理有充分物理证据的部分判罚。详见 [2026 规则对照](docs/HSL_RULES_2026.md) 和 [自动判罚范围](docs/AUTOMATIC_REFEREE.md)。快速比赛和自定义房间继续使用娱乐赛规则。

## 原生 T2 十席比赛

按[比赛主机安装](docs/HARDWARE_HOST.md)准备仿真环境，然后在源码仓库根目录运行：

```bash
./scripts/start_match.sh
```

入口使用仓库的 `.venv/bin/python`，也可用 `ROBOCUP_MATCH_PYTHON` 指定已安装依赖的 Python 3.11+ 绝对路径。每场独立分配 `logs/native-match/match.*`（可用 `ROBOCUP_RUN_DIR` 更换 `logs`），默认启用本机观战、虚拟电机限制和裁判阶段平衡。`--duration 60` 可用于短测，默认 900 仿真秒。

等待 `Hardware listeners ready`，在支持 RoboVerse v2 的 EFC Studio 选择启动时打印的 `match/hardware_endpoints.json` 和 T2 组合应用包。用命令行部署 Fleet 时，使用同一端点文件和入口打印的 `fleet` 运行目录。比赛等十个席位全部就绪才开球；部署需要预先构建机器人镜像和含运控的 T2 应用包，详见 T2 仓库 `docs/roboverse/README.md`。

默认关闭机器人 RGB-D 和主机观战真值流，分别用 `--rgbd` 和 `--truth` 开启。默认观测由几何可见性生成检测和场线，并使用本席自身位姿真值定位，不能作为真实相机感知或自主定位的验收。`spectator.json` 和 `view.json` 包含私有访问凭据，不交给球员。T2 侧负责机器人控制和运动策略，仿真器负责物理和虚拟硬件。

`Ctrl+C` 停止前台主机，也可用 `--background` 后台启动，再用 `./scripts/start_match.sh stop` 停止。多场并行时，将启动时打印的 `Native match run` 目录作为 `stop` 的参数，并保持同一个 `ROBOCUP_RUN_DIR`。Fleet 由部署工具独立管理。

## 浏览器研究玩法

在仓库根目录、Python 3.11+ 的环境中。将 `T2_ROOT` 设为本机有访问权限的 T2 源码检出目录（含 `src/motion`），补齐获准使用的模型和外观资源后，在同一个 Python 环境中安装模拟器和 T2 软件运控：

```bash
: "${T2_ROOT:?Set T2_ROOT to the local T2 checkout}"
python -m pip install -e '.[workbench]' -e "$T2_ROOT/src/motion[virtual-prone]"
./scripts/play.sh --port 8798
```

- 打开 `http://127.0.0.1:8798/`，接管蓝 1。默认 2v2，红队 autopilot；右键跑位或追球，看到球后在场地画面左键拖拽出脚。
- `/` 是球员主菜单，选席进入比赛，离场后回到菜单。T2 默认用浏览器内置的 Three.js 客户端，支持方向键、手柄和屏幕摇杆。右上角设置可改画质、跟随镜头、HUD、手柄和声音。
- `/watch` 只读观战，T2 的 Three.js 模式支持导播、即时回放和赛后精彩片段。`./scripts/play.sh --duration 60` 可开一场一分钟的短局。
- `/referee` 可开球、暂停、继续，并对单个席位判罚或解除判罚。比赛中的「重新开球」保留比分和时间；终场后由裁判「开新一局」，清零后等待裁判开球。裁判台按队展示席位接入方、技能请求、执行结果和本席观测。请使用启动时打印的完整裁判链接，不要分享其中的凭据。
- 5v5 球队策略作为[外部工作台插件](docs/CONFIG.md#external-team-policies)单独安装。Arena 提供空席、手动接管和基础追球演示。
- `./scripts/start_core.sh --config config/match.yaml` 启动空席 5v5 浏览器玩法。
- `./scripts/start_core.sh --config config/fifa.yaml` 启动 105 × 68 米、22 个独立空席的浏览器比赛，支持观战和逐席接管。
- `Ctrl+C` 停止前台实例。用 `--background` 启动时，可用同一 `ROBOCUP_RUN_DIR` 下的 `./scripts/start_core.sh stop` 停止。

此模式通过工作台私有 `_player_*` 接口控制席位，旧 HTTP / WebSocket Pilot SDK 和 ROS 桥已退役；正式比赛使用上面的虚拟硬件入口。

## 源码回归

Python 3.11+ 可运行不依赖机器人资产或外部运控的回归：

```bash
python -m pip install -r requirements/hardware.txt pytest 'websockets>=13' onnx onnxruntime
python scripts/test_source.py -q
node --test workbench/ui/tests/*.mjs
cargo test --locked --manifest-path gc/Cargo.toml
```

安装 `mkdocs-material>=9.5` 后可用 `mkdocs build --strict` 构建文档。完整仿真和比赛需要准备对应机型模型、浏览器外观与运控，具体要求见[比赛主机安装](docs/HARDWARE_HOST.md)和[浏览器玩法](docs/index.md#browser-play)。

## 文档与 Wiki

- [EFC 生态 Wiki](https://embodied-fc.github.io/wiki/)：了解具身足球生态与各项目。
- [Arena 文档站](https://embodied-fc.github.io/arena/)：游玩、观战、裁判、机器人接入和部署。站点从本仓库 `docs/` 构建，与生态 Wiki 分开维护。

- [仓库结构](docs/repository_structure.md)
- [场次配置](docs/CONFIG.md)
- [浏览器玩家操作](docs/BROWSER_PLAY.md)
- [架构、机型插件与 ONNX 策略](docs/CORE_ARCHITECTURE.md)
- [虚拟硬件比赛主机](docs/HARDWARE_HOST.md)
- [比赛录制与回放](docs/BRAIN_BRIDGE.md)

## 许可

EFC Arena 自有源码使用 [MITNC-1.0（MIT + NO CLAUDE）](LICENSE)。此许可仅适用于 Arena 自有源码；第三方组件、机器人模型、网格、贴图、运动权重、SDK、镜像和其他资产遵循各自许可与分发条件。
