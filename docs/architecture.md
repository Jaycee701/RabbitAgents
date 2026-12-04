## 2. 与架构文档的对应关系

| 文档层次 | 本仓库实现 | 位置 |
|---|---|---|
| 01 Web 控制中心 | 浅色画布控制台：分段侧栏 + 模型 chip 条 + 三列流程板 + 底部交接栏，SSE 实时刷新 | `frontend/` |
| 02 Rabbit Master 主 Agent | 8 个逻辑子模块共享一个决策上下文 | `backend/master/` |
| 03 Rabbit Memory | 四类记忆 + 审核生命周期 + 词面检索 | `backend/memory.py` |
| 04 Orchestrator 调度引擎 | DAG 拓扑调度、并发槽位、超时与故障恢复、死局收敛 | `backend/engine.py`、`backend/dag.py` |
| 05 Agent 执行与接入层 | Native 真实工具 + HTTP Adapter + 拉取 Worker + MCP 网关 | `backend/runtimes.py`、`registry.py`、`workers.py`、`mcp.py` |
| 06 安全与工具控制层 | 策略硬拒绝 → 授权范围 → 风险分级 → 审批时效 → 审计 | `backend/policy.py`、`security.py` |
| 07 数据与事件基础设施 | SQLite + 进程内事件总线 + SSE 扇出 + 成本记账 | `backend/db.py`、`events.py`、`quota.py` |

七个层次之间只通过明确的函数边界通信：业务层不碰 SQL 细节，调度层不含业务判断。

### 2.1 界面的四个区域

| 区域 | 内容 | 数据来源 |
|---|---|---|
| 左侧栏 | 品牌 + 额度环、模块导航（右侧挂实时计数；**攻击图 / 主 Agent 会话已迁出**，见下）、会话列表、主 Agent 状态 | `/api/overview`、`/api/quota` |
| 顶部 chip 条 | 身份（本地/免令牌）+ 执行中/待审批计数 + 新建项目（`master.llm.*` 模型预设已随「规划归主 Agent」移除） | `/api/overview` |
| 主区 | **项目流程画布**：执行者（按层或按 Agent 分组）→ 分析整合（Rabbit Master）→ 结果去向（报告 / 结构化数据 / 审计），虚线由 SVG 按卡片实测坐标实时绘制；整合卡顶部的进度环按「已完成 / 执行中」两条弧实时插值（满格转绿）；报告归档卡底部是归档箱，报告行可拖进拖出 | `/api/projects/{id}/dag`、`/api/reports` |
| 底部交接栏 | 最近一次「谁把材料交给谁」+ 最新事件 + **协作助手头像行**（2026-11-12 从侧栏迁入）+ 全部事件入口 | `/api/events`（SSE）、`/api/overview` |

画布的交互都是真的：分组下拉会重新聚合执行者卡片，`暂停动效` 只冻结连线动画不动数据，
报告行拖进归档箱会调 `POST /api/reports/{id}/archive` 改库（拖回即撤销，报告中心的表格与
`报告` 页的状态列同步变化）。拖拽期间 SSE 触发的整块重绘会被压住——否则 `innerHTML`
一替换，正在拖的那个元素连同拖拽会话一起消失。
其余页面（总览 / Agent 池 / 协作 / 记忆 / 安全 / 报告 / 设置）共用同一套浅色设计变量。

**主 Agent 任务分析卡片（2026-11-12 追加）**：项目流程画布顶部默认收起一张
「▸ 主 Agent 的任务分析与分工研判」，展开显示 `任务整体分析`（analysis 全文）与
`各 Agent 能力研判`（agent_assessment 逐条），数据来自
`GET /api/events?project_id=<pid>&limit=200` 里最新一条 `plan.analysis` 的 payload；
任务明细表新增「匹配依据」列、任务详情新增「匹配依据」行展示每步 `match_reason`。
该能力上线前创建的旧项目没有 `plan.analysis` 事件，卡片明确提示「没有分析记录」。
折叠状态存模块级变量，SSE 重绘不丢（追溯链路见 §3.0）。

**项目级视图归位（2026-11-12）**：「攻击图」（`#/graph`）与「主 Agent 会话」（`#/chat`）
本来就都依赖当前项目 —— 前者没有项目时直接显示「先选一个项目，攻击图是项目级的」，
后者首屏就是项目选择器。所以这两项从全局侧栏移到**项目流程页顶部工具条**
（与「交战规则 / 重新规划」并排，中间用竖线分隔），只在有项目时出现；点击仍走原有
hash 路由，两个组件本身不改。子视图头部补了项目名与「← 返回项目流程」按钮，
侧栏在这两个视图里高亮「项目流程」表示仍属于同一节，进出成闭环。
书签 / 刷新 / 直接改 hash 这类深链会绕过项目页，`renderProjectSubView()` 会在渲染前补一次
`loadProjects()`，避免明明有项目却落到「先选一个项目」的空态。工具条允许收缩换行，
窄屏时按钮折到第二行，不会把项目标题挤没或横向溢出。
**入口可见性（2026-11-12 追加）**：这两个是「切到另一个项目级视图」，和后面的
「交战规则 / 重新规划 / 取消」不是一类操作，所以做成带 `tree` / `chat` 图标的主色强调按钮
（主色边框 + 浅主色底 + 加粗 + 更大点击区 + hover 反馈）。hover 规则刻意与静态态写在
同一个选择器里 —— 通用 `.btn:hover` 会把背景刷回 `#fff`，分开写就会在鼠标移上去时掉色。

#### 底栏「协作助手」= Agent 池的真实投影

2026-11-12 起这一排圆头像从左侧栏迁到**底部交接栏右侧**（事件流与「全部事件」之间），
用一道分隔线隔开；侧栏腾出的高度全部给会话列表。底栏是横向单行，
头像缩到 30px、名字收进悬浮提示，超宽时横向滚动而不是截断。
它们**不是写死的占位**，就是 Agent 池里真实存在的那些 Agent，
两边同源同刷新（`/api/overview` → `registry.list_agents()`）：

- **只显示真实存在的**：平台里没有的 Agent 不会占位——早期版本常驻一个灰色「WorkBuddy」
  头像，平台里却根本没有这个 Agent，看着像坏了。
- **三态而不是两态**：在线（深色描边）／执行中（蓝色脉冲光环）／离线（降灰）。
  判定看 `status == "busy" || running > 0`，所以 Native 这类不置 `busy`、
  只靠并发计数体现忙碌的 Agent 也能正确亮起来。
- **并发角标**：右下角显示 `运行中/上限`（如 `2/3`），一眼看出负载。
- **有几台显示几台**：不做「只露 3 个 + 更多」的截断——协作规模本身就是要一眼看清的信息，
  藏进 `+N` 角标反而要再点一次才能知道接了几个终端。底栏横排铺开，超出宽度可横向滚动。
- **品牌图标**：WorkBuddy / DeepSeek Harness / Claude Code / pi 各用官方图标
  （`frontend/assets/` 下统一为 256×256 带留白、`object-fit: contain` 不裁切），
  名字对不上的仍用首字母色块——不认识的终端绝不假装"已接入"。
- **tooltip 有料**：名称、类型、状态、并发、执行次数、成功率，以及**正在执行的任务名**
  （后端 `busy_tasks` 字段，来自 `executions JOIN tasks`）。
- **排序**：执行中 → 在线 → 离线，离线的沉到最后，不挤占前排。
- **可点**：点头像跳到 Agent 池并高亮对应卡片（`.agent-card.focus`），滚进视野。

Agent 池的卡片头像与底栏用的是同一套图标逻辑（`assistIconFor`），
点过去能认出是同一个；名字对不上品牌图标（WorkBuddy / DeepSeek）的用首字母色块。

---

## 3. Rabbit Master 的八个逻辑子模块

| 模块 | 职责 | 文件 |
|---|---|---|
| Planner | 目标 → 计划（LLM 优先，失败降级启发式） | `master/planner.py` |
| Decomposer | 计划 → 任务 + DAG 依赖 + 版本记录 + 分路同伴信息 | `master/decomposer.py` |
| Router | 推模式兜底：客观过滤 + 加权排序（正常分工由主 Agent 分配，见 §3.0） | `master/router.py` |
| Supervisor | 超时检测、Agent 健康检查 | `master/supervisor.py` |
| Reviewer | 结果质量审查（不合格不许 Completed） | `master/reviewer.py` |
| Replanner | 失败后 retry / reassign / fail 决策 | `master/replanner.py` |
| Reporter | 项目级报告生成（模板拼装 + 主 Agent 汇总回填：风险等级与发现从主 Agent 报告抽回） | `master/reporter.py` + `templates.py` |
| Memory Manager | 记忆沉淀、检索、审核 | `master/core.py` + `memory.py` |
| **Conflict Detector** | 多路并行产出的一致性核对 | `master/conflict.py` |

**它们不是八个独立 Agent**，而是同一个主 Agent 的内部组件——刻意这样设计，避免多个「主 Agent」争抢控制权。

### 3.0 任务分发机制（2026-11-12 重构：移除全部分类标签）

平台**不再给任务或 Agent 打任何分类标签**。历史版本里用于**匹配选人**的
`capabilities`（能力标签）、`skills` / `affinity`（技能 / 倾向标签）、`kind` 任务类型词表，
以及按分类评分、硬匹配、能力白名单与 capability 改写整套逻辑已全部移除
（方法论技能包 `skills/*.md` 是另一回事，见 §3.5，仍保留）。现在 `capability` 不再参与
**任何分发决策**；它剩下的是「任务语义说明」与内部语义识别（风险下限 `RISK_BY_CAPABILITY`、
报告里识别汇总/风险节点、元任务判定、非自由模式下的方法论注入），以及作为 `tasks` 表的
DB 兼容列。平台不校验、不改写、**不依据它选人派单**。Agent 注册（`POST /api/agents` /
`PATCH /api/agents/{id}`）与 Worker 注册（`POST /api/workers`）即使仍收到
`capabilities` / `affinity` / `skills` 字段也直接忽略 —— 只为兼容老桥，行为不受影响。

**谁来决定分工：主 Agent。** 它先对输入目标做整体分析，再逐一研判每个 Agent 的能力，
据此分配下发。平台只做客观校验与搬运，不替它做匹配。

主 Agent 交出的计划（见 `master/agent_plan.py`）多了几个可追溯字段：

| 字段 | 含义 | 落点 |
|---|---|---|
| `analysis` | 对整个任务的整体分析：目标、关键难点、可并行的侧面、需要什么性质的能力与权限、步骤顺序与依赖、验收要点 | 计划版本 / 事件流 / 每个任务的 payload |
| `agent_assessment` | `[{name, assessment}]`，覆盖名单里**每一个**执行者（含主 Agent 自己），逐个说明适合 / 不适合承接哪类工作及理由 | 同上 |
| 每步 `assign_to` | 分配的执行者名字，必须来自可指派名单 | 解析成 `payload.assigned_agent` / `assigned_agent_name` |
| 每步 `match_reason` | 主 Agent 写的「为什么这一步交给它」，与 `analysis` / `agent_assessment` 对应 | `payload.match_reason`（`plan.assignment` 事件里的旧字段 `why` 已更名） |
| 每步 `needs` | 最低终端权限 `read\|write\|exec`，是安全约束不是分类 | `payload.needs` |

**派发链路**：

1. `master/core.py` 校验计划后，先把 `analysis` + `agent_assessment` 单独播一条
   `plan.analysis` 事件（message 也是拼好的可读文本），`plan.ready` 的 payload 也带上这两项；
   每一步的 `match_reason` 播成 `plan.assignment` 事件。
2. `master/decomposer.py` 把整份计划（含上述两个字段）写进 `plan_versions.dag`，
   并把 `plan_analysis` / `agent_assessment` / `match_reason` 逐任务写进 `payload`。
3. 分配结果落成 `payload.assigned_agent`，并**同时写进 `tasks.agent_id`** —— 这就是
   「直接分配」：任务一生成就有明确归属，界面与 API 立刻能看到分给谁，不必等某个
   Worker 抢到之后才算（`Blocked` 的下游任务同样带归属）。领取侧以
   `payload.assigned_agent` 为准：**claim 严格轮只接被分配给自己的任务**
   （被分配者离线 / 不存在时该任务留到放宽轮兜底，避免饿死）。放宽轮放开后大家一起抢，
   但 `needs × accept` 这类安全边界两轮都不放宽。元任务（规划 / 汇总）只给主 Agent
   属于执行语义，不是分类匹配。
4. 平台在派发侧只保留**客观过滤**：在线状态、并发槽位、`accept` 权限边界、
   依赖是否就绪、预指派守卫等。任务归谁完全由 `payload.assigned_agent` 决定。

**产物如何追溯**：

- 事件流：`plan.analysis`（整体分析 + 逐 Agent 研判）、`plan.ready`（payload 带
  `analysis` / `agent_assessment`）、`plan.assignment`（每步 `match_reason`）。
- `plan_versions.dag`：整份计划版本快照，含 `analysis` / `agent_assessment`。
- 每个任务的 `payload`：`plan_analysis` / `agent_assessment` / `match_reason` /
  `assigned_agent`。
- 前端「项目流程」页顶部默认收起的**「主 Agent 的任务分析与分工研判」卡片**
  （从 `GET /api/events?project_id=<pid>&limit=200` 筛最新一条 `plan.analysis` 的 payload）；
  任务明细表的「匹配依据」列与任务详情里的「匹配依据」展示每步 `match_reason`。
  该能力上线前创建的旧项目没有 `plan.analysis` 事件，卡片会明确提示「没有分析记录」。

**`ROUTE_WEIGHTS`（`backend/config.py`）**：历史 30% / 负载 20% / 成功率 30% / 速度 20%，
**已移除 capability 分项**。这四项只是客观运行指标，**仅用于推模式（http/native）兜底** ——
主 Agent 未分配、或被分配者不可用时的候选排序；拉取型（claim）与正常分配路径都不依赖它，
也不参与主 Agent 的分工决策。设置页不提供权重调整。

> 下面 §3.1.1 / §3.2 / §3.3 / §5.2.x 中关于「按 capability/skills/affinity/kind 匹配」、
> 「能力标签」、「能力覆盖」、「能力词汇表」的描述均为**重构前的历史记录**，
> 现行机制以本节为准。

### 3.1 角色划分

平台**不自带任何执行器**：Agent 全部由用户在「Agent 池」添加，再指定其中一个作为主 Agent。

| 角色 | 谁 | 干什么 |
|---|---|---|
| **主 Agent** | 用户从 Agent 池里指定的那一个（`agents.role='master'`） | 承接汇总、最终输出这类**元任务**。全局唯一，可随时切换 |
| **下属 Agent** | Agent 池里其余的那些（`agents.role='worker'`） | 承接具体的执行任务；`parent_id` 记录归属哪个主 Agent |
| **平台（Rabbit Master 模块）** | `master/*.py` | 规划、拆解、调度、审查、报告。**是平台的内部逻辑，不占 Agent 席位** |

为什么移除内置的 Native Agent
---------------------------
它原本是平台自带的本地执行器（http_probe / port_scan / report_writing …）。
留着它会出现一个说不清的状态：用户没配任何 Agent，任务照样有人干 ——
但那是**平台的**执行器在干，不是用户的 Agent。用户无法确认「我的 Agent 到底参没参与」。
移除后 Agent 池是干净的：池子里有谁，任务就由谁做。

代价必须讲清：不再有内置的 `report_writing` 执行者，所以
**必须指定一个主 Agent** 来承接汇总，否则项目会在收尾阶段报错（有明确提示）。

外部 Agent 的接入形态是**拉取**而不是推送：外部 CLI 都是单进程命令行工具，没有常驻 HTTP 服务可供回调。
所以由桥作为 Worker 去 claim、执行完再 report —— 顺便复用平台既有的
「claim 前必过 `security.evaluate`」这条安全约束，换入口不等于开后门。

### 3.1.1 主 Agent 的指定与切换

```
POST   /api/agents/{id}/master     # 设为主 Agent（原子切换，旧主自动降级）
DELETE /api/agents/master          # 取消主 Agent（降级为下属）
GET    /api/agents/master          # 查当前主 Agent
```

**切换是原子的**：一个事务里把旧 master 降级、目标升为 master，
数据库上还有 `idx_agents_single_master` 部分唯一索引兜底 ——
不会出现「零个主 Agent」或「两个主 Agent」的中间态。

**切换只影响之后派发的任务**。已经 Assigned/Running 的任务不改派、不打断 ——
改了会让同一个任务被执行两次。界面上的确认弹窗也把这点写明，
避免用户以为「切了但没生效」。

**派发规则**（详见 §3.0，分类标签已移除）：

任务归谁由**主 Agent 分配**决定：`payload.assigned_agent` 指向谁，claim 严格轮就只放给谁；
被分配者离线 / 不存在时任务留到放宽轮兜底。平台不再按 `capability` / `kind` / `skills` /
`affinity` 分类选人，只保留在线、并发、`accept` 权限边界、依赖就绪等客观过滤。

元任务（规划 / 汇总 / 最终输出）仍只派主 Agent —— 这是「需要全局视野」的执行语义，
不是按能力标签匹配。推模式（http/native）在主 Agent 未分配时才用 `ROUTE_WEIGHTS`
的客观指标兜底排序，权重不参与分工决策。主 Agent 不需要声明 `report_writing`：
「是主 Agent」本身就等于具备承接元任务的资格，不用再补任何能力标签。

### 3.1.2 兜底：没有可用 Agent / 主 Agent 被移除

| 情形 | 平台行为 | 用户看到什么 |
|---|---|---|
| **一个 Agent 都没有** | 创建项目直接拒绝（HTTP 500） | 「还没有添加任何 Agent。请先在「Agent 池」添加一个…」 |
| **Agent 全部离线** | 同上，拒绝启动 | 「当前 N 个 Agent 全部离线，没有可执行者」 |
| **有 Agent 但没设主 Agent** | 项目照常启动，元任务节点**快速失败**（不等 120 秒超时） | 任务 error：「该任务是元任务，但还没有指定主 Agent」+ 界面黄色警告条 |
| **项目已启动，Agent 中途全掉线** | 任务保持 `Ready`，按退避重试；超过 120 秒判超时失败 | 事件 `agent.none` 带客观原因（离线 / 并发已满 / `accept` 边界不够 / 只等拉取型 Worker claim，见 §3.0） |
| **主 Agent 被删除** | 自动摘掉主身份、清空下属的悬空归属，在事务里完成 | 接口回 `was_master: true` + hint；前端立刻提示「请重新指定一个」 |
| **主 Agent 离线但还在** | 元任务派不出去，快速失败并说明「主 Agent 不可用（离线或并发已满）」 | 用户把主 Agent 上线后，任务详情里点「重新排队」即可，不用重建项目 |

关键取舍：**元任务在没主 Agent 时不做无意义的重试**。
等 120 秒再报超时只会让用户以为平台卡了；直接失败并给出「去设主 Agent」的结论，
用户补上配置后手动重新排队，路径最短。

### 3.2 多 Agent 协同（lane 机制）

这是本项目最容易被做成「假协同」的地方，所以机制上钉死：

**拆**：主 Agent 在计划里为同一层（`depends_on` 相同）的步骤标 `lane`（编号）、
`lane_key`（execute/review/research/risk）、`lane_label`（这一路的侧重）、`role`（职责）。
它没标时，`agent_plan._fill_lanes` 按计划顺序补编号，保证「多路」这件事不会因为
模型偷懒而消失；`decomposer` 再把「同伴在做什么」写进每个节点的 `payload.peers`。

> 早期版本只生成 1 个 `agent_task` 节点，于是多个外部 Agent 只能**抢**同一个任务 ——
> 那不是协同，是竞争，而且任务被迫单线程串行。
>
> 2026-11-09 之前更糟：没有任何代码写 `payload.lane`，桥永远收到
> 「你是本次唯一执行者」，冲突检测永远因为「不足两路」直接返回 —— lane 是死代码。
> 现在规划侧补 lane、桥侧渲染分工、冲突检测按 lane 生效，三段接上了。

**派**：任务归谁由主 Agent 分配（`payload.assigned_agent`），claim 严格轮只接被分配任务，
未分配 / 被分配者离线 / 不存在的任务留到放宽轮兜底（宁可让任务有人做，也别让它饿死）。
Worker 不再声明 `affinity` / `capabilities`，平台也不按标签做「对口优先」匹配（见 §3.0）。
已被人领走的 lane 不会被第二个人领。主 Agent 分配的执行者如果暂时离线，**指派会保留**
（`payload.assign_pending`）：它上线后优先接取，其它人可兜底 —— 不再把分工决定直接丢掉。

**干**：桥把分工写进提示词——第几路、负责什么、旁边还有谁在干什么；同时把上游结论、
方法论、ROE、编排 API 一并送达。所以各路交出来的是**互补**的结论，而不是同一件事换个说法。

**汇**：最后的 `report_writing` 节点汇总全部产出。汇总前跑一次**冲突检测**
（`master/conflict.py`）：同一发现被两路评成不同严重度 → 高危冲突；
一路说「存在 X」另一路说「不存在 X」→ 软冲突。汇总节点自身不算一路（避免自证冲突），
冲突会被摆进汇总正文，而不是把矛盾段落直接拼在一起。

**契约**：每个任务带四个结构化字段（`objective` / `constraints` / `deliverable` / `acceptance`），
主 Agent 拆解时必须写清「目标是什么、交什么、什么算做完、不能碰什么」。
下游（桥、Reviewer、前端详情面板）都按这份契约核对，而不是从自由文本里猜。

### 3.3 规划模式

**只有一条路：主 Agent 拆解。**

平台不带大脑。目标拿到手，「拆几步、每步给谁」全部由主 Agent（Agent 池里指定的那个终端，
用它自己的模型）决定；平台只做三件事：把花名册给它、校验它给的计划、落库并派发。

- **没有主 Agent → 项目拒绝启动**（500，报错说清要先去 Agent 池设一个）。
- **主 Agent 是 native → 拒绝**（本地执行器不具备拆解能力）。
- **主 Agent 交不出可解析的计划 → 重试若干次后项目 Failed**，
  错误里附它最后一次输出的尾部 —— 让人能直接看到它为什么拆不出来。
- **不再有** `llm`（平台直调模型）与 `heuristic`（内置模板）两种退路，也没有「降级代拆」。

计划里每一步至少要有：`key`（唯一）、`title`、`capability`（只是主 Agent 写的
**任务语义说明**，任意字符串，平台不分类、不改写、不据此选人）、`assign_to`（分配执行者）、
`match_reason`（为什么这步交给它）、以及可选的 `needs`（`read|write|exec`，声明本步最低权限）、
`depends_on`（前置 key）、`lane/lane_key/lane_label`（并行分工）。计划整体还必须带
`analysis`（整体分析）与 `agent_assessment`（逐 Agent 能力研判）—— **先分析再分工**，
两者与每步的 `assign_to` / `match_reason` 必须能对应上（字段落点见 §3.0）。
平台校验 `needs × accept` 是否相容，不相容直接驳回。

**能力词汇表已移除**：不再有 `planner.CAPABILITY_POOL` / `KINDS` / `infer_kind`，
不再把 `nmap`/`sqlmap` 这类模型自创的能力名回落成 `agent_task`，也不再「按能力注入
方法论、工具准则与证据契约」来改写计划。`capability` 写什么就是什么，只用于阅读、
报告展示与 DB 兼容，不参与拆解与分发。

- 步骤上限 64（提示词里建议 8–16：渗透通常按攻击面拆到 10 步以上，而不是「扫一遍 + 出报告」）。
- `description` 上限 8000 字、`objective` 2000、`acceptance` 1500 —— 主 Agent 写的
  「要测什么、怎么测、交什么证据」不会再在派单前被砍掉。

意图分类（`planner._classify`）仍然保留：它只判断**用户输入的目标**属于哪一类，用于建项目前
判断是否需要授权范围；结果不写进任务、不参与拆解或派发，和上面移除的「任务类型词表」是两回事。

### 3.4 运行时编排（lead 动态派分支）

规划是**静态**的：项目启动时一次性拆出 lane 图。评估做到一半才发现新资产/新洞时，
回到规划器重排整张图代价太大。这里补了一条**运行时**通道：

- `POST /api/tasks/{id}/children` 让正在执行的 lead 任务动态派一个子任务，
  关系记 `tasks.parent_task`（列）+ 父任务 `meta.children`（列表）。
- **分支回传**：lead 执行完后如果还有分支没到终态，不落 `Completed`，而是回 `Blocked`
  （`meta.await_children=true`）；所有分支到终态后，`tick` 里的
  `_orchestration_sweep` 把结果打包塞进 `meta.children_results`，lead 回到 `Ready`
  做第二次派发 —— 这次上下文里会多一段「分支回传」，开头固定写死纪律：

  > 请先核对每个分支的交付物再汇总；不要因这条回传自动重试失败的分支，
  > 也不要因此创建额外任务；尚有分支未完成时，先说明进展。

  这段提示词用于防止 lead 把分支的「疑似」直接升级成报告结论。
- **lead 先跑完也能回传**：如果 lead 已经 `Completed` 之后才派生分支，平台会把它重新挂回
  `Blocked` 等回传（`orch.lead_reopened`），并把已收尾的项目拉回 `Running` ——
  否则「先汇总、后补分支」这条路永远走不通。
- **meta 重读**：lead 是在执行过程中派分支的，落定时必须从库里重读 `meta.children`
  —— 用派发时的快照会误判「没派过分支」，于是直接 Completed、分支结果永远回不来。
- **上限**（可用环境变量覆盖，括号内为上限）：

  | 限制 | 环境变量 | 默认 | 上限 |
  |---|---|---|---|
  | 编排深度（lead 链长度） | `RABBIT_MAX_ORCH_DEPTH` | 8 | 64 |
  | 单项目子任务总数 | `RABBIT_MAX_ORCH_TREE` | 512 | 4096 |
  | 单个 lead 的子任务数 | `RABBIT_MAX_ORCH_CHILDREN` | 64 | 512 |

  超限返回 409 + 明确文本（「深度超限 / 树规模超限 / 子任务数超限」），
  让模型自己收敛，而不是把平台打 500。默认值已经放宽到「正常多路取证碰不到」。
- **急停门控**：`POST /api/tasks/{id}/gate {"gate":"stop"}` 递归取消整棵子树
  （在跑执行记 `Interrupted`、释放 inflight），并把 lead 放回 `Ready` 带着**部分回传**去汇总。
- 子任务各自走完整的安全判定（`policy` + `security.evaluate` + 审批 + 配额），
  编排层本身是 passive 能力，风险在子任务层收口。
- 上下文里的 `context.orchestration` 会告诉外部 Agent 自己是 `lead` / `branch` / `executor`，
  以及可用的 4 个编排 API。普通执行者在有同伴在线时也会看到这份「可以派分支」的说明
  （以前只有 `is_lead` 才注入，而 `is_lead` 要等它先派过一次才会被写上 —— 鸡生蛋）。

### 3.5 技能包与工具准则

`skills/*.md` 是「方法论」而不是报告模板：frontmatter 声明 `capabilities`，
正文是执行指南。派发时 `engine._context` 按任务能力把正文注入 `context.playbook`，
外部 Agent 拿到的是「任务 + 契约 + 上游 + 方法论 + 工具准则」五件套。

**桥会把这份上下文原样拼进提示词**（`tools/bridge_agent.py: _context_block`）：
ROE、playbook、工具准则、项目凭据、上游结论与 findings、过程线索、分路冲突、
编排角色与平台 API、已审核的历史经验。以前这些只在平台侧组装、桥从不读取，
外部 Agent 实际只拿到一句任务描述 —— 这是「协同能力上不去」的最大漏点。

- **单文件技能（6 个）**：`recon`（信息收集/暴露面）、`web-vuln`（按漏洞类型的逐项清单）、
  `code-audit`、`data-analysis`、`agent-task`、`report-writing`。
- **技能包（1 个）**：`skills/jiejieskill/SKILL.md` —— 完整的 PTES 全流程方法论（约 2 万字），
  配套 `references/`（16 个方向的命令速查，约 18 万字符）与 `scripts/`
  （零依赖 `http_brute.py`、`xss_scan.py` + 弱口令字典）。
  **注入策略**：只注入 SKILL.md + 一份「参考文件索引」（路径 + 标题），
  references 正文按需读取 —— 全量展开是 18 万字符，会直接把任务挤掉。
- 用户放 `skills/custom/<name>.md` 即可覆盖同名技能；frontmatter 必须声明 `capabilities`，
  否则永远注入不到。技能包的 `references/*.md` 没有 frontmatter，不会被当成技能注册。
- 工具自身的**安全使用准则**走 `runtimes.TOOL_GUIDELINES`，
  随能力注入 `context.tool_guidelines` —— 限速、只打授权范围、异常即停这些约束
  跟着工具走，而不是指望规划器每次都记得写。
- `vuln_probe` 有**内置实现**：SQL 报错、反射 XSS、路径穿越、开放重定向、CRLF，
  只证明存在性、不利用；请求预算与间隔走设置。

### 3.5.1 findings 契约（结构化发现）

外部 Agent 的正文末尾必须附一个 ```json `{"findings": [...]}` 代码块
（`tools/bridge_agent.py: FINDINGS_CONTRACT`）。平台三条路都收：

1. 桥解析出的 `result.findings`；
2. `data.findings`；
3. 正文里的 JSON 契约块（服务端兜底，`backend/findings.py`）。

落库时统一归一化（严重度中英归一、证据形状归一、去重），并写进
`tasks.output_data.findings`。报告、看板、冲突检测、证据链都读这一份 ——
以前 `result.findings` 永远是空，报告里的「关键发现」只能靠正则猜正文。

- 每条 finding：`title / severity / confidence / target / location / detail / repro / evidence`。
- `confidence=confirmed` 只给亲自复现过的；只有迹象用 `suspected`。
- 高危/严重但拿不出**原始请求/响应** → 平台标〔待核实〕（不再阻断任务）。
- 未复现的 critical/high 会自动派生一条 `vuln_probe` 复核任务（每项目上限 8 条，
  `security.auto_verify_findings` 可关）。

### 3.5.2 资产与记忆回路

- **资产**：`assets.extract_from_result` 除原生工具的 `data.open/found` 外，也从
  findings 的 `target/location` 抽 endpoint/subdomain/IP。以前外部 Agent 的产出一条
  都进不了资产库，「下个项目接着上次打」无从谈起。
  引擎传给资产抽取的是**归一化后的 `output_data`**（含 findings）——传原始
  `result.data` 的版本里，正文 JSON 契约块里的发现一条都到不了资产库，
  界面表现为「发现 27 条、资产 0 条」。
- **findings 位置解析**：渗透类 location 常写成「POST /user_login.php（id/password 表单）」
  「/phpinfo.php:112,735」——方法前缀、括号标注、行号会剥掉，路径挂到目标主机下；
  location 不带主机时兜底到**项目授权目标**。根域名支持二级后缀
  （www.example.com → example.com，不是 com.tw）。
- **存量回填**：修复前完成的项目用
  `POST /api/projects/{id}/assets/backfill` 补跑抽取（幂等，dedup_key 去重，
  资产 id 同时写回任务 meta 供「谁发现的」溯源）。
- **记忆**：`engine._context` 会检索已审核经验（`memory.retrieve`，按能力加分），
  规划提示词里也会带上跨项目经验；`capture_experience` 默认自动入库
  （`memory.auto_approve_experience`）。以前 retrieve 没有任何调用点，
  记忆是只写不读的死数据 —— 每一轮都等于第一轮。

### 3.5.3 报告生成与发现合并（2026-11-10）

报告正文由模板拼装，但**风险等级与发现清单从主 Agent 的汇总报告抽回**——
主 Agent 有全部任务上下文，它的结论优先于模板的机械聚合：

- **风险回填**：没有 `risk_assess` 任务时，从汇总报告正文抽总体结论
  （「总体结论/整体风险/总体风险：中（Medium）」三种句式都认），
  markdown 强调符先剥掉再匹配——`**总体风险：中（Medium）**` 的星号混进
  捕获组会让等级归一成 unknown，顶层「综合风险」恒为 -（0/100）。
  派生评分 = 等级锚定基分（critical 92 / high 78 / medium 58 / low 32 / info 12）
  + min(§3 风险分级总表行数, 10)；报告里标注〔推导分〕自证来源。
- **发现合并**：按标题归一化合并（剥空白/标点/括号差异），同一发现被两路
  不同措辞复述不再重复出现；保留较高严重度、更长详情、证据并集，来源任务
  合并记录（「第 5 路…、交叉复核…」）。
- **关键发现表**带 F-xx 编号列；任务表结论清洗（跳过 "Successfully wrote…"
  等工具回显，取第一条有意义的话）；证据摘录截断显式标注完整输出的位置。

### 3.5.4 交付物读回

Agent 把报告写到 `workspace/<目标>/reports/xxx.md` 再回一句路径，平台会把文件内容读进产出
（桥侧 `ingest_artifacts` + 平台侧 `backend/artifacts.py` 兜底）。
只读仓库内、白名单后缀、单文件 400KB 上限，绝不跟随仓库外路径。


### 3.5.5 目标驱动循环与探索图（2026-11-10）

项目收尾采用 explore-decide-execute 循环：不再"跑完一轮就结束"，
而是先看**探索图**（`backend/exploration.py`，资产级测试覆盖账本）里还有多少
没测透的资产，够条件就把账本交给主 Agent，**由它决定续拆还是宣布收尾**——
平台只提供事实，不做决定。

- **探索图四态**（按资产）：`vulnerable`（有 confirmed 发现）→ `suspected`
  （只有疑似发现）→ `tested`（被已完成任务碰过、无发现）→ `discovered`
  （只是被探测到，没有任何任务真正测过）。finding 按 target/location 归到
  资产，与 `assets.extract_from_result` 同一套解析口径；"没测透"只数
  endpoint / service / subdomain（根域名/IP 是基础设施，不构成缺口）。
- **循环裁决**（`exploration.next_round_decision`）：三个门槛——至少一单成功、
  轮次未达 `loop.max_rounds`（默认 2）、未覆盖资产 ≥ `loop.min_untested`（默认 1）。
  `loop.auto_continue=false` 可整体关闭。
- **续轮规划**：轮次上下文（覆盖账本 + 未覆盖清单 + 上一轮发现清单）随规划
  提示词发给主 Agent，它有两个出口：续拆新步骤（key 加 `r{n}-` 前缀避免与
  上轮冲突，标题带 `[第n轮]` 标签），或输出空 `steps` 宣布收尾——空计划只在
  轮次 ≥2 时被接受（`agent_plan.parse(..., allow_empty=True)`），首轮空计划
  仍按解析失败处理。
- **成本防线**：续轮前过 token 配额闸门；轮次上限硬约束；全败项目不续
  （没有可续的线索）。


### 3.5.6 攻击图（`#/graph`，2026-11-11）

看板上「资产 7 个 / 发现 28 条」是两个数字，看不出**它们之间是什么关系**。
攻击图回答的是路径问题：从哪个目标进来、经过哪台机器、落在哪个接口、测出了什么。
它是独立一页（不动「项目流程」画布），随 SSE 事件实时生长。

- **不新建表**：图中每个点都是三层现成数据的投影 —— `assets.py`（资产真值，
  跨项目共享）、`exploration.py`（覆盖账本四态）、`reporter.collect_findings`
  （发现聚合）。`backend/attackgraph.py` 只做渲染前聚合，不落库。
- **固定五层，不用力导向**：`目标 → 主机 → 服务 → 接口 → 发现`。力导向每帧重排，
  实时刷新时节点会跳，看的人刚锁定一个点就丢了。层内按父节点重心排序，
  新增节点只影响它附近。
- **补边分两档**：`assets.parent_id` 有值 → `discovered` 边（真实的子域关系）；
  为空 → 按 URL 主机归属推导 `resolve` 边（接口值里的主机名/端口反推）。
  主机在资产库里根本不存在时造一个 `synthetic` 节点（虚线框 + 「推断」标记），
  统计条上单列「推断 N」—— 不假装它是扫出来的。
- **空层不乱补**：库里没有 `service` 类资产时，「服务」层整列不出现，但层标题
  照旧写「目标 1 / 主机 2 / 接口 5 / 发现 28」。看图的人能分辨"这段没有"和
  "这段没画"。
- **按宽度等比缩放**：三列发现叠起来 1500px，1080 屏上右列会被裁掉，看着像数据
  不全。默认按画布宽度等比缩（下限 `MIN_SCALE=0.45`），右上角可切 1:1 看原尺寸
  （切换后横向滚动）。详情面板开合、窗口 resize 都会重算缩放。
- **diff 绘制**：同 id 节点只更新 `transform` / `class`，新节点才建元素（带入
  场动画）。整块 `innerHTML` 重建会让所有节点回到"没有坐标"状态，CSS transition
  失去起点，图会瞬移。后端给一个 `signature`（结构指纹），没变化就不重绘。
- **空态三态**：`no-data`（从没跑过，给「补抽资产」按钮）、`findings-only`
  （有发现没资产，历史任务没做资产抽取）、`assets-only`（有资产没发现）。
- **接口**：`GET /api/projects/{id}/attack-graph?limit=400`。

这一页踩过三个"代码看着对、页面却是坏的"坑，已写成断言放在 `tests/test_graph_page.py`：
`<svg>` 没有 `hidden` IDL 属性（必须 `setAttribute`，否则 `display:none` 一直生效，
且不抛错、try/catch 接不住）；标题按字数裁中文会溢出卡片（改成按像素裁）；
画布固定宽度会裁掉右边的列（改成按宽度缩放）。


### 3.6 交战规则（ROE）与项目凭据

- 每个项目一份 `roe`：创建时按「默认 ROE 模板」渲染授权范围生成，用户可整段改写
  （`PUT /api/projects/{id}/roe`）。派发时**强制注入**每个任务上下文（`context.roe`），
  子任务与编排分支同样带 —— 子线程不带父历史，但必须带规则。
- **默认模板可改**（2026-11-12）：系统设置 → 交战规则，配置项 `roe.default_template`。
  留空＝用内置模板 `engine.BUILTIN_ROE_TEMPLATE`。模板支持 `{scope}` / `{targets}`
  （授权范围，互为别名）、`{name}`（项目名）、`{goal}`（项目目标）四个占位符；
  只替换这四个，未知占位符原样保留（没用 `str.format`，模板里写 JSON / 正则的花括号安全）。
  设置页能预览渲染结果、恢复内置模板、以内置模板为起点编辑；项目 ROE 弹窗的
  「套用默认模板」按该项目的 targets/name/goal 渲染后填进编辑框，**仍需点保存**才写库。
  该设置只影响**之后新建且没单独填 ROE 的项目**，绝不回改已有项目的 `projects.roe`；
  渲染逻辑只在 `engine.render_roe_template()` 一份，预览和套用都走
  `POST /api/settings/roe/preview`。ROE 始终是文本软约束，硬边界是 `security.in_scope`。
- 项目的 `credentials` 只注入**本项目的非元任务**（汇总任务不需要口令），
  接口只回键名与掩码，审计只记键名；跨项目读不到（没有全局凭据池）。

---

