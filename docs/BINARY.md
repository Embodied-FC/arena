# EFC Arena 主机发行包

从 [GitHub Releases](https://github.com/Embodied-FC/arena/releases) 下载适合宿主机的归档和 `SHA256SUMS`。Windows x64 选 `windows-amd64.zip`，macOS 14 及以上的 Apple Silicon 选 `macos-arm64`，Linux 选 `linux-amd64` 或 `linux-arm64`。Linux 需 glibc 2.36 及以上（如 Debian 12）、`libstdc++`、Bash、`ps`（procps）和 `openssl`。macOS 包未经 Apple 公证。

## Windows x64

在 PowerShell 中核对 SHA-256，解压到当前用户可写的本机 NTFS 目录。保留完整目录，双击 `Arena.exe` 即可打开高级启动器。包内含 CPython、MuJoCo、OpenSSL、Windows 原生裁判和 Web 界面，无需另装 Python、Rust、Studio 或 Bash。程序未做 Windows 代码签名。

```powershell
Get-FileHash .\efc-arena-0.3.1-windows-amd64.zip -Algorithm SHA256
Expand-Archive .\efc-arena-0.3.1-windows-amd64.zip -DestinationPath .
cd arena-host
.\Arena.exe
```

如果已有机体库，首次启动前可在同一 PowerShell 窗口设置 `$env:EFC_ROBOT_ASSETS='F:\Robots'`。外接比赛无需 Docker；受管比赛需 Docker Desktop 的 **Linux 容器**模式，首次按下文构建裁判镜像。命令行把下文的 `./arena` 换成 `.\Arena.exe`。关闭后台服务用 `.\Arena.exe stop --name launcher`。启动器默认在 `%LOCALAPPDATA%\EFC Arena` 下保存场次。命令行的 `--out` 和凭据目录也要放在支持访问控制及硬链接的 NTFS 上。

## macOS 和 Linux

在下载目录校验对应文件的 SHA-256，再解压到可写目录。以下以 Linux x86-64 为例；macOS 用 `shasum -a 256` 代替 `sha256sum`。

```bash
sha256sum efc-arena-0.3.1-linux-amd64.tar.gz
tar -xzf efc-arena-0.3.1-linux-amd64.tar.gz
cd arena-host
./arena
```

`./arena` 打开本机高级启动器。无桌面时用 `./arena launcher --no-browser`，用 `./arena stop --name launcher` 关闭。保留解压后的完整目录（包括隐藏的 `.venv`）。主机自带 CPython、MuJoCo、官方 GameController 和 Web 界面，无需安装 Python、Rust 或 Studio。包内 `VERSION` 标识版本，`SHA256SUMS` 列出包内文件的校验值。

## 准备比赛

1. 按[身体包规范](https://github.com/Embodied-FC/arena/blob/main/docs/ROBOT_BODIES.md)准备已安装的身体库。首次启动前可设置 `export EFC_ROBOT_ASSETS=/absolute/path/to/library`。没有机体时列表为空。示例配置中的身体标识也要换成已安装的版本。
2. 选择外接程序或由 Arena 管理的镜像。逐席身份签发需要 `openssl`（Windows 已内置）。外接程序使用本席凭据，无需 Docker。受管模式需宿主机安装并启动 Docker，准备本机架构的球员镜像。首次在解压目录执行 `docker build -t efc/arena-gc:local gc`，使用包内预编译的 Linux 裁判构建镜像，无需下载编译工具链。也可用 `EFC_ARENA_GC_IMAGE` 指向已有镜像。
3. 选择赛制，配置阵容并开赛。所有席位通过硬件检查后比赛钟才会走。视觉比赛需要 Chrome、Chromium 或 Windows 上的 Edge；导出 MP4 还需要 ffmpeg。

主机不含机体、运动策略、球队决策、镜像或凭据。命令行可用 `./arena match --help`、`./arena seat_identity --help`、`./arena export_replay --help`。详见[配置与开赛](https://github.com/Embodied-FC/arena/blob/main/docs/zh/match.md)及[容器席位与网络](https://github.com/Embodied-FC/arena/blob/main/docs/zh/fleet.md)。

Arena 的许可见 `LICENSE`。裁判和运行时的第三方声明位于 `gc/`、`notices/`、`.venv/lib/python3.11/`（Windows 为 `runtime/`、`openssl/`）及各依赖的 `*.dist-info/licenses/`；前端组件许可随对应的 `vendor` 目录分发。
