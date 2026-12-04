---
name: web-vuln-playbook
description: "Web 漏洞验证指南：按漏洞类型逐类过清单，先证据后结论，禁止破坏性利用。适用于 vuln_probe / exploit 能力。"
capabilities: vuln_probe, exploit
---

# Web 漏洞验证

## 原则

- 目标是"证明漏洞存在"，不是"打穿"：最小化请求，能 PoC 就不利用。
- 每个漏洞声明必须带：请求/响应证据、复现步骤、影响面、CVSS 3.1。
- 先过清单再下结论。没测的类型必须写进「未测项」并说明原因，不许沉默跳过。

## 逐类清单（按顺序，能测就测）

### 1. 注入类

- **SQLi**：`'`、`"`、`')`、`1 AND 1=1` / `1 AND 1=2` 对比响应差异；
  报错型看 `SQL syntax` / `ORA-` / `pg_query` / `mysql_` 等特征；
  时间型 `SLEEP(3)`/`pg_sleep(3)` 只在授权明确、且平台允许时用，且单点只发一次。
  参数位置：GET/POST/Cookie/Header/JSON body 都要试，别只看 URL。
- **NoSQLi**：`{"$ne": null}`、`{"$gt":""}`、`username[$ne]=1`。
- **命令注入**：`;id`、`|id`、`$(id)`、`` `id` ``、`%0aid`；用无害命令（`id`/`whoami`/`nslookup`）证明。
- **模板注入（SSTI）**：`{{7*7}}`、`${7*7}`、`#{7*7}`、`<%= 7*7 %>`，看是否回显 `49`。
- **LDAP/XPath/表达式注入**：按参数语义试 `*)(uid=*`、`1 or 1=1`。
- **反序列化**：识别 `rO0`、`aced`、`H4sI` 等特征；只做识别与确认，利用必须走审批。

### 2. 客户端类

- **反射型 XSS**：注入唯一标记 `<rabbitpoc123>`，看是否原样回显；
  再验证上下文（HTML / 属性 / JS 字符串 / URL）与编码情况；能弹窗才算 PoC。
- **存储型 XSS**：在可写入口（资料、评论、工单、文件名）植入标记，去读取页确认。
- **DOM XSS**：看 `location.hash`/`innerHTML`/`eval`/`document.write` 的 sink 与 source 是否可控。
- **CSRF**：查 token 是否存在、是否绑定会话、是否可预测/可复用；无 token 且状态改变才定级。
- **点击劫持**：`X-Frame-Options` / `CSP frame-ancestors` 缺失 + 敏感操作页面。

### 3. 服务端类

- **SSRF**：`url=http://127.0.0.1:80`、`http://169.254.169.254/latest/meta-data/`、
  `file:///etc/passwd`、DNS 外带到自己的回连域名；只读，不碰内网其它目标。
- **路径穿越 / 任意文件读取**：`../../../../etc/passwd`、`..%2f..%2f`、`....//`、绝对路径；
  下载点优先。
- **文件上传**：改扩展名（`.php/.jsp/.aspx`）、改 Content-Type、双扩展名、`%00` 截断、
  `.htaccess`/`web.config`；**上传后只验证可访问，不执行命令**。
- **命令/代码执行回显**与 **XXE**：`<!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]>`，只读文件。
- **CRLF 注入**：`%0d%0aX-Test:1`，看响应头是否被写入。
- **开放重定向**：`next/url/redirect/return` 换外部域名，看 `Location`。

### 4. 访问控制

- **越权（水平/垂直）**：同一接口换 `id`、换普通用户/管理员身份、去掉鉴权头、改 `role` 参数；
  一次只改一个变量，记录两次响应的差异。
- **IDOR**：遍历相邻 id，只取 2-3 个证明，不批量拖数据。
- **未授权访问**：管理后台、`/api/*`、Swagger、actuator、`.git`、备份文件。
- **认证缺陷**：默认口令（小字典，≤10 组）、无验证码、无限速/无锁定、会话固定、
  JWT `alg:none` / 弱密钥 / 未校验签名、密码重置 token 可预测。
- **Mass Assignment**：在注册/资料更新里加 `is_admin/role/balance` 字段。

### 5. 业务逻辑

- 支付/订单：负数金额、0 元、改价、改数量、优惠券复用、并发下单。
- 流程绕过：跳步、重放、越权查看他人订单/发票。
- 竞态：同一请求并发 5-10 次，看是否超发/重复领取。
- 短信/邮件轰炸与验证码爆破：**只在授权的测试账号上做**，有次数上限。

### 6. 信息泄露

- 报错栈、调试开关、`phpinfo`、`.env`、`.git/config`、sourcemap、注释里的密钥、
  前端硬编码 AK/SK、Swagger/OpenAPI 暴露内部接口。

## 硬性规则

- 破坏性操作（删库、DoS、社工钓鱼）不做；写 webshell / 提权 / 横向是否要做，
  按 ROE 与项目授权决定 —— ROE 允许就做，并在 findings 里写清影响与取证。
- `exploit` 级动作默认只做「证明到这里为止」；要扩到实际利用时，先在正文里写明
  计划与影响面，再按项目授权执行。
- 拿到的凭据/cookie 只用于本项目验证，不外传、不写进报告正文。
- 触发 WAF 拦截、目标 5xx 风暴、连接被拒 → 先降速/换路径，必要时停下如实上报。
- 发现可提权/可内移路径时，记录证据；是否继续按 ROE 决定。

## 交付

- findings 每条给：`severity / title / location / detail / repro / evidence{request,response}`。
- 置信度：亲自复现过 = `confirmed`；只有迹象未复现 = `suspected`（平台会标「待核实」）。
- 阴性结论也要写：测了哪些参数/类型、请求次数、为什么判定不存在。
