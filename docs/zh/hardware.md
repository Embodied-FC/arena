# 虚拟硬件与机器人接入

Arena 提供共享球场的物理、传感器、电机、裁判和记录。机器人程序负责决策与运控：读自己席位的状态和检测，输出这一刻的关节目标。接入时先跑通单席位收发，再联调比赛配置中的全部席位。单席位收发成功只证明协议接通，不能证明机器人会平衡，也不能让正式比赛开球。

| 目标 | 入口 | 机器人控制 |
| --- | --- | --- |
| 验证主机与逐席收发 | [用两台测试机体验证主机](quickstart.md) | 按文档启动两个测试控制器 |
| 接入运控或厂商适配器 | [逐席 TCP 接线](#tcp-seat-probe)和[协议参考](#seat-protocol) | 每个客户端绑定一个席位 |
| 接入 ROS 2 应用 | [Arena ROS 2 驱动](#ros-driver) | 每席运行一个驱动，应用通过本席 ROS 2 话题收发 |
| 做机型、传感器或运控实验 | 下文的 Python 场景示例、[本机调试](match.md#local-debug)或 Studio F5 | 用自己的外部控制器；选择 Studio F5 时由 Studio 启动 |

```mermaid
flowchart LR
    Arena["Arena：共享 MuJoCo 球场"] -->|本席传感器与仿真时钟| App["外部程序：决策、运控、厂商或 ROS 适配"]
    App -->|每席 TCP：关节目标| Arena
    Arena -->|物理事件与步进| GC["官方 GameController"]
    GC -->|裁判状态| Arena
    GC -->|UDP 3838| App
    Arena -->|独立的主机视图| Host["裁判、观战与回放"]
```

## 启动与连接

先按[比赛主机指南](../HARDWARE_HOST.md)准备 Arena 环境并安装本场身体包，再[运行比赛](match.md)。硬件主机无需 Studio SDK、模型推理包或 ROS；机器人程序由启动方单独部署。

等待本次运行的 `match/hardware_endpoints.json` 出现。它是以 `robot_id` 为键的 JSON 对象，每个条目描述一台机器人：

| 字段 | 用途 |
| --- | --- |
| `host`、`port` | 本席 TCP 地址。默认在 `127.0.0.1` 监听动态端口，可用 [`--hardware-bind`](match.md#network)改变监听地址。 |
| `transport` | `"mtls"` 表示需要本场本席证书。旧版配置未启用身份目录时无此字段，使用可信网络里的明文 TCP。 |
| `team`、`team_number`、`player` | 场地侧（蓝 1、红 2）、官方裁判队号（蓝 117、红 118）和球衣号。 |
| `body_id`、`joint_names` | v3 的顶层字段，标识本席机体和关节顺序；所有现行版本也可从 `hardware` 获取。 |
| `rgbd`、`motor_envelope`、`actuator_contract`、`actuator_curve`、`referee_balance` | 本席传感器和电机配置。仅启用裁判平衡时出现 `referee_balance: true`。 |
| `hardware` | [逐席硬件描述](#seat-descriptor)，包括编译后的关节、设备、采样率和输入契约。 |

同一时刻每席只接一个客户端。v2 和 v3 强制 mTLS，签发见[席位授权](match.md#seat-identity)。向每个程序只交付本席的条目和凭据；`view.json`、`spectator.json` 和调试凭据由主机单独保管。

端点公布表示可接入。开赛还需要配置中的全部席位连接、主机提供所需的传感器输出、控制器持续发送有效关节指令。标准入口用 `seats[].connected` 和 `seats[].ready` 分开显示两项状态，`match/match_status.json` 的 `blockers` 指出未就绪的席位。直接托管低层主机时，也可能在全部就绪后等待 [Worker 启动](contracts.md#match-control)。

<a id="tcp-seat-probe"></a>

### 用 Python 验证逐席接线

仓库附带[可直接运行的 `seat_probe.py`](examples/seat_probe.py)，只依赖 Python 3.11+ 和 `msgpack`，主机环境已包含。探针接收本席状态，并按在线关节顺序回发姿态测试指令；它持续运行到主机关闭连接或按 Ctrl+C。它能检查收发和命令格式，不能代替机器人平衡、行走或正式比赛的控制器，也不接收 GC UDP。只在测试比赛中使用：若每席都就绪，自动模式会开始比赛。

在 Arena 根目录启动 [v3 示例](match.md#mixed-bodies)并等到端点清单出现，再从另一个终端连接未被使用的 `blue_1`。验证其他席位时，需同时替换席位名和其证书目录：

```bash
.venv/bin/python docs/zh/examples/seat_probe.py runs/four-bodies/match/hardware_endpoints.json blue_1 \
  --identity .mixed-identities/clients/blue_1
```

在外部机器运行时，只需一份包含本席条目的 JSON（保留 `{"blue_1": {...}}` 的外层对象）和该席的三个 PEM 文件。`--identity` 指向包含这三个文件的目录。TLS 在 TCP 地址上校验服务端名 `arena.local`，无需配置 DNS。旧 v1 无身份目录的可信网络测试可以省略 `--identity`；探针不会将声明为 `mtls` 的端点降级为明文。

探针打印 `warmup=True` 代表收到预热状态并写出了第一条指令。是否通过开赛检查以主机的 `ready` 为准，`warmup=False` 代表进入正常仿真。正式控制器应消化所需的 `observation` 和 `camera` 输出，并按[状态时钟和指令有效期](#command-lifetime)持续计算关节目标。Studio 受管席位可使用 [Studio SDK](https://github.com/Embodied-FC/studio/blob/HEAD/docs/sdk/hardware.md) 的 `efc.hardware.environment_seat()` 和 `efc.hardware.connect()` 读取部署信息并接入。

<a id="seat-descriptor"></a>

### 逐席硬件描述

本次执行的端点条目 `hardware` 提供硬件描述（`schema_version: 1`），便于控制程序在连接前选择设备和分配数据缓冲。描述以 `robot_id` 标识席位，以 `body_id` 标识实际编译的机体。旧端点清单可能不带该字段；未获描述时，关节顺序仍以连接收到的 `state.joint_names` 为准。

开赛前可从 Arena 根目录运行 `.venv/bin/python launcher/match.py describe mixed.yaml`，把 `mixed.yaml` 换成本场配置路径。该命令用本场阵容编译物理模型，输出以 `robot_id` 为键的描述 JSON，无需连接机器人或启动裁判。

| 字段 | 内容 |
| --- | --- |
| `timing` | `physics_hz` 为编译场景的积分步频，`control_hz` 为读取并应用新关节目标的比赛循环频率，`state_hz` 为状态流的配置采样率，三者以仿真时间计。 |
| `topics` | ROS 2 驱动的逐席话题表。每项包含 `type`、`direction`（从驱动看）、`frequency_hz` 和 `qos`，随该席实际启用的传感器生成。选装驱动由身体包声明话题，默认驱动使用 EFC 接口。 |
| `driver`（可选） | 本席 [身体包](../ROBOT_BODIES.md#optional-ros-driver)声明的 ROS 包 `package`、`executable` 和 `sha256`。摘要取 `robot.yaml` 的原始字节，对应清单及其中固定的文件。省略时采用默认 EFC 驱动。 |
| `joints` | 顺序与 `state.joint_names` 及所有关节命令向量一致。各项有 `name`、`type`（`hinge` 或 `slide`）、`unit`（`rad` 或 `m`）、`position_limits`、`effort_limits` 和 `default_position` / `default_kp` / `default_kd`。 |
| `sensors.imu` | `frame` 为机体定义的 IMU 站点名，`outputs` 列出 `state` 中的 IMU 字段，`frequency_hz` 与 `state` 同步。 |
| `sensors.head_camera` | `frame: "optical"`、`width`、`height`、`intrinsics: [fx, fy, cx, cy]`，以及与 `state.head` 同序的 `joint_names`。`outputs` 仅列出启用的输出。 |
| `actuation` | `modes: ["joint_pd"]`，`mode_codes.joint_pd` 为线上 `mode` 值，`cmd_type` 为线上命令类型。`command_fields` 列出所有关节向量字段，`command_constants.weight` 是要求的固定权重。`referee_balance_fields`、`motor_envelope` 只在相应机制启用时出现。 |

`position_limits`、`effort_limits` 均为 `[下限, 上限]`，无位置限幅时 `position_limits` 为 `null`。旋转关节的力矩用 N·m，滑动关节的力用 N；增益与对应关节的单位匹配。力限描述编译模型的静态限幅，动态包络可以进一步收紧可用力。默认姿态和增益来自机体配置。

`head_camera.outputs` 的 `observation` 对应 `observation` 帧；启用 RGB-D 后才另有 `rgb8`、`depth_f32`，共享 `camera` 帧里的 `rgb`（RGB8）和 `depth`（以米计的光轴深度，小端 float32）字段。`output_rates` 按输出名记录 `wire_type`、`frequency_hz` 与 `clock`；RGB-D 另有 `wire_field`。相机顶层的 `frequency_hz` 与 `clock` 指几何观测；视觉赛制只启用 RGB-D 时则指 RGB-D。没有启用任一输出时省略 `head_camera`。采样时钟以 `simulation` 或 `wall` 标明，描述的是采样计划，实际帧速率受物理步进、实时系数及输出背压影响；预热时物理冻结，以墙钟发出预热状态。用帧内时间戳关联数据。

<a id="gc-network"></a>

## 裁判、队网与 ROS

裁判包是官方 `RGme` v20，通过 UDP 3838 下发；机器人自己的 TCP 不转发裁判或队报。默认向 `127.0.0.1` 单播，跨网络按[比赛配置](match.md)使用 `--gc-target` 或 `--gc-routes`。本机多个程序也可由外部部署方接收再分发。

如需要接收官方 v4 `RGrt` 回报，使用 `--gc-team-interface TEAM_ID=IP` 指定 GC 所在网络的本地 IPv4 接口；端口为 UDP 3939。该配置还让 GC 在 `239.0.0.1:10000+队号` 统计队报，队友数据仍由队内网络传输。队号应使用 `team_number`，而非场地侧编号。并行比赛或多容器联调时隔离网络；各机器人地址和 GC 接口按实际部署配置。

常规预设自动推进开球和比赛。需要明确由裁判执裁时，按[裁判台操作指南](referee.md)启动手动模式，使用 `view.json` 中的 `official_gc_url` 打开私有 `/gc/`；手动模式默认有两个半场。这两条路径都使用官方 GC，常规预设不会为本场提供手动 `/gc/`。

<a id="ros-driver"></a>

使用 ROS 2 的球队可直接在机器人应用所在主机[部署和启动驱动](https://github.com/embodied-fc/arena/blob/HEAD/ros/README.md)。默认 EFC 驱动发布 `/low_state`、`/imu`、`/clock` 和启用的观测，接收应用发布的 `/low_cmd`。身体包声明选装驱动时，部署方审查、构建并授权该驱动；应用依据本次 `hardware.topics` 接入。Arena 主机只验证、读取身体数据并发布席位描述，无需安装 ROS 或运行驱动。

每台驱动用本席证书直接连接 Arena。为每个席位设置独立的 DDS 域；mTLS 只用于 Arena 到驱动的逐席 TCP 链路。裁判 UDP 和队报仍由应用或部署方另外接入。

驱动将状态的 `stamp_ns` 发布到 `/clock`；预热物理时间和 GC 比赛计时见[时钟与命令有效期](#command-lifetime)。连接仿真前先停止同域的真机驱动，切回真机前先停止 Arena 驱动，并核对话题、关节、坐标系、时钟和命令契约。Studio F5 同样走逐席硬件连接；场景单步使用独立的本机调试接口，不能据此推断正式比赛的墙钟时序。

<a id="seat-protocol"></a>

## 席位协议参考

TCP 每帧为 4 字节大端无符号长度（长度不含头）接 MessagePack map，字段名为字符串。TCP 是字节流，要读满长度头和消息体；一次 `recv` 可能只读到半帧，也可能拿到多帧。Arena 发送 `version: 1`，接收的 `cmd` 只接受版本 1，省略版本时按 1 处理。

**客户端发给主机**的命令消息体上限按席位计算：`max(8192, 512 + 63 × 关节数)` 字节。主机发给客户端的 RGB-D 可能更大。客户端应单独设置主机入站帧上限，并考虑相机分辨率和像素格式；上面的探针用 16 MiB。`state`、`observation` 与 `camera` 独立到达；背压时尚未发送的同类帧可被更新帧替换。用样本时间和代数关联数据，不能把接收序号当成物理步数。

| 类型与方向 | 帧字段与用途 |
| --- | --- |
| `state` → 客户端 | `stamp_ns`、`sim_time_ns`、`generation`、`warmup`；`joint_names` 与等长的 `q`、`dq`、`ddq`、`tau_est`；`head`（按机型配置；T2 为 `[yaw,pitch]`），`rpy`、`quaternion`、`gyro`、`acc`；裁判平衡模式另带 `permission_epoch`、`restricted`。端点启用退场或起身跟踪时，适用阶段的 `state` 会附带 `removal_epoch`，可选附带 `recovery_attempts`。 |
| `observation` → 客户端，限几何赛制 | `stamp_ns`、`sim_time_ns`、`generation`、`width`、`height`、`k`、`max_range_m`、`camera_pos_footprint`、`camera_quat_footprint`、`blue_defends`、`self_pose`、`objects`、`lines_robot`、`lines_uv`、`corners_robot`。 |
| `camera` → 客户端，可选 | `stamp_ns`、`sim_time_ns`、`generation`、`width`、`height`、`k`、`camera_pos_robot`、`camera_quat_robot`、`nominal_base_height`。`rgb` 为 `H×W×3` RGB8，`depth` 为 `H×W` 小端 float32（米），按行紧密排列，MessagePack binary。 |
| `cmd` → Arena | `valid: true`、`cmd_type: 1`、当前 `generation`、与 `state.joint_names` 等长的七组向量 `q`、`dq`、`tau`、`kp`、`kd`、`mode`、`weight`。裁判平衡模式还需要下文的三个标签。显式空闲可发 `{"type":"cmd","version":1,"valid":false}`。 |
| `request_removal` → Arena | 球员起身失败时，可用自己的席位连接申请退场。只接受 `type`、`version: 1`、`generation`、`removal_epoch`、`source_stamp_ns` 这五项，后三个值从当前连接的最新 `state` 取得。 |


### 坐标系、单位与可见性

- 旋转关节的 `q` / `dq` / `ddq` 分别是 rad、rad/s、rad/s²；`tau_est` 和 `tau` 是 N·m。`kp` 是 N·m/rad，`kd` 是 N·m/(rad/s)。电机向量逐项对应本席 `state.joint_names`。混合阵容中每席的关节数量和顺序可以不同；T1 和 T2 的同名机型也可能有不同版本。T2 的部分步态策略只有 23 路输出，需要由运控按整机 31 路电机补齐后再发。
- `rpy` 为 roll、pitch、yaw（rad），姿态四元数为 `[w,x,y,z]`；IMU 使用机型配置的传感器坐标轴（默认 T2 身体包与本体轴重合），`gyro` 为 rad/s，`acc` 为 MuJoCo IMU 加速度计读数（m/s²）。姿态 yaw 在本代首个姿态样本建立参考，重摆位后重建；几何赛制下比赛航向可读 `self_pose`，不要拿 IMU yaw 做队内绝对航向。
- `self_pose=[x,y,yaw]` 以米和弧度表示本席根位姿，本方始终向 +X 进攻。按该帧采样时的 `blue_defends`（`left` 或 `right`）判断：防守左端的球队保留世界场地坐标，防守右端的球队把场地绕原点转 180°，即 `[-x,-y,wrap(yaw+π)]`。换边后两队同时改变方向。这一转换只作用于自位姿，不能再旋转视觉消息里的本体局部坐标。
- `objects` 每项有 `label`、`confidence`、`uv`、`box`、`position_robot`、`position_cam`。`position_robot` 使用地面对齐的 footprint，原点是机器人根在地面上的投影，X 前、Y 左、Z 上。`position_cam` 是光学坐标，X 右、Y 下、Z 前。二者单位为米。`camera_pos_footprint` 和 `camera_quat_footprint` 将光学坐标变换到 footprint；RGB-D 帧的 `camera_pos_robot` 和 `camera_quat_robot` 则将光学坐标变换到机器人根刚体，随身体俯仰和横滚变化的两个坐标系不能混用。
- `uv=[u,v]` 用像素，原点左上；`box=[xmin,ymin,xmax,ymax]` 是裁剪到图像内的像素边界。`k=[fx,0,cx,0,fy,cy,0,0,1]` 按行展开。`lines_robot` 每四值是一条线段的 `[x0,y0,x1,y1]`（footprint 米），`lines_uv` 是同段 `[u0,v0,u1,v1]`（像素），`corners_robot` 平铺视锥在地面上的 `x,y` 边界点，可能为空。
- 默认的几何检测来自相机视场、距离和射线遮挡检查，能看见 `Ball`、队友 `Person`、`Opponent` 与已配置的 `Goalpost`、`PenaltyPoint`、部分场地线。没看到球时 `objects` 没有 `Ball`，不要回填全场球坐标。几何检测和 `self_pose` 来自模拟状态；默认配置能考查用这些传感器做决策和控制，不能用来验收真机视觉或自主定位。单独启用 `--rgbd` 只增加图像。选择 `perception: vision`（低层主机使用 `--perception vision --rgbd`）才会关闭整个 `observation` 输出，包括 `self_pose`。

<a id="command-lifetime"></a>

### 时钟与命令有效期

默认 T2 比赛在 1 ms 物理步长上运行，20 ms 一个控制周期：周期开始读入席位命令并更新关节目标，PD 在每个物理子步重算，传感器按子步中的采样计划发布。实际控制周期可查 `match.json` 的 `control_step_ns`；换场景不要用这个默认值推断积分步长。比赛主机的 `state` 默认 100 Hz，`observation` 默认 15 Hz，分别可用 `--state-hz`、`--observation-hz` 配置。

开启 RGB-D 后，默认每席 0.3 Hz（最低 0.25 Hz），用于联调接线。比赛主机按墙钟同步请求各席图像，同一物理步到期的相机共用一份场景快照；几何检测仍按仿真时钟错峰。每席图像保留采样时的仿真戳，实际到达时间可以不同。渲染繁忙时，每席只保留最新的待处理样本。每帧像素占 `宽 × 高 × 7` 字节，设置高频率时应同时检查客户端实收间隔、图像延迟和比赛实时倍率。

`sim_time_ns` 是物理时间。`stamp_ns = 1_000_000_000 + warmup_offset_ns + sim_time_ns`，供桥映射到 ROS `/clock`。预热时物理不动，`state.warmup=true`，但 ROS 时钟前进以便启动；开球后预热偏移固定。裁判比赛计时单独维护。跨 `generation` 丢弃旧命令和传感器缓存；观察帧应与已知的同代 `state` 匹配。断线重连后重新用新的状态产生命令，不恢复旧目标。

`mode` 每项发送 1，`weight` 每项发送 1.0。所有向量须为有限数值、每项绝对值不超过 `1e5`，`kp`、`kd` 非负。主机将 `q` 裁到该关节设定的位置范围；每个物理子步按 `kp × (q目标 − q实测) + kd × (dq目标 − dq实测) + tau前馈` 计算力矩，再施加 MJCF 的静态限制和机型配置的动态扭矩包络（若启用）。没有有效指令时（空闲、断线、超时等），主机用当前关节角作为姿态保持目标，不等同于主动站立或起身。

T2 预设默认启用 `t2-torque-speed-pd-v1`。T2 身体包的 `motor_envelope` 按串联关节给出曲线，速度超过拐点后可用力矩随转速绝对值下降，在速度上限降为零。实际力矩同时受 MJCF 静态范围约束。运行的 `match.json` 与端点清单用 `actuator_curve` 和 `actuator_contract` 记录这两者的配置，禁用动态包络时值为 `null`。

ROS 驱动发送的命令始终带 `source_stamp_ns=state.stamp_ns`。主机从该状态进入发送队列时起算 200 ms，源状态戳须严格递增。未知、过期或重复的来源不能刷新期限，计算和往返传输延迟都占用这段时间。正常比赛与预热使用墙钟；`command_clock: simulation` 的调试席位在预热结束后按仿真时间计时。仅当裁判平衡关闭、原生 TCP 客户端没有提供源状态戳时，主机才从收到命令时起算 200 ms。

裁判平衡模式要求启用机体已声明的动态扭矩包络；未声明包络的机体仍可参加，适用 MJCF 的静态限幅。此时所有有效命令都必须携带源状态戳，并从同一个 `state` 原样复制 `generation`、`permission_epoch`、`restricted`。裁判改变权限或身体重置可使旧命令立即失效。`restricted=true` 时外部运控只应产出原地平衡目标，主机审计根位姿漂移。发送成功只代表写入 TCP；确认命令生效要看主机接收、应用和保持计数。

<a id="recovery-report"></a>

### 球员主动申请退场

在外部控制器确认起身失败后，同一条 TCP 连接可发送以下帧。没有 `removal_epoch` 时不发；它会随连接、身体重置和比赛代数变化。主机只接受同连接发出的、未满 200 ms（墙钟）的状态戳，每席最多每 500 ms 提交一次申请，忽略重复或过期的请求。请求不替代关节指令，也不能指定球员或摆位。裁判仍根据仿真中本席实际的倒地状态判定是否退场；没有单独的 TCP 回执，通过 UDP 裁判包中的本席处罚状态确认裁决，主机可在 `physical_events.jsonl` 中查阅对应记录。

```python
if recovery_failed and "removal_epoch" in state:
    body = msgpack.packb({
        "type": "request_removal", "version": 1,
        "generation": state["generation"],
        "removal_epoch": state["removal_epoch"],
        "source_stamp_ns": state["stamp_ns"],
    }, use_bin_type=True)
    peer.sendall(HEADER.pack(len(body)) + body)
```

**起身进度与退场申请是两种消息。** 仅当状态包含 `recovery_attempts: true` 时，正在执行起身或验证站稳的控制器可发送 `type: "get_up_progress"`。沿用上例的 `version`、`generation`、`removal_epoch`、`source_stamp_ns`，另带正整数 `attempt_seq`（uint64），同一次尝试保持序号不变，续报时引用新状态。排队等候、取消或执行结束时不要继续报告。进度消息不会主动申请退场，也不替代电机指令。

<a id="custom-robot"></a>

## 接入新机型

`VirtualHardware` 按每席的 `RobotProfile` 绑定。[v3 混合阵容](match.md#mixed-bodies)允许已安装的 Workshop 身体共用一块球场。制作机体请用 [`robot.yaml` 身体包](../ROBOT_BODIES.md)。

支持 TCP 的模型需要 `RobotProfile.imu_site_name`、相机标定及对应挂载刚体；Plant 还绑定模型中的 `position`、`orientation`、`linear-velocity` 和 `angular-velocity` 传感器。`configure_virtual_hardware` 按配置添加仿真的相机和加速度计。串联关节目标按 `actuator_names` 排列；并联传动或厂商专用报文由外部适配器转换。身体包可声明按关节顺序配置的 `motor_envelope` 动态限幅。

以下是在 Arena 根目录可运行的单机型 T1 物理场景示例，需先安装 `booster-t1/1.0.0` 身体包并按[资产库优先级](../ROBOT_BODIES.md)配置搜索路径。它只创建虚拟端点并推进一个物理步，不启动比赛或 ROS。若需要用外部控制器验证持续收发，把步进部分放进循环，给端点发送和接收留出墙钟时间。

```python
from contextlib import closing
from pathlib import Path

from efc_arena.core.robot.assets import discover
from efc_arena.core.backends.mujoco import MujocoScene
from efc_arena.core.hardware import GeometricObserver
from efc_arena.core.hardware.virtual import VirtualHardware, configure_virtual_hardware

asset = discover(Path.cwd()).get("booster-t1/1.0.0")
scene = MujocoScene(timestep=0.002, configure_robot_spec=configure_virtual_hardware)
robot_id = "blue_1"
scene.add_robot(asset, robot_id=robot_id, team_id=1)
scene.add_ball(position=(2.0, 0.0, 0.11))
scene.build()

with closing(VirtualHardware(
    scene.plant(robot_id), team_id=scene.team_of(robot_id),
    observer=GeometricObserver(scene, robot_id), sensor_data=scene.forwarded_sensor_data,
)) as seat:
    seat.before_step()
    scene.step()
    with scene.sensor_batch():
        seat.after_step()
    print(seat.address, scene.plant(robot_id).dof_count)
```

多机时，每个控制步先对所有端点调用 `before_step()`，再统一推进场景；在同一个 `scene.sensor_batch()` 内采样各席的 `after_step()`，退出时关闭所有端点。自建混合场景可传入场地 `base_xml` 和积分步长；身体包不提供地面或比赛求解器设置。开启 RGB-D 时，全场共用一个 Three.js 渲染器，每台相机独立使用本席分辨率和内参。自行装配时用 `with scene.sensor_batch(), renderer.capture_batch():` 包住同一次采样的所有席位，在这个作用域内不要推进物理或修改姿态。完整用法见 `benchmarks/virtual_hardware.py`，不同关节数的机体收发测试见 `tests/core/test_mixed_hardware.py`。

## 验证与排查

从 Arena 根目录执行；已装硬件依赖后还需要 `pytest`：

```bash
.venv/bin/python -m pytest -q tests/core/test_virtual_hardware.py \
  tests/core/test_mixed_hardware.py tests/core/test_geometric_hardware.py \
  tests/core/test_async_transport.py tests/core/test_hardware_mtls.py \
  tests/core/test_shared_rgbd.py tests/launcher/test_seat_identity.py \
  tests/launcher/test_archived_hardware_match.py tests/launcher/test_mixed_hardware_match.py
```

| 检查 | 通过证据 |
| --- | --- |
| 席位收发 | `test_virtual_hardware.py` 用真 MuJoCo 和本机 TCP 验证状态、关节目标、超时、重置和裁判权限。 |
| 感知与队内坐标 | `test_geometric_hardware.py` 和硬件席位测试覆盖视场、遮挡、局部坐标、自位姿。默认无 RGB-D 不会打开机器人图像渲染。 |
| 比赛主机 | `test_archived_hardware_match.py` 用十个 mTLS 客户端验证整场启动、赛果和回放。`test_mixed_hardware_match.py` 验证不同机体同时接入、缺一席有效指令时仿真与比赛钟均不走、全部就绪后只开球一次。 |
| RGB-D | `T2_TEST_RGBD=1` 启用 `test_shared_rgbd.py` 中的真实相机渲染检查。需要主机可用的 Chrome 或 Chromium；可用 `EFC_RGBD_CHROME` 指定可执行文件。 |
| ROS 联调与正式比赛 | 先在对应机器人进程中确认本体状态、几何检测、运控输出和官方裁判包都可用，再连接配置的全部席位完成联调。核对 `match.json`、`physical_events.jsonl` 中状态／几何观测／控制计数及超时原因，并核对比赛阶段、末帧和比分。 |

本机开发可用低层主机的 `--debug-telemetry` 显式开启[调试遥测](../DEBUG_TELEMETRY.md)，由每席独立上报策略或感知数据。它不能与手动裁判台同时开启，也不作为比赛控制或普通回放输入。

若能看见场地但球员没动，先区分未开球、裁判限制、控制器未发有效命令和已经进入保持。检查 `watchdog_hold_steps`、`transport.frame_errors`、`hold_steps_by_reason` 与 `stale_command_count`；如遇 `stale_permission` 或 `stale_source`，重新用当前状态生成目标。若仅图像过期，先关闭 RGB-D 复测，确认本体与几何流能独立正常运行。低延迟或跨主机结果应另核对实时系数、接收间隔和超时比例，见[比赛诊断](../MATCH_DIAGNOSTICS.md)。
