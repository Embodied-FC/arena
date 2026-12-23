# 虚拟硬件与机器人接入

Arena 提供共享球场的物理、传感器、电机、裁判和记录。机器人程序负责决策与运控：读自己席位的状态和检测，输出这一刻的关节目标。接入时先跑通单席位收发，再跑十席联调。单席位收发成功只证明协议接通，不能证明机器人会平衡，也不能让正式比赛开球。

| 目标 | 入口 | 控制在哪里运行 |
| --- | --- | --- |
| 用现成 T2 应用跑正式 5v5 | `scripts/start_match.sh` → `hardware_endpoints.json` → EFC Studio / Fleet | 每个席位的外部机器人应用 |
| 写自己的 T2 运控或机器人桥 | 直接读写本页的席位 TCP 协议 | 外部客户端 |
| 在 Workbench 本机调试软件技能 | `scripts/start_core.sh --robot <profile-key> --no-record` | Arena 进程内的机型插件；T2 另装 `t2-motion` |
| 接真实机器人 | `RealPlant` + 具体的 `RobotTransport` | 真机固件与机器人程序；仓内仅验证了回环 |

旧独立 HTTP / WebSocket Pilot SDK 和旧 ROS 桥不再是 Arena 机器人接入口。浏览器球员用 Workbench 的会话、命令队列和回执，供交互使用。EFC Studio 的图与 SDK 用来开发、构建和部署机器人程序；它的 RoboVerse v2 联调入口与席位 TCP 消息的 `version: 1` 是两层版本号。

```mermaid
flowchart LR
    Arena["Arena：共享 MuJoCo 球场"] -->|本席传感器与裁判封包| TCP["每席独立 TCP"]
    TCP --> App["机器人应用：桥接、决策与运控"]
    App -->|31 路 serial LowCmd| TCP
    TCP -->|PD 和力矩限制| Arena
    Arena --> Host["主机：裁判、观战与回放"]
    Studio["EFC Studio / Fleet"] -->|部署并绑定席位| App
```

## 启动主机，接入 T2 应用

在包含实际模型和网格的 Arena 根目录准备 Python 3.11 或更高版本。已打包的主机也可按[比赛主机](../HARDWARE_HOST.md)解包运行。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements/hardware.txt
./scripts/start_match.sh --duration 90
```

等待 `Hardware listeners ready`。启动日志会给出本场的 `match/hardware_endpoints.json` 与 `fleet/` 目录。席位文件以 `blue_1` 至 `blue_5`、`red_1` 至 `red_5` 为键，含 `host`、`port`、`team`、`team_number`、`player`、`role`、`rgbd` 和执行器配置。`team` 是 Arena 内部编号（蓝 1，红 2），`team_number` 是裁判包中的队号（蓝 117，红 118）。默认监听在 `127.0.0.1` 的动态端口；每席同一时刻只接一个客户端。请用匹配的 EFC Studio / Fleet 环境选中该端点清单和机器人应用包，由部署入口处理容器到主机的地址。Arena 不载入球队策略、`t2-motion` 或 PyTorch 来代替外部控制器。

在 T2 仓库，`deploy/robot-image/` 定义仿真镜像，`deploy/robot-app/` 构建组合应用包，`deploy/fleet/` 为每席启动容器并核对就绪；`deploy/hardware-bridge/README.md` 列出了 TCP 与 ROS 2 的话题映射、QoS 和容器测试。镜像架构与应用包必须匹配。标准桥将本体状态、IMU、检测、线段、相机标定、队内坐标自位姿和 `/clock` 发给应用，裁判包交给席位本地 GameController 节点。`start_match.sh` 默认启用带力矩包络的裁判平衡模式；匹配的桥和控制器通过容器内私有 Unix 数据报通道传递电机目标，这条路径不消费普通 ROS `/low_cmd`。只替换 ROS 决策节点时，保留匹配的运控与桥接层。

主机冻结物理，直到十席都已产生所需传感器样本、持有未过期的有效关节指令，且 Fleet 的本场就绪回执通过检查。每席 ROS domain 独立；主机检查队号、球员号、端口、角色、模式和执行器契约等字段。`fleet/<席位>/readiness.json` 超过 5 秒未更新即失效。开球卡住先看 `match/physical_events.jsonl` 的 `pending_hardware`，再查对应席位的 `readiness.jsonl` 和控制器输出，不要用延长看门狗掩盖联调故障。端点未提供网络层身份认证，供可信本机／比赛网络使用。`view.json` 及 `--truth` 写出的 `spectator.json` 属于主机侧，不应随席位端点交给球员。

## 席位协议参考

TCP 每帧为 4 字节大端无符号长度（长度不含头）接 MessagePack map，字段名为字符串。TCP 是字节流，要读满长度头和消息体；一次 `recv` 可能只读到半帧，也可能拿到多帧。Arena 发送 `version: 1`，接收的 `cmd` 只接受版本 1，省略版本时按 1 处理。主机给客户端的 RGB-D 可能大于 8192 字节；8192 字节是**客户端发给主机**的消息体上限。T2 官方桥对入站帧另设 16 MiB 上限。`state`、`observation`、`camera` 与 `game_controller` 独立到达；背压时尚未发送的同类帧可被更新帧替换。用样本时间和代数关联数据，不能把接收序号当成物理步数。

| 类型与方向 | 帧字段与用途 |
| --- | --- |
| `state` → 客户端 | `stamp_ns`、`sim_time_ns`、`generation`、`warmup`；`joint_names` 与 31 值 `q`、`dq`、`ddq`、`tau_est`；`head=[yaw,pitch]`，`rpy`、`quaternion`、`gyro`、`acc`；裁判平衡模式另带 `permission_epoch`、`restricted`。 |
| `observation` → 客户端 | `stamp_ns`、`sim_time_ns`、`generation`、`width`、`height`、`k`、`max_range_m`、`camera_pos_footprint`、`camera_quat_footprint`、`self_pose`、`objects`、`lines_robot`、`lines_uv`、`corners_robot`。 |
| `camera` → 客户端，可选 | `stamp_ns`、`sim_time_ns`、`generation`、`width`、`height`、`k`、`camera_pos_robot`、`camera_quat_robot`、`nominal_base_height`。`rgb` 为 `H×W×3` RGB8，`depth` 为 `H×W` 小端 float32（米），按行紧密排列，MessagePack binary。 |
| `game_controller` → 客户端 | `data` 为原样的 198 字节 RoboCup GameController v19 封包，开头 `RGme\x13`。按比赛状态变化和墙钟周期发送；没有通用时间戳字段。 |
| `cmd` → Arena | `valid: true`、`cmd_type: 1`、当前 `generation`、七组 31 值 `q`、`dq`、`tau`、`kp`、`kd`、`mode`、`weight`。裁判平衡模式还需要下文的三个标签。显式空闲可发 `{"type":"cmd","version":1,"valid":false}`。 |

### 坐标系、单位与可见性

- 旋转关节的 `q` / `dq` / `ddq` 分别是 rad、rad/s、rad/s²；`tau_est` 和 `tau` 是 N·m。`kp` 是 N·m/rad，`kd` 是 N·m/(rad/s)。电机向量逐项对应 `state.joint_names`，其顺序定义在 `robots/t2/profile.py` 的 `T2_JOINTS`。走路策略的 23 个关节只是 31 个实体电机的子集。完整 `LowCmd` 仍须写 31 路，不可把策略向量直接发到网络。
- `rpy` 为 roll、pitch、yaw（rad），姿态四元数为 `[w,x,y,z]`；IMU 使用本体轴，`gyro` 为 rad/s，`acc` 为 MuJoCo IMU 加速度计读数（m/s²）。姿态 yaw 在本代首个姿态样本建立参考，重摆位后重建；比赛航向请读 `self_pose`，不要拿 IMU yaw 做队内绝对航向。
- `self_pose=[x,y,yaw]` 以米和弧度表示本席根位姿，蓝队保留世界场地坐标，红队把场地绕原点转 180°，即 `[-x,-y,wrap(yaw+π)]`，红方 yaw 归一到 `[-π,π)`。这一转换只作用于自位姿，不能再旋转视觉消息里的本体局部坐标。
- `objects` 每项有 `label`、`confidence`、`uv`、`box`、`position_robot`、`position_cam`。`position_robot` 使用地面对齐的 footprint，原点是机器人根在地面上的投影，X 前、Y 左、Z 上。`position_cam` 是光学坐标，X 右、Y 下、Z 前。二者单位为米。`camera_pos_footprint` 和 `camera_quat_footprint` 将光学坐标变换到 footprint；RGB-D 帧的 `camera_pos_robot` 和 `camera_quat_robot` 则将光学坐标变换到机器人根刚体，随身体俯仰和横滚变化的两个坐标系不能混用。
- `uv=[u,v]` 用像素，原点左上；`box=[xmin,ymin,xmax,ymax]` 是裁剪到图像内的像素边界。`k=[fx,0,cx,0,fy,cy,0,0,1]` 按行展开。`lines_robot` 每四值是一条线段的 `[x0,y0,x1,y1]`（footprint 米），`lines_uv` 是同段 `[u0,v0,u1,v1]`（像素），`corners_robot` 平铺视锥在地面上的 `x,y` 边界点，可能为空。
- 默认的几何检测来自相机视场、距离和射线遮挡检查，能看见 `Ball`、队友 `Person`、`Opponent` 与已配置的 `Goalpost`、`PenaltyPoint`、部分场地线。没看到球时 `objects` 没有 `Ball`，不要回填全场球坐标。几何检测和 `self_pose` 来自模拟状态；默认配置能考查用这些传感器做决策和控制，不能用来验收真机视觉或自主定位。启用 `--rgbd` 只增加图像，不撤掉几何检测或自位姿。

### 时钟与命令有效期

默认比赛在 1 ms 物理步长上运行，20 ms 一个 Workbench 控制周期：周期开始读入席位命令并更新关节目标，PD 在每个物理子步重算，传感器按子步中的采样计划发布。实际控制周期可查 `match.json` 的 `control_step_ns`；换场景不要用这个默认值推断积分步长。低层 `state` 默认 100 Hz，`observation` 默认 15 Hz，分别可用 `--state-hz`、`--observation-hz` 配置。开启 RGB-D 后，默认每席 0.3 Hz（最低 0.25 Hz），生成按墙钟错峰，图像保留采样时的仿真戳，繁忙时可丢帧。这一速率用于联调相机接线，不是连续视频。

`sim_time_ns` 是物理时间。`stamp_ns = 1_000_000_000 + warmup_offset_ns + sim_time_ns`，供桥映射到 ROS `/clock`。预热时物理不动，`state.warmup=true`，但 ROS 时钟前进以便启动；开球后预热偏移固定。裁判比赛计时单独维护。跨 `generation` 丢弃旧命令和传感器缓存；观察帧应与已知的同代 `state` 匹配。断线重连后重新用新的状态产生命令，不恢复旧目标。

`mode` 全为整数 1，`weight` 全为 1.0。所有向量须为有限数值、每项绝对值不超过 `1e5`，`kp`、`kd` 非负。主机将 `q` 裁到关节角度范围；每个物理子步按 `kp × (q目标 − q实测) + kd × (dq目标 − dq实测) + tau前馈` 计算力矩，再施加静态限制和已启用的 `t2-torque-speed-pd-v1` 扭矩-转速包络。没有有效指令时（空闲、断线、超时等），主机用当前关节角作为姿态保持目标，不等同于主动站立或起身。

动态包络按 Booster Robotics [官方电机参数与并联换算](https://github.com/BoosterRobotics/booster_train/blob/83037fde138c49cd8d6459a4b592538e6e979ffb/source/booster_train/booster_train/assets/robots/actuator.py#L422-L491)和[关节映射](https://github.com/BoosterRobotics/booster_train/blob/83037fde138c49cd8d6459a4b592538e6e979ffb/source/booster_train/booster_train/assets/robots/booster_t2.py#L44-L130)覆盖 31 个串联关节，含双腕。腰、踝使用关节侧等效值；踝 pitch / roll 的低速上限分别为 132 / 72 N·m。超过拐点后，可用扭矩随转速绝对值线性下降，到速度上限时降为零。实际输出还受所加载 MJCF 的静态范围约束，两者取更严格者。硬件比赛的 `match.json` 和端点清单用 `actuator_curve` 记录曲线版本（禁用时为 `null`，旧仿真目录未声明版本时为 `unversioned`），`actuator_contract` 表示主机与控制端的限幅分工。

在裁判平衡模式下，从生成目标所用的同一个 `state` 原样复制 `generation`、`permission_epoch`、`restricted`，并令 `source_stamp_ns=state.stamp_ns`。主机要求同一权限代内的源状态戳严格递增，且源状态自进入主机发送队列后未满 200 ms（墙钟）；也用该截止时间判断命令何时停止生效。普通模式以收到命令起算 200 ms。裁判改变权限或重置可使旧命令立即失效。`restricted=true` 时外部运控只应产出原地平衡目标；这不是对机器人走位的授权，主机审计根位姿漂移。发送成功只代表写入 TCP；确认命令生效要看主机接收、应用和保持计数。

## 最小 TCP 接线测试

把下面的代码保存为 `seat_probe.py`。主机预热期间，在同一台机器用已有 `.venv` 指定端点清单与**未被 Fleet 占用**的席位，例如：

```bash
.venv/bin/python seat_probe.py /path/to/run/match/hardware_endpoints.json blue_1
```

它读五条新状态并回传短暂的关节姿态测试命令，打印首条状态并退出。这里不创建 Fleet 就绪回执，不能替代正式开球或平衡测试。命令仅供模拟席位测试，输出不接真实电机。

```python
import json
from pathlib import Path
import socket
import struct
import sys

import msgpack

HEADER = struct.Struct("!I")
MAX_FRAME = 16 * 1024 * 1024


def read_exact(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise EOFError("seat closed before end of frame")
    return data


seat = json.loads(Path(sys.argv[1]).read_text())[sys.argv[2]]
with socket.create_connection((seat["host"], seat["port"]), timeout=5) as peer:
    peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    with peer.makefile("rb") as stream:
        previous = None
        sent = 0
        while sent < 5:
            (size,) = HEADER.unpack(read_exact(stream, HEADER.size))
            if not 0 < size <= MAX_FRAME:
                raise ValueError("invalid frame size")
            state = msgpack.unpackb(read_exact(stream, size), raw=False)
            if state["type"] != "state":
                continue
            if state["version"] != 1 or len(state["joint_names"]) != 31 or len(state["q"]) != 31:
                raise ValueError("expected the T2 serial state contract")
            key = state["generation"], state["stamp_ns"]
            if previous is not None and key <= previous:
                continue
            previous = key
            cmd = {
                "type": "cmd", "version": 1, "valid": True, "cmd_type": 1,
                "generation": state["generation"],
                "q": state["q"], "dq": [0.0] * 31, "tau": [0.0] * 31,
                "kp": [20.0] * 31, "kd": [1.0] * 31,
                "mode": [1] * 31, "weight": [1.0] * 31,
            }
            if seat.get("referee_balance", False):
                cmd.update(permission_epoch=state["permission_epoch"],
                           restricted=state["restricted"], source_stamp_ns=state["stamp_ns"])
            body = msgpack.packb(cmd, use_bin_type=True)
            peer.sendall(HEADER.pack(len(body)) + body)
            if sent == 0:
                print(f"state {key}: {state['joint_names'][0]}, warmup={state['warmup']}")
            sent += 1
```

## 接入新机型或实机

**适配现有 T2。** 使用 `robots.t2.hardware_asset(root)` 加载纯物理模型。其 `RobotProfile` 给出 MJCF、网格、关节排序与默认角、增益、相机标定和速度包络；`configure_t2_hardware()` 在编译 `MjSpec` 前加入头部相机和 IMU 加速度计。预设 `T2HardwareSeat` 只支持 31 路串联 T2。平行电机、其他机型的 LowCmd、高层技能命令都不能直接走这一条线。

**新增 Workbench 机型。** 在 `robots/<name>/` 创建 Python 插件，提供 `register(registry)`，注册 `RobotAsset(profile, registry.root_dir, policy_dir, skill_factories=...)`。`profile` 须和 MJCF 的根刚体／自由关节、执行器、IMU 和相机名称一致，并指定与物理关节一一对应的默认角和 PD。模型、网格及 `release.yaml` 随机型；源码与权重按项目许可分发。先用现有 `hold` 验证加载和绑定，再增加本机型的技能工厂和传感器依赖；客户端可依据 `RobotCapabilities` 检查技能和传感器的可用性。`RobotProfile.export()` 可导出 JSON/YAML 给训练或外部适配端核对关节方向、位置标定和策略输入输出。最小插件与 ONNX 接法见[运行时与插件架构](../CORE_ARCHITECTURE.md)，可运行小模型见 `robocup_core/tests/test_robot_plugins.py`。

**给新机型增加外部硬件席位。** 模型插件注册只建立物理本体，外部接入还需对照 `robocup_core/contracts/embodiment.py` 的 `RobotPlant` / `ProprioState` / `JointTarget` 建立传感器和命令映射。参照 `T2HardwareSeat` 将席位的控制回调接到物理前、采样接到物理后；为该机型定义独立的电机顺序、控制模式、限制和协议版本。先一席验证每个关节，再验证裁判权限、超时、断连及重连，最后才纳入十席。不要让外部线程直接读写比赛线程的 `MjData`；用不可变消息或快照交接。

**实机边界。** `robocup_core/backends/real/` 的 `RealPlant` 将 `JointTarget` 交给 `REAL_LOWCMD` 固件，或在 `REAL_HIGHCMD` 模式转发 `HighLevelPassthrough`。该接口需要提供具体的 `RobotTransport`，不使用模拟大厅的 TCP 端点，也不自动实现真机摆位、急停或传感器驱动。仓内 `FakeRobotTransport` 只能验证协议映射。真实机器人的运控、急停、校准与真机验收仍由机器人侧负责。

## 验证与排查

从 Arena 根目录执行；已装硬件依赖后还需要 `pytest`：

```bash
.venv/bin/python -m pytest -q robocup_core/tests/test_t2_hardware.py \
  robocup_core/tests/test_geometric_hardware.py robocup_core/tests/test_async_transport.py \
  robocup_core/tests/test_real_backend.py scripts/tests/test_hardware_launcher.py
```

| 检查 | 通过证据 |
| --- | --- |
| 席位收发 | `test_t2_hardware.py` 用真 MuJoCo 和本机 TCP 验证状态、关节目标、超时、重置和裁判权限。 |
| 感知与队内坐标 | `test_geometric_hardware.py` 和硬件席位测试覆盖视场、遮挡、局部坐标、自位姿。默认无 RGB-D 不会打开机器人图像渲染。 |
| 比赛主机 | `test_hardware_launcher.py` 以十个 TCP 测试端验证第十席不到不会开球，双方就绪后才推进比赛。RGB-D 用例需要可用的 OpenGL 环境并设置 `ROBOCUP_TEST_RGBD=1`。 |
| ROS 联调与正式比赛 | T2 桥在相应镜像里运行 `smoke_test.py` 与 `referee_smoke_test.py`；再运行十席 Fleet，保存版本和端点配置。核对 `match.json`、`physical_events.jsonl` 中状态／几何观测／控制计数及超时原因，并核对比赛阶段、末帧和比分。 |

若能看见场地但球员没动，先区分未开球、裁判限制、控制器未发有效命令和已经进入保持。检查 `watchdog_hold_steps`、`transport.frame_errors`、`hold_steps_by_reason` 与 `stale_command_count`；如遇 `stale_permission` 或 `stale_source`，重新用当前状态生成目标。若仅图像过期，先关闭 RGB-D 复测，确认本体与几何流能独立正常运行。低延迟或跨主机结果应另核对实时系数、接收间隔和超时比例，见[工程 Wiki](../ROBOVERSE.md)。
