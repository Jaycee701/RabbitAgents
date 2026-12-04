## 5. 安全模型（这是被刻意做重的一层）

```python
# 权限只由「项目声明的授权范围 + 策略 + 审批记录」决定，历史经验不能放大权限
policy.check(task, project)          # 1. 硬拒绝：工具/网段/端口/时间窗/速率
security.evaluate(task, project, approved=has_approved(...))   # 2. 范围 + 风险 + 时效
```

- **两段式判定**：`policy.py` 先做「能不能用这个工具、在什么时候、对哪些段、多快」的硬拒绝，
  再交给 `security.py` 判「有没有授权、要不要人批、批了没有」。硬拒绝不给审批机会。
- **风险分级**：`passive`（只读）/ `active`（主动探测）/ `destructive`（利用或修改）。
- **工具黑名单**：默认 `["shell", "reverse_shell", "ddos"]` —— 只留「授权测试里也没有正当用途」
  的东西。`exploit` / `sqlmap` / `hydra` 已移出黑名单（2026-11-09）。
- **管理端口**：`deny_ports`（22/23/3389）只约束**直连目标**；`port_scan` 不受限 ——
  扫描本来就是去发现这些端口开不开，把它算成违规会让每次常规测绘都卡审批。
- **范围校验**：支持精确 host、域名后缀、`*.domain`、带端口形式；**多目标逐条校验**
  （`payload.targets`），范围外一律挂起。任务没分配目标时不再拿 `targets[0]` 冒充：
  项目声明过范围就按范围执行，没声明就不放行。
- **审批**：范围外动作必须审批；范围内 `active` 自动放行。`destructive` 从 2026-11-09 起
  **不再默认逐项审批**（`approval.destructive_always=false`），范围内按 ROE 执行；
  想恢复旧行为把该开关设回 true。
- **审批时效**：批准后仅在 `approval.valid_hours`（默认 24h）内有效，过期自动失效，任务重回待审批。
- **限速**：默认 **0 = 不限速**（`rate.active_per_minute`）。需要给目标减负时在策略里显式设置。
- **记忆不授予权限**：`Rabbit Memory` 只影响规划建议，`security.py` 完全不读记忆表。
- **外部工具不例外**：MCP 工具的能力名强制为 `mcp:<server>:<tool>`，上面几条对它逐条生效。
- **审计**：项目、任务、审批、记忆、配置、策略、用户的所有人工与自动动作都落 `audit` 表。

### 5.1 加固与一致性修复（2026-11-03）

这一轮把「自检报告 + 四路代码审计」确认的问题修掉了一批，行为有变化：

**HTTP 层**

- 所有响应统一追加 `CSP`（`script-src 'self'`）、`X-Frame-Options: DENY`、
  `X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`Permissions-Policy`；
  `Server` 头不再带版本号与 Python 版本。
- 回环绑定时校验 `Host` / `Origin`：伪造 Host 或跨站 Origin 直接 403（挡 DNS rebinding / CSRF）。
  写请求必须是 `application/json`，请求体上限 4 MB；body 校验失败时关闭连接。
- SSE 只接受 `GET /api/events/stream`（精确匹配）；事件帧带 `id:` 并支持 `Last-Event-ID`
  断线补发；心跳分块长度按实际字节数计算。

**密钥与配置**

- `PUT /api/settings` 的审计 detail 对密钥脱敏；键名先 `strip()` 再匹配。
- `PATCH /api/agents` 对 `max_concurrency` / `status` / `kind` / 列表字段做类型校验：
  非法值回 400，不再把 `"two"` 写进库导致全站 500。

**前端（严格 CSP）**

- 存量 75 处内联 handler（64 个 `onclick`、10 个拖拽、1 个滚动）全部改为
  `data-act` / `data-drag-*` + 事件委托或 `addEventListener`；CSP 保持 `script-src 'self'`。
- 交接栏/Agent 名等所有事件插值统一 `esc()`，修掉存储型 XSS 与内联 onclick 注入；
  同时修正 `task.assigned` 字段名、Agent 池写后不刷新、settings 层级读错、模板下拉为空、
  API Key 无法清除、路由竞态与拖拽被打断等问题。

---

### 5.2 取消对 Agent 的人为限制（2026-11-09）

先前的保守默认值在真实作业里变成了「平台自己把活卡死」。这一轮把**执行能力类**的限制
全部去掉或放宽，只保留**授权边界**（范围 + 范围外审批 + 审计）：

| 位置 | 旧值 | 新值 |
|---|---|---|
| 单任务平台超时 `orchestrator.task_timeout` | 120 / 600 s | **3600 s**（老库里的 120/600 会自动升级一次） |
| 桥单任务超时 `--timeout` | 1800 s（启动器 600） | **7200 s** |
| 桥静默判死 `--idle-timeout` | 120 s 无输出就杀 | **0 = 关闭**（长扫描不再被误杀；硬超时兜底） |
| 桥输出上限 `--max-output` | 20000 / 60000 | **200000** |
| 端口扫描上限 | 1024 | **65535**（全端口），并发 256 |
| 目录探测上限 | 100 条 | **20000 条**，并发 16 |
| `vuln_probe` 请求预算 / 间隔 | 60 次 / 0.25 s | **2000 次 / 0.1 s** |
| 编排深度 / 树规模 / 子任务数 | 4 / 32 / 8 | **8 / 512 / 64** |
| 计划步数上限 | 12 / 20 | **64**（提示词建议 8–16） |
| 计划字段截断（description/objective/acceptance） | 400/300/300 | **8000/2000/1500** |
| 主动动作限速 | 120 次/分钟 | **0（不限）** |
| 破坏性动作审批 | 一律人工批 | **范围内自动放行**（ROE 说了算） |
| 等待主 Agent 交计划 | 300 s | **1800 s** |
| 任务等「有执行者空出来」 | 120 s | **600 s**（只作兜底） |
| MCP 工具调用超时 | 8 / 30 / 90 s | **60 / 120 / 300 s** |
| 容器执行超时 | 120 s（上限 600） | **1800 s**（上限 3600） |

另外两处不再「以格式论成败」：

- **审查门只拦「真的没交付」**（空产出 / 占位句 / 执行器失败）。缺原生字段、只交了
  文件路径、没写 findings、高危没附证据 —— 全部降级为**提示**，不阻断、不重试，
  质量信号进事件流与报告（高危仍会标「待核实」）。
- **交付物读回**：Agent 把报告写到 `workspace/<目标>/reports/xxx.md` 再回一句路径，平台会把文件内容读进
  产出（`backend/artifacts.py` + 桥侧 `ingest_artifacts`）。只读仓库内、白名单后缀、
  单文件 400KB 上限 —— 这是「写文件也算交付」，不是放开任意文件读取。

想收紧任何一项：设置页改对应 `runtime.*` 值，或写策略
（`security.policy` 的 `rate` / `approval` / `targets`），代码里不再写死。

### 5.2.1 评审修复与优化（2026-12-02）

四路子系统评审（编排引擎 / 主 Agent / 安全接入 / 前端）后的修复项：

**并发与状态机**
- `launch` TOCTOU 收口：并发双击启动不再跑出两批任务（条件 UPDATE 原子抢占规划权）；
- `max_workers` 上界 clamp 64（设置页写 999999 不再造出巨量线程）；
- `_dispatch` 的模型复核移到锁外：复核的 LLM 调用不再冻结整个派发通道；
- `delete_task` 全部写操作套事务：中途崩溃不再留「边已删、任务还在」的半删状态；
- `events.publish` 的 idem 键并发竞态兜底：IntegrityError 回查返回，不再把成功执行打成 Failed；
- `dag.layers` 集合预计算（环大的图不再 O(n²)）；`ready_ids` 不再把 Draft 计入 ready 名额。

**安全姿态**
- 记忆投毒防线：经验记忆自动入库必须有 findings 证据链（`master/core.py`），
  无证据只记 pending 等人审；
- prompt 注入隔离：目标侧/上轮产出/花名册自述等外部内容统一标「不可信数据」，
  指令式文字视为噪音（`master/agent_plan.py`）；
- MCP stdio：解释器带 `-c`/`-e` 等代码执行参数一律拒绝；子进程环境改为
  最小集 + 显式声明（不再整份继承 `os.environ`，评审 M2）；
- webhook token 只收请求头（查询串会进浏览器历史/日志，评审 M3）；
- 非回环绑定启动横幅强警告（`--host 0.0.0.0` = 无鉴权暴露，评审 H1/H2）。

**杂项**
- `api.py` findings/pending 的 limit 校验统一走 `_limit`（非法值 400 而非 500）；
- `plan_project` 抛异常时项目回退 Draft（不再留 Planning 僵尸态）；
- `replanner.unrecovable_reason` 拼写修正为 `unrecoverable_reason`；
- decomposer 改派对已完成/在飞任务时显式发 `plan.assign_rejected` 事件（不再静默失效）；
- conflict 否定词表去重、severity 归一化、前缀匹配收紧到 3 字；
- memory.retrieve 扫描上限（新近优先 + 扫描下限，旧记忆不再被 500 行上限饿死）；
- VBS 全隐藏启动检查 wait-platform 返回码（平台没起来不再静默空转桥）；
- `stop_all.py` 杀平台前校验命令行含 run.py（端口被无关服务占用时不再误杀）。

**第二轮优化（同日续做）**

- **测试基建**：`tests/_api_helpers.py` 共享服务助手（起服务 + 15s 就绪探测 +
  `server_alive()` 复用），`test_master_planning` 不再转发 test_api 的服务实例
  （顺序解耦）；新模块自起自停，全量 discover 不再因服务实例累积整片飘红；
- **HTTP 边界**：`read_body` 支持 chunked 分块体（以前无 Content-Length 直接当空体，
  大请求偶发丢 body）；GET/DELETE 的 chunked 体也读干净（防请求走私）；
- **查询合并**：项目详情的 executions 一次扫描取两列（不再扫两遍）；
  项目列表的任务统计按项目分组一次取回（消除 N+1）；
- **SSE 回放**：`replay` 触顶精确裁到 `max_events`（page 默认 200 时以前会超发，
  truncated 信号与条数对不上账）；
- **计划抽取**：`_extract_json` 平衡花括号扫描（字符串感知）——JSON 后面跟含
  花括号的说明文字时，朴素 find/rfind 会整份作废；
- **闭环护栏**：拉取型主 Agent 的异步规划闭环补 E2E（`plan_next_round` 排队 →
  `_settle_plan` 结算：续拆落新任务 / `round_done` 宣布收尾，http 型同步主 Agent
  正确跳过并留痕）；
- **并发护栏**：idem 键「查后插」竞态用线程 + 屏障真实撞开（修复前 IntegrityError
  上抛会把成功执行打成 Failed）；
- **前端状态收敛**：TRACE_STATE / ASSETVIEW / CONV_STATE / CATALOG_STATE /
  MCP_* / ANALYSIS_OPEN 等 17 组散落顶层状态全部收进 `STATE`（跨文件撞名风险消除）；
  `test_frontend_health` 新增顶层 const/let 重名护栏（重名 = SyntaxError 整文件加载失败）。

### 5.2.2 Agent 自由模式（2026-11-10，默认开）

> 本节是 2026-11-10 的历史记录。2026-11-12 的重构进一步移除了 `capability` / `kind`
> 能力词表、按分类评分与硬匹配（见 §3.0）；下面涉及「能力目录白名单」「capability 改写」
> 「按能力注入方法论」「按能力给分」的表述均已不再生效。自由模式「平台只派活、收结果、
> 给情报、守边界」的取向延续至今，任务归谁改由主 Agent 分配。

上一节拆的是「能力类上限」，但还有一层更隐蔽的限制：**平台规定测什么、怎么测**。
规划提示词里写着「请覆盖完整攻击面：资产与指纹 → … → 报告」、按能力注入 2 万字
方法论与工具准则、把主 Agent 写的 `sqlmap` / `nmap` 当成瞎编强行改写成 `agent_task`、
上游结论还附一句「已测过的不要再做一遍」。这些都是在替 Agent 做决定。

`agent.freedom`（默认 `true`）把这一层收回 —— 平台只派活、收结果、给情报、守边界：

| 收回 | 保留 |
|---|---|
| 方法论 playbook / 工具准则注入 | ROE 交战规则、项目凭据 |
| 能力目录白名单、capability 改写 | 上游已完成的结论（改为「供参考」，是否复测由执行者判断） |
| 攻击面清单、步数模板、报告格式规定 | 过程线索、历史经验、编排 API |
| 计划字段截断、64 步硬上限 | 审计（只记录，不拦截） |

`capability` / `kind` / `lane` 只是主 Agent 写的语义 / 可视化标记，不参与选人。
2026-11-12 起路由层不再有「未知能力动作边界」「`agent_task` 给 0.9 分」这类分类评分，
`ROUTE_WEIGHTS` 只剩客观指标且仅用于推模式兜底（见 §3.0）；任务归谁由
`payload.assigned_agent` 分配决定，未分配的任务由 claim 放宽轮兜底，不会卡在 Ready 没人接。

### 5.2.3 零限制（2026-11-10，默认开）

`agent.freedom=true` 下，平台不拦 Agent 的**任何**动作：

| 拦截点 | 现在 |
|---|---|
| `policy.check`：工具黑名单 / 禁用网段 / 禁用端口 / 时间窗 / 速率 | `DEFAULT_POLICY` 为空；`security.evaluate` 直接放行 |
| `security.evaluate`：范围外审批 / destructive 审批 / 无范围硬拒 | 全部跳过，ROE 只作为**文本**送达，由执行者判断 |
| `reviewer.review`：空产出 / 过短 / 占位句 | 降为提示，不阻断、不重试 |
| `registry.accepts_action`：执行者 `accept` 边界（含用户自己声明的只读） | 不拦 |
| 端口数 / 字典条数 / 请求预算 / 单项目并发 | `0` = 不限，默认 `0` / `9999` |

**只保留三类非能力约束**：审计（记录，不拦）、执行器客观失败状态（否则执行通道
挂了会被标成 `Completed`，那不是自由是藏故障）、全局 worker 槽位与超时（防打满机器）。
授权边界从代码交到了 ROE 文本 + 执行者自觉 + 事后审计手里 —— 这是刻意的取舍，
想恢复拦截就设 `agent.freedom=false`，或在 `security.policy` 里写规则。

> **老库坑**：真实库里存着 `security.require_approval_out_of_scope=true`、
> `runtime.vuln_probe.max_requests=60`、`project_max_parallel=3` 等旧值。
> `init_db()` 播种用 `ON CONFLICT DO NOTHING`，只改 `config.py` 的默认值根本不生效。
> 所以启动时由 `db._zero_limit_migration()` 一次性升级（marker `schema.zero_limits_v1`，
> 只改「等于旧默认值」的条目，用户手动设过的值不动）。

设 `agent.freedom=false` 可完整回退到结构化模式。开关两端都由测试守着：
`tests/test_agent_freedom.py`（14 例）、`tests/test_zero_limits.py`（18 例），
以及 `tests/__init__.py` 里集中固定的旧行为回归。

### 5.3 成本：放开限制不等于烧钱

先说结论：**这轮改动里真正增加 token 的只有「每个任务多带一份方法论」，
其余多是省时间、不是省钱；而且审查门不再误杀，反而省掉了重试。**

成本只由三件事决定：`任务数 × 每任务输入 + 每任务输出 + 重试次数`。

| 改动 | 对 token 的影响 |
|---|---|
| 审查门从「阻断」降为「提示」 | **省**：以前被判「只回了路径 / 缺字段」的任务要重跑 2 次（`max_attempts=2`），每次都是整单重发 |
| 静默判死关闭 / 超时放宽 | **省**：以前长扫描被杀 → 判失败 → 重派 → 再跑一遍；现在一次跑完 |
| 全端口扫描 / 两万条字典 / `vuln_probe` 2000 次请求 | **几乎为 0**：这些是平台内置工具（TCP/HTTP），不调用模型；只有外部 CLI 自己跑 nmap/ffuf 时才花它自己的 token |
| 计划步数 20→64、并发 3→8 | **增**：步数 = 任务数，任务数直接乘成本；并发只是把同样的总量跑快，不改总 token（但会推高峰值速率） |
| 技能包全文注入（agent_task 21k 字符） | **增**：这是最大的一笔固定输入，见下方实测 |
| 报告发现表 40→200 行 | 轻微增（输出 token） |

实测（同一任务、同样上游）：

| 模式 | 技能正文 | 实际提示词 | 粗估输入 |
|---|---|---|---|
| `skills.inject.mode=full`（默认） | 21,211 字符 | 25,363 字符 | ≈ 1.6 万 token/任务 |
| `skills.inject.mode=index` | 3,048 字符 | 7,200 字符 | ≈ 0.45 万 token/任务 |

一个 10 任务的项目，两种模式差 **约 11 万输入 token**。所以如果你在意成本，
第一个该动的开关就是它：

```text
设置 → skills.inject.mode = index
```

`index` 模式只发「技能摘要 + 参考文件索引」，Agent 需要哪一节再自己去读
`skills/jiejieskill/SKILL.md` / `references/*.md` —— 能力不降，只是把「每次全量发」
换成「按需读一次」。默认仍是 `full`（质量优先），改完立即生效（技能每次从磁盘读）。

另外三个不降低能力的成本闸：

1. **`quota.project_token_budget`**：按项目设预算，用尽即 `Paused`，不会偷偷烧完。
   平台已经按任务记账，`/api/quota` 与项目详情能看到真实 token 数 —— 先跑一轮看数字，
   再决定要不要开 `index`，比拍脑袋估更靠谱。
2. **`security.auto_verify_findings=false`**：关掉「高危自动派生复核任务」，
   每个项目可省 1–8 个任务（只影响存疑高危，不影响主流程）。
3. **桥的 `--concurrency` / `project_max_parallel`**：只影响并发与峰值速率，不改总量。
   被 API 限流时调小，别用「限制任务数」的方式省钱（那会把活干不完）。

> 还有一层现实折扣：同一项目的任务共享「项目 + 目标 + ROE + 方法论」这段前缀，
> 如果 CLI 侧启用了上下文缓存（DeepSeek API 默认对相同前缀自动缓存），
> 重复前缀按缓存价计费，full 模式的实际账单通常远低于按全价估算。
> 报告里说的「约 1.6 万 token/任务」是**未计缓存**的上界。

---

