# Arena 管理的容器席位

Arena 可以为一场比赛启动官方 GameController 与各席机器人容器。Arena 签发逐席硬件凭据，核对编译后的硬件和 ROS 驱动描述，准备裁判路由及队伍网络，确认就绪后开球。结束或取消时，Arena 回收本场启动的容器、网络和临时凭据。桌面菜单和赛事 Worker 都可调用这一执行入口。

## 本机镜像比赛

需要可运行 Linux 容器的本机 Docker、主机上可执行的 `openssl`（Windows 发行包内置）、已安装的 Workshop 身体包，以及兼容本机架构的裁判和球员镜像。裁判默认镜像是 `efc/arena-gc:local`。从 Arena 根目录运行 `docker build -t efc/arena-gc:local gc` 构建，或设置 `EFC_ARENA_GC_IMAGE` 指向已有镜像。

每场比赛启动时，Arena 会固定本机 Docker 的 Unix 套接字或 Windows 本机命名管道。Windows 需将 Docker Desktop 切换到 Linux 容器模式。比赛中切换 Docker 上下文不会改变本场容器、网络和回收操作的目标。请保持原来的 Docker 服务运行至回收完成。

参赛镜像需有启动命令及 `io.embodied-fc.arena.robot=1` 标签。让 Arena 解析实际镜像 ID：

```sh
printf '%s\n' '{"blue":"blue-team:local","red":"red-team:local"}' | .venv/bin/python launcher/match.py images
```

该命令读取别名到 Docker 引用的 JSON，返回相同别名到 `sha256:…` 完整 ID 的 JSON，也会确认本地裁判镜像可用。创建 `fleet.json`，把示例 ID 换成上述输出的 ID：

```json
{
  "schema": 1,
  "robots": {
    "blue_1": "sha256:1111111111111111111111111111111111111111111111111111111111111111",
    "red_1": "sha256:2222222222222222222222222222222222222222222222222222222222222222"
  }
}
```

```sh
.venv/bin/python launcher/match.py run match.yaml --fleet fleet.json --out ./runs/duel
```

`match.yaml` 仍是[比赛物理配置](match.md)。`fleet.json` 只描述部署，每个比赛席位须恰好分配一次；可跨席复用镜像。Arena 使用计划指定的 ID 并禁止拉取球员镜像。容器内从 `EFC_ARENA_ROBOT` 读取硬件地址、端口、ROS 话题、机体和 GC 配置。每个容器只读挂载本席的 `/run/efc/identity`，硬件连接使用 mTLS，服务端名为 `arena.local`。需要定制 ROS 驱动的席位要求镜像声明相符的 `EFC_ROS_BODY_DRIVER=包:可执行文件:sha256`（末段为驱动清单的十六进制摘要）。

本机容器队伍各有独立的 IPv4 网桥。`network` 可对 `team`（队内队报）、`gc`（裁判到球员）和 `return`（球员到裁判）配置 `delay_ms`、`jitter_ms`、`loss_pct`，比如 `{"network":{"team":{"delay_ms":24}}}`。硬件 TCP 不应用这些 UDP 条件。非零条件需要带 NET_ADMIN 的临时辅助容器；该权限不授予球员镜像。

## 独立机器人

可以在部署计划中用 `remote` 绑定独立主机：

```json
{
  "host": "192.168.10.20",
  "address": "192.168.10.20",
  "targets": {"red_1": "192.168.10.21"}
}
```

`host` 是 Arena 本机硬件监听和裁判回报 UDP 3939 的绑定地址；可选的 `address` 是发给端点的地址，省略时沿用 `host`。`targets` 为各独立席位接收官方裁判 UDP 3838 的目标。地址须为数字形式的私有 IPv4。目标需彼此不同，且不能与本机地址或比赛网桥重叠。独立端点单独占一方；其余席位仍填在 `robots`。含独立端点的部署不接受非零弱网条件。

独立端点模式需要 `--fleet-assignments /private/path/assignments.json`。指定文件必须不存在，其父目录须由运行进程的用户所有、权限为 `0700`，并且位于比赛输出目录之外。Arena 原子发布权限为 `0600` 的文件，内容是 `{schema: 1, match_id, assignments}`；`match_id` 等于本场输出目录名，`assignments` 以席位 ID 为键，每项为 `{robot, identity}`。`robot` 含本席的 mTLS 硬件与裁判设置，`identity` 含 `ca.pem`、`cert.pem` 和 `key.pem` 的文本。调用方把对应分配交给本席的受信端点。Arena 退出前移除该文件；不要保存到赛果或打印到日志。

## 验收和故障定位

入口输出 JSON 状态。本场有效物理配置在 `match.yaml`，运行时固定的镜像 ID 与网络条件在 `fleet/lineup.json`，主机与容器的诊断分别在 `host.log`、`docker-logs/`。核对本场 `match/match_result.json` 的标识和终态，导出的回放在 `replay.html`。`SIGINT` 或 `SIGTERM` 请求 Arena 停止本场并回收后退出。退出码 `78` 表示不能确认回收，应从报告的 `run_id` 核实本场资源再启动下一场。

从 Arena 根目录运行 `python3 -m pytest tests/launcher/test_fleet*.py`。加 `EFC_TEST_NETEM_DOCKER=1` 可使用 Docker 验证队内隔离、GC UDP 与硬件 TCP 分流、弱网和取消回收。
