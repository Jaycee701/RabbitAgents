## 7. API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 存活探测 |
| GET | `/api/overview` | 仪表盘聚合数据 |
| GET | `/api/metrics/quality?project_id=` | 质量基线：首次通过率 / 返工轮次 / 每任务成本 / 路由命中 / 上下文截断率 / 证据覆盖率（不传项目 ID 为全局） |
| GET | `/api/executions/{id}/trace` | 一次执行的证据链：过程步骤 + 流量留痕 + 上下文压缩记录 + evidence_refs |
| POST | `/api/projects/{id}/steer` | 给主 Agent 发一条引导（生成预指派任务，走 claim/report 链路） |
| GET | `/api/projects/{id}/steer` | 主 Agent 编排会话消息 + 会话树（主 Agent / 规划 Planner / Workers） |
| GET | `/api/agent-catalog` | Agent 应用目录 + 本机 CLI 扫描 + 已接入状态 |
| POST | `/api/agent-catalog/add` `remove` | 把目录项幂等写入 / 精确移出 `bridges.json` |
| POST | `/api/agent-catalog/generic` | 用通用通道接入未适配的 CLI（自己填命令，写 `generic_providers.json` + `bridges.json`） |
| GET/POST | `/api/projects` | 项目列表 / 新建（默认创建后立即规划） |
| GET | `/api/projects/{id}` | 项目 + 任务 + 依赖 + 最新报告 |
| POST | `/api/projects/{id}/launch` `/cancel` | 重新规划 / 取消 |
| GET | `/api/projects/{id}/dag` | DAG 节点与边（含分层） |
| GET | `/api/tasks?status=` | 按状态过滤任务 |
| POST | `/api/tasks/{id}/retry` | 人工重排队 |
| GET/POST/PATCH | `/api/agents` | 注册表 |
| POST | `/api/agents/{id}/health` | 健康检查 |
| GET/POST | `/api/memories` | 记忆查询 / 写入 |
| POST | `/api/memories/{id}/review` | 审核入库 |
| GET | `/api/approvals` · POST `/api/approvals/{id}/decide` | 审批 |
| GET | `/api/audit` · `/api/reports` · `/api/reports/{id}` | 审计 / 报告 |
| POST | `/api/reports/{id}/regenerate` | 换模板重出一版（版本递增，不覆盖） |
| POST | `/api/reports/{id}/archive` | 归档 / 取回（`{"archived":true\|false}`，只打标记，幂等） |
| GET | `/api/templates` | 报告模板列表与默认项 |
| GET/PUT | `/api/settings` | 系统配置 |
| GET/PUT | `/api/policy` | 访问策略：工具/网段/端口/时间窗/速率/审批时效 |
| GET | `/api/quota` · `/api/quota/{project_id}` | 全库用量 / 单项目预算 |
| GET | `/api/auth/me` | 当前身份（单机模式恒为本地 admin） |
| GET/POST/PATCH/DELETE | `/api/mcp` | MCP Server 登记、刷新、试调用 |
| GET/POST/DELETE | `/api/workers` | 拉取 Worker 登记与移除 |
| POST | `/api/workers/{id}/heartbeat` `/claim` `/report` | 心跳 / 领任务 / 回报 |
| GET | `/api/events` · `/api/events/stream` | 历史事件 / SSE 实时流 |
| GET/PUT | `/api/projects/{id}/roe` | 交战规则（ROE）读取 / 更新 |
| GET | `/api/settings/roe` | 默认 ROE 模板快照：模板、内置原文、占位符、示例目标 |
| POST | `/api/settings/roe/preview` | 按给定 targets/name/goal 渲染 ROE 模板（只返回文本，不写库） |
| GET/PUT | `/api/projects/{id}/credentials` | 项目凭据（只回键名与掩码，不回值） |
| POST | `/api/projects/{id}/tasks` | 手工加任务（容器驱动 / 人工补测） |
| GET/POST | `/api/tasks/{id}/children` | 查看 / 派生编排子任务（上限见 §3.4） |
| POST | `/api/tasks/{id}/message` | 给任务留言（lead ↔ 分支沟通） |
| POST | `/api/tasks/{id}/gate` | 编排门控：`{"gate":"stop"}` 急停整棵子树 |
| GET/POST | `/api/schedules` · PATCH/DELETE `/api/schedules/{id}` | 定时重扫 |
| GET | `/api/skills` | 技能（单文件 + 技能包）清单 |
| GET | `/api/projects/{id}/assets` · `/api/assets` | 项目资产图 / 全局资产库 |
| POST | `/api/projects/{id}/assets/backfill` | 存量项目补跑资产抽取（幂等） |
| GET | `/api/projects/{id}/findings` | 项目发现（与报告同一份口径） |
| GET | `/api/projects/{id}/attack-graph` | 攻击图（五层节点 + 补边 + 结构指纹，`limit` 默认 400） |
| GET | `/api/traffic` · `/api/traffic/{id}` | 原生工具的请求/响应留痕 |
| GET | `/api/traces/list` · `/api/traces/{id}` · POST `/api/traces/search` | 执行过程检索（跨任务复用观察） |
| GET | `/api/projects/{id}/todolist` · `/api/retry-policy` | 推进链 / 重试策略 |
| GET | `/api/verdicts` · `/api/verdicts/{id}` | 模型复核裁决记录（开启复核后才有） |
| GET | `/api/master` | Rabbit Master 模块与主 Agent 状态 |
| POST | `/api/reports/bulk-archive` · `/api/reports/bulk-delete` | 报告批量归档 / 删除 |
| POST | `/api/memories/bulk-review` · `/api/memories/bulk-delete` | 记忆批量审核 / 删除 |
| GET | `/api/agents/master` · POST `/api/agents/{id}/master` · DELETE `/api/agents/master` | 主 Agent 指定 / 切换 / 取消 |
| DELETE | `/api/projects/{id}` | 删除会话（级联清任务/执行/报告/审批，事件与审计保留） |
| POST | `/api/projects/{id}/retry-failed` | 把项目里失败的任务批量重排队 |
| GET | `/api/tasks/{id}` | 单任务详情（含执行记录与过程步骤） |
| POST | `/api/settings/secret` | 单独读取某个密钥明文（留审计） |
| GET | `/api/demo/bootstrap` | 演示项目引导 |
| GET | `/api/events/stream` | SSE 实时事件流（支持 `Last-Event-ID` 补发） |

---

