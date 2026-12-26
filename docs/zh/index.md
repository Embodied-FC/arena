# 本地启动器与比赛入口

Arena 主机运行球场和裁判。要让机器人上场，每台还需要一个控制它的程序。先根据手头的材料选择入口：

| 你已经有 | 下一步 |
| --- | --- |
| 只有一份 Arena 源码 | [用两台测试机体验证主机](quickstart.md)，不需要另外安装机体 |
| 阵容配置和控制程序 | [用终端运行 v3 比赛](match.md#mixed-bodies)，各席可使用不同机体 |
| 身体包和球队镜像 | 打开本地启动器，配置 [Docker 席位](fleet.md) |
| Human Player 或 Starter Team 项目 | 在 [Studio 中操控或调试](play.md)，由 Studio 启动本场程序 |
| 主办方给的观战链接、裁判链接或录像 | [观战与回放](watch.md) · [官方裁判台](referee.md) |

<a id="local-server"></a>

## 在本机启动 Arena Server

先按[比赛主机安装](../HARDWARE_HOST.md#source-install)准备环境。macOS 用户可以双击已安装的 `EFC Arena.app`。也可以从 Arena 源码目录运行：

```bash
.venv/bin/python launcher/arena-server launcher
```

高级启动器随 Arena 提供，无需安装 Studio。默认在宿主机上使用 Docker：未安装时按页面提示安装，已安装但未运行时启动 Docker，再重新检测。按[容器部署](fleet.md)准备裁判和球队镜像。选好每席身体、镜像、开球方、半场和感知权限后启动。Arena 在本场结束或取消时回收受管资源。

可以打开 `.efcmatch`，或导入 v1/v2/v3 [比赛配置](match.md)。导入 YAML 时展开为逐席阵容，默认进入外接模式；即使导入旧配置，桌面启动也按本场逐席签发 mTLS 身份。

已有独立运行的机器人程序时，选择外接模式，启动后把每席的 ZIP 只交给对应程序。`endpoint.json` 给出本席端点、硬件描述和裁判通信设置；`ca.pem`、`cert.pem`、`key.pem` 是本场凭据。使用 SDK 时将 `identity_dir` 设为客户端本机的解压目录。比赛结束后删除该副本。

关闭浏览器不会停止后台服务；需要停止时运行 `./launcher/arena-server stop --name launcher`，并沿用启动时的 `ROBOCUP_RUN_DIR` 与 `EFC_ARENA_PORT`（如果设置过）。

终端也可以管理本地实例，`start`、`status` 和 `stop` 用同一实例名称，`run` 在前台运行：

```bash
./launcher/arena-server start --name matchday
./launcher/arena-server status --name matchday
./launcher/arena-server stop --name matchday
./launcher/arena-server run --port 8798
```

`start` 打印启动器 URL 和日志路径；`run` 可按 Ctrl+C 停止。多个实例使用不同名称和端口，省略端口时可自动分配。启动器仅在本机回环地址提供页面，操作受同源限制。跨主机布置机器人请按[比赛网配置](match.md#network)设置 TCP 监听和 GC 报文目标。

<a id="architecture"></a>

## 比赛由谁启动和管理

- **Arena 桌面或终端**：配置单场比赛，托管容器或等待外部程序按公布的[逐席端点](hardware.md)接入。比赛开始后使用本场的 `watch_url` 观战。
- **Studio**：读取 Arena 的编排界面，提供本地项目绑定和 F5 调试。普通全镜像比赛由 Arena 部署。
- **League 整机赛**：一个 Worker 同时只监督一个 Arena 实例，提交部署计划，读取[运行状态与结果](contracts.md)。Arena 管理本场容器和网络。赛程、重试与结算由 League 处理。

这些入口共用 Arena 的物理和虚拟硬件。官方 GameController（GC）决定阶段、计时、比分和处罚。参赛程序读取本席观测及独立的裁判报文，全场观战和执裁各有[单独的授权](api.md)。内部调用顺序见[运行时架构](../CORE_ARCHITECTURE.md)。
