# 自建 Cloudflare 优选 IP 池（替代 182682）

目标：不再依赖第三方 `cloudflare.182682.xyz`，自己测速 + 自己维护一组 Cloudflare Anycast IP，
作为 `blog.example.org` 等子域的优选入口。

## 0. 结构变化

```
现状（第三方）：
blog.example.org  CNAME  apeedup.example.com  CNAME  cloudflare.182682.xyz  → …动态 5A+5AAAA

改成（自建）：
blog.example.org  CNAME  pool.example.com     （5×A + 5×AAAA，TTL 60，DNS only）
apeedup.example.com       CNAME  cloudflare.182682.xyz   ← 保留当备用链，随时切回
```

要点：
- **新建一个名字 `pool.example.com`**（不要复用 apeedup：Cloudflare 不允许同一名字既有 CNAME 又有 A/AAAA）。
- 新增的 A / AAAA 记录：**DNS only（不要小云朵）**、TTL = 60（免费版能设的最小值；面板选 `1 min`，API 写 `ttl: 60`）。
- 切换只改 `blog` 的 CNAME：`apeedup.example.com` ↔ `pool.example.com`，一处生效。
- 备用链保持可见：`apeedup.example.com` 继续 CNAME → `cloudflare.182682.xyz` 不动。

## 1. 改 DNS（一次性，手动或 API）

在 **example.com** zone（id `<REDACTED_ZONE_ID_B>`）加：

| 名称 | 类型 | 内容 | 代理 | TTL |
|---|---|---|---|---|
| `pool` | A | 5 个 IPv4（后文脚本写入） | DNS only | 1 min |
| `pool` | AAAA | 5 个 IPv6（后文脚本写入） | DNS only | 1 min |

在 **example.org** zone 改：

| 名称 | 类型 | 内容 | 代理 | TTL |
|---|---|---|---|---|
| `blog` | CNAME | `pool.example.com`（原来是 apeedup.example.com） | DNS only | Auto |

（其余 8 个子域同理，要换就一起换。）

## 2. 准备 CloudflareSpeedTest

下载（Windows / Linux / OpenWrt 版都有）：
<https://github.com/XIU2/CloudflareSpeedTest/releases>

放到本目录，Windows 叫 `CloudflareSpeedTest.exe`，Linux 叫 `CloudflareSpeedTest`。

常用参数：

```bash
# IPv4 测速（默认）
CloudflareSpeedTest.exe -n 200 -t 4 -tl 250 -dn 10 -o result4.csv

# IPv6 测速（需要自备 ipv6.txt 号码段列表）
CloudflareSpeedTest.exe -f ipv6.txt -n 200 -t 4 -tl 250 -dn 10 -o result6.csv
```

- `-n 200` 延迟测速线程，`-t 4` 每 IP 延迟测速次数
- `-tl 250` 平均延迟上限（ms），`-dn 10` 下载测速数量
- `-o` 导出 CSV（第一列 IP，第 5 列延迟，第 6 列下载速度）

**测速要跑在「用户所在网络」里**（本机或家里的 iStoreOS 路由），GitHub Actions / VPS 测出来
的 IP 是那些机房视角的最优，对国内访客没意义。

## 3. 拿 Cloudflare API Token

Cloudflare → 右上角头像 → My Profile → API Tokens → Create Token
- 模板：Edit zone DNS
- 权限：Zone / DNS / Edit
- 作用域：Zone example.com

```bash
export CF_API_TOKEN=xxx
export CF_ZONE_ID=<REDACTED_ZONE_ID_B>
```

## 4. 更新 DNS 池

```bash
# 只看算出来的前 5+5，不调 API
python cf-pool-update.py --csv4 result4.csv --csv6 result6.csv --name pool.example.com --print-only

# 预览 diff
python cf-pool-update.py --csv4 result4.csv --csv6 result6.csv --name pool.example.com --dry-run

# 真更新
python cf-pool-update.py --csv4 result4.csv --csv6 result6.csv --name pool.example.com
```

脚本做的事：读 CSV → 按 下载速度降序 / 延迟升序 取前 N（丢包 >20% 丢掉）→
和 Cloudflare 上该名字的 A/AAAA 差量对比 → DELETE 不用的、CREATE 新的（proxied=false, ttl=60）。

配置好后跑一键脚本：

```bash
chmod +x update-pool.sh
CF_API_TOKEN=xxx CF_ZONE_ID=<REDACTED_ZONE_ID_B> ./update-pool.sh
```

## 5. 定时跑

**Windows 任务计划**（Git Bash / Python 都在 PATH 里）：

```powershell
schtasks /Create /SC MINUTE /MO 30 /TN "CF优选IP池" /TR "C:\Program Files\Git\bin\bash.exe -lc 'cd /f/agent/域名优选/selfhost-pool && CF_API_TOKEN=xxx CF_ZONE_ID=<REDACTED_ZONE_ID_B> ./update-pool.sh >> pool.log 2>&1'"
```

**iStoreOS / OpenWrt（crontab）**：

```cron
*/30 * * * * CF_API_TOKEN=xxx CF_ZONE_ID=<REDACTED_ZONE_ID_B> /root/cf-pool/update-pool.sh >> /tmp/cf-pool.log 2>&1
```

**Linux cron**：

```cron
*/30 * * * * cd /opt/cf-pool && CF_API_TOKEN=xxx CF_ZONE_ID=... ./update-pool.sh >> pool.log 2>&1
```

频率：30 分钟一次足够（TTL 60s，池子不用太勤）。别 5 分钟跑一次，测速本身耗带宽。

## 6. 验证

```bash
# 看 A/AAAA 是否 5+5、TTL 60
curl -s -H 'accept: application/dns-json' 'https://cloudflare-dns.com/dns-query?name=pool.example.com&type=A'

# 看 blog 是否指到池子
curl -s -H 'accept: application/dns-json' 'https://cloudflare-dns.com/dns-query?name=blog.example.org&type=CNAME'

# 换池后确认整站正常
curl -sI https://blog.example.org | head -3
```

## 7. 回退

- 想回 182682：把 `blog.example.org` 的 CNAME 改回 `apeedup.example.com`
- `apeedup.example.com` 的 CNAME → cloudflare.182682.xyz 一直保留没动，随时能切回去
- 想彻底删池子：删掉 `pool` 的 10 条 A/AAAA 记录即可

## 注意

- Cloudflare 免费版 TTL 最低就是 60 秒（面板 `1 min`）。想要 TTL=1 秒只能像 182682 那样用自建权威 DNS，不值得。
- Cloudflare 官方不推荐把域名 CNAME/解析到「非自己账号控制」的优选 IP，但这是业界通行做法；IP 是公共 Anycast 段，测速别过量（别下载压测）。
- 测速结果在不同运营商/地区差异很大：手机流量和家宽的最优 IP 不一定相同。想更准，就按运营商各测一份再合并。
