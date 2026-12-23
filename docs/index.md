# EFC Arena

**在浏览器里接管人形机器人踢球，在三维球场上回看整场比赛。** 开一场快速赛练跑位和传射，或者部署自己的机器人应用，接入同一块虚拟球场。

| 想做什么 | 去哪里 |
| --- | --- |
| 上场踢球、练习、自建房间 | [玩家手册](zh/play.md) |
| 看直播、回放、分析空间 | [观战、回放与战术分析](zh/watch.md) |
| 按官方赛制开球和执裁 | [官方裁判台](zh/referee.md) |
| 开发观战工具或联调工作台 | [HTTP 与 WebSocket 参考](zh/api.md) |
| 让独立机器人程序参加比赛 | [虚拟硬件与机器人接入](zh/hardware.md) |

[产品概览与系统图](zh/index.md)解释三种比赛模式，以及球员、观众、裁判和机器人程序各从哪里接入。工程联调可从[工程 Wiki](ROBOVERSE.md)和[比赛主机安装](HARDWARE_HOST.md)开始。

## 快速开始

<a id="native-t2-match"></a>

### 原生 T2 十席比赛

按[比赛主机安装](HARDWARE_HOST.md)准备仿真环境，然后在仓库或主机归档根目录运行：

```bash
./scripts/start_match.sh
```

等待 `Hardware listeners ready`，再用 T2 部署工具读取启动时打印的 `match/hardware_endpoints.json` 并启动十席 Fleet，使用打印的 `fleet` 运行目录。需预先准备机器人镜像和含运控的 T2 应用包，部署步骤见 T2 仓库 `docs/roboverse/README.md`。全部席位就绪后开赛；默认 900 仿真秒，`--duration 60` 可用于短测。

默认关闭机器人 RGB-D；`--rgbd` 才额外开启。机器人检测和场线由几何可见性生成，定位使用本席自身位姿真值，因此不构成真实相机感知或自主定位验收。`--truth` 开启单独的主机观战真值流，默认提供本机观战；不要把含凭据的 `spectator.json` 或 `view.json` 交给球员。T2 侧负责机器人控制和运动策略，仿真器负责物理和虚拟硬件。

<a id="browser-play"></a>

### 浏览器玩法

需要 Python 3.11+ 和另行提供的机器人模型、浏览器外观及 T2 运控。将 `T2_ROOT` 设为本机有访问权限的 T2 源码检出目录（含 `src/motion`），再在同一个 Python 环境安装：

```bash
: "${T2_ROOT:?Set T2_ROOT to the local T2 checkout}"
python -m pip install -e '.[workbench]' -e "$T2_ROOT/src/motion[virtual-prone]"
./scripts/play.sh --port 8798
```

打开浏览器访问 `http://127.0.0.1:8798/`，选择蓝 1 点击「接管席位」即可开球：

- 玩家页 (`/`)：T2 默认使用按席位过滤的 Three.js 3D 视野与小雷达，右键跑位/追球，左键拖球瞄准出脚。
- 全场观战 (`/watch`)：只读全景 3D 与战术视图，不占用席位。
- 裁判台 (`/referee`)：使用终端打印的带凭据完整链接；可以开球、暂停、继续、重新开球和处理席位判罚，也能逐个查看谁在接入、请求和执行的技能，以及本席观测。
- 5v5 整场：运行 `./scripts/start_core.sh --config config/match.yaml`；加 `--no-3d` 可切到轻量 2D 战术图。

浏览器研究模式使用工作台私有 `_player_*` 接口。旧 HTTP / WebSocket Pilot SDK 和 ROS 桥已退役。

## 源码回归

```bash
python -m pip install -r requirements/hardware.txt pytest 'websockets>=13' onnx onnxruntime
python scripts/test_source.py -q
node --test workbench/ui/tests/*.mjs
cargo test --locked --manifest-path gc/Cargo.toml
```

以上命令运行核心、工作台前端与裁判协议回归。完整比赛需要可用的机器人模型和运行环境；详见[比赛主机安装](HARDWARE_HOST.md)和[浏览器玩法](#browser-play)。

## 文档导航

| 文档                                           | 内容                                                                 |
| ---------------------------------------------- | -------------------------------------------------------------------- |
| [浏览器玩家操作](BROWSER_PLAY.md) | 浏览器操作、观战和回放 |
| [场次配置](CONFIG.md)                           | `config/play.yaml`、`config/match.yaml` 与 CLI 覆盖规则          |
| [运行时与插件架构](CORE_ARCHITECTURE.md)        | 依赖边界、比赛周期、注册新机型与导入 mjlab / Isaac Lab ONNX 策略     |
| [比赛录制与回放](BRAIN_BRIDGE.md)    | 比赛录制、浏览器片段与程序化回放 |
| [仓库结构](repository_structure.md)             | 目录职责、主链入口与日常修改落点                                     |
