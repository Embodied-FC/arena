# EFC Arena · 比赛主机

先读[仓库结构](docs/repository_structure.md)。接入看 [Robot 与 Match 契约](docs/zh/contracts.md)和[虚拟硬件](docs/zh/hardware.md)，配置与启动看[比赛运行](docs/zh/match.md)。

## 比赛与机器人

- Core 负责通用仿真、比赛循环和虚拟硬件。机型模型、关节顺序、传感器标定与电机限制来自已安装的 [Workshop 身体包](docs/ROBOT_BODIES.md)。赛前和运行时共用逐席硬件描述，按编译模型和本场配置生成。通用路径不写死机型、关节数或脚部偏移。场地参数从 [Core 场地定义](efc_arena/core/field/)和场地预设读取。
- 官方 GameController（GC）决定比赛阶段、时钟、比分和处罚。自动裁判识别物理事件并向 GC 提交合法操作。改主循环时检查最后一个物理步的触球、越线判定和终场顺序。
- 独立主机、Studio 试跑与 League 整机赛共用逐席虚拟硬件。`match.yaml` 只描述比赛；外部程序自行接入，或由 Arena 根据[部署计划](docs/zh/fleet.md)管理单场容器。一个 League Worker 同时只负责一个 Arena 实例，不直接操作其容器或网络。标准主机不加载球队策略、真人输入、技能、运控权重或 Studio SDK。
- [integrations/](efc_arena/integrations/) 维护共享观测、调试遥测和 Pilot 报文契约。League 在进程内复用 `MatchHost` 装配开发赛；保持依赖方向，不让标准主机依赖 League，也不让硬件客户端依赖主机内部状态。
- 硬件 TCP、官方 GC UDP 和队内通信各自独立。配置 v2、v3 使用本场逐席 mTLS；改接入时验证正确身份能接入、错席或缺失身份被拒绝，不回退到旧版明文连接。
- 以本场配置的阵容逐台检查身份、所需传感器收发和有效指令。进程启动或 TCP 连通不代表就绪。区分主机执行状态与 GC 比赛阶段。

## 入口与展示

- 改启动入口前先核对 [比赛入口](launcher/match.py)、桌面、CLI 和手动执裁流程。[高级启动界面](efc_arena/web/launcher/)由 Arena 维护，Studio 读取同一份资源。各入口共用 `match.yaml` 的语义与校验，新增配置沿用现有入口。
- 本机调试由标准比赛入口的 `--debug` 启用。Arena 管物理事实、时钟、授权数据的绘制和从录制帧恢复场景；独立分析插件处理所声明的输入，Studio 管用户程序调试。从回放重跑是新场次，只恢复可重建的物理状态，不能假定裁判或策略记忆延续。修改时检查未启用调试的比赛路径及独立主机归档。
- 浏览器负责比赛配置、Three.js 场景、观战、分析、裁判和回放。RGB-D 在主机私有的 Chromium 实例中复用 Three.js 场景，球员只能收到本席传感器输出。分开管理观众权限、裁判权限和球队感知。

## 验收

从仓库根目录按影响选择检查。占用相同 UDP 端口的套件串行运行。

| 改动 | 检查 |
| --- | --- |
| 公开依赖下的核心回归 | `./tests/test_core.sh --public -q` |
| 比赛主机打包 | `bash tests/launcher/check_hardware_host_archive.sh` |
| 官方 GC 集成 | `cargo test --release --locked --manifest-path gc/Cargo.toml --workspace` |
| 比赛生命周期 | 配置阵容缺一台时比赛钟不走；全部就绪后自动开球只触发一次；取消后释放本场资源 |
| 比赛展示 | 打开真实观战或回放页面，核对画面与该场比赛记录 |
