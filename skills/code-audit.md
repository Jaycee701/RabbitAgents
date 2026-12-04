---
name: code-audit-playbook
description: "代码安全审计指南：污点思路 + 证据定位。适用于 code_review 能力。"
capabilities: code_review
---

# 代码安全审计

## 方法

1. **先看入口**：路由/控制器/中间件、反序列化点、文件解析、定时任务、回调接口、
   命令行参数、消息队列消费端。
2. **沿污点走**：用户可控输入（`request.*`、`params`、`body`、`header`、`cookie`、
   上传文件名）→ 是否经过校验/编码 → 是否到达危险汇。
3. **危险汇清单**：
   - SQL：字符串拼接、`execute(f"...")`、`ORDER BY ${}`、MyBatis `${}`
   - 命令：`Runtime.exec`、`subprocess(shell=True)`、`os.system`、`exec`、`eval`
   - 文件：`open()`、`send_file`、`readFile`、路径拼接、解压（Zip Slip）
   - 反序列化：`pickle.loads`、`yaml.load`、`ObjectInputStream`、`unserialize`
   - 出网：`requests.get(url)`、`urllib`、`HttpClient`（SSRF）
   - 模板：`render_template_string`、`eval` 型模板、前端 `innerHTML`
   - 加密：硬编码密钥/IV、ECB、`md5` 存口令、随机数用 `rand()`
4. **每条发现给**：`文件:行号` + 关键代码片段（3-5 行）+ 污点路径 + 利用条件 + 修复建议。

## 优先级

- 先看**认证与授权**（谁能做什么），再看**输入类**（注入/XSS/SSRF），
  最后看**配置与依赖**（默认口令、调试开关、已知 CVE 组件）。
- 同一根因合并成一条；同一文件的多处同类问题列位置即可。

## 硬性规则

- 只读分析；即使发现可利用点也不在本地起 exploit、不连生产库。
- 不确定的可疑点标"待核实"（缺调用链、缺路由、缺权限判断），不要写成确定漏洞。
- 引用依赖版本时给出实际文件位置（`pom.xml`/`package.json`/`requirements.txt`），
  版本号对应 CVE 要能指出影响条件，不要只凭版本号断言可利用。
- 按严重度排序输出；结论先行，证据在后。

## 交付

- 问题清单：严重度 / 标题 / 位置 / 污点链 / 影响 / 修复建议。
- 附「未能审计到的部分」（缺源码、缺依赖、动态生成代码），供下一轮补测。
- 有价值的发现同步写进 findings JSON 契约块（severity + location + detail + evidence）。
