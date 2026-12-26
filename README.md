# EFC Arena

**在同一座虚拟球场上运行、执裁和回看一场机器人足球比赛。** Arena 用 MuJoCo 模拟球场、机器人、电机与传感器。每台机器人的程序从自己的席位读取观测、发送关节目标。官方 GameController（GC）决定比赛阶段、时钟、比分和处罚。

[快速入门](docs/zh/quickstart.md) · [配置比赛](docs/zh/match.md) · [接入机器人](docs/zh/hardware.md) · [接口索引](docs/zh/api.md) · [运行时架构](docs/CORE_ARCHITECTURE.md) · [参与贡献](CONTRIBUTING.md)

观战、即时回放和分析录像均可使用球场事实图层；挂载 Workshop 分析资产后还可查看模型图层与定点读数。

[设计哲学](docs/design-philosophy.md) · 不同的机器人，共同的物理世界，公平的比赛。

## 直接运行

从 [Releases](https://github.com/Embodied-FC/arena/releases) 下载 [主机发行包](docs/BINARY.md)，Windows x64 解压 ZIP 后双击 `arena-host/Arena.exe`；macOS 和 Linux 解压后在 `arena-host` 下执行 `./arena`。包含 Python 运行时、MuJoCo、官方 GC 和高级启动器。机体、运控和球队程序由参赛方另行提供。使用受管镜像时需要本机 Docker。

## 从源码开始

在 Linux 或 macOS 上准备 Bash、Python 3.11+ 和 `openssl`。首次从源码构建 GC 需要 Rust 1.82+ 和 Cargo。在仓库根目录运行：

```bash
./launcher/setup.sh
```

出现 `Arena host is ready` 表示主机环境可用。运行 `./launcher/arena-server launcher` 打开 [Arena 高级启动器](docs/zh/index.md#local-server)，配置阵容、赛制、身体与[本机 Docker 镜像](docs/zh/fleet.md)，也可以让外部程序逐席接入。

**第一次使用，按[双席实验](docs/zh/quickstart.md)启动两台测试机。** 只需本仓源码，就能看到缺席时比赛钟停在零、两席就绪后自动开赛，并打开赛后生成的 `replay.html`。测试机只回送关节姿态。

已有控制程序时，准备与它匹配的[身体包](docs/ROBOT_BODIES.md)，按 [v3 比赛指南](docs/zh/match.md#mixed-bodies)配置阵容。桌面启动器为外接程序提供逐席凭据包，为受管镜像自动挂载本席凭据。身体包定义物理模型和硬件；运控、球队策略和真人输入由外部程序提供。

## 选择入口

| 你要做的事 | 从这里开始 |
| --- | --- |
| 运行比赛主机或交付独立归档 | [安装与部署](docs/HARDWARE_HOST.md) · [桌面启动器](docs/zh/index.md#local-server) · [比赛诊断](docs/MATCH_DIAGNOSTICS.md) |
| 用键鼠操控机器人，或在 Studio 调试球队 | [玩家手册](docs/zh/play.md) |
| 接入自己的程序 | [双向 TLS 示例客户端](docs/zh/hardware.md#tcp-seat-probe) · [传感器与关节命令](docs/zh/hardware.md#seat-protocol) · [GC 和队内通信](docs/zh/hardware.md#gc-network) |
| 执裁、观战或分析比赛 | [官方裁判台](docs/zh/referee.md) · [观战与导出](docs/zh/watch.md) · [读取物理帧](docs/MATCH_RECORDING.md) |
| 编排比赛或开发观战工具 | [Robot 与 Match 契约](docs/zh/contracts.md) · [观战 HTTP](docs/zh/api.md#watch-api) |

## 开发

[贡献指南](CONTRIBUTING.md)说明如何运行公开回归、构建文档、复现问题及提交修改。[仓库结构](docs/repository_structure.md)按任务定位源码；[运行时架构](docs/CORE_ARCHITECTURE.md)沿一个控制周期解释物理、传感器、裁判和录制的顺序。完整目录见[文档首页](docs/index.md)。

## 许可

Arena 自有源码使用 [MITNC-1.0（MIT + NO CLAUDE）](LICENSE)。第三方组件、机器人模型、网格、贴图、运动权重、SDK 和镜像遵循各自的许可与分发条件。
