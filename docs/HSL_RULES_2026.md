# RoboCup HSL 2026 规则与 EFC Arena 的实现边界

以 HSL 2026 正式发布的 v1.1.1 为基准。本页是工程对照：它标出可从仿真事实直接判定的规则、需要跨帧证据或例外处理的规则，以及应留给主裁的决定。文中的 Arena 建议不等于已经实现。

## 版本与来源

- [HSL 官网][hsl]把规则和 GameController 分别指向联盟 GitHub 仓库。[2026 正式发布页][release]发布于 **2026 年 6 月 29 日**，明确说明 v1.1.1 是 2026 最终版。其[发布附件 Rules.pdf][pdf]和标签 `rules-2026-v1.1.1` 指向的 `06c44d4b0ea2fd3cd4fdcc2a7cb907f6ace400dc` 中的 PDF 逐字节相同，SHA-256 为 `38736e557fafc8570b78bb405d1e17b890276ccd786559242059476f52533588`。封面还保留 **DRAFT** 字样，仓库 README 的发布链接也没有补全；以明确标为最终版的发布页及其附件为准。
- 2026 年 12 月 21 日核对，[上游 `main`][main] 为 `b35161057a41e7c50c3db800b1653c0871dd475c`。它已切换到 2027 年文本，删除 Foundation/Advanced 配置、增加只可加入满足身高和重量条件的最小组别的要求，并拆分了各 Law 源文件。2026 模式不导入这些差异。本文的条文链接都固定在 2026 标签。
- [官方 GC v7.0.0][gc]（`f15ab3f0884812f615d14bb27ebeb00b371730e6`）是单独发布的软件。发布页称其对应 2026 赛事，发布日期是 **2026 年 11 月 23 日**，不据此推断 7 月赛事现场二进制的版本。HSL [2026 年 7 月 3 日的赛事公告][budget]明确，通信余量以 GC 报送为准，超限会执行处罚。

## 赛事配置与场地

[Law 1–2][field]、[Law 3.1–3.5][roster]。组别约束参赛机器人和人数，场型决定几何；两者必须分别配置。Middle 可用 S 或 M 场，Large 可用 M 或 L 场。以下是规则表的**示例标准场尺寸**，不是对每一场赛事的强制固定长度。

| 组别 | 身高 / 质量上限 | 每队人数上限：Foundation / Advanced | 球 |
| --- | --- | --- | --- |
| Small | 1.10 m / 15 kg | 4 / 7 | FIFA Mini |
| Middle | 1.25 m / 25 kg | 3 / 5 | FIFA 3 或 4 号，主办方统一选型 |
| Large | 1.90 m / 80 kg | 3 / 5 | FIFA 5 号 |

正式主赛同组别对阵；任一队选择 Foundation 时双方用 Foundation，但 Middle 从四分之一决赛起必须用 Advanced。场上每队最多一名指定门将，满员时必须有门将。替补名册人数无规则上限；换人须主裁批准并录入 GC，一般限 `INITIAL`、`SET` 和 `FINISHED`，移除处罚中的球员也可在短暂停比赛时换下。替补继承未服完的移除处罚，不继承被换球员个人黄牌；红牌缺席名额不能由替补填上。首局的开球权与防守方向由赛前掷硬币及选择确定。循环赛可平局；需决胜时规则允许两段等长且每段最多 5 分钟的加时和点球大战，进入加时阶段及点球大战前各有 5 分钟休息。具体赛程、组内排名与何时需要决胜由赛事配置提供，不从比赛状态机推导。[赛前会][pregame] · [Law 10.2–11][scoring] · [赛事条款][competition]

**2026 仁川世界赛的赛事配置**见[官方结果页的 Tournament Structure][results]：Small 和 Middle 打 5 轮瑞士制、Large 4 轮。胜/平/负得 3/1/0 分，同分依次比 BHN、fBHN、净胜球。种子 1–4 直进八强，5–12 打附加赛，Small 与 Middle 其余队进入 Consolation Cup。八强胜者依次踢半决赛、季军赛与决赛。这是该届赛事的编排，不写进通用单场 GC。

| 场型 | 长 × 宽 | 球门净宽 × 高的允许范围 | 球门区深 × 宽 | 罚球区深 × 宽 | 点球点距门线 | 中圈半径 | 示例线宽 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| S | 9 × 6 m | 1.8–1.9 × 1.2–1.3 m | 1 × 3 m | 2 × 4 m | 1.5 m | 0.75 m | 0.05 m |
| M | 14 × 9 m | 2.4–2.6 × 1.5–1.9 m | 1 × 4 m | 3 × 6 m | 2.0 m | 1.5 m | 0.05 m |
| L | 22 × 14 m | 2.6–3.1 × 1.8–2.0 m | 1 × 5 m | 3.5 × 7 m | 2.5 m | 2.0 m | 0.12 m |

标线属于划定的区域，尺寸从线外沿量；最小草毯外扩 1 m。S 无角弧，M、L 角弧半径为 0.5、1.0 m。人形机器人任一身体部分**在该区域或边线上接触地面**即算位于区域内；球是否在界内取决于球体向下投影与区域的重叠。球门例外，须整球由两柱与横梁内侧通过球门线外沿，进入球门体积。[场地尺寸][dimensions] · [边界定义][boundary]。Arena 应让物理、场地绘制、规则取样和录像引用同一份 `field` 与 `ball` 配置。尤其不能把涂线边界与草毯边界混为一条线。

## A｜可直接自动化

这里的“直接”指输入已明确、无需裁判判断意图。短时钟、抖动过滤等仿真容差仍应有配置和测试。

| 项目 | HSL 规则 | GC 与 Arena 的分工 |
| --- | --- | --- |
| 阶段与开球权 | `INITIAL` 可动头、校准，不得走；`READY` 通常 45 秒，可自主站位；`SET` 冻住步态，允许头、臂动作及必要起身；哨响转 `PLAYING`。下半场换攻守并由上半场未首先开球的一队先开；进球后失球方开球。无越位。[Law 7.1–7.5][clock] · [Law 8.1][kickoff] · [Law 11][scoring] | GC 管阶段、队和计时。Arena 的玩家、虚拟硬件和运控在各阶段应有不同的能力许可；不能把所有阶段压成行走开关。记录 `whistle_at` 与公开状态发布时间：中圈开球和坠球哨后 10 秒才发送 `PLAYING`，比赛计时与开球约束以哨声起算。点球条文也引用标准延迟。 |
| 时钟、短暂停、提前结束 | 常规上下半场各 10 分钟，半场休息至少 10 分钟（双方可约定缩短）；每节第一次开球前 `READY/SET` 不计时，以后 `READY/SET` 照常走表。短暂停时主表继续，副表与罚时暂停，机器人不可起身；恢复原子状态，若此前活球则放回原位。净胜球到 10 必须结束。[Law 7.1.7–7.8][clock] | 只保留一个主表权威。UI 区分 `brief stop`、`timeout`、本地 Playtest 暂停。暂停用的仿真时钟不得改变比赛时钟契约。 |
| 整球出界与归属 | 整球过边线，判给末触球对手；整球过底线且未进门，末触球来自攻方判门球，来自守方判角球。反弹碰柱、横梁或裁判且球仍在场内，通常不出界。[Law 9][out] · [Laws 15–17][boundary-restarts] | Arena 计算哪条边先被整球越过、过线点、贯穿该事件的末触球；GC 接受判决后才摆球和发布。高速斜穿角点要按首个越线时间，而非一帧同时发现越两线后优先按边线。末触球未知或无法排序时转 B/C；底线不得默认判门球。 |
| 标准定位球位置 | 边线球置于实际过线处；门球在靠同侧的球门区角，条文明确排除门线上的 T 字交点；角球置于同侧球场角；[开球、坠球][kickoff]位于中点；[点球][penalty-kick]位于对手罚球点。[Laws 15–17][boundary-restarts] | Arena 依据已确认归属摆球。门球把内侧角的坐标作为规则版本的摆点固定下来；优先用正式场型的球门区尺寸，禁止用场宽比例猜落点。 |
| 确定性计数 | 全场球差、胜负、名单人数、红黄牌累计、标准罚时与报文预算均可由状态机计算。[处罚][penalties] · [通信预算][comms] | GC 验证命令、保存比分、累计次数、报告合法动作；Arena 测试物理和所有玩家入口只应用这份状态。 |

## B｜需要连续证据、阶段上下文或例外处理

下列检测器可从仿真提供候选。只有关键证据完整且例外均已排除时才自动提交 GC；模型未标注、证据中断、多个归属同一子步时应留下待判断事件。

| 候选 | 判定和阈值 | Arena 应保存的证据或例外 |
| --- | --- | --- |
| 进门与有效进球 | [Law 10.1][scoring]：整球进门且进球方无导致本次进球无效的在先犯规；判罚后的意外进门也可能无效。失球方获开球权。 | 分开存 `goal_crossing` 和 `goal_awarded`。逐物理子步记录首个过线时刻、球体和门框几何、触球链、已有主裁叫停和本次定位球约束。甩帧后不能靠球心位置倒推有效进球。 |
| 中圈开球与坠球 | [Law 8.1–8.2][kickoff]：防方在己方半场且在中圈外；攻方最多一人在对方半场的中圈内，该员如在 `SET` 被确定则必须开球。球被踢且明显移动或哨后满 **10 秒**即进入比赛，站位限制随之解除。禁止直接射进对方门：开球队场上 **≥3** 机器人时须有两名不同机器人触球；**≤2** 时开球者须在圈外至少触球一次。坠球双方均在本半场且圈外，哨响即活球，可直接得分；直接干扰可重踢。 | 活球与进球资格是两件事。记开球人、站位和在场人数，用球位与触球链持续判断，不能清除 GC 子状态就丢掉射门资格限制。该段未说明开球直接乌龙及禁止直进对方门后的归属，需赛事裁判确定，不能自行套用其他联赛的规则。 |
| 任意球 (free kick) | [Law 13][free-kicks]：角球、门球、推人任意球可直接进对方门；边线球为间接球，须另一球员触球才能得分。直接从任意球进自家门判对方角球；间接球直进对方门判对方门球。攻方未在 **45 秒**内执行时球恢复活球，守方若先触球可直接进球。 | 先停球摆球再恢复。攻方明显移球才结束重开约束，起身动作碰球例外。防方通常退到以球为中心的中圈半径外；自家门线上两柱间是例外，罚球区内的进攻任意球另要求退到区外；门球用整个罚球区。已在避让区且马上尝试退出，未及退出即被开球，不罚；违规直接干扰才重踢并单独罚球员。追加犯规不叠加任意球。 |
| 边线球、门球、角球二触 | [Laws 15–17][boundary-restarts]：边线球进场才是活球。开球队在第二次触球时场上 **≥3** 机器人，开球者未经另一球员触球又触球，判对手间接任意球。按手抛边线球须面向场内、两脚各有部分在线上或场外地面、至少单手持球、从后越头抛、**10 秒**内放球，违规按 Law 15 处理。 | 按接触事件去重，不能把连续一脚接触当两次。记录球重进场时间、身体区域、站位、队伍当前在场人数。手抛能力缺失可使其不可选，但不能把脚踢的重开叫作普通直接任意球。 |
| 比赛内点球 | [Law 14.1][penalty-kick]：活球时防守队在己方罚球区内犯应判直接任意球的犯规。主罚前除守门员与唯一罚球者的例外，其他人须区外、罚球点后且离点至少一个中圈半径；所有非门将在点后。门将双脚在门线，球未被攻方触及前不能离线或扑倒，违规直接判攻方进球。第一触球后球完全停下、主罚者在球明显动后再触、出界、进球或 **60 秒**到期，点球结束；二触无进球，不追加普通任意球。 | 记录脚地接触、球与门线、首触与二触顺序、停球、各球员站位及门将动作。正文 `READY` 明写 **30 秒**；同 tag 的未引用 `PenaltyKickSetupTime` 宏及 GC v7 配置均为 **45 秒**，实现须显式说明选用哪一口径。 |
| 点球大战与终场延长 | [Laws 7.9–7.10][period-end] · [Law 14.2][shootout]：半场表归零若球仍在动，则延至停稳或整球出界（合法进球照计）；点球阶段含 `READY/SET` 均延至该点球结束。点球大战同一球门、每队先踢 **3** 次、可数学锁定提前决胜；每队预报至多 **6** 台，每脚选一个主罚和一个门将，限 **60 秒**。仍平则最多 **3** 轮突然死亡，按进球、门将封堵、触门柱、从柱旁越底线、其他踢球、未踢依次比较，仍平由裁判掷硬币。 | 归零是触发检测，不等于吹停，球速容差和持续窗口属于 Arena。点球大战除分数还要记录单脚分类证据，不能拿普通进球逻辑代替；掷硬币结果由裁判输入。 |
| 局部 / 全局僵局 | [Law 8.3][stuck]：球 **10 秒**无明显运动且有机器人靠近，移除最近者，球原地、移除后接着踢；**30 秒**没有机器人到球 **1 m** 内则停赛并坠球。 | 全局用持续距离；局部“明显运动”“靠近”和几何距离应用可调口径，明确它们不是额外官方阈值。无有效活球时间、摆球帧、噪声或最近者并列时不能自动累计。 |
| 站位、离场、无能力 | [Law 12.5][infractions]：`SET` 出涂线场地可判非法站位；`PLAYING` 离开草毯、卡门柱/网 **>5 秒**、肢端缠网可判离场。`SET/PLAYING` 己方球门区最多 **3** 人；多余者在 `PLAYING` 按进入顺序、`SET` 按最贴边判，受推入者有 **5 秒**退出，摔倒则从起身后计。失能含停止活动 **10 秒**或断电；倒地 **20 秒**没尝试起身或起身失败 **3 次**（初期受干扰 **4 次**）；持续过宽站姿 **>10 秒**，约 **1.5 倍肩宽**只是指导值。 | 姿势、真实地面接触、同场状态、活动/找球、起身动作和失败回执要按席位积累。不能用原地等待或遥控输入失联直接推断失能。合理回场、被推、主动搜索/跟踪球、门将在点球时积极防守都须作为例外。 |
| 抱球、手球、推人 | [Law 12.5.7–12.5.10][infractions]：凸包覆盖球超过一半即可能抱球，不要求发生接触；一般限 **5 秒**，门将至少一脚在己方罚球区内限 **10 秒**。短暂松开再抱合并计时；倒在球上或球夹腿不是抱球。门将在己方罚球区可用手；倒地或起身时的意外手臂接触不罚，但因此打进对方门仍不计，改门球。推人须为使对手失稳的力或持续 **>5 秒**的接触。 | 标出身体部件、几何覆盖、姿态、接触时间与方向、受力和因果。正面相抵通常不罚，显著速度/力量不对称除外；被推者不能同时是施推者，静止或有效踢球动作有例外。故意动作、因果模糊或“直接干扰”交主裁。手球致乌龙照计且不罚手球；非法防守者乌龙也照计。 |

[Law 12–13][free-kicks] 的出罚与重开不是同一个动作：活球时，犯规在球附近（该场中圈半径内）通常停止、处罚并给对手任意球；远处通常只罚人。需结合专门条款和有利原则决定球权、退回位置、是否判点球、是否保留原重开。推人任意球原则上留球原处，因推人显著移球应复位到犯规时刻；一般任意球从犯规点，进攻方在对手罚球区内获间接任意球时移到最近的平行于门线的区线，防守方在己方球门区内的任意球可在该区内取点。死球时的犯规不改变既定重开。

## C｜应给主裁的决定，并执行处罚与回场

[Laws 5–6][judgment] 将判罚、暂停、重开和有利原则的最终决定交给主裁，GC 操作员按裁判叫法录入；正式条文不以赛中录像推翻主裁裁决。Arena 的回放可以提供证据、对齐判决时刻和调试检测，不能把复盘结论自动改写成正式比分。应保留以下人工入口：

- 证据不确定的最后触球、故意手球、显著推挤/妨碍、犯规有利及是否收回、故意干扰、危险动作、抱球争议及球夹腿的 `Clear Ball`；外部干扰或事故、赛程资格、球队或人类处罚亦一样。
- 时钟补时以整分钟计，通常在半场最后一分钟宣布，由主裁裁量。每队全场一次不超过 **5 分钟**的队伍暂停，只在规定停球窗口可叫，暂停回到本次停球的时刻，恢复由另一队开球。提前结束后另一队有最多 **2 分钟**且不能超过原截止时间。裁判暂停用于特殊情况，可多次；结束后双方 **2 分钟**内准备，原有开球队则保留，否则坠球；故障持续 **10 分钟**应问技术委员会。[Law 7.6–7.7][timeouts]
- 例外批准：抬走危险机器人、因纠缠请两队分开机器人（不罚，放回时不能让任一队获益且距球至少 **0.50 m**）、换人和换门将、坏球更换、严重或反复不当行为的黄红牌。球踢坏时，活球通常坠球，原为死球则按原重开；点球前进且未碰任何球员或门框时坏球则重踢。[Law 2][ball] · [Law 3][roster] · [Law 12][infractions]

**处罚/回场应单独建模。** `Motion in Set` 是 **15 秒原地罚**，允许尝试起身；一般是 **45 秒起的移除罚**，每次计入累计的同队追加违规使后续适用罚时多 **10 秒**。非法站位、失能、请求抬走、局部僵局不增加队伍累计。标准移除罚可以在队区维护；机器人整个在草场竞技边界外、放在**己方半场、边线罚球点同高度**、面向对侧边线的位置，拥挤时找己方半场附近空位。放妥并报告 `Ready` 才启动罚时；`SET`、短暂停时罚时不走。队员擅自干预已开始的服罚应警告并重置罚时。计满后解除处罚并让机器人自行回场。原地罚和标准移除罚半场结束清除；黄牌随同一球员跨半场与替换保留，第二张黄牌等于红牌，红牌整场不得替补。[Law 12.1–12.4、12.7][penalties]

因此，状态至少区分 `原地罚`、`已移除等就绪`、`服罚计时中`、`计满等解除`、`已放行正在回场` 与 `红牌退出`。现有 GC 内核的 `Unpenalize` 第一次可用于开始计时，计满后的调用才解除；页面应按实际动作显示“已就绪，开始计时”与“解除处罚”。[GC 解罚动作][gc-unpenalize]不回改队伍累计；判错的处罚按 Law 12.7 仍先移出放到指定点再解除且不计累计，Arena 需要明确纠错的提交路径。Arena 若仍只锁席位的指令、让受罚机器人留在场上参与碰撞，不能称为官方移除罚。

## 感知、通信和人控模式

- [Law 3.7–3.9][sensors]：正式参赛禁止外部电源、场外感知/运算、遥控与远程大脑。相机在头部、可见光、联合视场连续；正文上限水平 **220°**、垂直 **160°**，仅转动相机与头所得动态联合视场上限 **340° × 220°**。同节 RGB 相机汇总表另列 **180° × 140°**，正文未解释二者关系；配置时并列保留这两个口径，实机提交请按赛事验机解释。支持关节/电流等自身感知、相对 IMU、头部麦克风、触觉；禁止使用磁罗盘的绝对方位，近距一维测距最多 **4** 个。裁判、观众、回放拥有的全场状态不进入球员观测；即使筛过 FoV，提前给全局定位、准确物体坐标或对手信息依然是赛场感知的仿真代理。
- [Law 3.9.3–3.9.5][comms]：允许经赛事 AP 发同队 UDP 广播，端口 `10000 + GC 队号`，负载最多 **512 bytes**，不得单播或 ad-hoc。每队合计 **12,000** 包，按 `READY/SET/PLAYING` 计，补时每分钟加 **600**，进入加时共加 **6,000**；点球大战不计。超出包数或包长按 Law 12.9 及 GC 清零该队本场进球。比赛 GC 广播 **2 Hz**，机器人需回报状态；每机器人可向单一队内有线端点单向输出至多 **1 包/秒**调试数据，这不是外部控制或相互转发的豁免。仿真若开放队内通信，计数须位于裁判掌控的收包点，规则入口不能因选择 Web、本地进程或虚拟硬件而绕过。
- **EFC 人控、混合对抗及 Playtest** 可以借用同一场型与裁判原语。它们的浏览器 `SeatObservation`、接入令牌、技能队列、VR 和玩家摄像机是 EFC 游戏接口；不应算作 HSL 合规传感器或合法 GC 球员报文。分别记录 `规则版本`、`对局模式`、`控制来源`、`感知配置` 与 `通信策略`；用“按 HSL 规则模拟”的标签描述可证实的规则范围，避免把自主/人控的对局都叫正式 HSL。

## Arena 的裁判实现

| 层 | 可核对的现状 | 补齐规则时归属 |
| --- | --- | --- |
| 官方 GC 内核及本地封装 | [`gc/game_controller_core`](https://github.com/embodied-fc/arena/blob/HEAD/gc/game_controller_core/src/lib.rs) 有阶段、比分、计时器、判罚计数与合法动作，代码中也有补时、暂停、换人、点球大战和队内通信预算。[JSON 命令入口](https://github.com/embodied-fc/arena/blob/HEAD/gc/src/main.rs)仅开放一部分，并启用了 `no_delay`，可用 Arena 名册覆盖官方人数。 | GC 继续作为比分、状态、表和罚时权威；把未接动作按规则接出，不能用工作台另外存一份比分。选定规则版本后固定该版时序。 |
| Bridge、自动判罚和物理 | [`OfficialGameControllerBridge`](https://github.com/embodied-fc/arena/blob/HEAD/workbench/official_gc.py) 用仿真步推进 GC，开启 `auto_finish` 并用工作台半场时长，按回执投影。[重开追踪](https://github.com/embodied-fc/arena/blob/HEAD/workbench/restart_law.py)记录开球、界外球和任意球的触球证据，活球后继续核验进球资格；证据不足交主裁复核。几何出界仍有 margin，末触球未知的底线球可落到默认门球。[自动候选器](https://github.com/embodied-fc/arena/blob/HEAD/workbench/automatic_calls.py)支持部分明确离场与倒地失能，遇外部碰撞、近球需追加任意球等情况转人工。 | 自动判定的信号是比赛线程每个物理子步的观测；球入网仅是候选，先授权判决再提交。物理摆位、移出、复位、回场局部感知与虚拟硬件门控均归 Arena。达到半场时按球停/出界、点球完成与规则例外吹停。 |
| 控制台与记录 | [裁判台 `/gc`](zh/referee.md)显示比分、合法动作、判罚和日志。本地是 v7 内核的 JSON 包装；独立的[外部 GC 接收器](https://github.com/embodied-fc/arena/blob/HEAD/robocup_core/arena/game_controller.py)只解析 UDP v19，而[官方 GC v7][gc]的 UDP 线协议是 v20，不能把内核接入视为 v20 兼容。 | 单场指定唯一 GC 权威；日志将 `physics_evidence → referee_call → gc_accepted/rejected → placement_applied` 对齐到同一场次、阶段、仿真时刻与判罚身份。只把获准的角色状态/哨声流发布到对应席位；录像可见真值和队内通信预算必须分开。 |

[hsl]: https://hsl.robocup.org/
[release]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/releases/tag/rules-2026-v1.1.1
[pdf]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/releases/download/rules-2026-v1.1.1/Rules.pdf
[main]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/compare/rules-2026-v1.1.1...b35161057a41e7c50c3db800b1653c0871dd475c
[budget]: https://hsl.robocup.org/2026/07/03/gamecontroller-and-message-limit/
[results]: https://hsl.robocup.org/robocup-2026/results/
[gc]: https://github.com/RoboCup-HumanoidSoccerLeague/GameController/releases/tag/v7.0.0
[gc-unpenalize]: https://github.com/RoboCup-HumanoidSoccerLeague/GameController/blob/f15ab3f0884812f615d14bb27ebeb00b371730e6/game_controller_core/src/actions/unpenalize.rs
[field]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/environment.tex#L5-L282
[dimensions]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/environment.tex#L73-L192
[boundary]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/environment.tex#L209-L217
[ball]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/environment.tex#L240-L282
[roster]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/robot_players.tex#L3-L128
[sensors]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/robot_players.tex#L155-L299
[comms]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/robot_players.tex#L301-L376
[judgment]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/judgement.tex#L24-L88
[pregame]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/judgement.tex#L191-L198
[clock]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/game.tex#L4-L179
[timeouts]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/game.tex#L120-L172
[period-end]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/game.tex#L175-L195
[kickoff]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/game.tex#L198-L305
[stuck]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/game.tex#L309-L342
[out]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/game.tex#L343-L363
[scoring]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/game.tex#L365-L396
[penalties]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/game.tex#L398-L484
[infractions]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/game.tex#L486-L615
[free-kicks]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/game.tex#L617-L730
[penalty-kick]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/game.tex#L733-L787
[shootout]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/game.tex#L789-L833
[boundary-restarts]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/game.tex#L836-L922
[competition]: https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/rules-2026-v1.1.1/rules/competition_rules.tex
