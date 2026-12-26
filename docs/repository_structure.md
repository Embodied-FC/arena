# 仓库结构

这页用于定位源码。先看[运行时架构](CORE_ARCHITECTURE.md)了解各部分如何协作；接入方从 [Robot 与 Match 契约](zh/contracts.md)开始。以下路径均相对于仓库根目录。

| 要找什么 | 路径 |
| --- | --- |
| 比赛配置、校验和启动 | `config/match.yaml` 是示例配置；`launcher/match.py` 负责校验、描述和监督主机，`launcher/hardware_match.py` 装配一场硬件比赛。 |
| 桌面入口和进程管理 | `launcher/arena-server`、`launcher/desktop.py`、`launcher/desktop_composer.py`、`efc_arena/web/launcher/` 与 `launcher/_detached_launch.py`；本机 Match 控制客户端在 `launcher/match_control_client.py`。 |
| 单场容器部署和回收 | `launcher/fleet.py` 管镜像、逐席授权与生命周期，`launcher/fleet_network.py` 管比赛网络、GC 路由与弱网条件。 |
| 单场装配与生命周期 | `efc_arena/server/app.py` 中的 `CompiledMatch`、`MatchHost`；`efc_arena/server/match_control.py` 管本场执行控制和结果。 |
| 离线回放导出 | `launcher/export_replay.py` 是 HTML、轨迹和视频的共用入口；导出实现在 `efc_arena/server/replay_export/`。 |
| 比赛循环、判罚与录制 | `efc_arena/core/arena/`；物理比赛帧从 `runner.py` 读，GC 接入从 `engine.py`、`automatic_gc.py` 与 `gc_client.py` 读，记录在 `recording.py` 和 `replay.py`。 |
| 共用契约与场地 | `efc_arena/core/contracts/` 定义控制、传感器与比赛类型；`efc_arena/core/field/` 管球场参数和几何；`efc_arena/assets/pitch/` 存预设与材质。 |
| 身体与物理 | `efc_arena/core/robot/` 查包加载、执行器映射和传感器能力；`efc_arena/core/backends/mujoco/` 查场景、PD、接触和几何感知。可安装机体数据见[身体包规范](ROBOT_BODIES.md)。 |
| 逐席收发和相机 | `efc_arena/core/hardware/` 查逐席描述、TLS 与消息收发、目标校验、观测和相机调度；`efc_arena/server/rgbd.py` 管主机私有 Chromium。 |
| 裁判、观测和遥测集成 | `efc_arena/integrations/` 提供手动裁判桥、观测与调试遥测编码、软件 Pilot 接口和报文；`gc/` 是官方规则内核与主机的 Rust 入口。 |
| 观战、分析与浏览器 UI | 主机侧从 `efc_arena/server/console.py`、`match_view.py` 和 `spectator.py` 读。`efc_arena/web/` 下的 `launcher/` 是本机菜单，`match/` 是观战、分析与回放，`gc/` 是裁判台，`ui/` 是共用渲染与界面组件，`layers/` 提供事实、时间对齐、授权输入和插件绘制。战术公式由比赛挂载的外部分析项目提供。 |
| 构建、性能与示例 | `tools/` 管 GC、批量 PD、主机打包和场地资源生成；`benchmarks/` 放虚拟硬件和观战渲染测量，`examples/debug/` 放独立的 Python 调试上报示例。 |
| 测试 | `tests/core/` 管通用物理与接口，`tests/launcher/` 管启动和打包，`tests/integrations/` 管调试遥测示例，`efc_arena/web/ui/tests/` 管 Web 测试。 |

## 从哪个入口运行

| 任务 | 入口 |
| --- | --- |
| [准备环境或安装桌面入口](HARDWARE_HOST.md) | `./launcher/setup.sh` 准备环境，`./launcher/arena-server launcher` 打开高级启动器。 |
| [验证配置、读取逐席描述或开赛](zh/match.md) | `launcher/match.py` 的 `validate`、`describe`、`run`。 |
| [人工执裁与硬件联调](HARDWARE_HOST.md) | `./launcher/start_match.sh --official-gc`，其他选项见 `--help`。 |
| [运行与调试球队](zh/play.md) | Studio 中按 F5，或用 `launcher/match.py run match.yaml --debug` 并另行启动外部控制器。 |
| [导出离线回放](zh/watch.md) | `launcher/export_replay.py`，输入场次目录或分析归档。 |

标准比赛与硬件联调复用 `launcher/hardware_match.py`。观战、调试与回放入口见[接口索引](zh/api.md)。
