## 1. 快速开始

```bash
cd RabbitAgents
python run.py                  # 默认 http://127.0.0.1:8000，自动开浏览器
python run.py --port 8123      # 换端口
python run.py --no-browser     # 只起服务
```

Windows 下两种启动方式：

- **双击 `一键开启.bat`**（带窗口）：探活平台（没跑就新窗口拉起并等就绪），然后在本窗口接管终端桥（r = 重启全部，q = 退出）。参数：`--bridges-only` 只起桥、`--platform-only` 只起平台，其余参数透传给桥。
- **双击 `一键开启（无cmd黑框）.vbs`（全隐藏，不弹任何 cmd 框）**：平台用 `pythonw` 无窗口跑（仍会自动打开浏览器到控制台），桥以 headless 常驻（日志在 `data/logs/bridge-*.log`）。
- **一键全停**：双击 `一键关闭.bat` —— 按 PID 文件 / 端口监听者定向停止平台与桥，绝不按进程名批量杀。

打开控制台 → 右上角「+ 新建项目」→ 点「填入演示目标」→ 创建并启动。
演示目标是**控制台自己**（`http://127.0.0.1:8000`），会真实发起请求、真实扫端口，5 秒左右跑完 7 个任务并生成报告。

要求：Python 3.10+（开发环境 3.13），无需 `pip install`。

---

## 1.1 分发给别人 / 首次运行（Agent 池是空的怎么办）

平台不内置任何执行器。别人 clone 下来、起好服务后 Agent 池是空的，
建项目会被 `master.plan_project` 直接拒掉。「Agent 池 → 发现与接入」面板就是为这个场景做的：

1. 面板**默认收起**（12 张目录卡片不占首屏）；点顶部「发现与接入」或面板右上角加粗的
   「▸ 展开」打开。展开后自动扫描本机已装的 CLI（`shutil.which` + 常见安装路径），
   逐项标出 **本机已装 / 未检测到 / 已接入 / 需适配**。
2. 已装的直接点「接入项目」→ 幂等写 `bridges.json`（同目录临时文件 + `os.replace` 原子替换，
   保留 `platform` / `comment` 等原有字段）。若本机已有**同 provider 的手工终端**（例如已经手写了
   一条 `claude` 终端），会先弹确认说明「再接一条会有两个 Worker 抢同一 CLI」，不会静默重复。
3. 点顶部「**重启桥**」→ 平台停掉现有看护进程、按 `bridges.json` 重新拉起全部终端，
   几秒后桥会自己 `POST /api/workers` 注册，Agent 池出现卡片。也可以只起新增的一条：
   `python tools/start_bridges.py --only catalog-<id> --headless`。
   有任务在执行/待派时会先拦下让你确认——停桥会丢在飞任务的回报。
4. 在卡片上点「设为主 Agent」，之后才能建项目（规划全权归主 Agent）。

**边界**：平台**不代下载、不代安装** CLI —— 安装会写系统目录、可能要管理员权限，
而控制台是本机无鉴权 admin，让 HTTP 接口执行安装命令等于开口子。目录只给官方链接与
安装提示，装完点「重新扫描」即可。

「**复制安装命令**」是这条边界下的折中：`backend/catalog.py` 的每项带 `install` 列表，
每条命令都从厂商官方安装文档/仓库逐字核实后写死（`label` + `cmd`），卡片上**明文展示命令全文**，
点「复制安装命令」只调用 `navigator.clipboard.writeText()` —— 不下载、不执行、不拼 shell。
`official` 只放官方文档/下载页，早期那批 `github.com/search?...` 搜索结果页已全部换掉。
查不到权威命令的条目宁可留空列表、只保留「官方下载 ↗」入口，也**不编一条看起来对的命令**；
例如 Antigravity 只核实到 Linux/WSL 脚本，就只给那一条并标明平台，不补 Windows 命令。
目录也不再收**没有非交互执行入口 / 可读 stdout 的 GUI 客户端**：原 Claude Desktop 那张
只写着「接不了」的占位卡已于 2026-11-12 移除（收进来除了重复解释为什么接不了，没有任何用处）。
涉及 `irm ... | iex` / `curl ... | bash` 的命令请粘贴前先打开官方文档核对来源。

「重启桥」沿用同一条边界：`POST /api/agent-catalog/restart`
只执行仓库内的 `stop_all.py --bridges` 与 `start_bridges.py --headless --no-autostart`，
argv 全为固定字符串、不开 shell、cwd 固定、没有任何用户输入进入命令行；`--bridges`
只杀桥看护进程树，绝不碰平台进程。桥目前适配 6 种 provider：
`dsh / codebuddy / claude / pi / codex / gemini`；目录里其它应用明确标「需适配」及原因，
不会假装已接入。

> **只允许一个平台实例**：Windows 的 `SO_REUSEADDR` 允许多个进程同时 LISTEN 8000，
> 反复双击「一键开启」会起出好几个平台，请求随机落到旧进程（表现为「代码改了、
> 新接口还是 404」），多份调度器还会共用一个 SQLite 重复派单。`RabbitServer`
> 已在 Windows 上关掉该行为，第二个实例会直接报端口占用；若已出现多个 LISTENING，
> 用 `一键关闭.bat` 按 PID 全部停掉，再起一个即可。

---

