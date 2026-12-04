# 多终端统一接入设计 v2（dsh / WorkBuddy / claude / pi）— 2026-11-03

状态：**方案定稿待实施**。
v1 修订点：**分工决策权归主 Agent**（分析任务 → 按各终端优势指派），
配置文件里的 lane 标签降级为「安全边界 + 兜底提示」，不再是分工表。

## -1. 协议选型（联网调研后定案，不变）

| 方案 | 层次 | 结论 |
|---|---|---|
| 拉取式 Worker 桥 | 任务编排（控制面） | ✅ 保持：claim 原子抢占 / Supervisor 超时 / 统一审查 |
| A2A（Linux Foundation） | 跨信任域代理联邦 | ❌ 暂不引入（规范自述不管子代理调度；四端 CLI 均不说 A2A） |
| MCP | agent→工具 | ⚠️ 维持现状：工具归 MCP（平台已有网关），任务归桥，不混层 |
| ACP（Zed） | 编辑器↔代理 | ❌ 不适用 |
| PTY 接管运行中终端 | 会话驱动 | ❌ 拒绝（安全 + Windows 无可靠 PTY 注入） |
| claude stream-json / pi rpc | 单任务传输层（数据面） | ✅ P1 升级；P0 用一次性模式跑通 |

## 0. 核心设计：三层决策 + 平台保底

**分工是主 Agent 的决策，平台只提供依据、执行约束和兜底。**

```
第 1 层 · 能力档案（主 Agent 分工的依据，平台持有）
  bridges.json 给每个终端两样东西：
    accept    —— 安全硬边界：这个终端的 CLI 能执行哪类动作（read / write / exec），平台强制
    strengths —— 擅长什么（给主 Agent 看的自由文本 + 工具面/模型）
  平台自动附加「战绩」：近 20 个任务成功率 / 平均耗时
    （registry.record_result 一直在记，只是从没喂给主 Agent —— 这是本次新增）

第 2 层 · 主 Agent 规划时分工（项目启动，LLM 路径）
  build_prompt 的花名册升级：名字 + 能力 + accept 边界 + strengths + 战绩
  主 Agent 计划 JSON 每步：assign_to（已有）+ why（新增：一句话分工理由）
  why 随计划落库、进事件流 —— 用户看得见「这步为什么给 claude」
  校验：assign_to 的终端必须 accept 该步动作类，否则回退匹配并告警

第 3 层 · lead 运行时分工（执行中）
  context.orchestration 增加在线终端花名册（精简档案）
  POST /api/tasks/{id}/children 支持 executor 偏好 → 写 meta.prefer_executor
  claim 匹配时偏好加分；偏好的终端离线/满载 → 其他桥自动兜底（现有两轮扫描）

平台保底（现有机制，零改动）
  workers.claim 本来就是「严格匹配 → 放宽兜底」两轮扫描
  全链路 ROE / 审批 / 配额 / Reviewer 对四端一视同仁
```

**分工示例**（主 Agent 拿到「对 http://x 做授权评估」后的实际行为）：

```json
{
  "steps": [
    { "title": "子域与端口测绘", "capability": "port_scan", "assign_to": "pi-res",
      "why": "侦察类轻任务要快，pi 战绩 98%/均时 4s，且 read-only 边界足够" },
    { "title": "Web 指纹与敏感路径", "capability": "path_discover", "assign_to": "dsh-exe",
      "why": "需要执行扫描命令，只有 dsh 声明了 exec 边界" },
    { "title": "目标站点 JS 审计", "capability": "code_review", "assign_to": "cc-code",
      "why": "claude 长上下文审计近 20 单 0 误报" },
    { "title": "交叉复核所有 finding", "capability": "risk_assess", "assign_to": "wb-review",
      "why": "复核必须用与产出者不同的执行者，WorkBuddy 只读边界正合适" }
  ]
}
```

## 1. 连接配置 `bridges.json`（配置与密钥分离，密钥在 .env）

```json
{
  "platform": "http://127.0.0.1:8000",
  "terminals": [
    { "id": "dsh-exe",   "provider": "dsh",       "concurrency": 3,
      "accept": ["read", "write", "exec"],
      "strengths": "渗透执行主力；命令行工具链；长任务稳定（900s 级）" },
    { "id": "wb-review", "provider": "codebuddy", "concurrency": 2,
      "accept": ["read"], "cb_tools": "Read,Grep,Glob", "cb_port": 29978,
      "strengths": "结果复核与对照分析；只读边界天然防越权改动" },
    { "id": "cc-code",   "provider": "claude",    "concurrency": 2,
      "accept": ["read", "write"], "allowed_tools": "Read,Grep,Glob",
      "strengths": "代码审计、长上下文推理；工具白名单可随审批扩展" },
    { "id": "pi-res",    "provider": "pi",        "concurrency": 2,
      "accept": ["read"], "strengths": "侦察调研、资料归纳；单任务快（秒级）" }
  ]
}
```

- `accept` 是**硬边界**：桥把它翻译成 CLI 参数（claude `--allowedTools`、
  codebuddy `--tools`、pi 自身 read 工具集）；平台在 assign 校验和 claim 匹配两处强制。
  审批通过的 destructive 任务可以临时扩展白名单（P1：随审批单动态传参）。
- `strengths` 是**给主 Agent 看的档案**，用户可在 Agent 池界面直接改（存 meta）。
- 桥注册字段：`capabilities=["agent_task"]` + `affinity`（兜底提示）+ `meta.strengths`
  + `meta.accept` + `max_concurrency`。

## 2. 通信机制（不变）

```
桥                          平台
POST /api/workers ────────▶ 注册（档案入 meta）
POST .../claim ───────────▶ 领活（两轮：lane 严格 → 放宽兜底；preassigned 只给被指派者）
POST heartbeat(20s) ──────▶ 在线状态
subprocess（一次性 -p 模式）  超时三层：平台 120s ≥ 桥 900s ≥ CLI 自身
POST .../report ──────────▶ Reviewer / 证据链 / 状态机，与本地执行同一路径
SSE /api/events ◀─────────  事件（含 plan.step.assigned + why）
```

## 3. 整体协作架构

```
              RabbitAgents（唯一事实源）
   主 Agent：读档案+战绩 → 拆解 → 每步 assign_to + why
   lead：执行中读花名册 → 动态派分支并指名执行者
                    │ claim/report（原子抢占）
   ┌─────────┬──────┴───┬──────────┐
 dsh ×3   codebuddy   claude ×2    pi ×2
 (execute) (review)   (code)      (research)
 人工终端：pi/claude 交互窗口照常自用，-c/--session-dir 与桥共享目录级现场
```

## 4. 实施清单（v2 修订）

| # | 改动 | 文件 | 规模 |
|---|---|---|---|
| 1 | `pi`/`claude` provider（argv + json 解析 + 失败映射 + 会话续接参数） | `tools/bridge_agent.py` | ~150 行 |
| 2 | 注册时带 `accept`/`strengths` 档案；bridges.json 加载 + CLI 覆盖 | 同上 + 新文件 | ~90 行 |
| 3 | **花名册升级**：describe_roster/build_prompt 纳入档案 + 战绩；plan 校验 assign_to×accept；`why` 透传落库 | `backend/master/agent_plan.py` | ~80 行 |
| 4 | **战绩聚合**：每 agent 近 20 任务成功率/均耗时（供档案用） | `backend/registry.py` | ~30 行 |
| 5 | **lead 运行时分工**：context 花名册 + children 支持 executor 偏好 | `backend/engine.py` | ~50 行 |
| 6 | 启发式降级分工映射（能力→终端偏好，可配置、带「降级」标注） | `backend/master/planner.py` | ~30 行 |
| 7 | `start-bridges.bat` 多端一键 + 四端探活 | 新 bat + `tools/check_ready.py` | ~90 行 |
| 8 | 回归：provider argv ×4、输出解析、档案注入、assign×边界校验、claim 兜底 | `tests/test_terminal_bridges.py` | ~340 行 |

平台后端改动集中在 master/agent_plan + engine + registry（~190 行），桥端 ~240 行。
预计总量 ~660 行，零依赖不变。

验收：四桥起 + check-ready 四绿；LLM/heuristic 两种规划都产出带 assign_to+why 的分工；
指名终端离线时任务被兜底接管且事件说明原因；lead 派分支指名 claude 能被认领；
全量测试不回归（338+）。

## 5. 落地状态（已实施）

| # | 改动 | 落点 | 状态 |
|---|---|---|---|
| 1 | `claude` / `pi` provider：argv、JSON 解析、失败特征映射、会话参数 | `tools/bridge_agent.py`（`cli_argv`/`_claude_bin`/`_pi_bin`/`_parse_claude_json`/`_parse_pi_stream`） | ✅ 真机验证（两 CLI 均实际应答） |
| 2 | 注册与心跳携带 `accept` + `strengths`；`bridges.json` + 启动器 | 同上 + `bridges.json` + `tools/start_bridges.py` + `start-bridges.bat` | ✅ |
| 3 | 花名册带档案与战绩；`why`/`needs` 落 payload；assign_to×边界校验 | `backend/master/agent_plan.py`、`backend/master/core.py`（事件流） | ✅ |
| 4 | 战绩聚合 `registry.performance()`（近 20 单成功率/均耗时，查询失败降级空档案） | `backend/registry.py` | ✅ |
| 5 | lead 花名册进 `context.orchestration.roster`；`create_child_task(executor=...)` 偏好 + 在线/边界校验 | `backend/engine.py`、`backend/api.py` | ✅ |
| 6 | 启发式降级分工（能力→execute/review/research/code，标注「降级」） | `backend/master/planner.py` | ✅ |
| 7 | 四端一键启动 + `check_ready` 加 claude/pi 探针 | `start-bridges.bat`、`tools/check_ready.py` | ✅ |
| 8 | 回归：`tests/test_terminal_bridges.py` 36 例；全量 374 例 | `tests/` | ✅ 374 passed |

### 与 v2 设计的两处实做差异（都属收紧，语义不变）

1. **新增 `needs` 字段**：`PLAN_SPEC` 只允许 `agent_task` / `report_writing`，
   能力名看不出「这步要执行命令还是只读」—— 单靠 capability 反查动作类，
   指派校验对 `agent_task` 恒通过，边界形同虚设。因此计划步骤增加
   `needs: read|write|exec`，由主 Agent 声明该步最低权限；
   `parse()` 校验 `needs × accept`，`claim()` 两轮都按它硬过滤。
   不写 `needs` 时行为与旧版一致（按能力反查，未知不设限）。

2. **指派与偏好的强度分层**：主 Agent 的 `assign_to` 对拉取型 Worker 也生效
   （指名者在线时别人两轮都不能抢；指名者离线自动回落，避免点名一个已下线
   终端导致任务饿死）。lead 的 `executor` 是**软偏好**（严格轮让位、放宽轮
   大家可抢）—— lead 是执行期判断，可靠性交给平台兜底。

### 验证记录（本机实测）

- `check_ready --only claude --only pi`：两项 OK，均实际返回内容。
- 四终端按 `bridges.json` 注册后，`describe_roster` 输出含
  `可执行边界：exec/read/write`、`擅长：…`、`战绩：近 N 单`。
- 模拟主 Agent 计划（6 步）：4 步按档案正确指派并落库（含 `needs` 与 `why`），
  1 步「让只读终端跑 exec」被平台拒绝并生成警告事件，1 步汇总留空。
- `claim` 验证：只读终端领不到 `needs=exec` 任务；被指派终端领到自己那份；
  汇总任务因前置未完成不可领（依赖门生效）。
- 全量测试 `python -m unittest discover -s tests -t .` → **375 passed**。

### 顺带修掉的一个真 bug：同名 Worker 重复注册

验证时直接调 `POST /api/workers` 注册四终端，库里出现了同名重复行
（4 个终端 → 6 条记录）。原因：桥侧的 `load_worker` 会按名字复用已有
Worker，但 `workers.register()` 自身不做去重，**任何直接调 API 的调用方
都会插新行**。后果不只是列表变长：重复行里往往是在线的旧记录（无档案）
与离线的新记录（有档案）并存，主 Agent 的花名册会读到空档案。

已改为幂等：同名只保留最早一条，重复注册即更新 `capabilities` / `meta`
（含 `accept`、`strengths`、`max_concurrency`）并同步 `agents.meta`，
事件标注 `reused: true`。回归用例 `test_register_same_name_is_idempotent`。

### 真机联调中暴露并修掉的四个 bug

打通「四个终端真跑一个任务」这条链路时，暴露了四个与设计无关、但会让
整套东西看起来「全坏了」的实现缺陷。全部已修 + 有回归用例：

| # | 现象 | 根因 | 修法 |
|---|---|---|---|
| 1 | 启动器只拉起第一个桥，其余终端全不出现 | `start_bridges.py` 打印 `✓`，Windows 控制台是 GBK，`UnicodeEncodeError` 在启动循环里抛出，后面的终端根本没启动 | 启动器与桥都把 stdout 重配成 UTF-8（`errors="replace"`），符号降级为 ASCII |
| 2 | pi / claude 领到任务后永久停在 Running | `subprocess.run(input=None)` 会继承一个**打开着的** stdin 管道，这两个 CLI 非交互模式下仍读 stdin 等 EOF | `stdin=DEVNULL when stdin_text is None`（实测 pi 从 >120s 挂起 → 1.5s 完成） |
| 3 | dsh 报 `failed to apply loader entry credentials` | 只有 `_dotenv_has_key()` 判断「有没有 key」，**没有取值函数**，于是选了桌面运行时却从没把 key 递进子进程 | 新增 `_dotenv_key_value()`，desktop 分支把值注入 `extra_env` |
| 4 | pi 正常答题却被判「WorkBuddy 未登录」 | 失败特征扫描的是整个 pi 事件流，而事件流里带着 system prompt 与历史消息（含 "login" 之类字样） | `detect_cli_failure_for()`：pi 只扫结构化错误字段（`stopReason=error` 的 `errorMessage`、`type=error`），其它 provider 维持原行为 |

### 审查器把「三字任务」判死

回归测试用的廉价任务是「只回复三个字：已就绪」。子任务完美交付了三个字，
却被审查器判「输出过短，缺乏实质内容」——`len(output) < 8` 是硬阈值，
汇总节点连续两次被驳回，项目直接 Failed。

这个阈值对**任务本身要求短输出**的场景是错的。改为：
- 任务在 `acceptance` / `deliverable` / `objective` 里声明了「N 个字/字符」
  （阿拉伯数字与「三个字」这类中文数字都认）→ 按声明判，达标即合格；
- 未声明时仍要求 8 个字符，但中文字符按 1.5 计权（一个汉字的信息量
  约等于英文一个词，按字节比会误伤简短结论）。

修完实测：建项目 → 主 Agent 拆解 → 领取 → 审查评分 100 → 完成，
全流程 **16 秒**，产出正是「已就绪」，事件链
`plan.ready → task.claimed → task.reviewed → task.completed → project.finished`。

⚠️ 部署提醒：改完 `backend/` 的代码必须**重启平台进程**才生效（Python
已加载的模块不会热更新）。联调时踩过一次「改了但没生效」，误以为是逻辑没修对。
全量测试 `python -m unittest discover -s tests -t .` → **387 passed**。

### 「主 Agent 没有返回可解析的 JSON 计划」的两个根因

用户实际遇到这个报错，贴回来的错误正文是：

```
回复前 200 字：{'content': [{'type': 'text', 'text': 'lancer-pentest-adaptation.md:91: 尚有依赖未完成时...
```

两个独立问题叠在一起：

**根因 1：正文不是字符串，`str(dict)` 直接进了任务产出。**
dsh 的 `final.text` 可能是 Anthropic 风格的 `{"content":[{"type":"text","text":"…"}]}`，
而解析器一律按字符串处理。于是任务产出变成了 Python dict 的字符串表示。
修法：新增 `_text_of()`，按 `str / dict(content|result|text|message) / list` 逐层取证，
dsh / claude / pi / codebuddy 四个解析器全部走它。

**根因 2：规划任务带着工具，Agent 去翻代码库而不是输出 JSON。**
规划任务的期望输出是一段严格 JSON，但带 `read/grep` 的 Agent 看到「拆解这个项目」
的第一反应是 `grep` 代码库找线索，最后交回一堆 `backend/dag.py:64: ...` 的文件内容 ——
平台自然解析不出计划。这既不省钱也不正确。
修法：`build_prompt` 对规划任务打 `plan: True`，`provider_argv(..., no_tools=True)`：
- pi → `--no-tools`
- claude → `--allowedTools ""`（空白名单 = 什么都不许用）
- 普通任务保持原白名单不变

**根因 3（诱因）：只读终端被设成了主 Agent。**
测试过程中 pi 被留成了主 Agent。只读终端能规划，但拆解复杂目标时更容易去翻文件。
`registry.set_master` 现在会对「只读终端当主 Agent」给出显式警告（事件 + 返回原因），
不再静默通过 —— 但不禁止，因为简单目标下它确实能干。

修复后实测：`plan.ready → 子任务 Completed`，**15 秒**完成，计划正常解析落库。
回归用例：`TestTextExtraction`（6 条）+ `TestPlanModeDisablesTools`（5 条）。
全量 **405 passed**。
