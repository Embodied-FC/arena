# 用 ROS 2 接入 Arena

每个 ROS 2 驱动把一个 Arena 席位的虚拟硬件接到机器人应用：发布传感器数据，接收运控计算出的关节目标。身体包未声明驱动时使用默认 EFC 驱动；[声明了厂商接口](../docs/ROBOT_BODIES.md#选装-ros-2-驱动)时，使用在机器人运行环境中构建和授权的适配驱动。两者都通过逐席 mTLS 直接连接 Arena。驱动和应用可在 ROS 2 主机或容器中运行，无需 Studio；比赛主机无需 ROS。

| ROS 2 包 | 用途 |
| --- | --- |
| [`efc_interfaces`](efc_interfaces/) | 只生成 `LowState`、`LowCmd`、`Observation` 和 `CallGraph` 接口。使用这些类型的应用或真机适配器可以单独构建此包；`CallGraph` 由提供相应服务的应用实现。 |
| [`efc_arena_driver`](efc_arena_driver/) | 提供默认 `driver`、启动驱动和本席应用的 `seat`，以及供厂商驱动直接复用的 Python 传输库 `efc_arena_transport`。机器人的运控、裁判接入和真机驱动独立部署。 |

## 构建

在已安装 ROS 2（支持 Foxy、Humble、Jazzy 或 Kilted）、`colcon` 和 `rosdep` 的 Linux 主机上，从 Arena 仓库根目录运行。`rosdep` 需已初始化并更新；它根据包声明安装生成接口和运行驱动所需的依赖，包括 `rclpy`、`sensor_msgs`、`rosgraph_msgs` 和 `python3-msgpack`。运行时使用与 ROS 2 安装匹配的 Python。

```bash
export EFC_ROS_DISTRO=kilted   # 可选：foxy、humble、jazzy、kilted
source "/opt/ros/$EFC_ROS_DISTRO/setup.bash"
rosdep install --from-paths ros --ignore-src -y
colcon --log-base build/ros/log build --base-paths ros \
  --packages-select efc_interfaces efc_arena_driver \
  --build-base build/ros/build --install-base build/ros/install --merge-install
source build/ros/install/local_setup.bash
ros2 pkg executables efc_arena_driver
```

仅构建消息接口时，改用 `--packages-select efc_interfaces`。已有 ROS 工作区也可以把所需的包放入其 `src/` 再运行 `colcon build`。不同 ROS 发行版、CPU 架构或 Python 版本应各自从源码构建。

部署方若需要容器用的安装目录，可运行 `EFC_ROS_DISTRO=kilted bash ros/build-interfaces.sh "$PWD/build/ros-image"`（`EFC_ROS_DISTRO` 可取 `foxy`、`humble`、`jazzy`、`kilted`，默认 `kilted`）。脚本把两个包构建到 `build/ros-image/install`，构建时的安装前缀是 `/opt/efc/interfaces`；将产物放到匹配运行环境的该路径，加载 ROS 2 和 `/opt/efc/interfaces/local_setup.bash`。普通主机安装不需要运行此脚本。

## 使用默认驱动连接一个席位

1. 按 [v3 比赛指南](../docs/zh/match.md#mixed-bodies)启动 Arena，等待 `match/hardware_endpoints.json` 出现。将本席端点条目（保留以席位名为键的外层对象）和本席的 `ca.pem`、`cert.pem`、`key.pem` 交给驱动运行方。先停掉此席的探针或其他控制器；同一时刻只有一个客户端能连接本席。
2. 为每个席位使用独立的 `ROS_DOMAIN_ID`。驱动、应用和诊断终端使用同一个域及兼容的 DDS 配置；默认话题名相同，请勿将多席混到同一域。驱动和应用同机时，按发行版将发现限制在本机：Jazzy / Kilted 设 `ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST` 并清除 `ROS_LOCALHOST_ONLY`；Foxy / Humble 设 `ROS_LOCALHOST_ONLY=1` 并清除 `ROS_AUTOMATIC_DISCOVERY_RANGE`，同时清除显式远端发现或静态对等配置。
3. 从已加载 ROS 环境和上一步安装目录的 Bash 终端启动驱动。下例在 Arena 根目录连接 `blue_1`（Foxy / Humble 请将 `ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST` 换为 `ROS_LOCALHOST_ONLY=1`）；跨主机时改用收到的本席 JSON 和 PEM 文件路径，并保证端点通告的 TCP 地址从驱动所在主机可达。

```bash
export ROS_DOMAIN_ID=41 ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST ROS_STATIC_PEERS=
unset ROS_DISCOVERY_SERVER
export EFC_ARENA_ROBOT
EFC_ARENA_ROBOT=$(python3 - \
  runs/four-bodies/match/hardware_endpoints.json blue_1 .mixed-identities/clients/blue_1 <<'PY'
import json
from pathlib import Path
import sys

endpoints, robot_id, identity_dir = sys.argv[1:]
seat = json.loads(Path(endpoints).read_text())[robot_id]
print(json.dumps({**seat, "robot_id": robot_id,
                  "identity_dir": str(Path(identity_dir).resolve())}))
PY
) && ros2 run efc_arena_driver driver
```

若启动方要一起管理驱动和应用，可把最后的 `ros2 run efc_arena_driver driver` 换成 `ros2 run efc_arena_driver seat /path/to/play`，其中 `/path/to/play` 是应用的启动命令。`seat` 让应用看到 `transport: "ros2"` 的席位描述，并从交给应用的描述中移除 TCP 地址和证书目录；驱动仍持有原始 mTLS 分配。网络和凭据的访问权限仍由部署方管理。

另开一个加载了相同 ROS 环境和域配置的终端，用 `ros2 topic list -t` 检查类型，再用 `ros2 topic echo /low_state --qos-reliability best_effort --once` 检查状态与关节顺序。启动应用后，检查驱动是否转发有效命令，并以 Arena 的 `seats[].ready` 和比赛运行状态为准。首帧日志只表明状态已到达；驱动不会自行生成站立或行走指令。

## 使用身体包声明的驱动

1. 安装对应的身体包；在机器人运行端取得同一版本的包并核对清单及其中固定的文件哈希。审查 `driver/` 源码和构建文件。加载上文构建的 EFC ROS 2 包，以及驱动要求的厂商消息依赖。
2. 在机器人运行端构建驱动源码。以下示例使用前面规范中的 `scout_arena_driver`，实际使用时替换包目录和包名：

   ```bash
   body=/absolute/path/to/scout
   rosdep install --from-paths "$body/driver" --ignore-src -y
   colcon --log-base build/body/log build --base-paths "$body/driver" \
     --packages-select scout_arena_driver --build-base build/body/build \
     --install-base build/body/install --merge-install
   source build/body/install/local_setup.bash
   ros2 pkg executables scout_arena_driver
   ```

3. 按上一节准备本席 `EFC_ARENA_ROBOT`、证书和 DDS 域，跳过启动默认驱动的命令。用已审查的本地 `robot.yaml` **原始文件字节**计算 SHA-256，确认与本席 `hardware.driver.sha256` 相同。以该结果授权本地包、可执行入口和版本，再用 `seat` 启动：

   ```bash
   body_sha256=$(sha256sum "$body/robot.yaml" | cut -d ' ' -f 1)
   export EFC_ROS_BODY_DRIVER="scout_arena_driver:driver:$body_sha256"
   ros2 run efc_arena_driver seat /path/to/play
   ```

   `seat` 要求本地凭据与该席 `hardware.driver` 匹配，才会启动相应 ROS 可执行文件。比赛描述只声明需要哪一个驱动；部署方依据已审查的文件设置授权。启动后用 `ros2 topic list -t` 核对本次 `hardware.topics`，并确认应用发出有效关节命令、主机报告本席就绪。

在 macOS 上，从已加载 ROS 及相应 overlay 的终端，用与 ROS 安装匹配的 Python 直接启动 `seat` 和 Python 应用。例如：

```bash
ros_python=/absolute/path/to/ros/bin/python3
seat=/absolute/path/to/arena-overlay/lib/efc_arena_driver/seat
"$ros_python" "$seat" "$ros_python" /absolute/path/to/play.py
```

macOS 的系统启动器可能清除 `DYLD_LIBRARY_PATH` 等动态库搜索路径。`seat` 直接用当前 ROS Python 执行标准 `#!/usr/bin/env python3` 的厂商驱动入口；其他可执行入口按原样启动。应用自己的 shell 包装器或 `ros2 run` 仍取决于各自的动态库加载方式。厂商驱动所需的 ROS 版本、DDS 实现和本机时钟条件以其包说明为准。

### 编写厂商适配驱动

在自己的 ROS 2 进程中导入 `efc_arena_transport.ArenaTransport` 和 `load_assignment`。`load_assignment()` 从 `EFC_ARENA_ROBOT` 读取本席分配，传输库负责 mTLS、逐席报文和指令有效期。驱动通过 `on_state`、`on_observation`、`on_camera` 回调把收到的帧转换为厂商消息，订阅应用的命令，并把同一源状态的 `generation`、`permission_epoch`、`restricted`、`source_stamp_ns` 与按席位关节顺序排列的 `q`、`dq`、`kp`、`kd`、`tau` 一起交给 `submit_command()`。自定义驱动直接接 Arena，避免再经过默认 EFC 驱动或第二层 ROS 转发。具体转换、话题 QoS 及厂商契约由驱动作者负责。

## 话题、时钟和网络

以本次端点的 `hardware.topics` 为准，其中包含类型、方向、配置频率和 QoS。选装驱动的应用直接使用相应 ROS 2 消息类型；依赖 EFC 消息的应用需要核对兼容性。下表展示 EFC 驱动在默认命名空间中的话题。

| 话题 | 类型、数据及方向 |
| --- | --- |
| `/low_state` | 发布 `efc_interfaces/msg/LowState`，含关节、IMU、时钟及当前命令标签。 |
| `/low_cmd` | 订阅 `efc_interfaces/msg/LowCmd`。发布者使用 `reliable`；沿用来源状态的 `generation`、`permission_epoch` 和 `restricted`，把其 `stamp_ns` 填入 `source_stamp_ns`。五组 PD 向量依 `joint_names` 排列。同一来源状态只可用一次，重复、过期和旧代命令会被丢弃。 |
| `/clock`、`/imu` | 发布 `rosgraph_msgs/msg/Clock`、`sensor_msgs/msg/Imu`，均使用状态样本的 `stamp_ns`。 |
| `/observation` | 有几何观测时发布 `efc_interfaces/msg/Observation`，`data_json` 保留 Arena 的几何检测字段。 |
| `/camera/color`、`/camera/depth`、`/camera/camera_info`、`/camera/metadata` | 启用 RGB-D 时发布两个 `sensor_msgs/msg/Image`（`rgb8`、`32FC1`，深度单位米）、`sensor_msgs/msg/CameraInfo` 和 `efc_interfaces/msg/Observation` 元数据。图像与元数据用同一采样戳关联。 |

默认驱动发布的话题使用 `best_effort`，接收端需用兼容的 QoS。要让应用的 ROS 时钟跟随 Arena，驱动须提供 `/clock`，应用在需要的节点启用 `use_sim_time`。预热时 `/clock` 前进，但物理时间 `sim_time_ns` 不动；裁判的比赛计时仍由官方 GameController 决定。默认比赛用墙钟检查命令期限；启用仿真时钟的调试路径以主机席位分配的 `command_clock` 为准。完整语义见[时钟与命令有效期](../docs/zh/hardware.md#command-lifetime)。

驱动通过本席证书建立 mTLS，连接端点地址并验证服务端名 `arena.local`，不支持明文降级。mTLS 只保护驱动与 Arena 的链路；`ROS_DOMAIN_ID` 和本机发现用于隔离常规 DDS 发现，不能代替访问控制。裁判 `RGme` UDP 3838 和队报由应用或部署方在各自网络接入，不经过驱动或本席 TCP。见[裁判与队网](../docs/zh/hardware.md#gc-network)。

## 在仿真和真机间切换

只有应用依赖的话题类型、方向、QoS、关节顺序、单位、坐标系、时间戳和命令有效期都一致，才可在两个驱动之间复用应用。使用 Arena 前停掉同域内的真机驱动，并确认物理控制链路不会收到该域的命令；使用真机时停掉 Arena 驱动，改由真机驱动或厂商适配器提供经过确认的契约。`use_sim_time` 也应随实际时钟来源配置。Arena 的仿真接入不构成对任何真机驱动或控制行为的验收。
