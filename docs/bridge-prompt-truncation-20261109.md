# 派单在投递环节丢了正文：`cmd /c` 二次解析（待一条命令复验）

> 记录时间：2026-11-09 · 记录者：pi-res Worker（`bridges.json` → `pi` provider）
> 触发场景：本轮收到的派单**只有模板第一行**，项目 / 目标 / 要做的事 / 交付物 / 验收标准全部缺失。
> 状态：根因定位到投递路径（高置信、未 100% 坐实），已做防御性修复 + 留痕；复验命令在 §2。

---

## 1. 现象（一手证据）

本轮我收到的**全部**输入就是这一行：

```
你在执行 RabbitAgents 编排平台派发的一个任务。平台上还有调度器与审查员，你只需把这一件事做完。
```

它正好等于 `tools/bridge_agent.py` 里 `PROMPT_HEAD` 的**第一行**；紧随其后的空行、
`项目：/ 项目目标：/ 授权范围：/ 目标：/ 要做的事：/ 交付物：/ 验收标准：` 一个字都没到。

同一台机器上 `reports/_cmdline.txt` 是更早一次排查留下的同类痕迹：
claude 的命令行被记到「…你只需把这一件事做完。」就断了，没有闭合引号；而后来
`reports/_cmdline2.json` 里同一位置的命令行是完整的 1594 字符（含 `\n`）。
→ 说明「命令行里的提示词被切在第一个换行处」在这个仓库里**至少发生过一次**，并非本轮独有。

## 2. 复验（30 秒，先证伪再谈修复）

本会话拿不到 shell（pi 的 bash 工具在本机找不到 Git Bash，见 `windows.md` 的解析顺序），
所以我**没能跑任何命令**。请在任意终端执行下面这条，检验「`cmd /c` 是否吃掉跨行参数」：

```bash
python -c "import subprocess;r=subprocess.run(['cmd','/c','node','-e','console.log(JSON.stringify(process.argv[1]))','line1\nline2'],capture_output=True,text=True);print(repr(r.stdout),repr(r.stderr))"
```

- 输出 `'"line1\nline2"'` → cmd 不截断，**下面的根因不成立**，问题在别处（继续看 §3.2 的留痕）。
- 输出 `'"line1"'`（或只有 `line1`）→ **根因坐实**，本轮派单即由此丢失。

## 3. 根因（高置信）

Windows 上 pi / claude / codex / gemini 都是 npm 或安装器生成的 `.cmd` shim，
`cli_argv()` 会给它们套一层 `cmd /c`：

```python
if os.name == "nt" and bin_.lower().endswith((".cmd", ".bat")):
    return ["cmd", "/c", bin_]          # ← 提示词要再过一遍 cmd.exe 的解析
```

`provider_argv()` 把提示词放在 argv 末尾（`-p "<多行提示词>"`），而 cmd.exe 会**再解析一遍**
这条命令行：换行被当成命令结束，引号内的后续内容一并丢弃。`PROMPT_HEAD` 第二行就是空行，
所以丢得干干净净、连残缺的项目名都没留下。

同一解释也覆盖仓库里两处历史怪现象（属**推断**，需 §2 坐实后成立）：

1. `data/logs/bridge-pi-res.log`：pi 领到「拆解目标并分派子任务」永远回一堆 grep 结果 →
   `主 Agent 没有返回可解析的 JSON 计划`。规划任务的 `plan_prompt` 同样是多行，JSON schema 在后半段，
   被截断后 Agent 只剩一句开场白，自然去翻文件。
2. `provider_argv()` 里那条注释「短 prompt 1.5s、完整桥 prompt 挂 >120s」——
   如果完整提示词其实只到了一行，这个「慢」的归因需要重做。

## 4. 已做的改动

### 4.1 `tools/bridge_agent.py`：`.cmd` shim 改为 node 入口直调

新增 `shim_entry_argv()`，把 shim 还原成 `node <入口.js>`，参数原样进 `CreateProcess`，
**不经过任何 shell**：换行、引号、`& | ^ ( )` 全部失去特殊含义。

```python
def cli_argv(bin_: str) -> list[str]:
    if os.name == "nt" and bin_.lower().endswith((".cmd", ".bat")):
        direct = shim_entry_argv(bin_)   # 拆得出来就直调 node
        if direct:
            return direct
        return ["cmd", "/c", bin_]       # 拆不出来才回落
    return [bin_]
```

解析规则覆盖两类真实 shim（本机两份 shim 的实际写法）：

| CLI | shim 里的写法 | 解析结果 |
|---|---|---|
| pi | `"%node%" "%~dp0pi-launcher.js" %*` | `node C:\Users\<user>\.pi\agent\bin\pi-launcher.js` |
| claude / codex / gemini（npm） | `"%_prog%" "%dp0%\node_modules\...\cli.js" %*` | `node ...\cli.js` |

**回落是硬约束**：只有「shim 是真实文件 + 入口文件存在 + 找得到 node」三条同时成立才直调，
否则保持原 `cmd /c`。→ 解析失败不会变成「CLI 起不来」，`tests/test_terminal_bridges.py`
里那些 `C:\fake\pi.cmd` 的断言依然成立。

> 这个改动**独立成立**：即使 §2 的复验推翻了截断假设，`node` 直调也顺手消掉了
> cmd 二次解析带来的引号 / `&` / `|` / `^` / 括号一整类问题（提示词里出现 `( )` 或 `&`
> 时同样会炸）。

### 4.2 `run_job()`：残提示词不许静默上线

万一某天还有运行时必须走 `cmd /c`、而提示词又含换行，桥日志会打印
`[!] 提示词含换行却要经 cmd /c 转发…`，并写 `executions.meta.prompt_truncated_risk = true`。
这样「Agent 说不知道要做什么」能一眼区分是**投递故障**还是**Agent 不行**。

### 4.3 `tests/test_terminal_bridges.py`：新增 `TestShimDirectArgv`

真实写一个 npm 形态的 `.cmd` 到临时目录，断言：

- 入口存在 → 走 `node <入口.js>`，argv 里没有 `cmd`；
- shim 不存在 / 入口不存在 → 回落 `["cmd","/c", bin_]`；
- 非 shim（`.exe`）原样返回。

复验命令：

```bash
python -m unittest tests.test_terminal_bridges -v
python -m unittest tests.test_bridge -v
```

> 本环境无法执行（无 shell），**测试未跑过**，这一条请审查员代劳；跑不过我认。

## 5. 给平台侧的三条建议（不在我这次的可改范围内）

1. **投递后自检**：spawn 之后把「实际投递的提示词」回读/比对一次（长度或首末行哈希），
   而不是只在 `meta.argv_tail` 里记一份「我拼得对」的自我安慰。本次就是记录完整、投递残缺。
2. **规划任务单独设防**：`plan_prompt` 解析失败时，把**实际投递**的提示词一起上报，
   否则永远分不清是 Agent 笨还是提示词没送到。
3. **审查员验收话术**：问一句「你收到的最长一条约束是什么」，只回得上第一行的按**投递故障**重派。

## 6. 一句话结论

派单没坏，**送单的路可能坏了**：`.cmd` shim + `cmd /c` 会把多行提示词切在第一个换行处，
所有经 shim 启动的外部 Agent 都可能一直在只读第一行的情况下干活。
已改为 `node 入口直调` + `cmd /c` 路径强制留痕；截断是否成立待 §2 那条命令复验。
