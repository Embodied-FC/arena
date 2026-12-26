# 真人操控与球队调试

想直接用键鼠与 AI 打 1 对 1，可以打开[浏览器练习赛](https://embodied-fc.github.io/practice/)。它使用独立的练习机。下面介绍本机 MuJoCo 比赛：Arena 负责球场，每个控制程序负责一台机器人。

## 在 Arena 开赛

第一次安装、还没有机体时，先做[双席接入实验](quickstart.md)。若已有身体包和兼容的控制器，可以[配置自己的阵容](match.md#mixed-bodies)。

用 Arena [本地启动器](index.md#local-server)为每席选择机体和 Docker 镜像，或选外接模式连接已有控制程序。全部就绪后自动开球。键鼠不会自动分配给某个球员。人工执裁见[裁判台专用入口](referee.md#manual-referee)。

## 用 Human Player 控制一席

Human Player 是独立的机器人应用，Arena 源码不含这个项目。需要已有的 Human Player 源码、Studio CLI、Arena 主机、比赛用 `t2/v1p2-games-2026` 身体和匹配的 T2 运控及固件。按该项目的 README 准备环境和追球对手；`booster-t2` 的关节约定与这套运控不同。

进入含 `efc.yaml` 和 `practice.efcmatch` 的 **Human Player 项目目录**运行：

```bash
efc robot list
efc match validate practice.efcmatch
efc run
```

确认列表中有比赛用的 T2 身体、预检通过后再启动。Studio 会把真人程序接到 `blue_1`，其余九席由 Chase Ball 控制。点击操控页的球场以获得输入焦点。浏览器未自动打开时，使用终端的 `Human Player practice` 地址。

| 操作 | 键鼠 | 标准手柄 |
| --- | --- | --- |
| 移动 | WASD | 左摇杆 |
| 转向 | 鼠标或 Q / E | 右摇杆 |
| 射门 | 空格 | RT |
| 切换自动追球 | C | RB |

按 X 停步会清除尚未执行的射门。已开始的手动射门会完成，裁判撤销行动许可时切回站稳。页面失焦、手柄断开或裁判重新许可后，需重新输入。用 Ctrl+C 结束本地练习。

操控页根据本席感知重建场景，球离开视野后可能消失。要查看全场，另开[观战页](watch.md)。参加主办方安排的比赛时，让启动方把 Human Player 绑定到指定席位，不再启动自己的练习场。

## 在 Studio 调试自己的球队

按 [Studio 本地比赛指南](https://github.com/embodied-fc/studio/blob/HEAD/docs/playtest.md)配置 [Starter Team](https://github.com/Embodied-FC/starter-team)、比赛机体和运控。打开项目，按 **F5**。默认由 Starter Team 对阵 Chase Ball。选择蓝方球员，在蓝图中查看它实际执行的分支，用观战画面对照机器人动作。按 **Shift+F5** 结束调试。

策略选择射门、运控执行动作、机器人碰到球是三件事。前两项查程序的 Trace 和技能回执；实际触球查主机记录，进球是否有效以 GC 为准。需要直接调试物理时钟时，可从终端[启动调试场次](match.md#local-debug)。
