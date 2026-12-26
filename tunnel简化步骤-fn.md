# Tunnel 精简操作步骤（以 fn 为例）

> ⚠️ **实测结论（2026-12-24 17:52）**：本方案**不成立**，已回滚。
> 删掉 custom hostname 后 CF 边缘返回 **403 / Error 1000（DNS points to prohibited IP）**——
> tunnel ingress 的 hostname 不能单独让 CF 边缘认领。详见文末「3. 执行记录」。
>
> 原计划：去掉 `fn.example.org` 的 Cloudflare for SaaS 中转层，让 CF 边缘凭 tunnel ingress 直接认领该主机名。
> 写入时间：2026-12-24 17:45 (UTC+8)

---

## 0. 改前 / 改后

**改前（3 层中转）**

```
fn.example.org   CNAME  apeedup.example.com          DNS only   （保留）
  → CF 边缘（SNI = fn.example.org）
  → CF for SaaS custom hostname: fn.example.org @example.com（独立证书，要续期）
  → custom_origin_server: fn.example.com
  → fn.example.com  CNAME  <REDACTED_ID>-….cfargotunnel.com   proxied
  → tunnel ingress: fn.example.com → localhost:5666
```

**改后（1 条 ingress 直连）**

```
fn.example.org   CNAME  apeedup.example.com          DNS only   （不变）
  → CF 边缘（SNI = fn.example.org）
  → tunnel ingress: fn.example.org → http://<REDACTED_INTERNAL_IP>:5666   （已存在）
  → 证书：example.org zone 的 Universal SSL（*.example.org）
```

要删的 4 样东西：custom hostname、`fn.example.com` 中转 CNAME、`_acme-challenge.fn.example.org` DCV 委托、tunnel ingress 里 `fn.example.com` 那条。

---

## 1. 前提（2026-12-24 17:45 已核对 ✅）

| 检查项 | 状态 |
|---|---|
| `fn.example.org` → CNAME `apeedup.example.com`，DNS only（record `<REDACTED_ID>…`） | ✅ 已是 |
| fnOS tunnel（`<REDACTED_UUID>`）config v63 有 ingress `fn.example.org → http://<REDACTED_INTERNAL_IP>:5666` | ✅ 已有 |
| example.org zone 的 Universal SSL（`*.example.org` 通配） | ✅ enabled |
| 改前基线：HTTP 200，证书 `CN=fn.example.org`（SaaS 证书） | ✅ 已测 |

---

## 2. 操作步骤

### 第 0 步 — 备份（回滚用）

把要删的 4 个对象存到 `backups/fn-tunnel-simplify-2026-12-24.json`：
custom hostname 全量、两条 DNS 记录、tunnel config v63 全量 ingress。

### 第 1 步 — 删除 CF for SaaS custom hostname `fn.example.org`（@example.com）

```bash
curl -X DELETE "https://api.cloudflare.com/client/v4/zones/$ZONE_B/custom_hostnames/<REDACTED_UUID>" \
  -H "Authorization: Bearer $CF_API_TOKEN"
```

### 第 2 步 — 删除 `fn.example.com` 的 CNAME 记录（中转源站）

```bash
curl -X DELETE "https://api.cloudflare.com/client/v4/zones/$ZONE_B/dns_records/<REDACTED_ID>" \
  -H "Authorization: Bearer $CF_API_TOKEN"
```

### 第 3 步 — 删除 `_acme-challenge.fn.example.org` 的 DCV 委托 CNAME

只为 custom hostname 的证书续期服务，custom hostname 删掉后即为残留。

```bash
curl -X DELETE "https://api.cloudflare.com/client/v4/zones/$ZONE_A/dns_records/<REDACTED_ID>" \
  -H "Authorization: Bearer $CF_API_TOKEN"
```

### 第 4 步 — 从 fnOS tunnel config 里删掉 `fn.example.com` 的 ingress 条目

整份 ingress 原样 PUT 回去，只删 `hostname: fn.example.com` 那一条（catch-all `http_status:404` 必须留在最后）：

```http
PUT https://api.cloudflare.com/client/v4/accounts/$ACCOUNT_ID/cfd_tunnel/<REDACTED_UUID>/configurations
Content-Type: application/json

{ "config": { "ingress": [ ...原样去掉 fn.example.com... ], "warp-routing": { "enabled": false } } }
```

### 第 5 步 — 验证

```bash
# 1) 证书：应变成 zone 的 Universal SSL（通配 *.example.org），不再是 CN=fn.example.org
echo | openssl s_client -connect fn.example.org:443 -servername fn.example.org 2>/dev/null \
  | openssl x509 -noout -subject -issuer

# 2) 访问：200 + server: cloudflare
curl -sI https://fn.example.org | head -5

# 3) Cloudflare 侧确认残留清干净
#    - example.com custom hostnames 里无 fn.example.org
#    - example.com DNS 无 fn.example.com
#    - example.org DNS 无 _acme-challenge.fn.example.org
#    - tunnel config 无 fn.example.com ingress
```

**验收标准**
- [ ] `https://fn.example.org` 返回 200（改前基线一致）
- [ ] 证书 subject 为 `*.example.org`（或 `example.org` + SAN `*.example.org`），issuer 为 zone 的 Universal SSL CA
- [ ] 4 个要删的对象在 Cloudflare 侧均已不存在
- [ ] `fn.example.org` DNS 仍是 `CNAME apeedup.example.com` DNS only（没动）

### 第 6 步 — 回滚（用备份 JSON 还原）

1. `POST /zones/$ZONE_B/custom_hostnames`：`{hostname: "fn.example.org", custom_origin_server: "fn.example.com"}`（重建后需走 TXT 验证）
2. `POST /zones/$ZONE_B/dns_records`：`fn.example.com CNAME <REDACTED_ID>-….cfargotunnel.com` proxied
3. `POST /zones/$ZONE_A/dns_records`：`_acme-challenge.fn.example.org CNAME fn.example.org.<REDACTED_ID>.dcv.cloudflare.com` DNS only
4. `PUT …/cfd_tunnel/<REDACTED_ID>-…/configurations`：还原备份里的 v63 ingress

（回滚耗时取决于 custom hostname 的证书重新签发，通常几分钟内自动完成。）

---

## 3. 执行记录（2026-12-24 17:46–17:52 UTC+8）

### 结果：❌ 方案不成立 → 已回滚，配置恢复改前状态

| 时间 (UTC+8) | 动作 | 结果 |
|---|---|---|
| 17:46 | 写备份 `backups/fn-tunnel-simplify-2026-12-24.json` | 完成 |
| 17:46 | **执行第 1 步**：DELETE custom hostname `<REDACTED_UUID>` | success |
| 17:46 | 立即验证 `curl https://fn.example.org` | **403 Forbidden**；页面标题 `DNS points to prohibited IP \| fn.example.org \| Cloudflare`（**Error 1000**）。证书变成 zone 的 Universal SSL：`CN=example.org`，issuer Google Trust Services WE1 |
| 17:47 | 判定边缘不认 hostname，**立即重建 custom hostname**（同 hostname / 同 origin `fn.example.com` / ssl txt+dv） | 新 id `<REDACTED_UUID>`；status pending → active |
| 17:48–17:52 | 等 DCV 验证（`_acme-challenge.fn.example.org` 委托 CNAME 还在） | ssl `pending_validation` → `active`，2 张新证书，到期 **2027-03-24** |
| 17:52 | 恢复后验证 | **200**；证书 `CN=fn.example.org`，issuer `Cloudflare TLS Issuing ECC CA 8`；正文为 fnOS 页面 |

**没执行的步骤**：第 2、3、4 步（删 `fn.example.com` 记录、删 `_acme-challenge.fn.example.org`、改 tunnel config）**全部未动**。
tunnel config 仍是 v63；`fn.example.com` 记录、`_acme-challenge.fn.example.org` 记录原样保留。

### 结论：为什么走不通

- CF 边缘对 tunnel 流量的认领，靠的是 **proxied CNAME → `<tunnel-id>.cfargotunnel.com`** 这条 DNS 记录（配合 CF for SaaS custom hostname 的 `custom_origin_server`）。
- tunnel `config.ingress` 里的 `hostname` 只是 cloudflared 侧「hostname → 本地 service」的映射，**不能**让 CF 边缘认领一个「灰云 CNAME → 优选域名 → CF IP」进来的 hostname。
- 删 custom hostname 后，`fn.example.org` 以灰云身份到边缘，无任何认领 → Error 1000「DNS points to prohibited IP」。
- ⇒ **tunnel + 优选必须保留 CF for SaaS custom hostname 这一层**；此前「tunnel 可以不用 SaaS」的说法是错的。

### 改后状态（= 改前，除 custom hostname id / 证书换新）

- custom hostname `fn.example.org`：id `<REDACTED_UUID>`，status active，origin `fn.example.com`，ssl active（txt, dv, 2 张证书，2027-03-24 到期）
- `fn.example.com` → CNAME `<REDACTED_ID>-…cfargotunnel.com`，proxied（未动）
- `_acme-challenge.fn.example.org` → dcv 委托 CNAME（未动）
- tunnel config v63（未动）
- `fn.example.org` → CNAME `apeedup.example.com`，DNS only（未动）

### 如果还想「简化」

唯一能顶替 custom hostname 做「边缘认领」的是 **Worker route 前置反代**：`fn.example.org/*` → 一个小 Worker，`fetch` 到 `https://fn.example.com`。
（12-22 审计时 u1~u3 只有 Worker route、走 apeedup 也能 200，说明 Worker route 认灰云 hostname。）
但要多维护一个 Worker、占免费额度（10 万次/天）、要处理 WebSocket / 流式转发，**不比现在简单**，不建议。

> 同款结构还有 `openlist.example.org`、`wordbuddy.example.org`（custom hostname @example.com + tunnel ingress），同样不能去掉 SaaS 层。
