# 安装 EFC Arena 比赛主机

比赛主机运行比赛物理、虚拟硬件和官方 GameController（GC）。每台机器人由外部应用控制；主机无需 Studio SDK、运控推理包或 ROS。桌面启动器、`efc match` 和 League 整机赛 Worker 使用 Arena 源码环境；独立主机归档也能使用同一份 YAML 开赛。

<a id="source-install"></a>

## 从源码准备主机

在 Linux 或 macOS 上准备 Bash 和 Python 3.11+。v2/v3 的席位签发还需要 PATH 中的 `openssl`。首次构建官方 `arena-gc` 需要 Rust 1.82+ 和 Cargo；已有兼容的二进制可通过 `EFC_ARENA_GC_BINARY` 指定绝对路径。在 Arena 源码目录运行：

```bash
./launcher/setup.sh
```

脚本在仓库根目录准备 `.venv`，编译或复用 GC，并试着创建 MuJoCo 模型和 GC 对局。看到 `Arena host is ready` 就可以进行接入实验。没有机体也能完成这一步。

| 场景 | 操作 |
| --- | --- |
| 首次创建环境时指定解释器 | `EFC_ARENA_BOOTSTRAP_PYTHON=python3.12 ./launcher/setup.sh`。已有 `.venv` 时先确认它是兼容的虚拟环境。 |
| 检查已有主机 | `./launcher/setup.sh --check`。不安装 Python 依赖；找不到可用的 GC 时仍会尝试构建。 |
| 安装或更新 macOS 桌面入口 | `./launcher/setup.sh --macos-app`。应用位于 `~/Applications/EFC Arena.app`，依赖当前检出。更新源码后若旧应用提示找不到工作目录，重新运行此命令即可。 |
| 指定已安装的机体 | 从 Arena 根目录使用 `.efc/assets`，或把 `EFC_ROBOT_ASSETS` 设为共享资产库的绝对路径。参见[身体包](ROBOT_BODIES.md)。 |

主机环境就绪后，用 `launcher/match.py describe` 编译实际阵容，检查关节、采样率和机体标识。随附 `config/match.yaml` 是 v1 的 T2 5v5 预设，只有配置校验通过并不能证明 T2 已安装。还没有机体时，可按源码中的 `docs/zh/quickstart.md` 做一次双席实验。

## 构建和运行独立主机归档

在与部署主机兼容的操作系统和 CPU 架构上，使用 Arena 源码、Python 3.11+、Rust 1.82+ 和 Cargo 打包。可以直接使用 `./launcher/setup.sh` 准备好的 Python 环境：

```bash
.venv/bin/python tools/package_hardware_host.py host.tar.gz
```

归档包含 `bin/arena-gc` 和相应的许可证与声明。默认归档不包含机体，构建时不会读取本地安装目录或 `EFC_ROBOT_ASSETS`。要预装机体，请先将 Workshop 身体包安装到专用目录，确认许可证允许分发，再运行 `.venv/bin/python tools/package_hardware_host.py host.tar.gz --robot-assets /path/to/assets`。构建会验证收录的身体清单，只打包安装记录、清单和清单中固定哈希的数据文件。需要分发的许可和归因也须在清单中固定；未列入清单的文件不会一同复制。

将归档复制到兼容主机，解包并安装依赖；目标机无需安装 Rust。下例使用先前预装的 `scout/1.0.0` 和 `booster-t1/1.0.0`；部署后也可另行安装机体，并用 `EFC_ROBOT_ASSETS` 指向资产目录。逐席认证需要 `openssl` 在 PATH 中：

```bash
tar -xzf host.tar.gz
cd arena-host
shasum -a 256 -c SHA256SUMS
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements/hardware.txt
cat > match-v3.yaml <<'YAML'
version: 3
duration_s: 180
field: stadium
referee_balance: true
roster: {blue_1: scout/1.0.0, red_1: booster-t1/1.0.0}
YAML
.venv/bin/python launcher/match.py validate match-v3.yaml
.venv/bin/python launcher/seat_identity.py issue .match-identities blue_1 red_1
.venv/bin/python launcher/match.py run match-v3.yaml --identity-dir .match-identities --out runs/first-match
```

等待第一份包含硬件端点的终端状态。仅向每台机器人交付 `runs/first-match/match/hardware_endpoints.json` 中本席的端点和 `.match-identities/clients/<robot_id>/` 中的文件。端点清单也提供本席的身体和关节顺序。客户端使用双向 TLS，验证服务端名 `arena.local`。两席准备好后自动开赛，用终端打印的链接观战；勿把裁判链接或全场录像发给参赛控制器。按 Ctrl+C 可停止前台运行。赛后或取消时停止双方程序，删除本场身份目录及分发的副本。

官方 GC 默认把裁判报文发送到 `127.0.0.1:3838`。跨主机比赛用 `--hardware-bind` 指定 Arena 主机上可达的本地 IPv4 地址，并按需重复传入 `--gc-target IP`。随附 `config/match.yaml` 是旧版 v1 的 5v5，需要另行安装历史 `t2/v1p2-games-2026` 机体；其硬件端口仅适合可信比赛网。旧版 v2 同样需要该机体，并使用逐席认证。其他阵容示例见源码中的 `docs/zh/match.md`。

单场联调也可用 `./launcher/start_match.sh --duration 180`，它提供人工执裁、RGB-D 和真值流选项。此入口打印 `Hardware listeners ready` 后即可接入控制器；`match/view.json` 存放观战链接。用 `--background` 启动的比赛可以运行 `./launcher/start_match.sh stop <运行目录>` 停止。

归档内可运行 `.venv/bin/python launcher/arena-server launcher` 打开高级启动器。默认托管模式要求宿主机 Docker 和本地镜像，外接模式可直接连接自己的程序。详见 [Arena 容器席位与网络](zh/fleet.md)。归档不含 Studio SDK 与 CLI、League Worker、机器人应用或运控权重。以上命令在解包目录直接运行。需要内置运行时的用户请下载[主机发行包](BINARY.md)。

<a id="manual-referee"></a>

## 人工执裁

标准比赛可在 `launcher/match.py run` 命令后追加 `--official-gc`，v2/v3 可选 `halves: 1` 或 `2`。准备好历史 T2 身体及十席控制器后，在源码或归档根目录运行 `./launcher/start_match.sh --official-gc --duration 180`。十席就绪后，打开 `match/view.json` 中的 `official_gc_url`，由裁判进入 Ready 并推进比赛。此入口的 `--duration` 指**每半场**的比赛秒数，等裁判切换半场。默认自动模式只踢一个半场。

## 观测和私有调试

默认每席获得视野内几何检测与自身真值位姿，适合决策与运控联调。`--rgbd` 另启用 RGB 与深度，需要主机安装 Chrome 或 Chromium；可用 `EFC_RGBD_CHROME` 指定浏览器的可执行文件。`--rgbd-hz` 控制每席图像采样频率，默认 0.3 Hz，最低 0.25 Hz。渲染繁忙时可丢帧；以图像采样时间戳核对画面，图像和几何观测可能以不同顺序送达。可从 `match/physical_events.jsonl` 查看每席的观测和图像计数。RGB-D 与自身真值定位的组合不能用于评价自主定位。

`--truth` 单独开放仅供主机侧使用的全场真值流，凭据写入 `match/spectator.json`；它不会开启相机。`--debug-telemetry` 供开发者接收各席主动提交的调试数据，见[私有调试遥测](DEBUG_TELEMETRY.md)。人工执裁模式不能与 `--debug-telemetry` 同时开启。不要把这些凭据或裁判链接发给球队。

标准 `launcher/match.py run` 加 `--debug` 可在源码或解包目录开启本机时钟控制与私有遥测。仍须单独启动各席的控制器；使用 v2/v3 时仍逐席验证 mTLS。`match/view.json` 提供私有 `clock_url`，访问时使用 `referee_url` 中的令牌。要从旧场次的物理帧启动新局，同时传入 `--replay-from <录制运行目录>/match --replay-time <秒>`；机器人身体和场地须匹配，只恢复场景，不延续比分或程序状态。

## 批量关节控制

Linux 和 macOS 可用原生批量 PD。使用 C 编译器和所选 Python 3.11+ 的开发头文件构建：

```bash
PYTHON=.venv/bin/python bash tools/build_batch_pd.sh
ROBOCUP_BATCH_PD=1 ./launcher/start_match.sh --duration 180
```

头文件不在 Python 的默认目录时设置 `PYTHON_INCLUDE`。默认从 `.runtime/native/` 加载库；可把输出路径作为构建脚本的第一个参数，再用 `ROBOCUP_BATCH_PD_LIBRARY` 指定该库。不支持批处理的子步仍逐席计算。用 `match/match.json` 的 `batch_pd_substeps` 确认实际使用的子步数。

## 导出归档场次的回放

对包含 `match/analysis.json.gz` 的完赛目录执行：

```bash
.venv/bin/python launcher/export_replay.py "$RUN" --html replay.html --trajectory tracks.csv
```

将 `RUN` 设为运行目录。离线 HTML 默认保留比赛事实，省略单席观测和球队调试遥测；`--include-debug-telemetry` 可将私有数据加入。已挂载的插件、参数和画像仍随 HTML 导出，分享前须确认接收者有权获得。需要可选 MP4 时，在导出环境中安装 `websockets>=13`、Chrome 或 Chromium 和带 libx264 的 FFmpeg，再加 `--video clip.mp4 --start 1 --end 5`。
