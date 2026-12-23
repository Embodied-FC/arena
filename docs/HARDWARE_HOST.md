# EFC Arena 比赛主机

## 运行依赖

主机使用 Python 3.11+ 运行物理仿真与虚拟硬件，机器人应用通过网络提供决策和运控。请向模型和场景资源的提供方取得与当前机型匹配的文件，按以下相对路径放在 Arena 根目录：

| 目录 | 文件 |
| --- | --- |
| `robots/t2/model/T2_v1p2_31dof/` | `T2_v1p2_31dof.xml` 及其引用的 `meshes/*.STL` |
| `assets/t2/` | 浏览器使用的 `game-full.json.gz`、`game-lite.json.gz`、头部和躯干贴图以及资源说明 |
| `assets/pitch/` | 场线、球网、看台模型和球场贴图 |

完整文件名见 `scripts/package_hardware_host.py` 的 `FILES`。只想检查代码时，可以先按仓库 README 的「源码回归」运行测试。

## 打包与启动

在 Arena 根目录执行 `python3 scripts/package_hardware_host.py host.tar.gz` 生成十席比赛主机包。接着在存放压缩包的目录执行：

```bash
tar -xzf host.tar.gz
cd roboverse-host
shasum -a 256 -c SHA256SUMS
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements/hardware.txt pytest
.venv/bin/python -m pytest -q scripts/tests/test_hardware_launcher.py
./scripts/start_match.sh --duration 90 --truth
```

测试使用真实物理与十个 TCP 测试端，不替代容器联调。正式运行时等到
`Hardware listeners ready`，在支持 RoboVerse v2 的 EFC Studio 中选择
启动时打印的 `match/hardware_endpoints.json` 和 T2 组合应用包。所有席位就绪后才开球。
球员默认获得视野内检测与自身位姿，`--rgbd` 额外启用图像。不要将
`spectator.json` 或 `view.json` 发给球员。监听端口仅用于可信网络。

## 批量关节控制

Linux 和 macOS 可以使用可选的原生批量 PD。用 C 编译器和 CPython 3.11 或更高版本的开发头文件构建：

```bash
PYTHON=.venv/bin/python bash scripts/build_batch_pd.sh
ROBOCUP_BATCH_PD=1 ./scripts/start_match.sh --duration 90 --truth
```

头文件不在所选 Python 的默认目录时，设置 `PYTHON_INCLUDE`。默认在
`.runtime/native/` 查找库；需要分开部署时，将构建脚本的第一个参数设为
输出路径，再用 `ROBOCUP_BATCH_PD_LIBRARY` 指定该库。任何不支持的子步
（例如某席使用自定义限幅）仍按原顺序逐席计算。开启后可在 `match.json`
的 `batch_pd_substeps` 检查实际使用原生算法的子步数。

## 图像和观测

常规 5v5 和 CI 不传 `--rgbd`，不创建机器人相机渲染器。`--truth` 仅打开供
EFC Studio 观战的独立真值接口，不开启相机，也不会把全场状态送给球员。
球员始终获得视野内几何检测和自身真值定位，不能用这套配置评估自主定位。

```bash
./scripts/start_match.sh --duration 60 --truth --rgbd --rgbd-hz 0.3
```

`--observation-hz` 控制几何观测（默认 15 Hz）。`--rgbd-hz` 仅在开启
`--rgbd` 时控制每席的图像采样（默认 0.3 Hz，最低 0.25 Hz），适合检查
相机接线和画面，不是视频帧率。十席共用一个离屏 OpenGL 渲染进程，
按墙钟错峰采样，繁忙时可丢帧。图像携带采样时的仿真时间戳，可能晚于
下一次几何观测或裁判摆球到达，不要按接收顺序推断场景。查看
`match/physical_events.jsonl` 中各席的 `observation_count` 和 `rgbd_count`，
并检查 `fleet/<席位>/readiness.jsonl` 中 RGB 和深度消息的 `age_s`。
每个图像话题最近一次接收距今需少于 5 秒；这不是整场预热时限。
若图像过期，先关闭 RGB-D 复测，不要放宽控制看门狗。
