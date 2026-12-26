# blog.example.org — DNS 与「优选域名」方案分析

- 查询时间：2026-12-22 09:48–09:51（UTC+8）
- 数据来源：`cloudflare-api` MCP `dns_records`（用户 Cloudflare 账户内 zones）＋ Cloudflare / Google DoH 实际解析 ＋ curl / openssl 探测

---

## 一、DNS 查询结果摘要

### 1. Cloudflare 账户内的记录（MCP）

**zone example.org**（zone id `<REDACTED_ZONE_ID_A>`）

| 名称 | 类型 | 内容 | 代理 | TTL |
|---|---|---|---|---|
| blog.example.org | CNAME | apeedup.example.com | DNS only | Auto |
| blog.example.org | TXT | `google-site-verification=…` | DNS only | Auto |

**zone example.com**（zone id `<REDACTED_ZONE_ID_B>`）

| 名称 | 类型 | 内容 | 代理 | TTL |
|---|---|---|---|---|
| apeedup.example.com | CNAME | cloudflare.182682.xyz | DNS only | Auto |
| blog.example.com | CNAME | example.github.io | proxied | Auto |
| fn / openlist / uptime-kuma / wordbuddy | CNAME | `*.cfargotunnel.com` | proxied | Auto |

**同一 zone example.org 里还有同样的写法**（9 条，全部 DNS only → `apeedup.example.com`）：
`blog`、`fn`、`omniroute`、`openlist`、`u1`、`u2`、`u3`、`uptime-kuma`、`wordbuddy`。

### 2. 实际解析链（DoH，Cloudflare 与 Google 结果一致）

```
blog.example.org
 ├─ CNAME  apeedup.example.com                              TTL 300
 │    └─ CNAME  cloudflare.182682.xyz                          TTL 300
 │         └─ CNAME  xn--vjq503ak8e1vs{×11}m05a.cloudflare.182682.xyz   TTL 1
 │              ├─ A     104.18.43.184        TTL 1
 │              ├─ A     172.64.155.210       TTL 1
 │              ├─ A     172.64.157.199       TTL 1
 │              ├─ A     172.64.158.228       TTL 1
 │              ├─ A     172.64.229.125       TTL 1
 │              ├─ AAAA  2606:4700:83b0::4e14:6bf4   TTL 1
 │              ├─ AAAA  2606:4700:83b1::4045:121a   TTL 1
 │              ├─ AAAA  2606:4700:83b9::df21:bd1d   TTL 1
 │              ├─ AAAA  2606:4700:8dec::1d96:534a   TTL 1
 │              └─ AAAA  2606:4700:9aef::9a48:d616   TTL 1
```

- 节点域名标签 `xn--vjq503ak8e1vs` 的 punycode 解码 = **「我爱学习」**，重复 11 次 + `m05a`
- 连续 5 次查询：A 集合固定为上面 5 个 IP，但 **顺序每次轮换**；TTL 均为 **1 秒**
- 10 个 IP 全属 **AS13335 Cloudflare**，`anycast: true`（ipinfo）
- NS：
  - `example.org` → `nile.ns.cloudflare.com` / `pam.ns.cloudflare.com`（TTL 86400）
  - `example.com` → 同上（同一 Cloudflare 账号）
  - `182682.xyz` → `ns1.huaweicloud-dns.com/.net/.org/.cn`（TTL 172800，**华为云 DNS**）
  - `182682.xyz` 本身 → CNAME `source.cfnode.eu.org`（Cloudflare 托管）
- TXT：只有 `google-site-verification`；MX / CAA / HTTPS / SRV **均无记录**（查询只返回 CNAME 链）
- TLS 证书：`CN=blog.example.org`，issuer = `Cloudflare TLS Issuing ECC CA 8`（SSL Corporation）→ **Cloudflare for SaaS 自定义主机名证书**
- HTTP 响应：`Server: cloudflare`、`CF-RAY: …-SIN`；回源 **GitHub Pages**（`x-github-request-id`、`via: 1.1 varnish`、`x-served-by: cache-sin-…`）
- 各 IP 直连耗时（`curl --resolve`）：建连 2–22 ms，总耗时 0.46–3.15 s，全部 200

---

## 二、优选域名方案总结

### 域名解析结构

- **多级 CNAME 跳转，共 4 跳**：业务域 → 自建中转域 → 第三方优选域 → 动态节点域 → A/AAAA
- `blog.example.org` 本身没有 A/AAAA，只有 CNAME（Cloudflare 里是 DNS only，不会被 flatten）
- 末端 **5 条 IPv4 ＋ 5 条 IPv6**，双栈
- 节点域名用长 punycode（「我爱学习」×11 + m05a）做占位，跟业务无关

### 优选手段

| 手段 | 表现 |
|---|---|
| 第三方 Cloudflare 优选域名服务 | `cloudflare.182682.xyz`（DNS 托管在华为云，本身 CNAME → `source.cfnode.eu.org`） |
| 动态 IP 池 + 极短 TTL | 末端记录 TTL = 1 s，服务方改 IP 池立刻生效 |
| 多 IP 轮询（round-robin） | 5 A ＋ 5 AAAA，每次查询顺序轮换，客户端做多路回退 |
| 上游全 DNS only | 保证 CNAME 链完整可见，才能把解析权交给优选域 |
| Cloudflare for SaaS | 自定义主机名 + 独立证书（`Cloudflare TLS Issuing ECC CA 8`） |
| 自建中转层 | `apeedup.example.com` 一处转发，example.org 下 9 个子域共用，换服务只改这一条 |
| TTL 分级 | 外层 300 s（CF Auto）稳定缓存，内层 1 s 勤刷新 |

### 设计意图与适用场景

- **意图**：绕开 Cloudflare 默认 Anycast IP 在中国大陆速度差的问题，把访客引到更快的 CF 边缘节点，同时继续吃 Cloudflare 免费套餐（缓存、WAF、DDoS 防护）。
- **适用**：个人博客 / GitHub Pages 静态站 / 小流量个人服务，零成本换国内可访问性。
- **风险**：依赖第三方域名（`182682.xyz` / `cfnode.eu.org`）无 SLA；优选 IP 会被墙、需要服务方持续维护；TTL=1 s 增加解析压力；依赖 CF for SaaS 自定义主机名配额。

---

## 三、AI 操作指南：遇到同类域名如何查、判断、总结

### 步骤

1. **拿账户内真相**：若域名在用户 Cloudflare 账户里，先 `cloudflare-api__dns_records(zone, name)`，拿到真实记录、proxied 状态、TTL（DoH 看不到 proxied 背后的真实记录）。
2. **拿外部视角**：DoH JSON 查询（Cloudflare / Google 两个端点互验）。
   ```bash
   curl -s -H 'accept: application/dns-json' \
     'https://cloudflare-dns.com/dns-query?name=blog.example.org&type=CNAME'
   curl -s 'https://dns.google/resolve?name=blog.example.org&type=A'
   ```
3. **遍历记录类型**：必查 `CNAME / A / AAAA / NS / TXT`；次查 `CAA / MX / HTTPS(SVCB) / SRV / SOA`。
4. **追 CNAME 链**：循环查 CNAME → 取下一跳 → 最多 5 层防环；记下每一跳 TTL 和域名，直到 A/AAAA。
5. **多次采样**：同类型连查 3–5 次，比较 IP 集合是否变、顺序是否变（判 round-robin / 动态池）。
6. **追加取证**：
   - `curl -sI https://<host>` → `Server: cloudflare`、`cf-ray`
   - `openssl s_client -connect host:443 -servername host | openssl x509 -noout -subject -issuer -ext subjectAltName` → 是否 Cloudflare for SaaS 证书
   - `curl -s https://ipinfo.io/<ip>/json` → `org` 是否 `AS13335 Cloudflare`、`anycast`
   - 查 NS 归属 → 判断 DNS 托管商（云厂商 / Cloudflare）
   - `curl --resolve host:443:<ip> -o /dev/null -w '%{time_connect}'` → 各 IP 建连耗时

### 判定规则（命中 ≥3 条 → 判为「优选域名」方案）

| 信号 | 判定 |
|---|---|
| CNAME 链 ≥2 跳，末跳为第三方域名 | 疑似优选/代理 |
| 末跳域名 NS 不属你的 DNS 服务商（如 182682.xyz、cfnode.eu.org 等） | 第三方优选服务 |
| 末端 A/AAAA TTL ≤ 60 s（常见 1 s），前级 300 s | 动态调度 |
| ≥3 条 A 且 ≥3 条 AAAA、重复查询顺序不同 | 多 IP 轮询 |
| 所有 IP 属 AS13335 Cloudflare 且 anycast | CF 优选 IP |
| 上层记录为 Cloudflare DNS only | 保留 CNAME 链（proxied 会被 flatten） |
| 证书 CN=主机名、issuer=Cloudflare TLS Issuing ECC CA | CF for SaaS 自定义主机名 |
| 存在自建中转 CNAME（如 `apeedup.*`） | 统一调度入口 |

**反例（不是优选）**：CNAME 到 `github.io / pages.dev / vercel.app / netlify.app`（普通托管）；单 A、TTL 3600–86400（静态托管）；`proxied=true` 直接返 CF IP（普通 CF 代理）。

### 示例输出格式

```markdown
## DNS 查询结果摘要
| 记录 | 值 | TTL |
|---|---|---|
| blog.example.com CNAME | apeedup.example.xyz | 300 |
| … CNAME | cloudflare.182682.xyz | 300 |
| 末端 A/AAAA | 104.18.x.x ×5 / 2606:4700:: ×5 | 1 |
| NS | ns1.huaweicloud-dns.com … | 172800 |
| TXT | google-site-verification=… | 300 |

## 优选域名方案
- 解析结构：…（几跳、是否多级 CNAME、是否多 A/AAAA）
- 优选手段：…（CDN / 轮询 / TTL / 第三方服务）
- 设计意图：…
- 风险：…

## 判定依据
- …
```
