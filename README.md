# cf-pool（个人备份）

Cloudflare 优选 IP 池项目的一份公开备份（已脱敏）。

- `panel/` — 测速选优脚本 + 网页面板（`update_pool.py`、`panel.py`、`index.html`、`README.md`）
- `selfhost-pool/` — 早期自托管版本（bash + Python）
- `*.md` — 方案与变更记录

> 脱敏说明：Cloudflare zone / account / tunnel / record 等 ID 与内网 IP 已替换为
> `<REDACTED_…>` 占位符，自有域名也替换成了 `example.com` / `example.org` / `example.net`；仓库不包含 `.env`、`panel.db`、`panel_auth.json`、`panel_key.txt`、
> `backups/`、`.alma-snapshots/`。
