## 6. 接入方式

### 6.1 本地执行器（`kind=native`）

> 注意：平台**不再自动种任何 Agent**（见 §3.1）。下面这些工具仍然可用，但前提是
> 用户自己在 Agent 池里添加一个 `kind=native` 的 Agent（注册不再需要声明能力，见 §3.0）。

`NativeRuntime` 是真正干活的本机执行器（不是 mock）：

| 工具 | 实际行为 |
|---|---|
| `http_probe` | 真实 HTTP 请求，取状态码 / Server / Title / 时延 |
| `header_audit` | 检查 6 项安全响应头 + 信息泄露头，给 0–100 评分 |
| `port_scan` | 真实 TCP connect 扫描：默认 25 个常见端口，可扫到全端口（`runtime.port_scan.max_ports`，默认 65535），并发 256，抓 banner |
| `path_discover` | 真实请求路径：默认 9 条敏感路径，可带 20000 条字典（`runtime.path_discover.max_paths`），并发 16 |
| `vuln_probe` | 主动验证：SQL 报错 / 反射 XSS / 路径穿越 / 开放重定向 / CRLF，只证明存在性；请求预算 2000、间隔 0.1s（可设） |
| `recon` | DNS 解析与地址收集 |
| `file_inventory` | 真实遍历目录统计文件数/体积 |
| `analysis` / `risk_assess` / `report_writing` | 汇总上游证据、加权风险分、组织 Markdown |

> 原生工具是「平台自己也能验一遍」的补充；外部 CLI Agent 用自己的工具链时，
> 平台只负责上下文、契约、审查与聚合。`vuln_probe` 未实现前的占位假成功已被禁止。

### 6.2 推送型 Agent（HTTP Adapter）

接外部 Agent（WorkBuddy / DSH / 自建）只需注册一个 HTTP 适配器，约定：

```http
POST {endpoint}
{"task": {...}, "context": {"upstream": [...]}, "agent": {...}}

200 OK
{"ok": true, "output": "文本结论", "data": {...}, "findings": [{"title","severity","detail"}]}
```

在 Agent Center 点「注册 Agent」填名称 / Endpoint / 并发即可（**不再填能力列表**，见 §3.0）；对端不可达会抛 `AgentOffline`，由调度器改派其它 Agent。

**Agent 的注销**

```
DELETE /api/agents/<agent_id>
```

Agent 池的卡片上就有「删除」按钮。几条约束是刻意的：

- **不再有内置 `ag_native`**：平台不自动种任何 Agent（见 §3.1），Agent 池里有什么就用什么。
- **有在飞任务（Assigned/Running/Retrying）时拒绝删**：任务正等着它回报，
  删掉等于让这些任务永远卡住（返回 409，带在飞任务数）。
- **`kind=remote` 的走 Worker 通道**：`remote` 行只是 Worker 在 `agents` 表里的镜像，
  删它必须连 `workers` 表一起清，否则 Worker 还在领活、卡片却没了。
- 删 Agent 会连带清掉它的 `agent_metrics` 行，不留幽灵计数；
  历史 `executions` 执行记录保留（审计要看），`tasks.agent_id` 置空但任务本身不删。

> 早期版本会在种子数据里种下两个 http 空壳 Agent（`ag_workbuddy` → `127.0.0.1:9101/execute`、
> `ag_dsh` → `127.0.0.1:9102/execute`）。那两个端口上从来没有服务，界面上永远是两张
> 「离线」废卡，**现已从种子中移除**。外部运行时请走 §6.5 的桥注册成 Worker，别再占 Agent 席位。

### 6.3 拉取型 Worker（分布式）

平台不需要能访问 Worker，Worker 自己来拿活：

```bash
python tools/demo_worker.py --url http://127.0.0.1:8000 --name worker-1
```

流程：`POST /api/workers` 注册 → 定时 `heartbeat` → `claim` 原子抢占 → 本地执行 → `report` 回报。

- **claim 前照样过 `security.evaluate`**：换个入口拿任务不能成为绕过审批的后门。
- 回报走 `Orchestrator.settle_remote`，与本地执行共用同一段审查/状态机，不另写一套。
- claim 用 `UPDATE ... WHERE status='Ready'` 做主键级抢占，靠"先查后写"会重复派发。
- 心跳超过 60s 未更新自动标离线，并把对应 Agent 置离线，本地调度不会选中它。
- 注册的 Worker 在 `agents` 表里是 `kind=remote`，`candidates()` 明确排除它——它只能被 claim，不能被 push。
- **任务租约**：claim 时写 `executions.lease_until = now + task_timeout + 30s`；Worker 心跳带
  `inflight_ids` 续约 → 只要还在续，跑多久都不判超时；Worker 失联、租约到期才回收
  （`task.lease_expired`），迟到的 report 会被 `settle_remote` 拒绝。
- 无租约的执行（native / push / 老数据）仍按 `started_at + task_timeout` 判超时；
  `task_timeout` 默认 3600s。

### 6.4 MCP 工具网关

```bash
python tools/fake_mcp_server.py --port 8901     # HTTP 传输的演示替身
python tools/fake_stdio_mcp.py                  # stdio 传输的演示替身
```

Settings →「外部接入」填服务器名与端点即可发现工具。当前实现：

- **两种传输**：
  - `http`：MCP streamable HTTP，自动处理 `Mcp-Session-Id` 会话头，兼容 `data:` 形态的 SSE 响应；
  - `stdio`：`command + args` 起一个**常驻**子进程，按换行分隔的 JSON-RPC 收发。
    必须常驻——stdio 型 server 把任务会话放在自己进程内存里，每次重开进程等于把上下文丢光。
- 调用的前置条件严格：只允许调「已登记 + 已发现」的 tool，不接受任意 URL，网关自身不发散。
- 发现失败不会让接入报错，`last_status` 记录原因并在界面展示（`command` 不存在也一样）。
- 能力名统一为 `mcp:<server>:<tool>`，所以策略黑名单、限速、风险分级对它们逐条生效。

```bash
# 登记一个 stdio MCP Server（WorkBuddy / Codex 这类本地桥基本都是 stdio）
curl -X POST http://127.0.0.1:8000/api/mcp -H "Content-Type: application/json" \
  -d '{"name":"workbuddy","transport":"stdio","command":"workbuddy-subagent","args":[]}'
```

### 6.5 外部 Agent 桥：一次性 CLI 调用（DeepSeek Harness / WorkBuddy）

这两个都是**单进程命令行**工具，没有常驻 HTTP 服务可供回调，所以接入形态只能是
「**拉**」而不是「推」：本仓库的桥作为拉取型 Worker 去 claim，执行完再 report。
好处是复用既有安全约束（claim 前照样过 `security.evaluate`），也天然不需要对方开端口。

#### 对方的接口（实测）

| 工具 | 调用形式 | 输出 | 前置条件 |
|---|---|---|---|
| DeepSeek Harness（桌面运行时） | `"<安装目录>\DeepSeek Harness.exe" --expose-internals …\dsh-desktop-host\lib\cli.js --profile headless --json`，提示词走 stdin | NDJSON 事件流，正文取 `final.text` | 环境里有 `DEEPSEEK_API_KEY`（headless 不读 GUI 登录态） |
| DeepSeek Harness（PATH 上的 dsh） | `cmd /c dsh --profile headless "<task>"`，提示词只能进 argv | stdout 纯文本（最后一条 assistant 消息） | `~/.dsh/.credentials.yaml` 可解析、profile 内配好模型 |
| WorkBuddy（CodeBuddy CLI） | `codebuddy -p "<task>" --output-format json --tools "" --port 29978` | 一条 JSON，正文在 `result` 字段 | CLI 已登录；端口避开桌面版占用的 `29977` |

机器上可能同时装了两份 dsh（本机：桌面 `0.2.1-rc.2` + npm 全局 `0.1.0-rc.6`），两代约定并不一样：

- **桌面 0.2.x**：headless 支持省略位置参数从 **stdin** 读任务，也支持 `--json` 事件流；
  但 headless 禁用了托管凭据库，**不读 GUI 登录态**，只认 `DEEPSEEK_API_KEY` / `.env`。
- **PATH 0.1.x**：只认位置参数（没有 stdin 支持），也没有 `--json`；在 Windows 上是 `.cmd`，必须 `cmd /c`。

所以桥默认 `--dsh-mode auto`：**桌面装好且环境里有 `DEEPSEEK_API_KEY`** 就用桌面 + `--json` + stdin，
否则退回 PATH 上的 dsh + 纯文本（没 key 硬用桌面，只会把本来能跑的路挤掉）。
`--dsh-mode desktop|path` 可强制，`--dsh-json on|off` 单独控制事件流，
`--dsh-exe` / `--dsh-cli-js` / `--dsh-bin` 指定路径。注意 asar 里的 `cli.js` 普通 Python 看不见，
所以探测只以「安装目录下有 `resources/app.asar`」为准。

执行期还有两件事由桥自己兜：任务在飞时每 `--heartbeat`（默认 20s）续一次 Worker 心跳
（平台 60s 无心跳就判离线）；启动时若平台 `orchestrator.task_timeout` 小于 `--timeout`，
会打印修法，`--raise-timeout` 可让桥自己调大。

#### 就绪自检：一次看清哪盏灯还红着

```bash
python tools/check_ready.py             # 全检
python tools/check_ready.py --json      # 机器可读
python tools/check_ready.py --only agents
```

各 Agent 的就绪判据不同，症状却都表现为「Agent 显示在线、任务就是不回话」：

| 检查项 | 判据 | 卡住时的报错 | 怎么解 |
|---|---|---|---|
| Agent 池 | 至少一个在线、指定了主 Agent | 项目创建被拒 / 汇总节点派不出 | 到「Agent 池」添加并设主 Agent |
| WorkBuddy CLI | CLI 已 `/login` | `Authentication required` | 双击 `login-workbuddy.bat` → `/login` → `/exit` |
| dsh 桌面运行时 | `DEEPSEEK_API_KEY` 有效且**有余额** | `QUOTA: Insufficient Balance` | 去平台充值，或换一个有余额的 key |
| 分工分配 | 计划的 `analysis` / `agent_assessment` / 每步 `assign_to` 齐全 | 任务无人认领，或各路抢同一份活 | 由主 Agent 在计划里分配（落 `payload.assigned_agent`）；被分配者离线时 claim 放宽轮兜底，见 §3.0。平台不再按 `affinity`/`capabilities` 分类 |

#### 清理 Agent 池：只留真正在用的

注册过的 Agent 会一直留在池子里——验证用的 echo 桥、试过的适配器、老版本的内置执行器，
它们占着界面，还可能在路由时被选中，让人搞不清到底是谁在干活。

```bash
python tools/purge_agents.py                      # 预演：只列出会删谁（不写库）
python tools/purge_agents.py --apply              # 执行
python tools/purge_agents.py --apply --seed       # 顺便补建 dsh / workbuddy 两条记录
python tools/purge_agents.py --apply --keep "我的主控,备用执行器"   # 自定义保留名单
```

默认保留 **DeepSeek Harness（dsh）** 和 **WorkBuddy CLI（workbuddy）**。

两条安全约束：
- **默认 dry-run**，想删必须显式 `--apply`；
- 有在飞任务（Assigned/Running/Retrying）的 Agent **拒绝删除**，并列出是哪几个任务
  —— 删了它们会永远等一个不会回来的 Agent。

`--seed` 补建的两条记录状态是 **offline**：桥还没启动，显示离线才是真实状态。
桥起来后 `load_worker` 会按名字复用这两条，不会额外多出一张卡。

> DeepSeek 网页版（本地 8787 桥）通道已下线：它依赖一份会过期的网页版 cookie，
> 登录态又落在包外的浏览器 profile 里，出问题时既难排查也难解释。
> dsh 现在只走官方 API，key 没余额就直接报 `QUOTA`，指向明确。

#### 实测踩过的坑（症状都长得不像自己的锅）

**坑 1：`upstream connect failed` 不是后端挂了，是代理在中间截胡。**
WorkBuddy 桌面把 `HTTP_PROXY=http://127.0.0.1:13198` 写进了环境变量，
而 `urllib.request` 默认读环境代理 —— 于是「访问本机 `127.0.0.1:8000`」也被塞进代理，
代理进程不在时就回 `HTTP 502: upstream connect failed: 由于目标计算机积极拒绝`。
长得极像「后端没起来」，实际后端好好的。
`clean_env()` 只能清**子进程**的环境，桥自己发出的请求同样中招，
所以 `bridge_agent.py` 里的 `api()` 必须显式装一个空 `ProxyHandler`：

```python
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
```

注意 `build_opener(ProxyHandler({}))` 会把这个 handler 换成「不代理」版本，
`opener.handlers` 里**看不到** `ProxyHandler` 才是正确状态 —— 所以别用
「handler 在不在列表里」当断言，要用行为断言（起个本地服务 + 把代理指向死端口）。

**坑 2：`settings.yaml` 会被 dsh 自己改名吃掉。**
新版本 dsh 启动时会把 harness home 里遗留的 `settings.yaml` **一次性导入**：
逐段写进同名 id 的 Cordis entry，**先改名成 `settings.yaml.imported` 再写**。
所以「手动复制一份 `settings.yaml` 过去」这件事，做完看着像没生效 ——
它确实生效了，只是被改名了，而且被转写到了 `profiles/<profile>/cordis.patch.yml`。
**判断有没有生效，要看 `profiles/headless/cordis.patch.yml` 里有没有 `baseURL`。**
（`settings.yaml.imported` 是导入痕迹，不是「待导入的模板」。）

**坑 3：计划不再需要跟「能力池」对齐（2026-11-12 起）。**
这是重构前的历史坑：平台移除内置执行器后，能力全靠用户添加的 Agent；若照旧生成
`http_probe / port_scan / report_writing` 这类计划而池子里没人声明这些能力，节点会永远
卡在 `Ready`，于是 `planner.servable_capabilities()` + `_adapt_to_pool()` 会把没人能接的
节点改写成 `agent_task`。这套「按能力对齐 / 改写」逻辑已随 §3.0 重构移除：现在
`capability` 只是主 Agent 写的语义说明，平台不按它选人，任务归谁由 `assign_to` 分配
（落 `payload.assigned_agent`），未分配 / 被分配者离线由 claim 放宽轮兜底，
不会再出现「按能力标签找不到执行者」而饿死。

**坑 4：cmd.exe 解析多字节 UTF-8 批处理文件不可靠，且是间歇性的。**
含中文的 `.bat` 行会被截断，剩下的片段被当成命令去执行：

```
'行中文' is not recognized as an internal or external command
```

同一个文件、同一台机器，**上一次报错下一次不报错** —— 因为 cmd 按字节读批处理文件，
遇到多字节字符时块解析的起始偏移偶尔算错。
所以本仓库的 `.bat` 一律**纯 ASCII**，面向人的中文全放在 `tools/msgs.py`，
由 Python 用 UTF-8 打印。（同一条 `rem` 行、`echo` 行、`if` 块内的行都一样会踩。）

顺带一个更隐蔽的坑：清代理时**大小写两种形式都要清**。
`set "HTTP_PROXY="` 之后 `http_proxy` 还在，CLI 照样抛
`TypeError: Right-hand side of 'instanceof' is not callable`。

#### 平台侧接入点

| 位置 | 角色 | 本次改动 |
|---|---|---|
| `backend/workers.py` | 拉取协议：注册 / claim / report | claim 载荷补 `project.goal`，让外部 Agent 拿到项目上下文 |
| `tools/bridge_agent.py` | 桥本体（约 340 行，零依赖） | **新增**：注册、心跳、claim、拼提示词、起子进程、解析、report |
| `backend/master/planner.py` | 意图分类与计划模板 | **新增** `bridge` 意图 + `agent_task` 能力 + 2 节点模板 |
| `backend/master/reviewer.py` | 结果审查 | 不用改：未知能力只要求正文非空，`agent_task` 不额外校验字段 |
| `backend/runtimes.py` | 内置执行器 | 不用改：`deliver` 节点复用 `report_writing`，靠 `payload.upstream` 汇总 |

#### 数据怎么流

```
POST /api/projects  {goal: "用 dsh 总结这个仓库"}     ← 目标里分配外部 Agent
  → planner.classify → "bridge"
  → DAG: dispatch(agent_task) → deliver(report_writing)
  → 桥 claim 拿到 {execution_id, project{id,name,goal,targets},
                   task{title,description,payload,risk,timeout}}
  → 拼提示词：项目 / 项目目标 / 授权范围 / 要做的事 / 附加参数 / 三条约束
  → 起 CLI 子进程（摘代理、限超时、限输出）
  → POST report {ok, output, data{provider,exit_code,duration_ms}, latency_ms}
  → reviewer 审查 → task Completed → 项目收尾自动出报告
```

配置怎么传：

- **平台侧**：`POST /api/workers` 注册（`name` / `endpoint` / `max_concurrency` /
  `accept` 等），`capabilities` / `affinity` / `skills` 等分类字段已废弃、服务端直接忽略（§3.0）。
  Worker 在 `agents` 表里是 `kind=remote`，只能被 claim 不能被 push。
- **桥侧**：`--base`（或环境变量 `RABBIT_BASE_URL`）、`--timeout`、`--max-output`、
  `--dsh-profile`、`--cb-bin`、`--cb-port`、`--cb-tools`、`--concurrency`。
- **状态**：`data/bridge-state/<provider>.json` 记 `worker_id`，重复启动不会在库里堆同名 Worker。
  这是运行期数据，已随 `data/` 一起被 git 忽略；旧版 `tools/.bridge/` 不再追踪。

#### 怎么接（可直接执行）

```bash
# 0. 平台先起来
python run.py --no-browser

# 1. 先看清「会执行什么」，不联网、不注册
python tools/bridge_agent.py --provider dsh --dry-run
python tools/bridge_agent.py --provider codebuddy --dry-run

# 2. 协议自检：不依赖任何外部 CLI，验证 平台↔桥 这条链路
python tools/bridge_agent.py --provider echo --max-tasks 1

# 3. 真接（各开一个终端，保持前台运行）
python tools/bridge_agent.py --provider dsh
python tools/bridge_agent.py --provider codebuddy --cb-tools "Read,Grep,Glob"

# 4. 让平台产出 agent_task（目标里分配 dsh / WorkBuddy 即可）
curl -s -X POST http://127.0.0.1:8000/api/projects \
  -H "Content-Type: application/json" \
  -d '{"name":"交给 dsh","goal":"用 dsh 总结这个仓库的用途，给出一句结论","autostart":true}'
```

#### 怎么验证

1. `--dry-run` 能打出完整 argv 与提示词，最后一行 `可执行文件是否存在` 为真。
2. `--provider echo --max-tasks 1` 配合一个 bridge 项目 → 项目 `Completed`，两个节点都有产出。
3. `python -m unittest tests.test_bridge tests.test_api.TestBridgeWorker` 全绿。
4. 界面上「项目流程画布」：dispatch 卡的 Agent 显示为 Worker 名（如 `DeepSeek Harness`），状态 `已完成`；
   `/api/workers` 里 `status=online` 且心跳持续更新。
5. 外部 Agent 的原始输出可在任务详情里看到，`deliver` 节点会把它整段包进「外部 Agent 交付」。

#### 超时：默认不判死，只留总上限

事件流 provider（dsh/claude/pi/codex/gemini）以前有「静默判死」：`--idle-timeout 120s`
没有输出就杀进程 —— 实测把全端口扫描这类「一条命令跑几分钟、中间没有事件」的正常任务杀掉了。
2026-11-09 起 **`--idle-timeout` 默认 0（关闭）**，只保留 `--timeout`（默认 7200s）作总上限；
确实要防「卡在权限确认」时再手动设 `--idle-timeout 300`。
codebuddy/echo 是一次性输出，本来就不启用 idle 判死。

#### 兼容性与依赖风险（都是实测出来的）

| 风险 | 现象 | 处置 |
|---|---|---|
| dsh 凭据文件损坏 | `credentials-local: the value for "version"/"refs" ... must be a string`，CLI 直接起不来 | 在 dsh 桌面里重新登录一次让它重建 `~/.dsh/.credentials.yaml`；**不要手改**该文件（有凭据，改错会连桌面版一起挂） |
| WorkBuddy CLI 未登录 | `Authentication required. Please use /login` | 终端跑一次 `codebuddy` → `/login`；桌面版登录态不会自动共享给 CLI |
| 端口冲突 | `EADDRINUSE 127.0.0.1:29977` | 桌面版占着 CLI 的服务端口，用 `--cb-port 29978`（桥默认已避开） |
| 代理变量污染 | `TypeError: Right-hand side of 'instanceof' is not callable` at `setProxy` | WorkBuddy 把 `HTTP(S)_PROXY=http://127.0.0.1:29994` 写进环境，桥调子进程时已自动摘掉代理变量 |
| CLI 只带 lite 产物 | `Cannot find module '.../dist/codebuddy.js'` / `MODULE_NOT_FOUND` | 桌面安装 `dist/` 里只有 `codebuddy-lite-wb.mjs`，入口靠 `CODEBUDDY_FORCE_LITE_WB_BUNDLE=1` 才走那条分支。桥 `clean_env()` 已自动注入，路径用绝对路径、不要自己拼 `dist/` |
| 任务超时 | 任务长时间停在 `Assigned`，最终失败 | 平台 `orchestrator.task_timeout` 默认 3600s，桥 `--timeout` 默认 7200s；正常渗透任务不会再被 120s 卡死 |
| **外部 Agent 越权** | 它能读写整台机器，平台管不到 | 默认 `--tools ""`（纯对话）；要放开就用 `--cb-tools` 白名单。**授权范围对它是提示，不是强制** |
| 输出过大 | `tasks.output` 膨胀、界面卡顿 | `--max-output` 默认 200000 字符，超出截断 |
| 并发争抢 | 多个 CLI 同时抢 CPU / 同时被限流 | 一个 provider 起一个桥，`--concurrency 1` |
| 分工争抢 | 多个桥都想领同一份活 | 由主 Agent 在计划里分配 `assign_to`（落 `payload.assigned_agent`），claim 严格轮只放给被分配者；`--affinity` 分类已废弃（§3.0） |

平台不再直调任何 LLM（`master.llm.*` 已随「规划归主 Agent」移除）：
规划、审查、汇总都用**主 Agent 自己的模型**，所以选谁当主 Agent 就等于选了哪套脑子。
执行器接入与「谁来做决策」因此不再有配置交叉 —— 桥只负责跑活，主 Agent 负责想。

---

### 6.5.1 通用 CLI 通道（没有内置协议的 CLI 怎么接）

`bridge_agent.py` 内置了 6 种调用协议（dsh / codebuddy / claude / pi / codex / gemini），
每种都是逐条实测踩出来的。其余 CLI（OpenCode、OpenClaw、Hermes、Grok Build、
MiniMax Code、Antigravity…）用**通用通道**接：不写 Python，只填配置。

CLI 之间没有统一约定——`-p`、子命令 `exec`、NDJSON 还是纯文本、关权限弹窗的参数各不同，
所以通用通道不猜，要求你把这几件事说清楚。两个入口二选一：

**界面**：Agent 池 →「发现与接入」→ 未适配项上的「用通用通道接入」，填完点「写入并接入」。

**配置**：直接编辑项目根的 `generic_providers.json`：

```json
{
  "version": 1,
  "providers": {
    "opencode": {
      "name": "OpenCode",
      "bin": "opencode",
      "args": ["run"],
      "prompt_via": "argv",
      "output": "text",
      "text_path": "",
      "cwd": "",
      "env": {}
    }
  }
}
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `bin` | ✅ | 可执行文件名（查 PATH）或完整路径。找不到时桥**拒绝启动**并告诉你改哪 |
| `args` | | 固定参数，原样按顺序排在提示词之前 |
| `prompt_via` | | `argv`（追加到参数末尾，默认）/ `stdin`（写进标准输入）。后者不受 Windows 命令行长度限制 |
| `output` | | `text`（整段就是正文，默认）/ `json`（整体一个 JSON）/ `ndjson`（逐行 JSON） |
| `text_path` | | `json`/`ndjson` 时取正文的点分路径（如 `result.text`）；留空按 text/content/result/output… 自动找 |
| `cwd` | | 子进程工作目录，留空用项目根。有些 CLI 必须在仓库根才认配置 |
| `env` | | 追加到子进程环境（在 `clean_env()` 之上），值是字符串 |

然后在 `bridges.json` 加一台终端（界面会自动加）：

```json
{"id": "catalog-opencode", "provider": "generic", "generic_id": "opencode",
 "name": "OpenCode", "concurrency": 2, "accept": "read,write,exec"}
```
（`affinity` / `capabilities` 等分类字段已废弃，注册时会被忽略，见 §3.0。）

跑之前先看命令长什么样（不联网、不注册、不花钱）：

```bash
python tools/bridge_agent.py --provider generic --generic-id opencode --dry-run
```

**能力边界（写在代码里，不是免责声明）**：

- 没有事件级步骤树 —— `summarize_steps()` 对 generic 恒返回空，前端只显示最终正文；
- 没有 per-provider 认证文案 —— 失败只走通用扫描，不会告诉你该跑哪条 `login`；
- 不参与静默判死 —— generic 不在 `STREAM_PROVIDERS`，卡住只能等总超时；
- 解析不出正文时**回传原文**并写 `generic_fallback` 说明原因，绝不交空字符串
  （空正文会被平台当成「Agent 没干活」，真实原因往往只是输出格式填错）。
- 没有非交互执行入口 / 可读 stdout 的 GUI 客户端不进目录；`catalog.add_generic()`
  对 `can_generic=False` 的条目直接抛错，不会被通用通道「假装接上」。

---

### 6.6 WorkBuddy 作为 MCP 子代理（workbuddy-subagent-bridge）

跟 6.5 不是一回事，别混：6.5 是**一次性 CLI 调用**（跑完就退，没有会话）；
这里是**MCP 多轮子代理**——主 Agent 用 `workbuddy_session_start / status / report / send /
permission_reply / cancel / close` 管一个长期会话，WorkBuddy 中途要改文件时由主 Agent 审批。

```
RabbitAgents（MCP client，stdio）
      └─> workbuddy-subagent-bridge（npm，stdio MCP server）
              └─> ACP（stdio）─> CodeBuddy CLI ─> WorkBuddy
```

**已落地**

- 桥已装：`npm i -g workbuddy-subagent-bridge`（0.1.0，MIT，`workbuddy-subagent` 命令）；
- 网关已支持 stdio 传输（见 6.4），`mcp:workbuddy:workbuddy_session_start` 这类能力
  自动进入策略/审批/限速的管辖范围；
- 登记一条命令：
  ```bash
  curl -X POST http://127.0.0.1:8000/api/mcp -H "Content-Type: application/json" \
    -d '{"name":"workbuddy","transport":"stdio","command":"workbuddy-subagent","args":[]}'
  ```

**这台机器上的硬阻塞（实测，非推测）**

| 现象 | 根因 |
|---|---|
| `workbuddy-subagent doctor` 只 fail `acp`/`models`，其余全 ok | 见下两行 |
| `ACP process exited (1/none)` | ACP 要 CLI 自己监听 `127.0.0.1:29977`，而该端口被 **WorkBuddy 主进程**（PID 19332，就是当前对话的服务）占着。同一个 codebuddy 运行时，一个端口只能有一个主人 |
| `--acp --port 29978` 进程能起，但 `initialize` 无响应后静默退出 | 2.165.0（桌面自带）与 2.179.2（npm 版）都一样，换版本无用 |
| `--serve --acp` 能回 `initialize` | 是 ACP over HTTP，端点不对 MCP，桥不认 |

另外 `doctor` 的 CLI 探测会认错安装目录（默认找 `D:\WorkBuddy`），需要
`WORKBUDDY_HOME` 指向真实安装位置（本例 `E:\软件\WorkBuddy`），否则直接 ENOENT。

**结论**：桥要求「CLI 独占 29977」，也就是 **WorkBuddy 桌面版没在运行**的时候才可能通。
两者同时开着时，这条路走不通——这不是配置问题，是端口所有权问题。

### 6.7 定时重扫（资产监控 / 周期复测）

授权期内的持续监控：到点从「模板项目」复制出一个新项目并启动，跑完自带报告。

- 类型：`once`（指定时间一次）/ `interval`（最小 60s、最大 7 天）/ `daily` / `weekly`；
- `max_runs` 默认 40、上限 200，到顶自动 `completed`（防爆表）；
- 启动失败（例如没有在线 Agent）**不消耗次数**、不回滚模板，只把下次时间往后推并告警；
- 模板项目的 `roe` / `credentials` / `targets` / 报告模板全部继承，
  所以外包评估的规则不会因为"定时跑"而漂移；
- 模板项目被删除时，挂在它上面的活动定时任务自动转 `paused`。

```bash
curl -X POST http://127.0.0.1:8000/api/schedules -H 'Content-Type: application/json' \
  -d '{"name":"夜间复测","project_id":"pj_xxx","kind":"daily","hour":2,"minute":0,"max_runs":14}'
```

### 6.8 容器驱动（实验性）

`kind=container` 的 Agent 把执行体放进 Docker，平台只下发「镜像 + 参数数组」：

- 命令**必须是参数数组**，传 shell 字符串直接拒绝；
- 默认 `--network none`，要联网必须同时打开 `runtime.container.allow_network`；
- 内存/CPU/超时由 `runtime.container.memory|cpus|timeout` 控制（默认 512m / 1 / 1800s）；
- `-v` / `--privileged` 这类挂载/提权参数出现在 cmd 里一律拒绝；
- 受 `runtime.container.enabled` 开关控制，默认关闭 —— 没装 Docker 的机器上
  只会得到一句明确的「未启用 / 没有可用的 docker 命令」。

典型用法：把 `nuclei` / `nmap` 之类封装镜像配成容器 Agent，
用 `POST /api/projects/{id}/tasks` 手工下发（`payload: {image, cmd, network}`）。

> 这不是沙箱：容器内仍然是 root，宿主 Docker 的权限边界要自己收紧
> （rootless / 远端 Docker / 专用主机）。它解决的是"工具依赖隔离"，
> 不是"恶意代码隔离"。

---

