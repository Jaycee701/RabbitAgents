<div align="center">
  <img src="frontend/assets/rabbit-logo-256.png" alt="RabbitAgents" width="128" height="128" />
</div>

# RabbitAgents

> 独立主 Agent · 智能任务编排 · 动态 Agent 协作 · 实时可视化管理

RabbitAgents 是一个多 Agent 协同办公平台：主 Agent 负责整体分析与任务拆解，Worker Agent 独立执行并回传结果，平台负责调度、状态机、审查与报告生成。

- **零第三方 Python 依赖**：Python 3.10+ 标准库即可运行（开发环境 3.13），无需 `pip install`
- **原生前端**：单页应用，无构建步骤，无 CDN 依赖
- **完整闭环**：整体分析 → 拆解研判 → 分配派发 → 并行执行 → 审查 → 重规划 → 报告

<div align="center">
  <img src="docs/ui/01-dashboard.png" alt="控制总览" width="720" />
</div>

> Windows 独立启动器（扫描本机 CLI、建终端表、一键拉起服务与桥）：

<div align="center">
  <img src="docs/ui/00-launcher.png" alt="Windows 启动器" width="720" />
</div>

---

## 目录

1. [快速开始](#1-快速开始)
2. [界面与使用](#2-界面与使用)
3. [核心概念](#3-核心概念)
4. [接入 Agent](#4-接入-agent)
5. [调度与状态机](#5-调度与状态机)
6. [安全与授权](#6-安全与授权)
7. [技能包与经验记忆](#7-技能包与经验记忆)
8. [任务模板与定时重扫](#8-任务模板与定时重扫)
9. [API 参考](#9-api-参考)
10. [配置参考](#10-配置参考)
11. [目录结构](#11-目录结构)
12. [测试](#12-测试)
13. [能力边界与常见问题](#13-能力边界与常见问题)

---

## 1. 快速开始

### 1.1 启动平台

**先看你拿到的是什么**，三条路任选：

| 你拿到的 | 怎么启动 | 说明 |
|---|---|---|
| **完整文件夹**（含 `_internal/`） | 双击 `RabbitAgents启动器.exe` | 推荐，带 GUI 启动中心 |
| **源码**（git clone / 只拿到代码） | 双击 `start-launcher.bat` | GUI 启动中心，需要 PyQt5 |
| 同上，但没有 PyQt5 | 双击 `start-platform.bat` | Web 界面，**零第三方依赖** |
| 只有命令行 | `python run.py` | 等价于上一条 |

> **为什么 `_internal/` 不在版本库里**：它是 PyInstaller onedir 的运行时依赖（自动裁剪
> 无用 Qt 模块后仍约 50 MB）。提交进 git 会让每次打包产生数十个二进制文件变动、仓库膨胀。
> 所以 exe 只随**打包好的文件夹 / 压缩包**分发；源码用户走 `start-launcher.bat`。

`start-launcher.bat` 会依次尝试 `python` → `py -3` → `%LOCALAPPDATA%` 下的
Python 3.13/3.12/3.11/3.10，挑**第一个装了 PyQt5 的**来启动——因为有些环境里
`python` 指向 IDE 自带的精简运行时（没有 PyQt5），直接用会报 ImportError。

命令行参数：

```bash
python run.py                  # 默认 http://127.0.0.1:8000，自动打开浏览器
python run.py --port 8123      # 换端口
python run.py --no-browser     # 只起服务，不自动开浏览器
```

GUI 启动中心（exe 或 `start-launcher.bat`）能做的事：

- 扫描本机已装的 Agent CLI，显示在线/未安装状态
- 重建终端表（同 provider 去重）
- 一键启动平台服务，状态栏自动检测就绪
- 勾选要启动的桥，一键拉起

> 启动器 exe 的完整性标签是 Medium。如果它写不了数据目录（表现为平台起不来、报 `Permission denied`），双击 `tools/fix_permissions.bat` 修复。该脚本会重置 exe 与数据目录的完整性标签。打包脚本已内置这一步，正常打包不会复现。

### 1.2 首次运行：Agent 池是空的

平台**不内置任何执行器**。首次启动后 Agent 池为空，建项目会被拒绝——必须先接入至少一个 Agent。

#### 路径 A：启动器（推荐，4 步）

1. 双击 `RabbitAgents启动器.exe`
2. 点「**1 扫描本机 Agent**」→ 表格列出本机已装的 CLI，状态为「未接入」。
   走通用通道的 CLI（如 Grok Build）会额外标「待探测」，因为它还没有调用协议配置
3. 勾选要用的 → 点「**2 按本机 Agent 安装终端表**」→ 生成 `bridges.json`
   - 途中若勾了「待探测」的项，会弹框引导你走「探测新 CLI 并接入」（执行一次 `--help` + 一句最小提示词，约 20 秒）
4. 点「**3 启动平台服务**」→ 再点「**4 启动桥服务**」

几秒后桥自己 `POST /api/workers` 注册，控制台 Agent 池出现卡片。
最后在卡片上点「**设为主 Agent**」——之后才能建项目（规划全权归主 Agent）。

#### 路径 B：控制台（等价，适合远程 / 无 GUI）

1. 打开控制台 → **Agent 池 → 发现与接入** 面板（默认收起，点顶部「发现与接入」或面板右上角「▸ 展开」）
2. 面板与启动器共用同一套扫描口径（`PATH` + `.env` 自定义路径 + WinGet / Scoop / npm / pnpm / Bun / Volta 等常见安装目录，并自动过滤卸载残留的空壳 `.cmd`），逐项标出 **本机已装 / 未检测到 / 已接入 / 需适配**
3. 已装的直接点「**接入项目**」→ 幂等写 `bridges.json`（临时文件 + `os.replace` 原子替换，保留原有字段）
   - 若已有同 provider 的手工终端，会先弹确认，避免两个 Worker 抢同一 CLI
4. 点顶部「**重启桥**」→ 平台停掉现有看护进程，按 `bridges.json` 重新拉起全部终端
5. 几秒后桥自己 `POST /api/workers` 注册，Agent 池出现卡片
6. 在卡片上点「**设为主 Agent**」

#### 边界

- 平台**不代下载、不代安装 CLI**。目录只给官方链接与安装提示，装完点「重新扫描」
- 「复制安装命令」只调 `navigator.clipboard.writeText()`，不执行、不拼 shell
- 桥内置 6 种 provider：`dsh / codebuddy / claude / pi / codex / gemini`。
  目录里其余应用标「需适配」，可走通用通道（4.4）或启动器探测接入

### 1.3 跑通第一个项目

打开控制台 → 右上角「**+ 新建项目**」→ 点「**填入演示目标**」→ 创建并启动。

演示目标是控制台自己（`http://127.0.0.1:8000`），会真实发起请求、真实扫端口，约 5 秒跑完 7 个任务并生成报告。

> **只允许一个平台实例**：Windows 的 `SO_REUSEADDR` 曾允许多个进程同时 LISTEN 8000，导致请求随机落到旧进程（表现为「代码改了、新接口还是 404」），多份调度器还会共用一个 SQLite 重复派单。现在第二个实例会直接报端口占用。若已出现多个 LISTENING，用 `python tools/stop_all.py --platform` 定向停止后重启。

### 1.4 就绪自检

```bash
python tools/check_ready.py            # 全量检查
python tools/check_ready.py --json     # JSON 输出
python tools/check_ready.py --only dsh # 只查一个通道
```

检查项：Agent 池在线数/主 Agent、各 CLI 能否实际问答（登录态/API key/余额）、能力自述完整性。退出码 0 = 全部就绪，1 = 至少一项 blocked。

Windows 下可双击 `check-ready.bat`。

---

## 2. 界面与使用

### 2.1 界面分区

控制台分四个区：

| 区域 | 内容 |
|---|---|
| **顶部状态栏** | 主 Agent 徽章、连接状态、在飞任务数、待审批数、Agent 数、主题切换、新建项目 |
| **左侧导航** | 控制总览、项目流程、协同指挥台、Agent 池、技能包、记忆、报告、设置 |
| **主内容区** | 随导航切换的页面（看板/项目详情/Agent 管理/设置等） |
| **助手栏** | 主 Agent 的分析与分工研判，随事件流更新 |

<div align="center">
  <img src="docs/ui/02-tasks.png" alt="任务看板" width="720" />
</div>

### 2.2 协同指挥台（`#/collab`）

把「主 Agent 指挥调用其余 Worker Agent」的实时调度画成可视化协同舞台：

- **双布局一键切换**：默认**中心辐射**（主 Agent 居中，Worker 左右环绕），也可切为**上下指挥**（主 Agent 置顶，Worker 横排展开）
- **实时双向光束与重播**：接入 SSE 事件流，区分「派发指令 / 结果回传 / 正在执行」脉冲，支持一键重播整轮协同轨迹
- **节点详情与主 Agent 对话**：点击任意 Agent 节点查看并发、成功率、Token 与名下任务；右侧「主 Agent 对话」与底部输入栏支持**派任务 / 纯问答**双模式引导

<div align="center">
  <img src="docs/ui/20-collab.png" alt="协同指挥台" width="720" />
</div>

主 Agent 完整编排会话（`#/chat` — 左侧规划与 Worker 会话树，右侧「纯问答 / 派任务」实时引导）：

<div align="center">
  <img src="docs/ui/24-chat.png" alt="主 Agent 对话" width="720" />
</div>

### 2.3 控制总览

- 活跃项目数、在飞任务、今日执行、待办审批
- 各 Agent 在线状态与能力标签
- 最近事件流（规划、派发、回传、复核）
- 一键新建项目 / 重启桥 / 查看日志

### 2.4 项目页

项目创建后可以：

- 设置 ROE（Rules of Engagement，交战规则）：目标范围、允许的工具、禁止项、时间窗口
- 配置凭据、MCP Server、项目级技能包
- 触发规划、启动/取消/重试失败任务
- 查看 DAG 图、事件流、执行过程、资产清单、发现列表、推进链
- 导出报告

<div align="center">
  <img src="docs/ui/03-agents.png" alt="Agent 池" width="720" />
</div>

MCP 工具网关与任务模板市场：

<div align="center">
  <img src="docs/ui/21-mcp.png" alt="MCP 工具网关" width="720" />
</div>

<div align="center">
  <img src="docs/ui/22-templates.png" alt="任务模板市场" width="720" />
</div>

### 2.5 Agent 池

- **发现与接入**：扫描本机 CLI，一键接入项目
- **设为主 Agent**：全局唯一，规划全权归它
- **健康检查**：逐个探测登录态与实际问答能力
- **能力自述**：每个 Agent 的 `strengths` 字段，主 Agent 据此分工
- **手动注册/编辑/删除**：支持自定义终端

### 2.6 设置页

分区：交战规则（ROE）、策略、配额与成本、鉴权、集成。零限制模式下只显示常用的几个标签，策略类标签在关闭自由模式后出现。

<div align="center">
  <img src="docs/ui/09-settings-policy.png" alt="策略设置" width="720" />
</div>

报告中心（列表、详情、重出模板）：

<div align="center">
  <img src="docs/ui/05-reports.png" alt="报告中心" width="720" />
</div>

主 Agent 的任务流与分工研判：

<div align="center">
  <img src="docs/ui/19-settings-master.png" alt="任务流与分工" width="720" />
</div>

### 2.7 安全与攻击面

范围校验、审批与风险分级；攻击面参考视图按类别给出「测 / 不测 + 原因」。

<div align="center">
  <img src="docs/ui/08-security.png" alt="安全与授权" width="720" />
</div>

<div align="center">
  <img src="docs/ui/13-responsive-1024.png" alt="攻击面参考视图" width="720" />
</div>

<div align="center">
  <img src="docs/ui/23-assets.png" alt="资产与发现" width="720" />
</div>

---

## 3. 核心概念

### 3.1 主 Agent（Master）

平台的规划全权交给一个指定的主 Agent。平台自身**不直调 LLM 做规划**——它把项目上下文、技能包、攻击面参考视图打包成提示词发给主 Agent，由主 Agent 输出 DAG 计划，平台负责解析、校验、派发。

- 全局唯一主 Agent，通过 `POST /api/agents/{id}/master` 设置
- 未设置主 Agent 时建项目会被拒绝，并给出明确提示
- 主 Agent 离线时项目规划会卡在等待，需重新指定或恢复

### 3.2 任务编排（DAG）

主 Agent 输出的任务图包含：

- 每个任务的 `id`、`description`、`assign_to`、`depends_on`
- 边的语义（spawns / derived_from / yields / proves）
- 每步写清「在等谁」——前置未满足时看得见

> **分工完全由主 Agent 决定**：平台不再给任务打能力标签，也不自动改写 `assign_to`。主 Agent 根据各 Agent 的能力自述（`strengths`）自行判断谁适合做什么。

平台校验后写入数据库，调度器按依赖与 worker 槽位派发。

### 3.3 Lane（协同车道）

多个任务可以在同一 lane 上协同，共享上下文与过程线索，避免重复劳动。运行时可以通过 `create_child_task` 动态派生子任务，全部到终态后批量回传给 lead 任务。

### 3.4 规划模式

- **full**：注入方法论全文
- **index**：只注入摘要 + 参考文件索引，Agent 需要哪一节再自己读

配置键：`skills.inject.mode`。默认 full。大体量技能包建议用 index，避免把任务本身挤掉。

### 3.5 技能包（Playbook）

`skills/*.md` 里的 SKILL.md 风格文档，frontmatter 描述 `name / description / capabilities`，正文是方法论指南。派发时由 `engine._context` 注入任务上下文。

- 内置包随仓库分发在 `skills/`
- 用户可往 `skills/custom/` 放自己的，同名时 custom 覆盖 builtin
- 攻击面参考视图从技能包的漏洞目录抽取，给类别与条目作地图，不当打勾表

### 3.6 ROE（Rules of Engagement）

项目级交战规则，文本形式送进提示词：目标范围、允许的工具、禁止项、时间窗口、授权凭证。

- 平台**不替执行者判断**授权边界，由 ROE 文本约束，执行者自行判断
- 审计照常记录
- 可配置 `security.require_approval_out_of_scope` 恢复强制审批（默认 false）

### 3.7 复核门（Review Gate）

规则闸之外的模型兜底：高危/严重但只有「疑似」的结论自动派生最小复现任务（每项目上限 8 条），形成「发现 → 验证」闭环。配置键 `security.auto_verify_findings`。

### 3.8 资产图与探索图

- **资产图**：全局共享的「测到了什么」真值库，节点为 root_domain / subdomain / ip / service / app / endpoint，跨项目复用
- **探索图**：资产级的测试覆盖账本，记录每个资产被测到什么程度、哪路任务碰过它、从什么事实出发
- 两者让后到的 Agent 能复用先到者的观察，不必重复劳动

### 3.9 流量留痕与证据链

原始 HTTP 请求/响应落进 `traffic_log`，配合审批门形成「每一步操作可追溯、可审查」。回传必须能指回「哪个分支、哪次执行」，高危结论无证据会标待核实。

### 3.10 运行时编排与 steer 会话

主 Agent 可以在执行过程中动态派生子任务；子任务全部到终态后批量回传给 lead 任务。急停门控上限：编排深度 8 / 树规模 512 / 子任务 64。

**主 Agent 编排会话（steer）**：`#/chat` 页左侧会话树（主 Agent / 规划 Planner / Workers），右侧气泡流，底部输入框「给主 Agent 发消息，引导探索方向…」。

- 一条引导 = 一条挂当前项目、预指派主 Agent 的 Ready 任务
- 提示词带项目态势、最近对话历史与编排 API
- 回复由桥 report 回传落 `tasks.output`
- 只对运行中项目开放

---

## 4. 接入 Agent

平台支持多种 Agent 形态，从本机 CLI 到远端 Worker 到容器。

### 4.1 CLI 接入：6 种内置协议（经桥，推荐）

**平台不预置任何 Agent，也不代下载 CLI。** 标准路径是「启动器扫描 → 安装终端表 → 启动桥」，
桥把每个 CLI 注册成 `kind=remote` 的拉取型 Worker。桥内置 6 种 provider 的调用协议：

| Provider | CLI | 调用方式 |
|---|---|---|
| `dsh` | `dsh` | 桌面运行时 / 官方 API |
| `codebuddy` | `workbuddy` | WorkBuddy CLI |
| `claude` | `claude` | Claude Code headless (`-p`) |
| `pi` | `pi` | pi Agent headless (`-p`) |
| `codex` | `codex` | Codex CLI (`exec --json`) |
| `gemini` | `gemini` | Gemini CLI (`-p`) |

表外的 CLI 走通用通道（4.4），或用启动器的「探测新 CLI 并接入」自动推断参数。

> 另有 `kind=native` 形态（平台进程内直接起子进程），保留但**不走启动器**，需要手动
> `POST /api/agents` 注册。日常接入用桥就行，native 适合把平台当库嵌进别的系统。

新 CLI 接入走通用通道（见 4.4）。平台**不会自动写协议**——但提供**自动探测**，两个入口：

**入口一：启动器（推荐，不用开网页）**

`RabbitAgents启动器.exe` → 操作区「**探测新 CLI 并接入**」：

- 从下拉选目录条目（OpenCode / OpenClaw / Hermes / Grok Build / MiniMax Code / Antigravity / Qwen Code / Aider），或手填任意目录外可执行文件
- 点「开始探测」→ 显示置信度、探测依据、建议配置
- 点「写入并接入」→ 直接写 `generic_providers.json` + `bridges.json`
- 之后回主窗口点「2 安装终端表」或「4 启动桥服务」生效

**入口二：控制台**

「Agent 池 → 发现与接入 → 用通用通道接入」表单里点「**自动探测协议**」，结果填表单后手动确认写入。

两个入口跑的是同一套探测逻辑：实际执行一次 CLI（`--help` 找子命令 + 一句无害提示词「回复两个字：就绪」），
自动推断 `args` / `prompt_via`（argv 还是 stdin）/ `output`（text/json/ndjson）/ `text_path`。

只读探测：20 秒超时、禁 shell、不写文件、不传凭据。探测不出来会明确标低置信度，不会瞎猜。

**TUI 型 CLI 的处理**：`grok` 这类默认打开全屏界面的 CLI，探测会先从 `--help` 里找非交互标志
（`-p` / `--single` / `--print` / `--headless` 等），找到就作为固定参数；若输出仍含大量终端控制序列，
会判定为 TUI 并提示你确认单轮模式。探测进程用 `CREATE_NO_WINDOW` 启动，不会在你屏幕上弹黑框。

> 启动器里手填目录外的可执行文件（例如 `aider`、`cursor-agent` 等）在探测成功后，同样可以直接点「写入并接入」——启动器会自动生成规范的 `provider_id` 并写入 `generic_providers.json` 与 `bridges.json`。

### 4.2 推送型 Agent（HTTP Adapter）

Agent 注册一个 HTTP endpoint，平台把任务推送过去：

```bash
curl -X POST http://127.0.0.1:8000/api/agents \
  -H 'Content-Type: application/json' \
  -d '{"name":"My Agent","kind":"http","endpoint":"http://127.0.0.1:9000/task","concurrency":2}'
```

Agent 侧接收任务、执行、回传 `POST /api/tasks/{id}/message`。

### 4.3 拉取型 Worker（分布式）

Worker 主动调 `POST /api/tasks/claim` 领任务，适合跨机器部署。平台不主动连 Worker，只要能访问平台 HTTP 即可。

### 4.4 通用 CLI 通道

没有内置协议的 CLI 走 `generic_providers.json` 配置：

- 可执行文件绝对路径
- 固定参数数组
- 提示词投递方式：`argv` / `stdin`
- 输出格式：`text` / `json` / `ndjson`

配置写进 `generic_providers.json`，桥照单执行。解析不出正文时回传原文并标 `generic_fallback`，不交空内容。

**边界**：拿不到事件级步骤树、没有 per-provider 的认证文案、不参与静默判死。没有可读 stdout 的 GUI 客户端不接入。

### 4.5 MCP 工具网关

MCP Server 按项目勾选，配置在项目的 `mcp-servers` 里。Agent 可以在任务步骤的 `capability` 里写 `mcp:<server>:<tool>` 来调用。

- `GET /api/projects/{id}/mcp-servers` 查看
- `PUT /api/projects/{id}/mcp-servers` 更新

### 4.6 定时重扫（规划中）

设计目标：授权期内持续监控，到点从「模板项目」复制出一个新项目并启动，跑完自带报告。

- 类型：`once` / `interval`（最小 60s、最大 7 天）/ `daily` / `weekly`
- `max_runs` 默认 40、上限 200，到顶自动 `completed`
- 启动失败（没有在线 Agent）不消耗次数、不回滚模板，只把下次时间往后推并告警
- 模板项目的 `roe` / `credentials` / `targets` / 报告模板全部继承

> 该功能的设计写在 `docs/integrations.md`，但**当前版本的 HTTP 路由尚未实现**。以 API 实际路由表为准。

### 4.7 容器驱动（实验性）

`kind=container` 的 Agent 把执行体放进 Docker，平台只下发「镜像 + 参数数组」：

- 命令**必须是参数数组**，shell 字符串直接拒绝
- 默认 `--network none`，联网需打开 `runtime.container.allow_network`
- 内存/CPU/超时由 `runtime.container.memory|cpus|timeout` 控制（默认 512m / 1 / 1800s）
- `-v` / `--privileged` 这类挂载/提权参数一律拒绝
- `runtime.container.enabled` 默认关闭

> 这不是沙箱：容器内仍是 root，宿主 Docker 的权限边界要自己收紧（rootless / 远端 Docker / 专用主机）。它解决的是工具依赖隔离，不是恶意代码隔离。

---

## 5. 调度与状态机

### 5.1 任务状态机

```
Draft → Planning → Ready ⇄ Assigned → Running → Reviewing → Completed
                      ↑                    ↓
                      └──── Blocked ←──────┘
失败：Failed / Blocked（等依赖）→ replan
```

- `Draft`：主 Agent 计划生成前的占位
- `Planning`：主 Agent 正在产出计划
- `Ready`：待派发（有 `assign_to`、前置满足）
- `Assigned`：已派发、等待 Worker 回传
- `Running`：Worker 已认领并正在执行
- `Reviewing`：回传后等待审查
- `Blocked`：依赖未满足或上游失败
- `Completed` / `Failed`：终态

状态迁移的条件检查集中在 `engine._tick_planning` / `_tick_ready` / `_tick_assigned` / `_tick_reviewing`。

### 5.2 调度规则

- 条件 `UPDATE` 原子抢占规划权，并发双击启动不会跑出两批任务
- `max_workers` 上界 clamp 64，全局 worker 槽位防打满机器
- `orchestrator.project_max_parallel` 默认 9999（不按项目卡并发）
- 失败任务：可恢复错误重试/改派；不可恢复错误（余额不足/未登录/密钥失效/越权/模型不存在）直接判死，给处置建议
- 死局收敛：上游失败后不再永久挂 Running
- 事件幂等键并发竞态兜底：重复投递不把成功执行打成 Failed

### 5.3 关键超时

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `orchestrator.task_timeout` | 3600s | 单任务平台超时 |
| `orchestrator.plan_wait_timeout` | 1800s | 等主 Agent 交计划 |
| `orchestrator.no_agent_wait` | 600s | 等执行者空出（兜底） |
| `orchestrator.max_attempts` | 2 | 重试次数 |
| MCP 工具调用 | 60/120/300s | 三级超时 |

桥侧：单任务 7200s，静默判死关闭（`--idle-timeout 0`），输出上限 200000。

---

## 6. 安全与授权

### 6.1 安全模型

平台采用**两层安全**：

1. **策略硬拒绝**：`security.policy` 配置的规则（rate / approval / targets）
2. **范围/风险/审批时效**：ROE 文本送进提示词，执行者自行判断

默认配置：

| 配置项 | 默认值 | 含义 |
|---|---|---|
| `security.require_approval_out_of_scope` | `false` | 范围外不强制审批 |
| `security.allow_active_scan_in_scope` | `true` | 范围内允许主动扫描 |
| `security.auto_verify_findings` | `true` | 高危未复现自动派生复核任务 |
| `security.policy` | 空 | 自定义策略规则 |

### 6.2 零限制模式

执行能力类限制已全部放宽或关闭，只保留授权边界（范围 + 审计）：

- 超时 3600s、端口全范围 65535、目录 20000 条
- 请求预算不限、主动动作不限速
- 编排深度 8 / 树规模 512 / 子任务 64
- 破坏性动作范围内自动放行（ROE 说了算）

想收紧：设置页改对应 `runtime.*` 值，或写 `security.policy` 规则。

### 6.3 审查门

只拦「真的没交付」（空产出 / 占位句 / 执行器失败）。缺原生字段、只交文件路径、没写 findings、高危没附证据 —— 全部降级为提示，不阻断、不重试，质量信号进事件流与报告。

### 6.4 交付物读回

Agent 把报告写到 `workspace/<目标>/reports/xxx.md` 再回一句路径，平台会把文件内容读进产出：

- 只读仓库内
- 白名单后缀
- 单文件 400KB 上限

### 6.5 密钥与鉴权

- 设置页填 API Key，列表接口只回掩码，看明文走单独接口并留审计
- 本机无鉴权：本机请求即 admin，SSE 直连
- Webhook secret 默认空=禁用，至少 16 字符才生效

### 6.6 证据链

- finding 自动挂 `evidence_refs`
- 无原始证据的高危标「待核实」
- 回传必须能指回「哪个分支、哪次执行」
- 原始请求/响应落 `traffic_log`，配合审批门形成完整审计链

### 6.7 ROE 默认模板

`roe.default_template` 可在「系统设置 → 交战规则」里整段改写：

- 只认 `{scope}` / `{targets}` / `{name}` / `{goal}` 四个占位符，未知的原样保留
- 渲染逻辑集中在 `engine.render_roe_template()`，设置页预览与项目弹窗「套用默认模板」都调 `POST /api/settings/roe/preview`
- **只对之后新建、且没单独填 ROE 的项目生效**，不回改已有项目
- 「套用」只填编辑框，仍要手动点保存
- 模板留空 = 回落内置模板
- ROE 本质是文本软约束，硬边界仍是 `security.in_scope`

### 6.8 成本口径

LLM 成本按 DeepSeek 官方价目表计算（`backend/pricing.py`）：

- 按 model 维度分价（`deepseek-flash` / `deepseek-v4-pro`）
- 含峰谷时段与法定节假日
- 旧模型名归一、空模型兜底
- 口径是按 token 推算，不是厂商账单

**省钱第一招**：把 `skills.inject.mode` 设为 `index`，只注入摘要 + 参考文件索引，避免大体量技能包挤掉任务本身。

---

## 7. 技能包与经验记忆

### 7.1 技能包

- `skills/` 内置 6 个单文件技能包 + `jiejieskill` 完整包（PTES 全流程 + 16 个 references + 零依赖脚本）
- `skills/custom/` 放用户自己的，同名时覆盖内置
- frontmatter 描述 `name / description / capabilities`，正文是方法论指南
- 派发时注入任务上下文

### 7.2 注入模式

| 模式 | 行为 |
|---|---|
| `full` | 注入方法论全文（默认） |
| `index` | 只注入摘要 + 参考文件索引，Agent 按需自己读 |

大体量技能包建议用 `index`，避免把任务本身挤掉。

### 7.3 记忆回路

- 已审核的经验进执行上下文与规划提示词
- 历史经验只作参考：能提示打法，不能放大授权范围
- findings 反哺资产库
- 冲突检测按 lane 生效

---

## 8. 任务模板与定时重扫

### 8.1 任务模板

- `GET /api/task-templates` 查看
- `POST /api/task-templates` 创建
- `POST /api/task-templates/{id}/apply` 套用到项目
- `POST /api/task-templates/{id}/clone` 克隆

### 8.2 报告模板

- 3 个内置模板 + `templates/*.md` 自定义
- 换模板重出不覆盖原报告
- `POST /api/reports/{id}/regenerate`

---

## 9. API 参考

平台共 133 个 HTTP 路由，全部以 `/api/` 开头。以下按功能分组列出主要端点。

### 9.1 系统

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查（返回 ok / version / db / inflight） |
| GET | `/api/overview` | 总览统计 |
| GET | `/api/stats/tools` | 工具使用统计 |
| GET | `/api/audit` | 审计日志 |

### 9.2 项目

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/projects` | 项目列表 |
| POST | `/api/projects` | 创建项目 |
| GET | `/api/projects/{id}` | 项目详情 |
| DELETE | `/api/projects/{id}` | 删除项目 |
| POST | `/api/projects/{id}/launch` | 启动规划 |
| POST | `/api/projects/{id}/cancel` | 取消 |
| POST | `/api/projects/{id}/retry-failed` | 重试失败任务 |
| GET/PUT | `/api/projects/{id}/roe` | 交战规则 |
| GET/PUT | `/api/projects/{id}/credentials` | 凭据 |
| GET/PUT | `/api/projects/{id}/mcp-servers` | MCP 服务器 |
| POST | `/api/projects/{id}/tasks` | 下发任务 |
| GET | `/api/projects/{id}/dag` | DAG 图 |
| GET | `/api/projects/{id}/events` | 事件流 |
| GET | `/api/projects/{id}/conversation` | 会话记录 |
| GET | `/api/projects/{id}/export` | 导出 |
| GET | `/api/projects/{id}/assets` | 项目资产 |
| GET | `/api/projects/{id}/attack-graph` | 攻击图 |
| GET | `/api/projects/{id}/findings` | 发现列表 |
| GET | `/api/projects/{id}/todolist` | 推进链 |

### 9.3 任务

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/tasks` | 任务列表 |
| GET | `/api/tasks/{id}` | 任务详情 |
| DELETE | `/api/tasks/{id}` | 删除任务 |
| POST | `/api/tasks/{id}/retry` | 重试 |
| GET | `/api/tasks/{id}/children` | 子任务 |
| POST | `/api/tasks/{id}/children` | 派生子任务 |
| POST | `/api/tasks/{id}/message` | 回传消息 |
| POST | `/api/tasks/{id}/gate` | 审批门 |

### 9.4 Agent

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/agents` | Agent 列表 |
| POST | `/api/agents` | 注册 Agent |
| PATCH | `/api/agents/{id}` | 编辑 |
| DELETE | `/api/agents/{id}` | 删除 |
| POST | `/api/agents/{id}/master` | 设为主 Agent |
| GET/DELETE | `/api/agents/master` | 查/取消主 Agent |
| POST | `/api/agents/health` | 全量健康检查 |
| POST | `/api/agents/{id}/health` | 单个健康检查 |
| POST | `/api/agents/{id}/scan` | 扫描接入 |
| GET | `/api/agent-catalog` | Agent 目录 |
| POST | `/api/agent-catalog/restart` | 重启桥 |
| GET | `/api/workers` | Worker 状态 |
| GET | `/api/bridges/health` | 桥健康 |

### 9.5 技能 / 模板 / 记忆

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/skills` | 技能包列表 |
| GET | `/api/task-templates` | 任务模板 |
| POST | `/api/task-templates/{id}/apply` | 套用模板 |
| GET | `/api/memories` | 记忆列表 |
| POST | `/api/memories` | 新增记忆 |
| POST | `/api/memories/{id}/review` | 审核记忆 |
| POST | `/api/memories/bulk-review` | 批量审核 |
| POST | `/api/memories/bulk-delete` | 批量删除 |

### 9.6 发现 / 证据 / 报告

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/assets` | 全局资产 |
| GET | `/api/traces/list` | 执行过程列表 |
| GET | `/api/traces/{id}` | 执行过程详情 |
| GET | `/api/payloads` | Payload 库 |
| GET | `/api/findings/pending` | 待核实发现 |
| POST | `/api/findings/{id}/status` | 更新发现状态 |
| GET | `/api/verdicts` | 复核结论 |
| GET | `/api/reports` | 报告列表 |
| GET | `/api/reports/{id}` | 报告详情 |
| POST | `/api/reports/{id}/regenerate` | 重出报告 |

### 9.7 设置 / 调度 / 审批

| 方法 | 路径 | 说明 |
|---|---|---|
| GET/PUT | `/api/settings` | 系统设置 |
| GET | `/api/settings/roe` | ROE 默认模板 |
| POST | `/api/settings/roe/preview` | 模板渲染预览 |
| POST | `/api/workers/{wid}/claim` | 拉取型 Worker 领任务 |
| GET | `/api/approvals` | 待审批 |
| POST | `/api/approvals/{id}/decide` | 审批决策 |
| GET | `/api/retry-policy` | 重试策略 |
| GET | `/api/webhook/status` | Webhook 状态 |

---

## 10. 配置参考

配置集中在 `backend/config.py`，运行时通过 `RABBIT_DATA_DIR` 等环境变量覆盖。

### 10.1 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `RABBIT_HOST` | `127.0.0.1` | 监听地址 |
| `RABBIT_PORT` | `8000` | 监听端口 |
| `RABBIT_DATA_DIR` | `<项目>/data` | 数据目录（含 rabbit.db） |

### 10.2 常用设置项

| 键 | 默认值 | 说明 |
|---|---|---|
| `orchestrator.max_workers` | 系统 CPU 数 | 全局 worker 上限（clamp 64） |
| `orchestrator.task_timeout` | `3600` | 单任务超时（秒） |
| `orchestrator.max_attempts` | `2` | 重试次数 |
| `orchestrator.plan_wait_timeout` | `1800` | 等主 Agent 交计划 |
| `orchestrator.no_agent_wait` | `600` | 等执行者兜底 |
| `orchestrator.project_max_parallel` | `9999` | 单项目并发（不卡） |
| `loop.auto_continue` | `true` | 探索图自动续轮 |
| `loop.max_rounds` | `2` | 最大续轮数 |
| `loop.min_untested` | `1` | 最少未测资产数 |
| `quota.project_token_budget` | `0` | 项目 token 预算（0=不限） |
| `quota.warn_ratio` | `0.8` | 预算预警阈值 |
| `webhook.secret` | 空 | Webhook 密钥（≥16 字符生效） |
| `security.require_approval_out_of_scope` | `false` | 范围外强制审批 |
| `security.allow_active_scan_in_scope` | `true` | 范围内主动扫描 |
| `security.auto_verify_findings` | `true` | 高危自动复核 |
| `skills.inject.mode` | `full` | 技能包注入模式 |
| `runtime.vuln_probe.interval` | `0.1` | 主动验证间隔 |
| `runtime.vuln_probe.max_requests` | `0` | 请求预算（0=不限） |
| `runtime.port_scan.max_ports` | `0` | 端口扫描上限（0=不限） |
| `runtime.path_discover.max_paths` | `0` | 路径字典上限（0=不限） |
| `runtime.container.enabled` | `false` | 容器驱动开关 |

设置页改完后即时生效，无需重启。

---

## 11. 目录结构

```
RabbitAgents/
├── README.md                  # 本文档
├── run.py                     # 平台启动入口（零第三方依赖）
├── start-platform.bat         # 源码模式：起 Web 界面（只要 Python）
├── start-launcher.bat         # 源码模式：起 GUI 启动中心（需要 PyQt5）
├── RabbitAgents启动器.exe      # 打包版 GUI 启动中心（依赖同目录 _internal/）
├── bridges.json               # Agent 终端表（自动生成/维护）
├── generic_providers.json     # 通用 CLI 通道配置
├── backend/                   # Python 后端（标准库）
│   ├── api.py                 # HTTP 路由（133 个）
│   ├── config.py              # 配置与默认值
│   ├── db.py                  # SQLite 持久化
│   ├── engine.py              # DAG 调度引擎
│   ├── master/                # 主 Agent 规划/拆解/重规划/报告
│   ├── assets.py              # 资产真值库
│   ├── exploration.py         # 探索图
│   ├── security.py            # 安全策略
│   ├── reviewgate.py          # 复核门
│   ├── skills.py              # 技能包加载
│   ├── checklist.py           # 攻击面参考视图
│   └── ...
├── frontend/                  # 原生前端（无构建）
│   ├── index.html
│   ├── app-core.js            # 状态与路由
│   ├── app-*.js               # 各页面模块
│   ├── style.css
│   └── assets/                # 图标
├── tools/
│   ├── check_ready.py         # Agent 就绪自检
│   ├── start_bridges.py       # 桥启动
│   ├── stop_all.py            # 定向停止
│   ├── launcher_gui.py        # GUI 启动中心源码
│   ├── build_launcher.py      # 打包脚本（自动修完整性标签）
│   └── fix_permissions.bat    # 权限修复
├── skills/                    # 技能包
│   ├── *.md                   # 内置单文件技能
│   ├── jiejieskill/           # 完整技能包
│   └── custom/                # 用户自定义（覆盖内置）
├── templates/                 # 报告模板
├── tests/                     # 测试套件（84 文件 / 1550 用例）
├── docs/                      # 补充文档与截图
├── output/ artifacts/ reports/ recon/   # 运行产物（首次启动自动创建）
└── data/                      # 运行时数据（首次启动自动创建）
    ├── rabbit.db              # SQLite 主库
    ├── workspaces/            # 各项目的靶场工作区（按目标一目录）
    ├── logs/                  # 平台与桥日志
    └── bridge-state/          # Worker 心跳状态
```

---

## 12. 测试

```bash
python -m unittest discover -s tests -t .        # 全量（约 60 秒）
python -m unittest tests.test_agent_plan         # 单个模块
python -m unittest tests.test_agent_plan.TestXXX.test_yyy  # 单个用例
```

当前规模：**84 个测试文件 / 1550 个用例**，覆盖：

- 主 Agent 规划与拆解
- 调度状态机与并发抢占
- 安全策略与审批
- MCP 网关与工具调用
- 桥协议与事件解析
- 前端状态收敛（Node Proxy shim）
- HTTP 边界（chunked / N+1 / replay cap）

多数用例通过 `RABBIT_DATA_DIR` 指向临时目录；**少数会触碰默认 `data/`**（会生成 `rabbit.db` / `logs/` 等约 18 个文件）。
所以「跑完测试 → 清 `data/` → 交付」这个顺序不能反，否则打包里会带一份测试库。

---

## 13. 能力边界与常见问题

### 13.1 已经能跑

- 项目/任务/执行/事件/记忆/审批/审计/报告/配额的持久化与版本
- 主 Agent 规划与动态调度
- Agent 发现与接入（6 内置协议 + 通用通道）
- DAG 并行执行、失败重试与改派、超时检测、死局收敛
- 两段式安全判定、ROE 强制注入、默认模板
- 结构化 findings 契约与证据链
- 内置主动验证与发现→验证闭环
- 资产图与记忆回路
- SSE 实时控制台、8 个页面 + 设置页
- MCP 工具网关、拉取模式分布式 Worker
- 多 provider 目录、通用 CLI 通道 + 协议自动探测、容器驱动（实验性）
- 报告模板系统、LLM 成本按官方价目表计算

### 13.2 还没做

- **只有单进程调度器**：`orchestrator.project_max_parallel` 限的是单项目并发，不是全局优先级——多项目争抢按 tick 顺序，没有公平调度
- **定时重扫/周期任务**：设计与数据表在 `docs/integrations.md`，**HTTP 路由尚未实现**，当前版本没有入口
- **多用户与权限**：无 `users` 表，本机请求即 admin，不做账号体系
- 不代下载/安装 CLI（写系统目录需管理员权限，且 HTTP 接口执行安装命令等于开口子）

### 13.3 常见问题

**Q：建项目被拒，提示没有主 Agent？**
Agent 池里点一个卡片 → 「设为主 Agent」。规划全权归主 Agent，没设就建不了项目。

**Q：启动平台后状态一直不就绪？**
先看启动器日志区或 `%LOCALAPPDATA%\RabbitAgents\platform.log`。常见原因：
- 8000 被旧实例占用 → `python tools/stop_all.py --platform` 后重启
- 数据库 WAL 锁残留 → 启动脚本会自动 checkpoint；手动清理可 `PRAGMA wal_checkpoint(TRUNCATE)`
- exe 完整性标签是 Low → 双击 `tools/fix_permissions.bat`

**Q：某个 CLI 显示 blocked？**
跑 `python tools/check_ready.py --only <channel>` 看详情。多数是未登录或缺 API key，按 `next` 提示处理。

**Q：桥起来了但 Agent 池没卡片？**
桥要自己 `POST /api/workers` 注册，几秒后出现。没出现就点「重启桥」，或单独跑 `python tools/start_bridges.py --only catalog-<id> --headless`。

**Q：报告里的高危标「待核实」？**
没有原始证据的高危结论会自动标待核实。配置 `security.auto_verify_findings=true` 时会自动派生最小复现任务验证。

**Q：改了代码但接口还是老的？**
多半是旧平台实例还在监听 8000。Windows 曾允许多个进程同时 LISTEN，请求随机落到旧进程。跑 `python tools/stop_all.py --platform` 全部停掉再起一个。

---

<!-- README 为唯一使用文档；架构分析、审计记录见 docs/ -->
