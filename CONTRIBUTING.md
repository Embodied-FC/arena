# 参与贡献 EFC Arena

欢迎提交缺陷报告、测试、文档和代码。Arena 是单场比赛主机：物理、虚拟硬件、官方
GameController（GC）、观战和回放属于本仓；控制程序由启动方另行部署。先看
[仓库结构](docs/repository_structure.md)，按改动阅读相应代码和文档。

## 开发环境

以下命令从仓库根目录执行。公开核心回归使用 Python 3.11+；从源码首次构建 GC
需要 Rust 1.82+ 和 Cargo。席位认证测试需要 `openssl`。若已运行 `./launcher/setup.sh`，直接从激活环境这一步开始：

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[core,dev]'
./tests/test_core.sh --public -q
```

公开回归使用自包含的测试机体，覆盖 `tests/core/`、`tests/launcher/` 和调试遥测示例，不要求安装 League、Studio 或私有研究运控。
脚本会查找或构建 GC；构建说明见 [gc/README.md](gc/README.md)。部分测试会占用
UDP 端口，请串行运行可能冲突的套件。实际开赛还需安装所用的机体数据包和外部
控制程序，参见[身体包规范](docs/ROBOT_BODIES.md)及[比赛运行](docs/zh/match.md)。

## 按改动选择检查

| 改动 | 检查或验收 |
| --- | --- |
| 物理、核心、硬件或主机 | `./tests/test_core.sh --public -q`；调试时可追加 pytest 参数，如 `-k hardware` |
| 独立比赛主机打包 | `bash tests/launcher/check_hardware_host_archive.sh`；脚本会创建环境并安装依赖，见[主机文档](docs/HARDWARE_HOST.md) |
| 官方 GC | `./tools/build_game_controller.sh` 和 `cargo test --release --locked --manifest-path gc/Cargo.toml --workspace` |
| 文档 | `python -m pip install -e '.[docs]'`，再运行 `mkdocs build --strict` |
| 页面、观战和回放 | 在真实浏览器打开受影响的比赛或回放页面，检查画面及交互；说明所用浏览器和场次 |
| RGB-D 渲染 | 安装 Chrome 或 Chromium，并执行下方可选的真实浏览器测试；检查本席图像和时间戳 |
| 比赛生命周期 | 用实际阵容检查缺席时比赛钟不走、全部就绪后自动开球只触发一次、取消后释放资源 |

真实浏览器测试需要本机 Chrome 或 Chromium；若未自动找到，可以设置
`EFC_RGBD_CHROME` 为浏览器可执行文件。测试使用合成机体：

```sh
T2_TEST_RGBD=1 python -m pytest -q tests/core/test_shared_rgbd.py::test_three_cameras_render_calibrated_pitch_ball_and_robot_occlusion
```

只想验一遍监听、就绪、开赛和回放，可以先运行下面的双席集成测试。要手动检查中间状态，请按[快速入门](docs/zh/quickstart.md)操作。

```sh
python -m pytest -q tests/launcher/test_mixed_hardware_match.py -k test_mixed_match
```

## 构建便携发行包

`tools/package_release.py` 复用主机归档的文件清单，只接受独立的运行时、依赖、裁判和许可目录。用干净检出构建，不要传本机开发环境。macOS 和 Linux 的构建输入如下：

- `--python`：用 `uv python install --no-bin --install-dir DIR` 安装目标平台的 CPython 3.11.17，传包含 `bin/python3.11` 的目录。`--python-notices` 指向对应 python-build-standalone 20261021 完整发行档中的 `python/licenses/`。
- `--deps`：把目标平台的 `msgpack==1.2.4`、`pyyaml==6.0.5`、`mujoco-core==4.2.0`、`websockets==17.4` 和 `numpy==2.4.6` 的 CPython 3.11 wheel 解压到同一空目录。macOS 选 NumPy 的 `macosx_14_0_arm64` wheel。Linux 在目标架构的 Debian 12 环境用 `python -m pip wheel --no-deps --no-binary=numpy -Csetup-args=-Dblas=none -Csetup-args=-Dlapack=none -Csetup-args=-Dallow-noblas=true -Csetup-args=-Dcpu-dispatch=none numpy==2.4.6` 构建，不捆绑额外 Fortran 运行库。
- `--linux-gc`：在对应架构的 `rust:1.90.0-alpine` 中安装 `musl-dev`，在 `gc/` 执行 `RUSTFLAGS="-C target-feature=+crt-static -C strip=symbols" cargo build --release --locked --target "$(rustc -Vv | sed -n 's/^host: //p')" --bin arena-gc`，取目标目录下的静态可执行文件。`--gc-notices` 提供对应的 `RUST-*`、`MUSL-*` 和 `GCC-*` 声明文件。
- macOS 还要传 `--mac-gc`（`./tools/build_game_controller.sh` 的输出路径）和 `--mac-notice`（Rust 的 `COPYRIGHT-library.html`），Linux ARM64 裁判供 Docker 使用。

运行 `python3 tools/package_release.py arena.tar.gz` 并附上以上参数。解压后核对 `SHA256SUMS` 和文件清单，在没有开发环境的机器上用 `./arena launcher --no-browser` 检查空库启动，再按[双席实验](docs/zh/quickstart.md)从包外接入测试机体和客户端，核对赛果与回放。发行包中不应出现测试机体、比赛记录、凭据或构建机路径。

### Windows x64 构建和验收

完整步骤见 `.github/workflows/windows.yml`。在 Windows x64 的干净检出下，用 Rust MSVC 编译 `tools/arena_windows.rs` 和锁定依赖的 `gc/`。将 `Arena.exe`、`arena-gc.exe`、Rust `COPYRIGHT-library.html` 和工作流列出的四个 Visual Studio x64 可再发行 CRT 文件置于 `windows-inputs`。用 Python 3.14+ 运行 `python tools/package_windows.py arena-windows-amd64.zip --inputs windows-inputs`。脚本校验下载摘要，使用嵌入式 CPython 3.13、五个 Windows wheel 和 OpenSSL。Docker 用的静态 Linux x64 GC 来自固定摘要的 0.3.0 发行包；`gc/` 有变化时须重新构建并更新来源、摘要和 Git 树标识。

用独立的 Python 3.13 测试环境在源码目录执行 `python tests/launcher/windows_release.py path/to/arena-host`。它会从测试机体库连接解压后的 `Arena.exe`，验证身份隔离、两半场、裁判报文、归档、离线回放和停止。受管比赛另外在运行 Linux 容器的 Windows Docker Desktop 上验收，按场次标签确认容器与网络已清理。

## 修改边界

- 机型参数来自已安装身体包，不在通用仿真路径中写死机型或关节数量。机体发布要求见
  [身体包规范](docs/ROBOT_BODIES.md)。
- `match.yaml` 描述单场比赛；启动方负责绑定和部署控制程序。Arena 管物理与单场
  执行，GC 决定比赛阶段、时钟、比分和处罚；赛程和积分不归 Arena。
- 修改通信时，对照 [Robot 与 Match 契约](docs/zh/contracts.md)和
  [虚拟硬件](docs/zh/hardware.md)，分别核对逐席 TCP、GC UDP 与队报。配置 v2/v3
  使用逐席 mTLS；检查正确身份可连接、错误或缺失身份被拒绝。TCP 连通不等于机器人就绪。
- 观众全场信息和本席传感器权限分开；改页面或传感器时验证相应消费端。
  修改公开接口时同步检查调用方、示例和文档。

## 报告问题与提交修改

提交 issue 时请写明版本或提交号、操作系统和依赖版本、使用的入口与配置、最小复现
步骤、预期和实际结果。涉及比赛时说明阵容、机体来源、使用的控制器或替身，以及
问题发生在启动、连接、就绪还是执行阶段；附必要的错误信息和可公开的日志片段。

提交 PR 时，说明问题、改动及其影响，列出运行过的检查、结果和未覆盖的场景；界面
变化可附截图或录屏。涉及协议、配置、资产或跨项目调用时，标出相应迁移和验证。
新增第三方代码、模型或素材时，说明来源、许可和归因，遵守各自的分发条件。

公开复现材料前请移除真实 IP、端口、访问地址、令牌、证书、私钥和个人信息；不要
上传私有机体、模型、权重或无权分发的资产。运行目录中的 `hardware_endpoints.json`、
`view.json`、配置、日志和录制文件可能包含连接信息或全场数据，先检查并脱敏。
可用合成机体、占位地址和最小配置描述问题，避免直接上传整个运行目录。
