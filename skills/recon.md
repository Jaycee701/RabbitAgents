---
name: recon-playbook
description: "信息收集与暴露面测绘指南：被动优先、限速、只碰授权范围。适用于 recon/http_probe/header_audit/port_scan/path_discover/file_inventory 能力。"
capabilities: recon, http_probe, header_audit, port_scan, path_discover, file_inventory
---

# 信息收集与暴露面测绘

## 顺序

1. **被动先行**：DNS/地址收集（recon）→ 证书与子域（crt.sh、证书透明日志）→
   HTTP 指纹（http_probe）→ 响应头审计（header_audit）→ 前端资源与 sourcemap。
2. **主动在后**：端口扫描（port_scan）→ 敏感路径（path_discover）→ 接口枚举。
   被动没做完不要急着打端口 —— 先知道目标"长什么样"，扫描才有针对性。

## 资产清点（每项都要能溯源）

- **域名**：主域、子域、CNAME 链；重点看指向第三方（S3/OSS/GitHub Pages）的悬挂 CNAME。
- **IP 与归属**：A/AAAA 记录、CDN 判定（`Server`、`Via`、`X-Cache`、多地解析差异）；
  找真实 IP 只在**授权范围内**（证书 SAN、历史 DNS、邮箱头），不扫旁站。
- **端口与服务**：常见端口 + 业务端口（8080/8443/9000/9200/6379/27017）；
  banner 拿版本号，用于对应 CVE，但**不要凭 banner 直接断定漏洞**。
- **应用与技术栈**：框架/中间件/CMS 版本、`X-Powered-By`、Cookie 名、错误页特征、
  静态资源路径（`/static/`、`/assets/`）、JS 里的接口列表与硬编码密钥。
- **接口面**：从 JS、Swagger/OpenAPI、抓包、`/api/` 猜测中收集；
  记录「方法 + 路径 + 参数 + 是否需要鉴权」。

## 敏感路径（path_discover 用）

`/robots.txt`、`/sitemap.xml`、`/.git/config`、`/.env`、`/admin`、`/api`、
`/health`、`/swagger-ui.html`、`/actuator`、`/phpinfo.php`、`/backup.zip`、
`/WEB-INF/web.xml`、`/server-status`、`/console`。

- 200/401/403/302 都要记录（401/403 本身就说明"这里有东西"）。
- 可以带自己的字典（大小按授权范围与时间预算决定，默认上限 20000 条）；
  命中即停，避免把时间全花在 404 上。
- 401/403 先记录并给出手工复核路径；是否尝试绕过认证按 ROE 决定（ROE 未禁止就可以试）。

## 响应头审计要点

- 缺失：`strict-transport-security`、`content-security-policy`、`x-frame-options`、
  `x-content-type-options`、`referrer-policy`、`permissions-policy`。
- 泄露：`server` 版本、`x-powered-by`、`x-aspnet-version`、`x-generator`、
  堆栈/调试头、`set-cookie` 缺少 `HttpOnly/Secure/SameSite`。

## 端口扫描

- 默认 25 个常见端口；需要扩到一段时用 `ports: "8000-8100"`，
  全端口写 `"1-65535"`（平台默认允许全端口，不再需要单独申请，只是会比较慢）。
- 全端口扫描很慢：先扫常见端口拿方向，再对感兴趣的段做全量；Windows 主机
  注意防火墙会把关闭端口的判定拖到超时。
- 只做 TCP connect 探测；不做 SYN 洪水、不做 UDP 大范围扫描。

## 硬性规则

- 只碰任务上下文里声明的授权目标；相邻网段、CDN 背后未授权源站一律不碰。
- 对同一目标注意限速；触发平台速率限制就停下等下一轮，不要换姿势硬打。
- 扫描结果里的内网地址、云元数据地址只记录，不主动访问。

## 交付

- 资产清单：类型（root_domain/subdomain/ip/service/endpoint）、值、来源（哪次探测）、时间。
- 每条结论注明依据（哪个端口/路径/响应头），没扫到就写"未发现"，不凑数。
- 给下游留接口：把「下一步该测什么」写清楚（例如"登录接口无验证码，建议测弱口令与枚举"）。
