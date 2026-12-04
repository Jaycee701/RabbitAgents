## 9. 测试

```bash
python -m unittest discover -s tests -t .      # 全量回归（约 50s）
python -m unittest tests.test_api -v           # 只跑端到端
python -m unittest tests.test_capability_upgrade -v   # 只跑「能力升级 / 不设限」回归
```

覆盖范围：

| 文件 | 覆盖 |
|---|---|
| `test_dag.py` | 分层、环检测、就绪判定、缺失父任务 |
| `test_policy.py` | 深度合并、工具黑白名单、禁用网段/端口、跨天时间窗、限速器 |
| `test_security.py` | 范围匹配、风险分级、审批生命周期与过期、防重复建单、多目标校验 |
| `test_templates.py` | 三套内置模板、严重度排序、未知模板回落、自定义占位符 |
| `test_quota.py` | 成本折算、按项目聚合、预算熔断边界 |
| `test_planner.py` | 输入目标意图校验、计划字段清洗（key/依赖/风险/64 步上限），不再有启发式模板与能力白名单 |
| `test_skill_routing.py` | 主 Agent 分配派发：claim 只认 `assigned_agent`/`prefer_executor`（+10/+5），skills/affinity/kind 不再计分；`_validate` 透传 analysis/agent_assessment、清 `kind`、capability 不改写；register/heartbeat 不写分类标签；花名册与 `score()` 不含 capability |
| `test_terminal_bridges.py` | 多终端桥 argv/输出解析、accept 硬边界按 `needs` 生效、分配与 `match_reason`、claim 严格轮/放宽轮、lead 偏好执行者、启动器状态机与前端图标映射 |
| `test_agent_plan.py` | 主 Agent 计划解析与指派宽容匹配、analysis/agent_assessment/match_reason 透传、两份 PLAN_SPEC 顺序、花名册只给客观字段、能力评分恒中性 |
| `test_mcp.py` | 真实 JSON-RPC 握手、Session 头、工具发现与调用、策略对 MCP 生效 |
| `test_api.py` | 进程内真服务：静态 404、策略/配额/模板路由、项目跑通、审批挂起、无令牌直连、拉取 Worker 接管 |
| `test_capability_upgrade.py` | 上下文送达桥、findings 契约、lane、离线指派保留、记忆回路、自动复核、审查门降级、多目标范围、内置 `vuln_probe`、无人工限制（超时/端口/字典/限速/交付物读回） |
| `test_assets.py` | 资产抽取/去重/凭据剔除、findings 位置解析（方法前缀/括号标注/行号）、项目目标主机兜底、回填幂等 |
| `test_exploration.py` | 探索图四态判定、未覆盖资产口径、循环裁决三门槛、空计划=收尾出口、续轮提示词注入 |
| `test_attackgraph.py` | 攻击图聚合：五层归属、父子/resolve 补边、synthetic 主机、注释值展示与合并、签名稳定、空态三态、路由 404/正常 |
| `test_graph_page.py` | 攻击图页面接线（导航/脚本顺序/样式）与三个坑的回归护栏：SVG `hidden` 特性、按像素裁字、按宽度缩放与 1:1 切换 |
| `test_reporter.py` | 主 Agent 汇总回填：结论句与 §3 表抽风险/发现、归一化、主路径优先于回填 |
| `test_metrics_quality.py` | 质量基线聚合（首次通过率/返工/成本/路由/截断率/证据覆盖）、执行证据链、上下文压缩统计、报告挂 evidence_refs 不伪造原始证据 |
| `test_master_steer.py` | 主 Agent 编排会话：预指派任务、会话树、历史注入、端到端 claim→report→回复可见、推模式让路、桥提示词不套任务模板 |
| `test_agent_catalog.py` | 应用目录与本机扫描、幂等接入/精确移除、原子写配置、坏 JSON 报错、路由不与 `/api/agents/{id}` 冲突 |
| `test_generic_provider.py` | 通用通道：配置校验与默认值、argv/stdin 两种投递、text/json/ndjson 正文抽取与回退原文、桥接线、目录双写与清理、GUI 客户端拒绝接入 |
| `test_review_fixes_20261202.py` | 2026-12-02 评审修复：launch 并发只跑一批、limit 校验 400、webhook token 不收查询串、dag 环/Draft、memory.retrieve 扫描上限、MCP 解释器参数拒绝与最小 env |
| `test_http_edge_cases.py` | HTTP 边界：MAX_BODY 超限 400、Content-Type 拒绝、chunked 分块体、Host 非回环 403、SSE 回放触顶 truncated 信号 |
| `test_concurrency.py` | 真并发：idem 键「查后插」竞态（线程 + 屏障），修复前 IntegrityError 上抛会把成功执行打成 Failed |
| `test_schema_migration.py` | schema 版本化迁移：老库（缺列、user_version=1）增量升级、重复 init 幂等、降级显式警告 |
| `test_frontend_runtime_smoke.py` | 前端加载冒烟：node + Proxy DOM shim 按 index.html 顺序拼接加载全部 JS（抓「语法合法但一加载就炸」） |

`test_api.py` 里的项目是用**真实执行器**打本机测试端口跑完的，不是 mock 返回。

---

