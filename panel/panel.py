#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""panel.py — Cloudflare 优选 IP 池网页面板（纯 Python 标准库，无第三方依赖）

  GET  /                    index.html 静态壳（无敏感数据）
  POST /api/login            {key} 校验访问密钥 → HttpOnly Cookie
  POST /api/logout
  GET  /api/overview        最近一轮结果 + 关键设置
  GET  /api/runs?limit=20
  GET  /api/settings
  PUT  /api/settings        修改运行参数（白名单校验）
  GET  /api/sources
  POST /api/sources         新增来源 {name, url}
  PUT  /api/sources/<id>    编辑 / 启停
  DELETE /api/sources/<id>
  POST /api/run             后台立即执行一轮 update_pool.py
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "panel.db")
AUTH_FILE = os.path.join(BASE, "panel_auth.json")
KEY_FILE = os.path.join(BASE, "panel_key.txt")
HTML_FILE = os.path.join(BASE, "index.html")
HOST = os.environ.get("CF_POOL_PANEL_HOST", "0.0.0.0")
PORT = int(os.environ.get("CF_POOL_PANEL_PORT", "8787"))

SESSION_TTL = 12 * 3600
PBKDF2_ITER = 120000

DEFAULT_SETTINGS = {
    "record": "pool.example.com",
    "sni": "blog.example.org",
    "ttl": "60",
    "top_n": "5",
    "speed_candidates": "12",
    "speed_max_time": "8",
    "speed_bytes": "99999999",
    "bandwidth_weight": "0.7",
    "latency_weight": "0.3",
    "probe_timeout": "4.0",
    "min_ok": "3",
    "interval_minutes": "30",
    "retain_margin": "10",
    "speed_ref_mbps": "30",
    "latency_ref_ms": "300",
    "scan_count": "40",
    "ewma_alpha": "0.5",
}
DEFAULT_SOURCES = [
    ("cleanip", "https://cleanip.io/api/cf-best-ip?region=HK&count=50&format=txt"),
    ("bestcf", "https://bestcf.pages.dev/uouin/all.txt"),
    ("随机扫段", "builtin://random-scan"),
]
# 参数校验：key -> (类型, 最小值, 最大值)
NUM_RULES = {
    "ttl": (int, 30, 86400),
    "top_n": (int, 1, 50),
    "speed_candidates": (int, 1, 60),
    "speed_max_time": (int, 1, 60),
    "speed_bytes": (int, 100000, 99999999),
    "bandwidth_weight": (float, 0.0, 1.0),
    "latency_weight": (float, 0.0, 1.0),
    "probe_timeout": (float, 1.0, 30.0),
    "min_ok": (int, 1, 50),
    "interval_minutes": (int, 1, 1440),
    "retain_margin": (int, 0, 100),
    "speed_ref_mbps": (float, 1.0, 1000.0),
    "latency_ref_ms": (float, 10.0, 5000.0),
    "scan_count": (int, 0, 200),
    "ewma_alpha": (float, 0.0, 1.0),
}
STR_RULES = ("record", "sni")

RUNNING = [False]
RUN_LOCK = threading.Lock()
LOGIN_FAILS = {}  # ip -> (count, until)
REVOKED = set()   # 已退出登录的 token（进程内，重启清空）


def db():
    conn = sqlite3.connect(DB, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = db()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS settings(
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS sources(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        url TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        created_at TEXT
    );
    CREATE TABLE IF NOT EXISTS runs(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at TEXT, finished_at TEXT, status TEXT,
        candidates INTEGER, ok INTEGER, selected TEXT, log TEXT, measured TEXT
    );
    CREATE TABLE IF NOT EXISTS grace(
        ip TEXT PRIMARY KEY,
        rounds_left INTEGER NOT NULL,
        added_at TEXT,
        score REAL
    );
    """)
    for ddl in ("ALTER TABLE runs ADD COLUMN measured TEXT",
                "ALTER TABLE grace ADD COLUMN score REAL"):
        try:
            conn.execute(ddl)
        except Exception:
            pass
    have = {r["key"] for r in conn.execute("SELECT key FROM settings")}
    for k, v in DEFAULT_SETTINGS.items():
        if k not in have:
            conn.execute("INSERT INTO settings(key, value) VALUES (?,?)", (k, v))
    if conn.execute("SELECT COUNT(*) c FROM sources").fetchone()["c"] == 0:
        for n, u in DEFAULT_SOURCES:
            conn.execute("INSERT INTO sources(name, url, enabled, created_at) VALUES (?,?,1,?)",
                         (n, u, time.strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()
    conn.close()


def _next_run():
    """从 systemd timer 读下次触发时间（拿不到就返回空串）"""
    try:
        out = subprocess.run(
            ["systemctl", "list-timers", "cf-pool.timer", "--no-pager", "--output=json"],
            capture_output=True, text=True, timeout=5).stdout.strip()
        arr = json.loads(out)
        if not arr or not arr[0].get("next"):
            return ""
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(arr[0]["next"] / 1e6))
    except Exception:
        return ""


def _alerts(conn, latest):
    """面板顶部健康提示：连续失败 / 最新状态 / 达标数过少"""
    alerts = []
    sts = [r[0] for r in conn.execute("SELECT status FROM runs ORDER BY id DESC LIMIT 5")]
    if not sts:
        return ["还没有运行记录"]
    bad = 0
    for s in sts:
        if s == "ok":
            break
        bad += 1
    if bad >= 2:
        alerts.append("连续 %d 轮未成功（最近：%s）" % (bad, sts[0]))
    elif sts[0] != "ok":
        alerts.append("最近一轮状态：%s" % sts[0])
    if latest is not None and latest["status"] == "ok":
        try:
            ms = json.loads(latest["measured"] or "[]")
        except Exception:
            ms = []
        if ms:
            passed = sum(1 for x in ms if (x.get("mbps") or 0) >= 1.0)
            if passed < 5:
                alerts.append("本轮 1 MB/s 达标数仅 %d（< 5）" % passed)
    return alerts


# ---------------- 鉴权 ----------------

def init_auth():
    if os.path.exists(AUTH_FILE):
        return
    key = os.environ.get("CF_POOL_PANEL_KEY") or secrets.token_urlsafe(12)
    salt = secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", key.encode(), salt, PBKDF2_ITER)
    data = {"salt": salt.hex(), "hash": h.hex(), "iter": PBKDF2_ITER,
            "session_secret": secrets.token_hex(32)}
    with open(AUTH_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.chmod(AUTH_FILE, 0o600)
    if not os.environ.get("CF_POOL_PANEL_KEY"):
        with open(KEY_FILE, "w", encoding="utf-8") as f:
            f.write(key + "\n")
        os.chmod(KEY_FILE, 0o600)


def load_auth():
    with open(AUTH_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def verify_key(key):
    a = load_auth()
    h = hashlib.pbkdf2_hmac("sha256", key.encode(), bytes.fromhex(a["salt"]), a.get("iter", PBKDF2_ITER))
    return hmac.compare_digest(h.hex(), a["hash"])


def make_token():
    a = load_auth()
    exp = str(int(time.time()) + SESSION_TTL)
    payload = "%s.%s" % (exp, secrets.token_hex(8))
    sig = hmac.new(bytes.fromhex(a["session_secret"]), payload.encode(), hashlib.sha256).hexdigest()
    return "%s.%s" % (payload, sig)


def check_token(tok):
    try:
        if tok in REVOKED:
            return False
        payload, sig = tok.rsplit(".", 1)
        exp = payload.split(".", 1)[0]
        if int(exp) < time.time():
            return False
        a = load_auth()
        good = hmac.new(bytes.fromhex(a["session_secret"]), payload.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good)
    except Exception:
        return False


# ---------------- 运行 update_pool.py ----------------

def run_update():
    with RUN_LOCK:
        if RUNNING[0]:
            return False
        RUNNING[0] = True
    def _work():
        try:
            subprocess.run([sys.executable, os.path.join(BASE, "update_pool.py")],
                           cwd=BASE, timeout=900, capture_output=True, text=True)
        except Exception as e:
            print("run failed:", e, flush=True)
        finally:
            RUNNING[0] = False
    threading.Thread(target=_work, daemon=True).start()
    return True


def apply_interval(minutes):
    """把定时间隔写进 systemd drop-in 并重载（只在 root 下生效）。"""
    try:
        d = "/etc/systemd/system/cf-pool.timer.d"
        if os.geteuid() != 0:
            return "非 root，未自动应用定时器"
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "override.conf"), "w", encoding="utf-8") as f:
            f.write("[Timer]\nOnBootSec=90\nOnUnitActiveSec=%dmin\nAccuracySec=1min\n" % int(minutes))
        subprocess.run(["systemctl", "daemon-reload"], timeout=20, check=False)
        subprocess.run(["systemctl", "restart", "cf-pool.timer"], timeout=20, check=False)
        return None
    except Exception as e:
        return str(e)


# ---------------- HTTP ----------------

class H(BaseHTTPRequestHandler):
    server_version = "cfpool-panel/1.0"

    def log_message(self, fmt, *args):
        pass

    # -- helpers --
    def _send(self, code, body, ctype="application/json; charset=utf-8", cookie=None):
        b = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(b)

    def _json(self, code, obj, cookie=None):
        self._send(code, json.dumps(obj, ensure_ascii=False), cookie=cookie)

    def _cookie(self):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "cfpool_sess":
                return v
        return ""

    def _authed(self):
        return check_token(self._cookie())

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n <= 0 or n > 1_000_000:
                return None
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return None

    # -- routes --
    def do_GET(self):
        p = self.path.split("?", 1)[0]
        if p in ("/", "/index.html"):
            try:
                with open(HTML_FILE, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except FileNotFoundError:
                self._json(500, {"error": "index.html 缺失"})
            return
        if p.startswith("/api/"):
            if not self._authed():
                return self._json(401, {"error": "unauthorized"})
            try:
                return self._get_api(p)
            except Exception as e:
                return self._json(500, {"error": str(e)})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        p = self.path.split("?", 1)[0]
        if p == "/api/login":
            return self._login()
        if not self._authed():
            return self._json(401, {"error": "unauthorized"})
        try:
            if p == "/api/logout":
                REVOKED.add(self._cookie())
                return self._json(200, {"ok": True},
                                  cookie="cfpool_sess=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
            if p == "/api/sources":
                body = self._body() or {}
                return self._add_source(body)
            if p == "/api/run":
                if run_update():
                    return self._json(200, {"ok": True})
                return self._json(409, {"error": "正在运行"})
            return self._json(404, {"error": "not found"})
        except Exception as e:
            return self._json(500, {"error": str(e)})

    def do_PUT(self):
        p = self.path.split("?", 1)[0]
        if not self._authed():
            return self._json(401, {"error": "unauthorized"})
        try:
            if p == "/api/settings":
                return self._put_settings(self._body() or {})
            m = re.match(r"^/api/sources/(\d+)$", p)
            if m:
                return self._edit_source(int(m.group(1)), self._body() or {})
            return self._json(404, {"error": "not found"})
        except Exception as e:
            return self._json(500, {"error": str(e)})

    def do_DELETE(self):
        p = self.path.split("?", 1)[0]
        if not self._authed():
            return self._json(401, {"error": "unauthorized"})
        try:
            m = re.match(r"^/api/sources/(\d+)$", p)
            if m:
                conn = db()
                conn.execute("DELETE FROM sources WHERE id=?", (int(m.group(1)),))
                conn.commit()
                conn.close()
                return self._json(200, {"ok": True})
            return self._json(404, {"error": "not found"})
        except Exception as e:
            return self._json(500, {"error": str(e)})

    # -- api impls --
    def _login(self):
        ip = self.client_address[0]
        cnt, until = LOGIN_FAILS.get(ip, (0, 0))
        if until > time.time():
            return self._json(429, {"error": "尝试太频繁，请稍后再试"})
        body = self._body() or {}
        key = str(body.get("key", ""))
        if verify_key(key):
            LOGIN_FAILS.pop(ip, None)
            tok = make_token()
            ck = "cfpool_sess=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Strict" % (tok, SESSION_TTL)
            return self._json(200, {"ok": True}, cookie=ck)
        cnt += 1
        if cnt >= 5:
            LOGIN_FAILS[ip] = (0, time.time() + 60)
        else:
            LOGIN_FAILS[ip] = (cnt, 0)
        return self._json(401, {"error": "密钥错误"})

    def _get_api(self, p):
        if p == "/api/overview":
            conn = db()
            row = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
            st = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")}
            try:
                grace = [dict(r) for r in conn.execute(
                    "SELECT ip, rounds_left, added_at, score FROM grace ORDER BY rounds_left DESC, ip")]
            except Exception:
                grace = []
            alerts = _alerts(conn, row)
            conn.close()
            run = None
            if row:
                try:
                    sel = json.loads(row["selected"] or "[]")
                except Exception:
                    sel = []
                try:
                    measured = json.loads(row["measured"] or "[]")
                except Exception:
                    measured = []
                run = {"time": row["finished_at"] or row["started_at"], "status": row["status"],
                       "candidates": row["candidates"], "ok": row["ok"], "selected": sel,
                       "measured": measured}
            return self._json(200, {
                "run": run,
                "running": RUNNING[0],
                "grace": grace,
                "alerts": alerts,
                "next_run": _next_run(),
                "settings": {"record": st.get("record", ""), "top_n": st.get("top_n", "5"),
                             "interval_minutes": st.get("interval_minutes", "30"),
                             "retain_margin": st.get("retain_margin", "10")},
            })
        if p == "/api/settings":
            conn = db()
            st = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")}
            conn.close()
            return self._json(200, st)
        if p == "/api/sources":
            conn = db()
            rows = [dict(r) for r in conn.execute("SELECT id, name, url, enabled, created_at FROM sources ORDER BY id")]
            conn.close()
            return self._json(200, rows)
        if p == "/api/colo-stats":
            days = 30
            if "days=" in self.path:
                try:
                    days = max(1, min(90, int(self.path.split("days=")[1].split("&")[0])))
                except Exception:
                    pass
            since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - days * 86400))
            conn = db()
            cnt = {}
            total = 0
            for (sel,) in conn.execute(
                    "SELECT selected FROM runs WHERE selected IS NOT NULL AND started_at >= ?",
                    (since,)):
                try:
                    arr = json.loads(sel or "[]")
                except Exception:
                    continue
                for x in arr:
                    c = x.get("colo") or "?"
                    cnt[c] = cnt.get(c, 0) + 1
                    total += 1
            conn.close()
            items = sorted([{"colo": k, "count": v} for k, v in cnt.items()],
                           key=lambda x: (-x["count"], x["colo"]))
            return self._json(200, {"days": days, "total": total, "items": items})
        if p == "/api/top-colo-stats":
            days = 30
            if "days=" in self.path:
                try:
                    days = max(1, min(90, int(self.path.split("days=")[1].split("&")[0])))
                except Exception:
                    pass
            since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - days * 86400))
            conn = db()
            cnt = {}
            rounds = []
            for _rid, t, sel, meas in conn.execute(
                    "SELECT id, COALESCE(finished_at, started_at), selected, measured"
                    " FROM runs WHERE started_at >= ? ORDER BY id DESC", (since,)):
                arr = []
                if meas:
                    try:
                        arr = json.loads(meas)
                    except Exception:
                        arr = []
                best = None
                for x in arr:
                    sc = x.get("score")
                    if sc is None:
                        continue
                    if best is None or sc > best["score"]:
                        best = x
                if best is None:          # 旧轮次没有 measured → 退回到 selected（top5）
                    try:
                        sels = json.loads(sel or "[]")
                    except Exception:
                        sels = []
                    for x in sels:
                        sc = x.get("score")
                        if sc is None:
                            continue
                        if best is None or sc > best["score"]:
                            best = x
                if best is None:
                    continue
                c = best.get("colo") or "?"
                cnt[c] = cnt.get(c, 0) + 1
                rounds.append({"time": t, "colo": c, "score": best.get("score"),
                               "ip": best.get("ip")})
            conn.close()
            items = sorted([{"colo": k, "count": v} for k, v in cnt.items()],
                           key=lambda x: (-x["count"], x["colo"]))
            return self._json(200, {"days": days, "total": len(rounds),
                                    "counts": items, "rounds": rounds})
        if p.startswith("/api/runs"):
            limit = 20
            if "limit=" in self.path:
                try:
                    limit = max(1, min(100, int(self.path.split("limit=")[1].split("&")[0])))
                except Exception:
                    pass
            conn = db()
            rows = [dict(r) for r in conn.execute(
                "SELECT id, started_at, finished_at, status, candidates, ok, selected, log, measured"
                " FROM runs ORDER BY id DESC LIMIT ?", (limit,))]
            conn.close()
            return self._json(200, rows)
        return self._json(404, {"error": "not found"})

    def _put_settings(self, body):
        if not isinstance(body, dict):
            return self._json(400, {"error": "bad body"})
        clean = {}
        for k, v in body.items():
            if k in STR_RULES:
                s = str(v).strip()
                if not s or len(s) > 253:
                    return self._json(400, {"error": "参数 %s 非法" % k})
                clean[k] = s
            elif k in NUM_RULES:
                try:
                    typ, lo, hi = NUM_RULES[k]
                    val = typ(v)
                    if val < lo or val > hi:
                        return self._json(400, {"error": "%s 超出范围 [%s, %s]" % (k, lo, hi)})
                    clean[k] = str(val)
                except Exception:
                    return self._json(400, {"error": "参数 %s 非法" % k})
            else:
                return self._json(400, {"error": "未知参数 %s" % k})
        conn = db()
        old = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")}
        for k, v in clean.items():
            conn.execute("INSERT INTO settings(key, value) VALUES (?,?)"
                         " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
        conn.commit()
        conn.close()
        msg = None
        if "interval_minutes" in clean and old.get("interval_minutes") != clean["interval_minutes"]:
            msg = apply_interval(clean["interval_minutes"])
        return self._json(200, {"ok": True, "message": msg or ""})

    def _add_source(self, body):
        name = str(body.get("name", "")).strip()
        url = str(body.get("url", "")).strip()
        if not re.match(r"^https?://\S+$", url):
            return self._json(400, {"error": "URL 必须以 http(s):// 开头"})
        if not name:
            name = url.split("//", 1)[-1].split("/", 1)[0][:30]
        conn = db()
        conn.execute("INSERT INTO sources(name, url, enabled, created_at) VALUES (?,?,1,?)",
                     (name[:60], url[:500], time.strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
        conn.close()
        return self._json(200, {"ok": True})

    def _edit_source(self, sid, body):
        conn = db()
        row = conn.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
        if not row:
            conn.close()
            return self._json(404, {"error": "来源不存在"})
        name = str(body.get("name", row["name"])).strip()[:60] or row["name"]
        url = str(body.get("url", row["url"])).strip()
        if not re.match(r"^https?://\S+$", url):
            conn.close()
            return self._json(400, {"error": "URL 必须以 http(s):// 开头"})
        enabled = int(bool(body.get("enabled", row["enabled"])))
        conn.execute("UPDATE sources SET name=?, url=?, enabled=? WHERE id=?",
                     (name, url[:500], enabled, sid))
        conn.commit()
        conn.close()
        return self._json(200, {"ok": True})


def main():
    init_db()
    init_auth()
    srv = ThreadingHTTPServer((HOST, PORT), H)
    print("panel listening on %s:%d" % (HOST, PORT), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
