# Arena 运行时架构

Arena 主机运行一场共享的物理比赛：编译球场与各席身体，模拟电机和传感器，采集裁判证据，并把官方 GameController（GC）的状态落实到场上。GC 决定比赛阶段、时钟、比分和处罚；机器人程序决定怎么踢；`match.yaml` 描述比赛，控制程序绑定独立保存。

```mermaid
flowchart TB
    L["启动方"] -->|阵容与配置| H["Arena 单场主机"]
    H -->|托管部署与逐席授权| P["机器人程序"]
    B["身体包"] -->|模型与标定| H
    P <-->|逐席 TCP| H
    H <-->|裁判操作与状态| G["官方 GC"]
    G -->|UDP| P
    H <-->|授权 HTTP| S["观战与裁判台"]
    H <-->|场景与图像| C["私有相机渲染器"]
```

Arena 持有高级启动器和[容器部署](zh/fleet.md)。桌面和 League Worker 都向同一个单场入口交付部署计划。Worker 只监督一个 Arena 实例，不能管理其容器；外接控制器仍可独立运行。所有机体共享同一个 MuJoCo 世界；私有相机渲染器只在开启 RGB-D 时需要。

每个 `robot_id` 对应本场的一台机器人。换程序或重连不创建新的物理实体，控制器须用当前连接和代次的数据重新生成命令。v2/v3 的 mTLS 将连接绑定到一席。GC UDP、队内通信、观战、执裁和本机 [Match 控制](zh/contracts.md#match-control)有各自的通道。部署方负责隔离程序、凭据和网络，按[比赛配置](zh/match.md)只交付本席所需的信息。

## 比赛如何推进

桌面与标准 CLI 复用 `launcher/match.py` 的 `MatchRunner`，它启动并监督 `launcher/hardware_match.py` 中的主机进程。`describe_match()` 与 `run_match()` 走相同的机体、场地与硬件描述生成逻辑；前者仅用 `CompiledMatch` 编译场景，后者用 `MatchHost` 启动运行时。主机先发布逐席端点，再预热和判断就绪。`try_start_hardware_match()` 在开赛边界复查所需硬件回调及逐席状态；此前收到端点或 TCP 建连，并不表示必需的传感器和有效命令已就绪。手动执裁时，就绪后仍由裁判推进 GC 阶段。

沿 `efc_arena/server/app.py` 的 `MatchHost.tick()` 可以追踪一个标准控制周期。这里调用的 `efc_arena/core/arena/runner.py` 中的 `MatchRunner` 与启动器同名，它负责仿真帧而非进程生命周期。

下列路径相对于 `efc_arena/`。

**1. 划定本次物理区间**

`core/arena/runner.py` 的 `begin_physics_interval()` 先取 GC 半场时钟的物理截止点。未暂停时才推进物理；半场结束落在本周期内时，积分不能越过截止点。

**2. 读取命令并更新目标**

`server/app.py` 的 `_begin_world_step()` 调用各席的 `VirtualHardware.before_step()`；`core/hardware/transport.py` 管收发，`core/hardware/virtual.py` 校验连接、代次、命令有效期和当下的裁判权限，再将关节目标交给 `RobotPlant.apply_command()`。TCP 写成功、主机采纳和物理应用是三个不同事件；保持姿势不等于主动平衡。

**3. 推进共享场景**

`_integrate_world()` 调用 `core/backends/mujoco/scene.py` 的 `MujocoScene.step()`。多个 `MujocoPlant` 共用一组 `MjModel` / `MjData`；每个子步重算 PD 与限幅，再推进整个世界一次。原生批量 PD 使用各机的执行器映射，无法用于当前子步时回到逐台计算控制量。球滚动阻力同样按子步更新；摆球与重置清除旧阻力。

**4. 采集新状态**

子步回调更新 `core/backends/mujoco/touch.py` 的 `TouchTracker`，并进入 `VirtualHardware.after_step()` 的采样计划。关节、本体、几何观测和 RGB-D 有各自的采样时机；传感器发布与仿真积分的完成是不同的边界。

**5. 提交裁判证据，推进比赛状态**

`MatchHost` 在每个物理子步把积分前后的球位交给 `AutoReferee.update()`，保留本周期第一次整球越线和当时的触球证据。`core/arena/runner.py` 的 `finish_frame()` 先通过 `MatchHost._resolve_crossing()` 判定，再推进时钟。即使越线发生在截止点前的最后一个子步，GC 也先收到裁决，随后才结束半场。

自动和人工入口共用 `server/restart_law.py` 的 `RestartEvidence`。自动入口由 `MatchEngine` / `AutomaticGC` 提交操作，人工入口由 `integrations/official_gc.py` 的 `OfficialGameControllerBridge` 提交，`OfficialMatchMirror` 映射结果。两条路径通向 `core/arena/gc_client.py` 的 `ControllerProcess` 和 `gc/src/main.rs`。证据不足时按[复核策略](AUTOMATIC_REFEREE.md)处理；`TickReport.referee_call` 只表示已执行的裁决。

**6. 留下可检查的结果**

`core/arena/recording.py` 写帧与事件；`MatchHost._publish_match()` 发布观战与检查快照。`server/match_control.py` 封存执行结果和产物信息。记录、执行状态和 HTTP 快照面向不同用途，不应互相替代。

判罚覆盖和操作见[裁判指南](zh/referee.md)。仿真时间、GC 比赛时间、报文发送和真实到达时间不可互换；在主机暂停物理期间，部分网络收发仍可继续。本机调试时钟由 `server/debug_clock.py` 驱动同一主机的物理和裁判边界，外部控制程序仍按自己的进程时钟执行。

## 安装身体数据包

[Workshop 身体包](ROBOT_BODIES.md)提供 `robot.yaml`、MJCF、网格、标定以及可选的外观和电机包络。`efc_arena/core/robot/assets/package.py` 从项目、共享与 Arena 本地资产库发现包，按该顺序解析机体键并校验安装收据与文件；默认 T2 比赛也需要安装所用的身体包。

`CompiledMatch` 将全场阵容编译为共享场景；`efc_arena/core/hardware/descriptor.py` 的 `describe_hardware()` 以编译结果生成逐席描述。不同席位可有不同的关节数、传感器标定和限幅，混合比赛用 [v3 阵容](zh/match.md)。内部 `RobotPlant.apply_command(JointTarget)` 使用 `profile.actuator_names` 的顺序；网络客户端应从本席描述与当前 `state.joint_names` 取得该顺序。新的机型从数据包接入，技能、运控和权重随控制应用交付。

## 传感器与可选软件运控

几何观测与图像是独立的感知路径。默认 `geometric` 提供本席自位姿和经视域、遮挡筛选的检测，可以叠加 RGB-D。`vision` 只提供本体状态和 RGB-D，主机不生成逐席几何观测。授权观战使用 `efc_arena/server/spectator.py` 生成的全场快照，不属于参赛输入。

相机到期时，`efc_arena/core/hardware/rgbd.py` 的 `SharedRgbdRenderer.capture_batch()` 只复制采样时的场景与相机位姿，物理线程不等待 GPU。`efc_arena/server/rgbd.py` 启动主机私有的 Chrome 或 Chromium，用 `efc_arena/web/ui/rgbd.js` 的 Three.js 渲染器绘制标定视口。当前实现组合图集、异步读回并限制在途批次；拥塞时仅保留各相机最新待处理样本。交付时按原相机、连接、代次和采样信息校验，重连后不交付上个连接的帧；客户端应按采样戳对齐本体和图像。

全场姿态通过进程私有管道送入渲染器；绑定在回环地址的临时 HTTP 通道凭本次渲染器的随机凭据提供资源和接收图像上传，不提供相机读取或比赛状态查询。它与 `efc_arena/server/console.py` 提供的观战与裁判 HTTP 分开；关闭观众页面不会停止主机相机，观战画面正常也不能证明球员收到了图像。

## 对外契约、Python 扩展与内部接口

| 接入面 | 归属与边界 |
| --- | --- |
| 对外：执行比赛 | 启动方用 `launcher/match.py` 的 `validate`、`describe` 和 `run`，读取执行状态与结果。Studio 和 League 整机赛经此路径；直接管理主机子进程时才需要本机 Match 控制套接字。见[比赛配置](zh/match.md)和 [Robot 与 Match 契约](zh/contracts.md)。 |
| 对外：控制与观察 | 外部程序按[虚拟硬件契约](zh/hardware.md)收本席传感器、发关节目标，通过独立 UDP 接收 GC 报文。可用 Studio SDK 的 `efc.hardware` 连接并用 `efc.skills` 在应用侧执行技能。观众使用[只读观战接口](zh/api.md)；全场检查、手动裁判与可选的本机调试按运行模式另行授权。 |
| Python：进程内装配 | `efc_arena/core/contracts/` 提供 `RobotPlant`、`JointTarget`、`RobotObservation` 等类型；`RobotAsset` 可在 Python 中描述模型与技能工厂。后端通过 `SensorRegistry` 供给能力，`SkillSpec.required_sensors` 声明依赖，与虚拟硬件采样频率分开。League 开发赛以 `DevelopmentMatch(MatchHost)` 装配本地控制器，使用 `_bind_robots()`、`_before_tick()`、`_after_tick()` 等钩子；改动时应联动检查 League。这条路径绕过部分整机赛的网络与进程边界。 |
| Python：共享类型与编码 | `efc_arena/core/contracts/`、`efc_arena/integrations/` 及 GC 报文解析也被外部 Python 模块直接引用。改类型、坐标或编码时检查实际消费者，例如 Studio 的 Arena 适配器、Starter Team 和 Human Player。共享的 `SkillCommand` 不表示硬件 TCP 接受技能名称。 |
| 内部实现 | 浏览器私有渲染通道、GC 子进程请求格式、主机回调及页面专用 HTTP 路由随直接调用方演进。观战、调试和标准启动器明确记录的契约应从对应指南接入。新增战术、真人输入、技能或运动策略由应用实现，标准硬件主机无需加载这些插件。 |

## 记录与验证

[比赛录制与回放](MATCH_RECORDING.md)区分状态、物理帧、事件和结果。`efc_arena/core/arena/replay.py` 中的 `load_bundle()` / `apply_frame()` 可读取并应用已录制的帧；从记录帧重跑是一场新比赛，只恢复可重建的物理状态，不能接续球队记忆或原 GC 执行。[调试遥测](DEBUG_TELEMETRY.md)是外部应用附加的说明，不参与控制，也不能替代物理和裁判记录。

按[贡献指南](https://github.com/embodied-fc/arena/blob/HEAD/CONTRIBUTING.md)安装开发依赖、激活虚拟环境后，运行 `./tests/test_core.sh --public -q` 做公开回归。改动以下边界时，优先验证表中的可观察结果；路径均相对于仓库根目录。

| 改动 | 对应验证及应保持的行为 |
| --- | --- |
| 身体、场地或执行器 | `tests/core/test_body_discovery.py`、`tests/core/test_mixed_hardware.py`、`tests/core/test_custom_pitch.py`：安装包能编译，混合机体各席关节不串线，物理、感知、裁判与界面读取一致的场地尺寸。 |
| 逐席接入与执行生命周期 | `tests/core/test_hardware_mtls.py`、`tests/core/test_virtual_hardware.py`、`tests/launcher/test_match_runner.py`：错席或缺身份被拒绝，旧命令失效，缺席不启动，齐备后只启动一次。另用 Studio 或 League 的真实调用方检查停止、重新连接和结果封存。 |
| 物理与执裁顺序 | `tests/core/test_engine_gc.py`、`tests/core/test_official_gc.py`、`tests/core/test_playtest_clock.py`：准确处理半场截止前后的越线、处罚和动作权限，GC 故障时停止放行，调试推进与常规推进保持相同边界。 |
| 相机、观战和检查权限 | `tests/core/test_shared_rgbd.py`、`tests/core/test_rgbd_channel.py`、`tests/core/test_hardware_match_view.py`：复查异步采样、帧归属和权限。验证真实相机时设置 `T2_TEST_RGBD=1` 并准备主机 Chromium；观战或队员侧的成功不能代替另一侧验证。 |
| 调试、录制和装配依赖 | `tests/core/test_playtest_replay.py`、`tests/core/test_recording.py`、`tests/launcher/test_layer_boundaries.py`：验证重跑的布局检查、录制可读和标准主机不依赖控制应用；改进程内钩子时另跑安装了 League 的开发赛。 |
