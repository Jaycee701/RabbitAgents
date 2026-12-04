# RabbitAgents 审计与修复报告（2026-11-03）

- **对象**：`D:\wordbuddy2\2026-11-02-10-19-35\RabbitAgents`（零依赖 Python + 原生前端）
- **方式**：主 Agent 先做基线侦察与运行时复现，再把审计拆成 4 路下发给子 Agent
  （调度引擎 / 安全与 HTTP API / Master 规划编排 / 前端与接口契约），
  汇总去重后由主 Agent 与前端子 Agent 分别修复，最后做全量回归与实测验收。
- **备份**：改动前的完整副本在 `D:\wordbuddy2\2026-11-02-10-19-35\RabbitAgents.bak-20261103`
  （仓库不是 git 仓库，备份用于对照与回滚）。
- **结论**：确认并修复 **30+ 项**缺陷，其中 P0 4 类、P1 15 类；新增 19 条回归测试，
  全量 **269 个用例通过**；关键路径（安全评估项目、Worker 领取/回报、取消、重启恢复、
  迟到回报、并发上限、离线 Agent）均做了真实运行验证。

---

## 1. 最严重的四类问题（P0）

| # | 问题 | 影响 | 修复 |
|---|---|---|---|
| 1 | LLM 模式下 bridge（`dsh`/WorkBuddy/外部 Agent）规划必然 `NameError` | 主 Agent 规划 500，旗舰"多 Agent 协同"路径不可用 | `planner.plan()` 补 `worker_count` 形参，缺省取在线下属数 |
| 2 | 旧 execution 的迟到回报可以覆盖新 attempt | 任务被旧结果写成 Completed，新执行永远 Running；取消后也能被改回完成 | 新增 `tasks.current_execution_id` 代际字段；落定前校验"执行仍 Running + 就是当前这次执行"；重排队/超时会作废旧执行 |
| 3 | 本地 `_dispatch` 与 Worker `claim` 抢同一任务互不排斥 | 同一任务两条 Running 执行、被两个执行者各跑一遍 | 两个入口统一用条件 UPDATE（`WHERE status IN (...)` + rowcount 校验），状态迁移与 execution 插入放同一事务 |
| 4 | MCP 网关可被用来起任意进程 / 读任意本地文件 | `POST /api/mcp` 的 stdio `command` 直通 `Popen`；http `url` 接受 `file://` 并把内容回显到 `last_status` | 禁止 shell/系统工具作为 stdio command；HTTP 只允许 `http/https`；错误信息不再回显响应体；`/api/mcp/{id}/call` 走策略层并落审计 |

> 说明：第 4 项的 stdio 仍允许 `python`/`node` 等解释器（真实 MCP Server 常这样启动），
> 所以它是"收窄"而不是"彻底沙箱"；单机无鉴权模型下，本机进程本来就有同等权限。

---

## 2. 调度与状态机（子 Agent A + 主 Agent 复现）

| 问题 | 触发 | 修复 |
|---|---|---|
| 本地执行超时后 `_inflight` 不释放 | 任务 Ready 但永远不再派发，项目永久 Running | 超时分支主动 `discard`，并把旧执行标失效 |
| 审批被驳回/过期后任务永久 Waiting Approval | 项目永不收敛、无报告 | tick 读取审批终态，rejected/expired 直接置 Failed |
| `refresh_blocked` 无条件写回 Ready | 并发 tick 把在跑的任务打回队列，Worker 重复领取 | 条件更新 `WHERE status='Blocked'` + rowcount |
| `check_timeouts` 按 execution 而非"当前执行"判定 | 旧 attempt 超时把正在跑的新 attempt 判 Failed | JOIN tasks + `current_execution_id` 过滤；旧执行只收掉不动任务 |
| Paused 死锁 | claim 仍从 Paused 项目领活；Paused 无恢复入口 | claim 只选 Planning/Running/Reviewing 且预算未耗尽；重排队/launch 可从 Paused 恢复 |
| `agent_metrics` 读-改-写丢更新 | 并发完成时指标大量丢失，影响路由评分 | 单条原子 UPSERT 累加 |
| 并发 tick 重复收尾 | 同一项目生成两份报告（v1/v2）、两条完成事件 | `_finish_project` 原子抢占 `Running/Planning → Reviewing` |
| 重复 launch 追加整套任务 | 同一项目任务数翻倍、各跑一遍 | 运行中拒绝 launch；Paused 改为恢复；创建失败回滚整条项目 |
| 离线主 Agent 仍被兜底派活 | 界面显示离线，实际还在执行 | 兜底分支校验 `status in ONLINE_STATES` |
| Worker claim 忽略并发/项目上限 | 一个 Worker 把整个项目领空，多 Agent 协同退化 | 平台侧校验 `max_concurrency`、`project_max_parallel`、项目状态、预算 |

---

## 3. 安全与 HTTP 层

**已修复**

- 响应头：CSP（`script-src 'self'`）、XFO、XCTO、Referrer-Policy、Permissions-Policy；
  `Server` 去掉版本号与 Python 版本。
- 来源校验：回环绑定时校验 `Host`/`Origin`（403），写请求强制 `application/json`（挡跨站简单请求），
  body 上限 4MB，非法/未读完 body 时关闭连接（避免长连接串包）。
- 密钥：`settings.update` 审计脱敏；键名 `strip()` 归一，变体键不再明文回显；
  `PATCH /api/agents` 类型校验（`max_concurrency:"two"` 不再写坏库导致全站 500）。
- MCP：`file://` 等协议拒绝；`deny` 列表对 `mcp:<server>:<tool>` 的工具短名生效；
  直调接口走 `policy.check` 并写 `mcp.call` 审计。
- 静态资源路径穿越复核（13 种变体）仍全部被 `resolve()+relative_to()` 挡住。
- SSE：只接受 `GET` + 精确路径；心跳分块长度修正（原来声明 5 实发 8，浏览器每 15s 报协议错误重连）；
  事件帧带 `id:` 并支持 `Last-Event-ID` 补发；订阅在 `finally` 回收。

**未修（有意/待后续）**

- 控制面无认证是单机设计前提；跨站面已通过 Host/Origin/Content-Type 收窄。
- `POST /api/settings/secret` 仍可看明文（本机 admin 语义），只做白名单 + 审计。
- `master.llm.base_url` 可指向内网（`llm.probe` 会探测 `/models`）；本地管理员本来就能配置，未加网段限制。
- `file_inventory` 仍可遍历任意可读目录（这是功能），只额外拒绝了 UNC/设备路径（避免 SMB 凭据外带）。

---

## 4. Master 规划 / 审查 / 报告

| 问题 | 修复 |
|---|---|
| 意图平票按字典序落到 security，"代码里找注入"被 400 拦下 | 补充 code 关键词（注入/sql/xss/越权…），平票按 bridge→code→data→security 优先 |
| `_ensure_lanes`：重复 lane、补路 key 撞车、汇总依赖出错 | lane 一律重编号 1..N；新 key 查重；汇总只依赖 dispatch 节点 |
| 计划成环/重复 key/悬空依赖仍先落库 | `apply_plan` 落库前完成校验，失败时 0 任务、0 plan_version |
| `conflict.py` 用 lane 号做 key，重复 lane 时静默失效；medium vs low 误报高危 | 改用 task id；`_is_high` 只认 high/critical |
| Reviewer：占位输出也能过、单章节报告被误杀、`"false"` 字符串不识别 | 占位拦截；章节阈值改 1；解析字符串布尔；不通过时评分封顶 60 |
| 报告严重度只认英文（高危排到 LOW 之后、高管摘要说 0 个高危） | 统一归一化（critical/high/medium/low/info + 中文别名），未知值显示"未评级" |
| findings 非列表导致报告/冲突检测 AttributeError | 统一 `normalize_findings()`，dict/str 都能安全处理 |
| 报告渲染失败后项目"结束了但没有报告" | 新增降级报告（任务明细 + 失败原因） |
| 人工重排队不重置 attempts，下次失败直接判死 | 重排队 attempts=0，历史留 `meta.attempts_history` |
| 风险分级信任 `task.risk`，`port_scan` 标 passive 即跳过范围/限速 | 能力风险下限（只许升级不许降级）；有 target 的被动任务也过范围校验 |

**未修**：多目标项目仍只测 `targets[0]`（未按 target 扇出）；LLM 流式端点不返回 usage 时 token 记 0。

---

## 5. 前端（子 Agent D 修复，保持严格 CSP）

- **存储型 XSS（P0）**：交接栏把事件 `actor` 直接拼进 `innerHTML`，注册一个名为
  `<img src=x onerror=...>` 的 Agent 并让它完成一次任务即可自动执行。已对所有事件插值 `esc()`，
  并修正 `task.assigned` 的字段名（`payload.agent_name`）。
- **内联 handler 注入（P1）**：Agent 名进入 `onclick="setMaster('...')"`，名字含单引号即
  SyntaxError、含 JS 即点击执行。已改为 `data-agent-act` + 事件委托。
- **CSP 兼容重构**：原有 64 处 `onclick`、10 处 `ondrag*`、1 处 `onscroll` 全部改为
  `data-act` + document 级委托 / 显式 `addEventListener`；`node --check` 通过，
  Playwright 实测无 CSP violation、无 pageerror。
- **SSE 断连**：后端心跳分块长度修正后，浏览器不再每 15s 重连；配合 `id:` + `Last-Event-ID` 可补发。
- **Agent 池不刷新**：写操作后重绘白名单补 `agents`。
- **设置页层级错误**：`GET /api/settings` 返回 `{settings,llm,master}`，页面按扁平 map 读导致
  "主动探测放行"永远显示"逐项审批"；已改为读 `settings.settings[...]`。
- **路由竞态**：异步渲染加 token，切页后旧请求回来不再覆盖新页面；拖拽在 `await` 后再检查一次。
- **模板下拉为空**：boot 时缓存 `/api/templates`，任务页报告弹窗与配额页都有选项。
- **API Key 无法清除**：用 dirty 标记区分"未改动"和"主动清空"，空串会显式提交。
- **1024 窄屏**：导航补 `aria-label/title`，侧栏空态不再逐字竖排。

---

## 6. 验证证据

**自动化**

```
python -m unittest discover -s tests -t .
Ran 269 tests in ~51s
OK
```

新增 `tests/test_regressions.py`（19 条）覆盖：默认配置落库、风险下限、被动任务越界、
lane 重编号/补路 key、LLM bridge 规划、落库前环校验、Reviewer 占位/单章节、
迟到执行不落定、指标并发累加、Agent 字段校验、MCP 协议/壳命令拒绝、报告中文严重度。

**真实运行（本机临时端口 + 临时 DB）**

- 安全评估项目 7/7 节点 Completed，报告 1717 字节。
- 取消项目：5 个任务保持 `Cancelled`，不再被在途执行改回 `Completed`。
- Worker 重排队场景：旧 execution 回报被 400 拒绝（`Interrupted`），新 execution 正常 Completed。
- Worker `max_concurrency=1`：连续 claim 结果为 `[True, False, False]`。
- 无 Agent 创建项目：500 且**不再留下空 Draft 项目**（回滚生效）。
- 安全头实测：`Server: RabbitAgents`；CSP/XFO/XCTO 齐全；伪造 Host/Origin → 403；
  `file://` MCP → 400；`cmd.exe` stdio → 400；`limit=abc` → 400（不再 500 泄漏 traceback）；
  `PATCH max_concurrency:"two"` → 400 且 `/api/agents` 仍 200；审计里查不到 API Key 明文。

**真浏览器（Playwright / Chromium）**

- 前端把 75 处内联 handler（64 `onclick` + 10 `ondrag*` + 1 `onscroll`）全部改为
  `data-act` / `data-drag-*` + 事件委托，`node --check` 通过，内联 handler 残留 0。
- 逐页实测 dashboard / Agent 池 / 任务画布 / 协作 / 记忆 / 安全 / 报告 / 设置 5 个页签，
  以及新建项目、报告打开与模板重出、归档拖拽两个方向、Key 清空、策略/配额保存、
  Agent 设主/上下线/删除：**CSP violation 0、pageerror 0、unknown action 0**。
- XSS 回归：把 `<img src=x onerror=...>` 与 `<svg onload=...>` 注入事件流，
  `window.__xss` 未定义、`#hdBody` 内无 img/svg 元素，显示为转义文本。
- 路由竞态：延迟 `/api/projects` 1.2s 后快速切页，2.6s 后 hash 与 DOM 一致；
  1024/375 宽无横向溢出，导航链接都有可访问名称。

---

## 6.1 改动文件

- 后端 16 个：`api.py`、`db.py`、`engine.py`、`workers.py`、`registry.py`、`security.py`、
  `policy.py`、`mcp.py`、`runtimes.py`、`templates.py`、`master/{planner,decomposer,reviewer,
  conflict,reporter,supervisor}.py`
- 前端 3 个：`app.js`（+265/−110）、`index.html`、`style.css`
- 测试：新增 `tests/test_regressions.py`（19 条），`tests/test_templates.py` 改为使用临时目录
  （原实现会 `rmtree` 仓库真实的 `templates/`，跑测试会删掉用户自定义模板）
- 文档：`README.md`（§5.1 加固说明 + 修正"内置执行器/测试数/stdio 支持"等过时描述）、本报告

---

## 7. 取舍与剩余风险

1. **严格 CSP 的代价**：前端不能再用任何内联 handler，后续新增交互必须走 `data-act` 或
   `addEventListener`；这次已把存量全部转换。
2. **MCP stdio 不是沙箱**：解释器类命令仍可启动，子进程继承环境变量；需要更强隔离时
   应把 MCP Server 放到独立低权限进程/容器。
3. **单机无鉴权**：任何本机进程都能调控制台 API；跨站入口已收窄，但多用户隔离仍未做。
4. **多目标未扇出**：一个项目声明多个 origins 时只会测第一个；报告却会列出全部范围。
5. **已收尾项目重新 launch 仍是追加语义**：会多出一整套任务；正确路径是重排队任务或新建项目。
6. **LLM usage 缺失**：部分 OpenAI 兼容端点不返回 usage，token 记账为 0，预算熔断不生效。

---

*本报告所有结论均可按仓库内文件与 `tests/test_regressions.py` 复核；审计子 Agent 的临时
脚本均在 `%TEMP%` 下创建并已清理，未改动项目数据目录。*
