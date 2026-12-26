# 为 Arena 制作 Workshop 身体包

Workshop 的 `robot` 条目对应一个身体包，包含一台机器人的 MuJoCo 模型和虚拟硬件配置，可选配一个机器人端 ROS 2 仿真驱动。Arena 根据模型数据配置物理、传感器和限幅；驱动只决定这些数据如何通过 ROS 2 接入应用。策略、步态、起身、运控权重及应用部署由单独的资产或项目提供。

按 [Workshop 投稿规范](https://github.com/Embodied-FC/workshop/blob/HEAD/CONTRIBUTING.md#robot-bodies)，在作者仓库添加 `.efc/workshop/<id>/asset.json` 和相应的介绍。条目使用 `kind: "robot"`；`path` 指向包目录。包须含 `robot.yaml`、MJCF、所引用的网格与必要的许可证和归因。`robot.yaml` 以 `schema_version: 1` 和 `status: ready` 声明就绪；`robot` 必须与条目的 `id` 一致。比赛用 `<id>/<product_version>` 引用机体，例如 `t2/v1p2-games-2026`。可用 `repositories` 记录所依赖的上游提交。

| `robot.yaml` 字段 | 编写要点 |
| --- | --- |
| `product_version`、`package_version` | `product_version` 标识机体型号，允许 `current`、`v1p2-games-2026` 等版本名。`package_version` 标识本次数据发布，必须为 SemVer，并与 Workshop 条目的 `version` 及安装收据完全一致。省略 `package_version` 时用 `product_version` 校验安装版本，已有使用 SemVer 作为型号版本的机体包仍可直接安装。 |
| `artifacts` | 包含 `model_xml`，并按包内相对路径和 SHA-256 固定模型引用的每个网格及选装驱动的每个文件。使用包内普通文件，不能通过符号链接或父级路径取用包外文件。 |
| `profile` | 将根刚体、浮动根关节、头部、IMU 站点和相机绑定到 MJCF；指定复位高度、默认关节角、`kp`、`kd` 和 `actuator_names`。阵列按 `actuator_names` 对齐。相机配置包含挂载位姿、内参、分辨率及光学坐标变换。可选的 `placement_radius_m` 为准备站位时与球、门柱及其他机体留出的水平半径，须为有限正数（米）；省略时由机体碰撞几何在复位姿态下估算。 |
| `motor_envelope`（可选） | 提供 `contract`、`curve` 字符串和 `joints` 映射；为 `actuator_names` 的每个关节声明 `[最大力矩, 速度上限, 拐点速度]`，单位分别是 N·m、rad/s、rad/s。数值须有限且非负，拐点速度不超过速度上限。动态包络与 MJCF 的静态限制同时生效；不提供时仍须满足静态限幅要求。 |
| `appearance`（可选） | 为观战和回放提供 `full`、`lite` 两份 `.json.gz` 外观，以及可选的 `textures` PNG 列表。两个细节级别须使用相同的骨架和关节绑定，所有文件须在 `artifacts` 固定哈希。没有单独外观时使用 MJCF 生成观战模型。 |
| `driver`（可选） | 声明 `driver/` 下 ROS 2 包的 `package`、`executable` 和 `topics`。省略时采用 Arena 的默认 EFC ROS 2 驱动。 |

MJCF 必须只有一个 `worldbody`，其中恰好只有一个子元素：名称为 `profile.root_body_name` 的根 `<body>`。这个根刚体直接拥有自由关节；若设置 `root_joint_name`，它必须指向该自由关节，省略时使用根刚体的首个关节。地面、照明和球属于比赛场景，不能放在身体包的 `worldbody` 中。

每个可控的标量铰链或滑动关节使用一个直接扭矩 `<motor>`，电机名须与关节名一致，`actuator_names` 须覆盖所有电机。电机的 gear 和固定增益必须为 1，不带执行器动力学或偏置；必须启用有限的静态 `ctrlrange`，下限小于零且上限大于零。默认关节角必须落在 MJCF 已启用的关节范围内。

MJCF 须在 `profile.imu_site_name` 对应的站点定义以下四个传感器，名称和类型均须一致；`framepos` 和 `framequat` 不使用参考坐标系。Arena 另行配置虚拟硬件的加速度计。

| 传感器名称 | MJCF 类型 | 维度 |
| --- | --- | --- |
| `position` | `framepos` | 3 |
| `orientation` | `framequat` | 4 |
| `linear-velocity` | `velocimeter` | 3 |
| `angular-velocity` | `gyro` | 3 |

相机 `image_size` 为整数 `[宽, 高]`，两边均为 1 至 4096，且须满足 `宽 × 高 × 7 + 512 ≤ 16 × 1024 × 1024`：每帧合并 RGB8、float32 深度及预留元数据。相机的 `optical_to_head` 须为刚体变换，四元数须为单位四元数。

`compiler` 的 `meshdir` 必须与 `profile.mesh_relpath` 指向同一个包内目录。MJCF 只支持引用本地、已在 `artifacts` 中固定哈希的 `.stl`、`.obj` 或 `.msh` 网格；即使安装器接受常见图片扩展名，MJCF 也不能引用外部纹理文件。Arena 拒绝 `include`、`extension`、`plugin`、`attach`、`model`、`composite`、`flexcomp`、`user` 及会改变包内路径解析的 `assetdir`、`texturedir`、`strippath`。`driver/` 之外只放 `robot.yaml`、模型与网格文件、常见图片、`.json.gz` 外观、Markdown、文本和许可声明。

<a id="optional-ros-driver"></a>

## 选装 ROS 2 驱动

需要沿用厂商 ROS 2 消息的应用，可以随身体包提供一个仿真适配驱动。把一个 ROS 2 包放在固定的 `driver/` 目录，目录根包含 `package.xml`，其包名与 `driver.package` 一致。在 `artifacts` 中逐文件记录相对路径和 SHA-256，包括 `driver/package.xml`、构建文件、源码和空的 ament 包索引标记（如有）。文件不得使用链接或设置执行位；ROS 包安装时再生成可执行入口。`driver/` 只放驱动源码、构建文件、必要的配置和许可文件，不附带嵌套的 ROS 包、预编译文件或仿真模型。省略 `driver` 时不附带 `driver/`。

以下是虚构厂商的清单片段；实际部署须使用已构建的消息类型与驱动可执行文件：

```yaml
driver:
  package: scout_arena_driver
  executable: driver
  topics:
    /vendor/state: {type: 'scout_interfaces/msg/LowState', source: state, qos: sensor_data}
    /vendor/cmd: {type: 'scout_interfaces/msg/LowCmd', source: command, qos: reliable}
```

话题用绝对名，每项声明 ROS 2 消息 `type`（`包名/msg/消息名`）、`source` 和 `qos`（`sensor_data` 或 `reliable`）。至少声明一个 `state` 和一个 `command` 话题；其余来源可用 `imu`、`clock`、`observation` 或 `camera`。`command` 对应驱动订阅，其他来源对应驱动发布。Arena 按该席实际启用的传感器和采样配置计算 `hardware.topics`；例如 `camera` 只在启用 RGB-D 时出现。驱动负责把列出的话题和厂商消息映射到原有逐席协议。关节、电机、传感器能力和各输出频率仍由身体数据与本场配置决定。

Workshop 和 Studio 安装只读取、验证并复制文件。Arena 主机验证包和已固定哈希的文件，不构建或运行驱动。部署方在机器人运行端审查源码、构建驱动并授权本地入口。见 [ROS 2 驱动接入](zh/hardware.md#ros-driver)。

从测试项目执行 `efc robot install /path/to/author-repository <id>` 并用 `efc robot list` 核对安装记录。Studio 启动比赛时会传递项目资产目录；直接启动 Arena 时，可用 `EFC_PROJECT_ROBOT_ASSETS=/path/to/project/.efc/assets` 执行 [v3 比赛配置校验](zh/match.md#mixed-bodies)。Arena 依次合并项目资产库、`EFC_ROBOT_ASSETS` 指定的共享库、Arena 根目录的 `.efc/assets`，同一机体键以排在前面的库为准。Arena 会校验安装收据、清单和已声明文件的哈希，并编译 MJCF 检查配置。实际接入时另用兼容的外部控制器检查复位、关节指令顺序、IMU、相机和观战回放。
