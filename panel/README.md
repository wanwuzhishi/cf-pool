# 优选 IP 池网页面板（/opt/cf-pool）

## 技术栈

| 层 | 选择 | 说明 |
|---|---|---|
| 后端 | **Python 3 标准库**（`http.server.ThreadingHTTPServer` + `sqlite3` + `hashlib`） | 无第三方依赖，不需要 pip / Node 构建；Debian 13 自带即跑 |
| 前端 | 单文件 `index.html`（原生 JS + 内联 CSS） | 无打包步骤、无外链资源（离线可用） |
| 存储 | **SQLite** `panel.db` | 表：`settings` / `sources` / `runs` |
| 调度 | 沿用 systemd timer `cf-pool.timer` | 面板里改「定时间隔」会写 `/etc/systemd/system/cf-pool.timer.d/override.conf` 并 reload |
| 进程 | systemd service `cf-pool-panel.service` | 监听 `0.0.0.0:8787` |

选它的理由：这台主机上已经跑着 python3 + curl（无 Node / 无 Docker 依赖），面板只是「查库 + 改库 + 触发脚本」，
标准库完全够，少装东西就少一个会坏的地方。

## 文件

```
/opt/cf-pool/
├── panel.py            # 面板服务（含 API 与鉴权）
├── index.html          # 前端（密钥弹窗 + 概览 / 来源管理 / 参数设置 / 运行记录）
├── update_pool.py      # 改造为从 panel.db 读配置、回写 runs
├── panel.db            # SQLite（首次启动自动创建 + 灌默认值）
├── panel_auth.json     # 鉴权材料（salt、key 哈希、会话签名密钥）0600
├── panel_key.txt       # 首次自动生成的访问密钥（0600）——登录后用 cat 看
└── .env                # CF_API_TOKEN / CF_ZONE_ID（原有）
```

## 密钥与后台鉴权设计

1. **访问密钥**：首次启动时随机生成 `secrets.token_urlsafe(12)`，明文只落在
   `panel_key.txt`（0600）；`panel_auth.json` 保存 `PBKDF2-HMAC-SHA256`（12 万次迭代 + 16 字节盐）的哈希，
   **不存明文**。也可启动前设置环境变量 `CF_POOL_PANEL_KEY` 作为初始密钥（此时不会生成 `panel_key.txt`）。
2. **登录**：`POST /api/login {key}` → 校验成功下发 Cookie：
   `cfpool_sess=<exp>.<hmac_sha256(exp)>; HttpOnly; SameSite=Strict; Max-Age=43200`（12 小时）。
   HMAC 用 `panel_auth.json` 里的 `session_secret`，过期自动失效；`/api/logout` 清 Cookie。
3. **防爆破**：同一来源 IP 连续错 5 次锁 60 秒（429）。
4. **未登录拿不到数据**：`index.html` 是纯静态壳，不含任何数据；`/api/*` 未带有效 Cookie 一律 401。
   前端一打开先调 `/api/overview`，401 就显示密钥弹窗（正确进入 / 错误提示「密钥错误」）。
5. 后台（来源管理 / 参数设置 / 运行记录）和面板同一套会话，登录后即可见。
6. 改密钥：`rm /opt/cf-pool/panel_auth.json /opt/cf-pool/panel_key.txt && systemctl restart cf-pool-panel`
   → 恢复「首次启动自动生成新密钥」的状态。

## 数据模型（panel.db）

```sql
settings(key TEXT PRIMARY KEY, value TEXT);      -- 运行参数，值都是字符串
  record, sni, ttl, top_n, speed_candidates, speed_max_time, speed_bytes,
  bandwidth_weight, latency_weight, probe_timeout, min_ok, interval_minutes
sources(id INTEGER PK, name TEXT, url TEXT, enabled INTEGER, created_at TEXT);
runs(id INTEGER PK, started_at TEXT, finished_at TEXT, status TEXT,   -- ok | skip | error
     candidates INTEGER, ok INTEGER, selected TEXT, log TEXT);
```

`update_pool.py` 每轮从 `settings`/`sources(enabled=1)` 读配置（缺表/缺行时用内置默认值 + 两个默认源），
结束后写一条 `runs` 记录（含选中 IP、延迟、带宽、评分、colo、完整日志）。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/login` | `{key}` → Cookie |
| POST | `/api/logout` | 清 Cookie |
| GET | `/api/overview` | 最近一轮结果 + 关键设置 |
| GET | `/api/runs?limit=20` | 运行记录 |
| GET/PUT | `/api/settings` | 读 / 改运行参数（白名单 + 范围校验） |
| GET/POST | `/api/sources` | 列 / 加来源 |
| PUT/DELETE | `/api/sources/<id>` | 改（名称/URL/enabled）/ 删 |
| POST | `/api/run` | 后台立即跑一轮 `update_pool.py` |

## 部署

```bash
# 1. 备份旧脚本
cp /opt/cf-pool/update_pool.py /opt/cf-pool/update_pool.py.v2.bak

# 2. 放文件（本仓库 ./*.py ./*.html 传到 /opt/cf-pool/）
# 3. systemd 单元
cat > /etc/systemd/system/cf-pool-panel.service <<'EOF'
[Unit]
Description=Cloudflare 优选池面板
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/cf-pool
ExecStart=/usr/bin/python3 /opt/cf-pool/panel.py
Environment=CF_POOL_PANEL_PORT=8787
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload && systemctl enable --now cf-pool-panel
systemctl status cf-pool-panel --no-pager

# 4. 看访问密钥（只在文件里，不会在日志里）
cat /opt/cf-pool/panel_key.txt
```

访问：`http://<REDACTED_INTERNAL_IP>:8787/` → 弹密钥窗 → 输入 `panel_key.txt` 里的密钥。

**外网访问（可选）**：在 Cloudflare Tunnel 的 ingress 加一条
`hostname: pool-panel.example.org → service: http://<REDACTED_INTERNAL_IP>:8787`，即可走 `https://pool-panel.example.org`。
（面板自带登录门，但仍建议只通过 HTTPS 暴露。）

## 每日操作

- 改来源：`来源管理` 页 → 添加 / 编辑 / 停用 / 删除（下一轮生效，立即运行可马上验证）
- 改参数：`参数设置` 页 → 保存；改 `interval_minutes` 会自动更新 systemd timer 并重启它
- 手动跑：概览页「立即运行」按钮（后台线程执行，页面每 2 秒刷新到出结果）
- 看历史：`运行记录` 页（状态、候选数、通过数、选中的 IP、日志）
