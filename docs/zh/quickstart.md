# 用两台测试机体验证主机

这次实验用一台单关节机体和一台双关节机体，跑完一场 **15 秒**的本机比赛。你会看到主机等第二席就绪、自动开赛、封存赛果，最后能在浏览器打开录像。两个程序只回送关节姿态，不会追球、射门或主动维持平衡。

需要 Arena **源码检出**、Bash、Python 3.11+、`openssl`，首次编译官方 GameController（GC）还需要 Rust 1.82+ 和 Cargo。无需 Studio、独立下载的身体包或运控权重。准备三个终端，都从同一个 Arena 仓库根目录运行。

## 1. 准备主机和阵容

在**终端 A** 运行。若已看到 `Arena host is ready`，可跳过安装。使用预编译 GC 或选择 Python 解释器，见[主机安装](../HARDWARE_HOST.md#source-install)。

```bash
./launcher/setup.sh
```

下面只用仓库的测试工具生成临时机体和配置。`runs/intro` 和 `runs/first-match` 都应是新目录。演示结束前保留它们。

```bash
.venv/bin/python - <<'PY'
from pathlib import Path
import yaml
from tests.robot_fixture import mixed_match_bodies

folder = Path("runs/intro")
folder.mkdir(parents=True)
config = {
    "version": 3, "duration_s": 15, "field": "stadium",
    "referee_balance": True, "roster": mixed_match_bodies(folder / "assets"),
}
(folder / "match.yaml").write_text(yaml.safe_dump(config, sort_keys=False))
PY
export EFC_PROJECT_ROBOT_ASSETS="$PWD/runs/intro/assets"
.venv/bin/python launcher/match.py validate runs/intro/match.yaml
.venv/bin/python launcher/match.py describe runs/intro/match.yaml --check-runtime
```

`validate` 会打印配置。`describe` 编译整个球场并输出逐席 JSON：`blue_1` 的 `joints` 有一项，`red_1` 有两项。这时没有开赛，也没有控制程序。接入自己的机体时，改用[已安装的身体包](../ROBOT_BODIES.md)和 [v3 阵容](match.md#mixed-bodies)，无需导入 `tests`。

## 2. 启动比赛，先只连蓝方

继续在**终端 A** 签发本场凭据并启动主机。保持命令运行，等逐行 JSON 里的 `endpoints` 出现两席地址。

```bash
.venv/bin/python launcher/seat_identity.py issue runs/intro/identities blue_1 red_1
.venv/bin/python launcher/match.py run runs/intro/match.yaml \
  --identity-dir runs/intro/identities --out runs/first-match
```

在**终端 B** 运行[示例客户端](examples/seat_probe.py)。它通过双向 TLS 连接蓝方，读取状态，再按该席的关节顺序发回目标。

```bash
.venv/bin/python docs/zh/examples/seat_probe.py \
  runs/first-match/match/hardware_endpoints.json blue_1 \
  --identity runs/intro/identities/clients/blue_1
```

蓝方会打印 `joints=1` 和 `warmup=True`。等终端 A 显示蓝方 `ready: true`，在**终端 C** 查看主机为什么还没开球：

```bash
.venv/bin/python -m json.tool runs/first-match/match/match_status.json
```

此时 `state` 是 `preparing`，`blockers` 含 `waiting_for_robot:red_1`，`sim_time_s` 和 `gc.clock_s` 都是零。主机正在向蓝方发数据，但还不能推进物理和比赛钟。

## 3. 接入红方，观察开赛

仍在**终端 C** 运行第二个客户端。注意席位名和凭据目录必须一起换。

```bash
.venv/bin/python docs/zh/examples/seat_probe.py \
  runs/first-match/match/hardware_endpoints.json red_1 \
  --identity runs/intro/identities/clients/red_1
```

红方会报告两个关节。两席就绪后，两个客户端都会看到 `warmup=False`，终端 A 会打印带 `url` 的运行状态。可趁比赛进行时在本机打开该链接[观战](watch.md)。错过直播也可以看回放。若一直未开始，先按[比赛诊断](../MATCH_DIAGNOSTICS.md)核对 `blockers` 和凭据。

## 4. 核对赛果，打开回放

等终端 A 的命令退出，再运行：

```bash
.venv/bin/python - <<'PY'
import json
from pathlib import Path

run = Path("runs/first-match")
result = json.loads((run / "match/match_result.json").read_text())
print(result["state"], result["complete"], result["gc"]["clock_s"])
print((run / "replay.html").resolve().as_uri())
PY
```

正常结果为 `finished True 15.0`。把第二行地址复制到浏览器，拖动进度条回看两台测试机。录像按间隔采样，进度条可能止于 14.90 秒。完赛时间以 `match/match_result.json` 中的比赛钟为准。若正常完赛但缺少 HTML，检查 `export.log`，也可[从分析文件重新导出](../MATCH_RECORDING.md)。

要中途退出，在终端 A 按 Ctrl+C，再停止仍在运行的客户端。结束后清理 `runs/intro/identities` 中的临时凭据，在终端 A 执行 `unset EFC_PROJECT_ROBOT_ASSETS`。重做实验前先移走这两个运行目录。

下一步可以[拆开客户端的收发流程](hardware.md#tcp-seat-probe)，或保持同一套主机命令，换成自己的[机体和控制程序](match.md)。正式部署时只给程序对应席位的端点和凭据，不交付整个运行目录。
