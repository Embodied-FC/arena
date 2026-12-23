# 运行时与插件

## 依赖方向

```mermaid
flowchart LR
    Workbench --> Plugins["robots/"]
    Workbench --> Core["robocup_core/"]
    Plugins --> Core
    Plugins --> Motion["T2 t2-motion 包"]
    T2["T2 程序与运控"] -->|虚拟硬件| Core
```

| 模块 | 职责 |
|---|---|
| `contracts/` | `RobotPlant`、`SeatObservation`、`SkillCommand`、`SkillReceipt`、`WorldSnapshot` 等纯数据与协议，以及四元数数学 |
| `robot/` | 资产和技能注册、单席位门面、租约、优先级、看门狗、恢复状态机、`hold` / `raw_joint` / ONNX |
| `backends/` | MuJoCo MjSpec、PD、接触、几何相机感知；实机 LowCmd/HighCmd 协议和回环 |
| `pilots/` | 进程内研究策略；浏览器会话、指令队列和回执由 `workbench/_player_*` 管理 |
| `arena/` | 阶段、比分、定位球、GC v19 适配、比赛循环和录制/加载 |
| `robots/<name>/` | Profile、MJCF/网格与机型注册；T1 还包含其技能和权重 |
| `t2-motion` | T2 软件运控、策略运行时及权重；由 T2 的 `src/motion` 独立安装 |
| `workbench/` | 组合场景、比赛与席位，提供玩家页、观战、裁判台和 autopilot |
| T2 外部程序 | 通过虚拟硬件交换状态与电机命令，负责机器人决策与运控 |

`requirements/core.txt` 不含 Studio。工作台通过 `render.py` 加载 Filament：
玩家席位发送过滤后的画面，全场 `/watch` 和 `/referee` 共用独立的全场渲染流，不使用 Studio 的操作界面。
全场流由比赛线程在 tick 末尾发布，HTTP 与 WebSocket 服务不直接读 `MjData`。
关闭 3D 时，观众席和裁判台显示轻量战术图。
浏览器球员通过工作台私有 `_player_*` 接口操作；旧 HTTP / WebSocket Pilot SDK 和 ROS 桥已退役。正式 T2 比赛使用虚拟硬件。

裁判台从比赛线程取得同一控制周期的席位租约、最近一次收到的 Pilot 技能请求、执行器选中的技能和最新回执。
本席观测 JSON 是该周期采样的观测，不是对网络送达的确认；球不可见时不会用全场真值补齐。
这些诊断仅随有效裁判凭据返回。判罚只限制该席的比赛动作，不移走机器人、不释放控制租约；
重新开球保留比分和计时，并等待裁判开球。

## 一个比赛周期

Pilot 先持有单席位租约，再提交技能和单调递增的 `seq`。Gateway 组装单席观测，
读取队列，执行器检查比赛规则、传感器与技能参数。技能更新关节目标，后端按物理子步
施加 PD、积分并记录触球。比赛引擎负责定位球与摆位，工作台发布本周期的新快照。
技能的 `can_enter()` 只校验；在 `on_enter()` 或 `step()` 中提交状态。

MuJoCo 场景在每个物理子步积分前，用球的水平速度更新标定草地阻力（沿用 `fe407cb` 前的模型）。
阻力公式使用 `0.45 kg` 的标定质量，球体实际质量仍为 `0.41 kg`；裁判摆球或场景重置时清除旧阻力。

`send()` 只确认入队；同一个 `seq` 的 `SkillReceipt` 才表示执行状态。
定位球、非 PLAY、处罚、暂停都不应被新技能名绕开。`OFFICIAL_MATCH` 只接受允许的裁判来源，
不同于支持本地人工裁判的 `INTERACTIVE`，也不同于允许训练控制的 `TRAINING_DEBUG`。
自动裁判仅在未暂停的 PLAY 执行；进球后由失球方开球，门球放在防守方门前且只放行其开球。

浏览器玩家取得 `SeatObservation`，观战、裁判、录制取得全局状态。
本机观战没有防作弊隔离，不把它作为 Agent 的感知输入，也不应公开监听到比赛网络。
原生 T2 十席比赛的几何检测、自身定位真值及独立观战真值边界见[首页](index.md#native-t2-match)。

## 注册新机型

在 `robots/<name>/` 新建带 `__init__.py` 的插件包和 `register(registry)` 入口。
Workbench 的入口调用 `robots.discover(repo_root)`；内核不扫描或导入具体机型。
最小可运行示例见 `robocup_core/tests/test_robot_plugins.py`。

1. 编写 `RobotProfile`，给出根刚体、自由关节、IMU/相机契约、执行器顺序、默认角、PD 和速度包络。
2. 添加 MJCF、网格和发布清单。机型专属策略、观测布局和权重由对应运控包提供。
3. 调用 `registry.register(RobotAsset(profile, registry.root_dir, weights, skill_factories=...))`。
   没有专属策略也可以注册，仅暴露实际支持的通用技能。
4. 用 `./scripts/start_core.sh --robot <profile-key> --no-record` 试跑。

已有例子：`robots/t1/__init__.py`、`robots/t2/__init__.py`。
定制单场覆盖可使用 `SkillRegistry.register(family, name, factory)`。工厂声明 `spec`，
共享运行时使用 `context.resource(key, factory)`。新传感器用 `SensorRegistry` 声明，再由后端提供，
技能在 `SkillSpec.required_sensors` 中声明依赖。

T2 软件运控从 T2 源码的 `src/motion` 安装：`python -m pip install "$T2_ROOT/src/motion"`。
模拟器保留机型模型和 `motion_bridge`，将席位观测、指令和关节目标适配到 `t2_motion`；
技能、策略及其权重由该包提供。纯虚拟硬件比赛不加载它，见[比赛主机](HARDWARE_HOST.md)。
T2 的 `chase` 支持追可见球或指定场地落点，实际步态由 `walk` 执行。发布版 CHASE actor 随
`t2-motion` 提供，无须构建 Brain；许可在包内 `t2_motion/CHASE_LICENSE`。
回执 `metrics.planner` 表示 actor 是否已加载。

Arena 在运控插件提供 `dribble` 时可转发场地朝向、目标球速和停球请求；策略实现由插件提供。
`WorkbenchConfig.pose_seats` 可以为串联 T2 软件席位启用模拟腿部二维关键点；只报告几何可见对手的可见点，
供同进程传感器使用。这是合成观测，未标定为真实姿态或深度估计。

T1 提供 `walk`、`dribble`、`pass`，还没有接入 T1 起身策略，`hold` 是姿态 PD。

## 新增运控服务

T1 使用 `robots/motion_services.py` 收集本机型的运控工厂。
一个服务是一个 Python 子包，不是常驻进程。在 `robots/t1/motion/<service>/` 放入实现和 `__init__.py`，例如：

```python
from .controller import TurnSkillPack

SKILLS = (TurnSkillPack,)
```

工厂接受 `SkillContext`，以 `factory.spec.name` 作为技能名，一个服务可以暴露多个入口。
启动时按子包名排序，包内按元组顺序注册；普通 `.py` 文件及 `_` 开头的包不参与发现。
同机型服务间重名、空声明或缺 `SkillSpec` 会报错。只安装可信的服务包，导入时不要加载权重或启动线程。
每个席位仍由 `SkillRegistry.build` 创建实例；机型默认工厂可覆盖通用技能，显式单场覆盖优先级最高。
T2 技能工厂在独立 `t2_motion` 包注册，不能通过在模拟器 `robots/t2/motion/` 新增服务来扩展。新技能被发现不代表已有 Pilot 会主动调用它。

## 导入 ONNX

`RobotProfile.export(Path("profile.yaml"))` 或 `.json` 导出训练侧可用的执行器顺序、
默认角、PD 与速度限制等配置。先对齐导出策略的观测顺序、单位、关节顺序和动作缩放，
对于 T1，再把 `policy.onnx` 与 `skill_manifest.yaml` 放在服务目录（例如 `robots/t1/motion/learned_walk/`）：

```yaml
schema_version: 1
name: learned_walk
model: policy.onnx
rate_hz: 40
joints: [left_hip, right_hip]
observations: [joint_pos_rel, joint_vel, base_ang_vel, projected_gravity, velocity_command, last_action]
action_scale: 0.25
# action_offset defaults to the profile's default angles for these joints
```

服务的 `__init__.py`：

```python
from pathlib import Path
from robocup_core.robot.skills.onnx_policy import OnnxPolicySkillPack

SKILLS = (OnnxPolicySkillPack.factory(Path(__file__).with_name("skill_manifest.yaml")),)
```

T1 服务目录下的 `skill_manifest.yaml` 和 `*.onnx` 会随模拟器 wheel 打包。
这不包含机型原有的 MJCF 与 LFS 权重；运行比赛仍需准备机型资产。T2 运控的模型和扩展由 `t2-motion` 管理。

运行需 `.[onnx]`，测试需 `.[dev]`。这是 CPU 的单输入、单输出 `float32` 向量策略：
先按 manifest 拼接观测，再把输出映射成 `offset + scale * action` 的位置目标。
循环网络、多输入、额外历史拼接或自定义归一化不自动推断；导出时需对齐支持的观测和布局。

## 录制与回放

`arena.recording` 写入 chunk、比赛事件和命令回执。`arena.replay.load_bundle()` /
`apply_frame()` 支持程序化加载与逐帧应用。工作台还提供本局即时回放和可导出的裁判分析，见[比赛录制与回放](BRAIN_BRIDGE.md)。
独立旧桥及 Python Pilot SDK 已退役，不再作为机器人接入方式。
旧工具和历史回放保留在 Git 历史中，不参与工作台运行。实机 transport 只有回环验证。

```sh
./scripts/test_core.sh
./scripts/test_core.sh -k 'goal_kick or workbench or onnx'
```

架构和依赖回归见 `scripts/tests/test_layer_boundaries.py`。
