# RabbitAgents 自检评估 · 授权安全评估报告

- **评估对象**：`http://127.0.0.1:8000`（RabbitAgents 控制台）
- **授权范围**：仅 `http://127.0.0.1:8000`；未测试任何其他主机、域名或端口
- **执行方**：DeepSeek Harness（RabbitAgents 派发的 `agent_task`）
- **平台实测记录时间**：2026-11-02T15:54:52+08:00（Native Agent 7/7 完成）
- **任务标识**：外部 Agent 执行 · 能力 `agent_task` · 风险 `passive`

---

## 0. 结论摘要

| 检查项 | 结果 |
|---|---|
| 服务指纹 | RabbitAgents `0.1.0`，Python `3.13.14`，HTTP 200，标题 `RabbitAgents · 控制中心` |
| 安全响应头 | **缺失 6 项**，信息泄露头 1 项（`Server`），平台评分 **23/100** |
| 暴露面端口 | 扫描 25 个常见端口，开放 **4 个**：`135`、`445`、`3306`、`8000` |
| 敏感路径 | 探测 9 条，仅 `/` 命中（200）；`/.env`、`/.git/config`、`/admin` 等 8 条均 404 |
| 平台综合风险 | **中**（23/100） |
| 本次复核结论 | **中**；若 `3306/445/135` 对不可信网络可达，或控制台改为非回环绑定，应升为**高** |

**优先处置顺序**：收敛 `3306/445/135` 的绑定与防火墙 → 补齐 6 项安全响应头 → 去除 `Server` 版本信息 → 为状态变更接口增加 `Origin/Host` 校验并保护密钥查看接口。

---

## 1. 执行方式与证据等级

### 1.1 必须先说明的环境限制

本次 DeepSeek Harness 进程内的命令执行被 DSH 沙箱 ACL 阻断：任何 `pwsh` 调用都在进程启动前失败，没有 stdout、没有退出码。

```text
> pwsh -Command "echo ok"
Error: SetNamedSecurityInfoW failed (Win32 5): grantWrite(D:\wordbuddy2\2026-11-02-10-19-35\RabbitAgents)
```

同一工作区下的子 Agent 复现同一错误。该错误发生在 DSH 的工作区授权阶段，与本目标服务无关；ACL 修复脚本需要交互审批，而本次 headless 派发没有审批通道，因此未执行、也未尝试绕过或提权。

**由此产生的方法边界**：本 Agent 没有重新发起 `curl`/`nmap` 形式的主动探测。报告中的四项探测结论取自 RabbitAgents 平台 **Native Agent 真实工具**在同一目标上的执行记录（2026-11-02T15:54:52，7/7 任务完成），并用本仓库源码逐项复核；端口 8000 的当前可达性另有本次会话的活证（见 §1.2）。这样处理是为了给出可复核结论，而不是把历史快照冒充成本次实测。

### 1.2 证据等级

| 等级 | 含义 | 本报告中的用途 |
|---|---|---|
| **E1 实测** | 平台原生工具对该目标发起的真实 HTTP/TCP 请求 | 指纹、响应头、端口、路径 |
| **E2 源码** | 本仓库 `file:line`，可逐行复核 | 响应头缺失、鉴权、路径处理、评分公式 |
| **E3 活证** | 本次会话期间服务可达的运行记录 | 8000 端口在线、API 可响应 |

**E3 活证**：

```text
tools/.bridge/bridge-dsh.log:5  [>] 领取：外部 Agent 执行（tk_267db188d6）
tools/.bridge/dsh.json:5        "updated_at": "2026-11-02T17:11:19"
```

Worker 领取任务走 `POST /api/workers/{id}/claim`（`backend/api.py:588-594`），该请求成功即证明 8000 端口在 17:11 仍可建立 HTTP 连接并返回 200。

---

## 2. 服务指纹识别

**E1 实测输出**（`data/rabbit.db`，`rg -a` 命中行 382）：

```text
http://127.0.0.1:8000/ -> HTTP 200，88ms，Server=RabbitAgents/0.1.0 Python/3.13.14，Title=RabbitAgents · 控制中心
```

任务表中的同一结论（行 364，结论列按模板截断到 70 字符）：

```text
| 服务指纹识别 | http_probe | Completed | Native Agent | 1 | http://127.0.0.1:8000/ -> HTTP 200，88ms，Server=RabbitAgents/0.1.0 Pyth |
```

**E2 源码复核**：

- `backend/config.py:39-41`：`HOST="127.0.0.1"`、`PORT=8000`、`VERSION="0.1.0"`
- `backend/api.py:709`：`server_version = "RabbitAgents/" + config.VERSION`
- Python 标准库 `BaseHTTPRequestHandler` 在 `send_response()` 中自动追加 `Server: <server_version> <sys_version>` 与 `Date`，因此 `Python/3.13.14` 也随响应头泄露。

**结论**：`Server` 头同时暴露产品名、版本号和 Python 运行时版本。单项为低危信息泄露，但可让攻击者直接定位已知漏洞版本，属于应消除的“免费情报”。

---

## 3. 安全响应头审计

**E1 实测输出**（`data/rabbit.db` 行 365）：

```text
| 安全响应头审计 | header_audit | Completed | Native Agent | 1 | 缺失 6 项安全响应头，信息泄露头 1 项，安全评分 23/100 |
```

**平台发现明细**（`data/rabbit.db` 行 351-357）：

| 严重度 | 发现 | 说明 |
|---|---|---|
| MEDIUM | 缺少 `content-security-policy` | CSP 缺失，XSS 缓解能力下降 |
| LOW | 缺少 `strict-transport-security` | HSTS 缺失，可被降级劫持 |
| LOW | 缺少 `x-frame-options` | 点击劫持风险 |
| LOW | 缺少 `x-content-type-options` | 未禁用 MIME 嗅探 |
| LOW | 缺少 `referrer-policy` | Referrer 信息可能外泄 |
| LOW | 缺少 `permissions-policy` | 浏览器特性未最小化 |

**E2 源码复核**：

- `backend/api.py:716-722`（JSON 响应）只写入 `Content-Type`、`Content-Length`、`Cache-Control`。
- `backend/api.py:802-806`（静态资源）只写入 `Content-Type`、`Content-Length`、`Cache-Control`。
- `backend/api.py` 中不存在上述 6 个安全头的任何写入点；6 项仅作为审计清单出现在 `backend/runtimes.py:22-29`。
- 评分公式见 `backend/runtimes.py:149`：`100 - 6×12 - 1×5 = 23`，与实测 23/100 完全一致，可反证“缺失 6 项、泄露 1 项”。

**说明**：HSTS 在纯 HTTP 回环场景下没有实际防护对象，建议在引入 TLS 后再启用；CSP、X-Frame-Options、X-Content-Type-Options、Referrer-Policy、Permissions-Policy 现在就可以加，成本很低。前端只通过外部 `/app.js` 加载脚本（`frontend/index.html:100`），CSP 可以做得比较严格。

---

## 4. 暴露面端口扫描

**E1 实测输出**（`data/rabbit.db` 行 366）：

```text
| 暴露面端口扫描 | port_scan | Completed | Native Agent | 1 | 127.0.0.1 扫描 25 个端口，开放 4 个：135, 445, 3306, 8000 |
```

| 端口 | 常见服务 | 判定 | 风险说明 |
|---|---|---|---|
| **8000** | RabbitAgents 控制台 | 授权目标 | 本报告评估对象 |
| **3306** | MySQL | 需确认绑定范围 | 若监听 `0.0.0.0` 且防火墙放行，数据库凭据与业务数据可被直连 |
| **445** | SMB | 需确认绑定范围 | 文件共享入口，历史上是横向移动与勒索软件的高价值目标 |
| **135** | MS RPC | 需确认绑定范围 | Windows RPC 端点，常被用于信息收集与远程调用 |

未开放的 21 个端口：`21, 22, 23, 25, 53, 80, 110, 139, 143, 443, 1433, 1521, 3389, 5432, 6379, 8080, 8443, 8888, 9000, 9200, 27017`。

**必须注意的边界**：该工具是从本机 `127.0.0.1` 发起 `socket.create_connection`（`backend/runtimes.py:77-82`、`162-192`）。能连上只证明“本机有监听”，**不等于**“可从局域网/公网访问”。本次授权范围也不包含远程探测，因此没有对这三个端口做跨主机验证。复核时应在本机执行：

```powershell
Get-NetTCPConnection -State Listen -LocalPort 135,445,3306,8000 |
  Select-Object LocalAddress,LocalPort,OwningProcess
```

若 `LocalAddress` 为 `0.0.0.0`/`::` 且防火墙入站规则放行，则按“暴露”处置；若仅 `127.0.0.1`/`::1`，则维持“本机服务”定级。

---

## 5. 敏感路径探测

**E1 实测输出**（`data/rabbit.db` 行 367）：

```text
| 敏感路径探测 | path_discover | Completed | Native Agent | 1 | 探测 9 条路径，命中 1 条：/(200) |
```

探测清单（`backend/runtimes.py:33`）：`/`、`/robots.txt`、`/sitemap.xml`、`/.git/config`、`/admin`、`/api`、`/health`、`/swagger-ui.html`、`/.env`。

结果：仅 `/` 返回 200；其余 8 条均未命中（404）。`/.env`、`/.git/config`、`/admin` 均不可访问。

**E2 源码复核**：

- `backend/api.py:784-797`：静态资源先 `resolve()`，再用 `relative_to(FRONTEND_DIR)` 做目录逃逸校验；越界返回 403。
- 未命中文件时明确返回 404 JSON，且**不做** `index.html` 兜底，避免把 `/.env`、`/admin` 之类的探测误判为存在（源码注释也写明了这一点）。
- `/api`、`/health` 不是已注册路由，落入静态处理器后返回 404。

**结论**：这是本次评估中最健康的一项。没有敏感文件泄露，路径穿越防护到位，“未知路径一律 404”也降低了误报。

---

## 6. 补充源码审计（平台四项探测未覆盖）

### 6.1 控制面无认证、无 Origin/Host 校验

- `backend/api.py:739-746`：`_authorize()` 恒返回 `True`，任何本机请求都按本地 admin 处理；`backend/auth.py:14-19` 固定返回 `{"role":"admin"}`。
- 全仓库 `backend/*.py` 未发现 `Origin`、`Referer`、`Host` 校验，也未实现 CSRF token。
- `backend/api.py:728-737` 的 `read_body()` 只按 `Content-Length` 读体并 `json.loads`，**不校验 `Content-Type`**。因此跨站 `text/plain` 的“简单请求”也能把 JSON 送进状态变更接口。
- 状态变更接口均为 POST/PUT/PATCH/DELETE（如创建/启动项目、改策略、改设置、调用 MCP、Worker claim/report）；GET 路由是只读的。

**影响**：在控制台打开的前提下，恶意网页（受浏览器 Private Network Access 限制，现代 Chrome 会先预检，而服务端没有 `do_OPTIONS`，会被挡住）或本机任意进程，可以创建项目、修改安全策略、调用 MCP 工具。若浏览器不做 PNA 预检，或攻击者使用 DNS rebinding，则还可读取响应。**定级：中（条件性）**。

### 6.2 密钥查看接口

- `backend/api.py:638-647`：`POST /api/settings/secret` 接收 `{"key":"master.llm.api_key"}`，经白名单校验后**原样返回明文密钥**，只有审计留痕，没有认证、没有 Origin 校验。
- 同用户的本地进程本来就能读数据库/`.env`，所以对本地攻击者增量有限；真正的增量风险在浏览器侧（DNS rebinding / 无 PNA 的客户端）。**定级：低-中**。

### 6.3 传输与信息泄露

- 控制台为纯 HTTP，无 TLS；回环场景可接受，但一旦改为非回环绑定，必须加 TLS 与认证。
- `Server` 头泄露产品/版本/运行时（见 §2）。

---

## 7. 风险评估

平台按 6 个响应头发现项做加权：CSP 记 8 分，5 个 LOW 各记 3 分，合计 **23/100**，落入“中”档（`backend/runtimes.py:245-253`）。该公式**不包含**端口暴露与控制面认证问题，因此 23 分只能代表“Web 头硬化”维度，不能代表整体风险。

| ID | 严重度 | 发现 | 主要证据 |
|---|---|---|---|
| F1 | 中 | CSP 缺失，XSS 缓解能力下降 | E1 行 352；E2 `api.py:716-722` |
| F2 | 低 | HSTS/XFO/XCTO/Referrer-Policy/Permissions-Policy 五项缺失 | E1 行 353-357；E2 同上 |
| F3 | 低 | `Server` 泄露 RabbitAgents 0.1.0 / Python 3.13.14 | E1 行 382；E2 `api.py:709` |
| F4 | 中 | 本机另有 3306/445/135 三个高价值服务在监听，绑定范围未确认 | E1 行 366 |
| F5 | 中（条件性） | 控制面无认证、无 Origin/Host 校验，状态变更接口可被跨站/本地进程驱动；密钥查看接口返回明文 | E2 `api.py:638-647`、`739-746`、`728-737` |
| F6 | 信息 | 纯 HTTP、无 TLS | E2 `config.py:39-41`、`api.py:802-806` |

**综合定级：中。** 升为“高”的触发条件：① `3306/445/135` 对不可信网络可达；② 控制台改为 `0.0.0.0` 绑定或经反向代理暴露；③ 主机为多用户/共享环境且 LLM 密钥有价值。

---

## 8. 修复建议

**P0（先做，成本最低、收益最高）**

1. 确认并收敛 `3306/445/135`：仅回环绑定，或在主机防火墙/安全组禁止来自非信任网段的入站；MySQL 单独设置强口令与最小权限账号。
2. 控制台保持 `127.0.0.1` 绑定；如需远程访问，必须经反向代理加认证与 TLS，不要直接暴露 8000。

**P1（Web 硬化）**

3. 在 `send_json()` 与 `serve_static()` 统一追加：
   - `Content-Security-Policy: default-src 'self'; script-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'`
   - `X-Frame-Options: DENY`
   - `X-Content-Type-Options: nosniff`
   - `Referrer-Policy: no-referrer`
   - `Permissions-Policy: camera=(), microphone=(), geolocation=()`
   - `Strict-Transport-Security` 仅在启用 HTTPS 后添加。
4. 将 `server_version` 改为不含版本的值，并把 `sys_version` 置空，消除 `Server` 指纹。
5. 对状态变更接口校验 `Origin`/`Host` 白名单；对 `/api/settings/secret` 增加二次确认或改为仅本机交互式终端可调用；如未来支持多用户，再引入令牌门禁。

**P2（可选）**

6. 为所有响应增加 `X-Request-Id` 与统一错误结构，便于审计关联（现有 `db.audit` 已记录关键动作）。
7. 定期复跑本报告 §9 的探测命令，形成基线对比。

---

## 9. 复核证据与命令

以下命令均在项目根目录 `D:\wordbuddy2\2026-11-02-10-19-35\RabbitAgents` 执行。

**9.1 复现 DSH 阻断（证明为何没有本次实时探测）**

```powershell
pwsh -Command "echo ok"
# Error: SetNamedSecurityInfoW failed (Win32 5): grantWrite(D:\wordbuddy2\2026-11-02-10-19-35\RabbitAgents)
```

**9.2 从数据库复核平台实测结果**

```powershell
rg -a -n "服务指纹识别|缺失 6 项|扫描 25 个端口|敏感路径探测|综合风险" data\rabbit.db
```

关键输出（行号为 `rg -a -n` 对二进制文件的行号）：

```text
364:| 服务指纹识别 | http_probe | Completed | Native Agent | 1 | http://127.0.0.1:8000/ -> HTTP 200，88ms，Server=RabbitAgents/0.1.0 Pyth |
365:| 安全响应头审计 | header_audit | Completed | Native Agent | 1 | 缺失 6 项安全响应头，信息泄露头 1 项，安全评分 23/100 |
366:| 暴露面端口扫描 | port_scan | Completed | Native Agent | 1 | 127.0.0.1 扫描 25 个端口，开放 4 个：135, 445, 3306, 8000 |
367:| 敏感路径探测 | path_discover | Completed | Native Agent | 1 | 探测 9 条路径，命中 1 条：/(200) |
368:| 证据汇总与风险评估 | risk_assess | Completed | Native Agent | 1 | 汇总 6 个发现项，综合风险 中（23/100） |
382:http://127.0.0.1:8000/ -> HTTP 200，88ms，Server=RabbitAgents/0.1.0 Python/3.13.14，Title=RabbitAgents · 控制中心
```

报告元数据（`data/rabbit.db` 行 342-346、427-430）：

```text
342:- 目标：对 8000 端口的 RabbitAgents 控制台做一次授权的安全评估：指纹识别、安全响应头审计、暴露面端口扫描、敏感路径探测，最后给出风险评估与报告
343:- 授权范围：http://127.0.0.1:8000
344:- 计划模式：**heuristic**，任务 7 个，完成 7 个，失败 0 个
345:- 综合风险：**中**（23/100）
346:- 生成时间：2026-11-02T15:54:52.185+08:00
427:- 任务总数 **7**，完成 **7**，失败 **0**
428:- 执行实例 **7** 次，平均耗时 **603 ms**
429:- 参与 Agent：Native Agent
```

**9.3 源码复核**

```powershell
Select-String -Path backend\api.py -Pattern "server_version|send_header|_authorize|settings/secret|relative_to"
Select-String -Path backend\config.py -Pattern "HOST|PORT|VERSION"
Select-String -Path backend\runtimes.py -Pattern "SECURITY_HEADERS|DEFAULT_PORTS|COMMON_PATHS|score = max"
```

**9.4 在有可用 shell 的环境中重新实测（建议运维复跑）**

```powershell
# 指纹与响应头
curl.exe -sS -D - -o NUL http://127.0.0.1:8000/
curl.exe -sS http://127.0.0.1:8000/api/health

# 端口与绑定
Get-NetTCPConnection -State Listen -LocalPort 135,445,3306,8000 |
  Select-Object LocalAddress,LocalPort,OwningProcess

# 敏感路径
"/robots.txt","/sitemap.xml","/.git/config","/admin","/api","/health","/swagger-ui.html","/.env" | ForEach-Object {
  $u = "http://127.0.0.1:8000$_"
  $code = (curl.exe -sS -o NUL -w "%{http_code}" $u)
  "$_ -> $code"
}
```

---

## 10. 授权边界与未验证项

- 只访问了 `http://127.0.0.1:8000`；未解析或访问任何外部域名，未做子域/主机发现。
- 端口扫描限定为 25 个常见端口、从本机发起；未做全端口扫描、未做远程扫描。
- 路径探测限定为 9 条 GET 路径；未做目录爆破、未做写操作。
- 未做口令猜测、漏洞利用、拒绝服务、文件上传或任何破坏性动作。
- **未验证**：`135/445/3306` 的远程可达性与实际绑定地址；本次会话时刻的响应头原值（源码与 15:54 实测一致，但未重新抓包）；`/api/settings/secret` 的在线返回内容（仅源码确认）。
- DSH 沙箱 ACL 属于执行环境缺陷；在获得审批并修复后，可按 §9.4 做一次完整的实时复测，届时本报告的四项结论可直接对照。

---

*报告正文完。所有结论均可按 §9 的命令与 `file:line` 复核；未使用任何未经记录的推测数据。*
