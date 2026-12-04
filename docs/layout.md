## 8. 目录

```
RabbitAgents/
├── run.py                    # 启动入口
├── 一键开启.bat              # 一键启动（带窗口）：平台（探活/新窗口拉起）+ 终端桥
├── 一键开启（无cmd黑框）.vbs # 一键启动（全隐藏）：pythonw 平台 + headless 桥
├── 一键关闭.bat              # 一键全停：按 PID 文件/端口定向停止平台与桥
├── check-ready.bat           # Agent 就绪自检（登录完跑这个）
├── .env.example              # 环境变量样例
├── backend/
│   ├── api.py                # HTTP + SSE + 静态资源
│   ├── catalog.py            # Agent 应用目录 + 本机 CLI 扫描 + 一键接入（含通用通道）
│   ├── metrics.py            # 质量基线与执行证据链（只读聚合，零 schema 改动）
│   ├── steer.py              # 主 Agent 编排会话（一条引导 = 一条预指派任务）
│   ├── engine.py             # Orchestrator（调度/并发/状态机/死局收敛）
│   ├── dag.py                # 拓扑分层 / 环检测 / 就绪判定
│   ├── registry.py           # Agent 注册表、主 Agent、评分与路由过滤
│   ├── runtimes.py           # Native 工具 + HTTP Adapter + 容器驱动 + MCP 分发
│   ├── security.py           # 范围校验 / 风险分级 / 审批 / 时效
│   ├── policy.py             # P7 策略引擎（工具/网段/端口/时间窗/限速）
│   ├── skills.py             # 技能加载（单文件 + 技能包 SKILL.md，按能力注入）
│   ├── findings.py           # findings 归一化 / 去重 / 证据判定
│   ├── exploration.py        # 探索图（资产级覆盖账本）与目标驱动循环裁决
│   ├── attackgraph.py        # 攻击图聚合（资产/覆盖/发现三层投影，只读）
│   ├── artifacts.py          # 交付物读回（Agent 写的文件读进产出）
│   ├── scheduler.py          # 定时重扫（once/interval/daily/weekly，max_runs 封顶）
│   ├── quota.py              # LLM token 记账与项目预算熔断
│   ├── auth.py               # 本地身份（单机模式，不发令牌）
│   ├── mcp.py                # MCP 工具网关（HTTP JSON-RPC）
│   ├── workers.py            # 拉取模式 Worker 与原子抢占（含 lane 亲和分派）
│   ├── templates.py          # 报告模板（3 内置 + 自定义 md）
│   ├── memory.py             # 四类记忆
│   ├── events.py             # 事件总线
│   ├── db.py                 # SQLite
│   ├── llm.py                # OpenAI 兼容客户端（含流式）
│   ├── config.py
│   └── master/               # Rabbit Master 八个逻辑子模块
│       ├── planner.py        # 目标 → 计划（多路 lane 拆分）
│       ├── decomposer.py     # 计划 → 任务树 + DAG + 契约字段
│       ├── conflict.py       # 分路冲突检测
│       ├── router.py         # 选 Agent
│       ├── reviewer.py       # 审查（按验收标准核对）
│       ├── replanner.py      # 失败重规划
│       ├── reporter.py       # 报告生成
│       ├── supervisor.py     # 超时与健康
│       └── core.py           # 主 Agent 统一入口
├── frontend/                 # index.html / style.css / app.js / graph.js（无构建）
├── tools/
│   ├── bridge_agent.py       # 外部 Agent 桥：6 种内置协议 + generic 通用通道 → 拉取型 Worker
│   ├── generic_provider.py   # 通用通道：generic_providers.json 的校验 / 命令拼装 / 正文抽取
│   ├── start_bridges.py      # 桥启动器/看护（交互面板 + --headless 常驻，写 data/bridges.pid）
│   ├── stop_all.py           # 一键全停（按 PID 文件/端口监听者定向，绝不按进程名）
│   ├── check_ready.py        # Agent 就绪自检（Agent 池 / 主 Agent / 分工标签 + 怎么解）
│   ├── purge_agents.py       # 清理 Agent 池：只留真正在用的（默认 dry-run）
│   ├── msgs.py               # 批处理脚本的中文文案 + codebuddy 路径探测（.bat 保持纯 ASCII）
│   ├── demo_worker.py        # 拉取模式 Worker 参考实现
│   ├── fake_mcp_server.py    # 最小 MCP Server 测试替身
│   └── fake_stdio_mcp.py     # stdio 传输的 MCP Server 测试替身
├── tests/                    # 1333 个用例（unittest，零依赖；全量 discover 约 50s）
├── skills/                   # 方法论：6 个单文件 + jiejieskill/ 技能包 + custom/ 覆盖
│   └── jiejieskill/          #   SKILL.md（PTES 全流程）+ references/（按需读）+ scripts/
│       ├── references/       #     checklist / vuln-catalog / web-vulns / auth-testing …
│       └── scripts/          #     http_brute.py / xss_scan.py / wordlists/
├── docs/                     # 平台层文档与 UI 资产
│   ├── ui/                   # 界面截图留档
│   └── *.md                  # 架构 / 接入 / 安全 / 测试等平台级文档
├── data/                     # 运行时数据（首次启动自动生成，不进版本库）
│   ├── rabbit.db             # SQLite 主库
│   ├── workspaces/           # 各项目的靶场工作区（按目标一目录）
│   ├── logs/                 # 平台与桥日志
│   └── bridge-state/         # 桥的 worker 状态
├── output/ artifacts/ reports/ recon/   # 运行产物（首次启动自动创建）
└── workspace/                # 预留：单项目工作区根
```

---

