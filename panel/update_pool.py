#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""update_pool.py — 多源 Cloudflare 优选 IP 池更新（mini 主机 /opt/cf-pool）

配置与人数据源来自 panel.db（由网页面板维护）：
  settings 表：运行参数（缺省用 DEFAULTS）
  sources  表：IP 来源链接（enabled=1）
每轮结果写入 runs 表，面板据此展示。也可脱离面板独立运行。
"""

import fcntl
import ipaddress
import json
import os
import random
import re
import socket
import sqlite3
import ssl
import statistics
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "panel.db")

SPEED_GATE_MBPS = 1.0   # 带宽硬门槛：低于它的 IP 直接不进候选池
GRACE_ROUNDS = 3        # 被挤掉（淘汰）的 IP 进候补池，再测 3 轮
GRACE_MAX = 8           # 候补池上限

# 随机扫段：Cloudflare 公布的 IPv4 段（https://www.cloudflare.com/ips-v4）
CF_V4_RANGES = [
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
    "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
    "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
]
RANDOM_SCAN_URL = "builtin://random-scan"   # sources 表里用这个 url 当「随机扫段」来源

DEFAULTS = {
    "record": "pool.example.com",
    "sni": "blog.example.org",
    "ttl": 60,
    "top_n": 5,
    "speed_candidates": 12,
    "speed_max_time": 8,
    "speed_bytes": 99999999,
    "bandwidth_weight": 0.7,
    "latency_weight": 0.3,
    "probe_timeout": 4.0,
    "min_ok": 3,
    "retain_margin": 10,   # 上一轮 IP 保留阈值（百分比）：新候选分数需高出它 X% 才替换
    "speed_ref_mbps": 30.0,   # 绝对刻度：带宽项满分对应的 MB/s
    "latency_ref_ms": 300.0,  # 绝对刻度：延迟项满分对应的 ms
    "scan_count": 40,         # 每轮随机扫段抽多少个 Cloudflare IP
    "ewma_alpha": 0.5,        # EWMA 平滑系数：新分权重（1-α 为历史权重）
}
INT_KEYS = {"ttl", "top_n", "speed_candidates", "speed_max_time", "speed_bytes", "min_ok",
            "retain_margin", "scan_count"}
FLOAT_KEYS = {"bandwidth_weight", "latency_weight", "probe_timeout",
              "speed_ref_mbps", "latency_ref_ms", "ewma_alpha"}
FALLBACK_SOURCES = [
    ("cleanip", "https://cleanip.io/api/cf-best-ip?region=HK&count=50&format=txt"),
    ("bestcf", "https://bestcf.pages.dev/uouin/all.txt"),
]

LOGS = []


def log(msg):
    print(msg, flush=True)
    LOGS.append(msg)


def _coerce(k, v):
    if k in INT_KEYS:
        return int(float(v))
    if k in FLOAT_KEYS:
        return float(v)
    return str(v)


def load_settings_sources():
    st = dict(DEFAULTS)
    src = []
    if os.path.exists(DB):
        try:
            conn = sqlite3.connect(DB)
            conn.row_factory = sqlite3.Row
            for r in conn.execute("SELECT key, value FROM settings"):
                if r["key"] in DEFAULTS:
                    try:
                        st[r["key"]] = _coerce(r["key"], r["value"])
                    except Exception:
                        pass
            src = [(r["name"], r["url"]) for r in conn.execute(
                "SELECT name, url FROM sources WHERE enabled=1 ORDER BY id")]
            conn.close()
        except Exception as e:
            log("[warn] 读 panel.db 失败，改用默认配置: %s" % e)
    if not src:
        src = list(FALLBACK_SOURCES)
    return st, src


def last_selected_ips():
    """上一轮（ok/error 记录，含 selected）选出的 IP 列表；读不到就返回 []"""
    try:
        if not os.path.exists(DB):
            return []
        conn = sqlite3.connect(DB, timeout=10)
        rows = conn.execute(
            "SELECT selected FROM runs WHERE status IN ('ok','error')"
            " AND selected IS NOT NULL ORDER BY id DESC LIMIT 5").fetchall()
        conn.close()
        for (sel,) in rows:                      # 越过空 selected 的 error 行，找最近一次有结果的
            try:
                ips = [x.get("ip") for x in json.loads(sel or "[]") if x.get("ip")]
            except Exception:
                continue
            if ips:
                return ips
        return []
    except Exception:
        return []


def save_run(started, finished, status, candidates, ok, selected, measured=None):
    try:
        conn = sqlite3.connect(DB, timeout=10)
        conn.execute("""CREATE TABLE IF NOT EXISTS runs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT, finished_at TEXT, status TEXT,
            candidates INTEGER, ok INTEGER, selected TEXT, log TEXT, measured TEXT)""")
        try:
            conn.execute("ALTER TABLE runs ADD COLUMN measured TEXT")
        except Exception:
            pass
        conn.execute(
            "INSERT INTO runs(started_at, finished_at, status, candidates, ok, selected, log, measured)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (started, finished, status, candidates, ok,
             json.dumps(selected, ensure_ascii=False), "\n".join(LOGS)[-8000:],
             json.dumps(measured, ensure_ascii=False) if measured is not None else None))
        conn.commit()
        conn.close()
    except Exception as e:
        print("[warn] 写 runs 失败: %s" % e, flush=True)


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (cf-pool)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def fetch_retry(url, tries=3, wait=1.0):
    """失败后按 1s、2s 退避重试，最多 3 次"""
    last = None
    for i in range(tries):
        try:
            return fetch(url)
        except Exception as e:
            last = e
            if i < tries - 1:
                time.sleep(wait * (i + 1))
    raise last


def acquire_lock():
    """跨进程互斥：手动触发与 timer 撞车时，后来的直接退出"""
    f = open(os.path.join(BASE, "run.lock"), "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


def parse_ips(text):
    out = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        host = line.split("#", 1)[0].strip()
        if not host:
            continue
        ip = host.rsplit(":", 1)[0] if ":" in host else host
        if re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}", ip):
            out.add(ip)
    return out


def random_cf_ips(n):
    """从 Cloudflare IPv4 段随机抽 n 个 IP（发现列表外的好 IP）"""
    if n <= 0:
        return set()
    nets = [ipaddress.ip_network(c) for c in CF_V4_RANGES]
    out = set()
    for _ in range(n):
        net = random.choice(nets)
        ip = int(net.network_address) + random.randrange(net.num_addresses)
        out.add(str(ipaddress.ip_address(ip)))
    return out


def ewma_score(old, raw, alpha):
    """EWMA 平滑：old 为 None 时直接用 raw"""
    if old is None:
        return raw
    return round(alpha * raw + (1.0 - alpha) * old, 4)


def load_scores():
    """EWMA 平滑分表 → {ip: ewma}"""
    try:
        conn = sqlite3.connect(DB, timeout=10)
        conn.execute("""CREATE TABLE IF NOT EXISTS ip_scores(
            ip TEXT PRIMARY KEY, ewma REAL, updated_at TEXT)""")
        rows = conn.execute("SELECT ip, ewma FROM ip_scores").fetchall()
        conn.close()
        return {r[0]: float(r[1]) for r in rows}
    except Exception:
        return {}


def save_scores(scores):
    """保存本轮 pool 的 ewma；顺带清掉 7 天没更新的旧记录"""
    try:
        conn = sqlite3.connect(DB, timeout=10)
        conn.execute("""CREATE TABLE IF NOT EXISTS ip_scores(
            ip TEXT PRIMARY KEY, ewma REAL, updated_at TEXT)""")
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        for ip, v in scores.items():
            conn.execute("INSERT OR REPLACE INTO ip_scores(ip, ewma, updated_at) VALUES (?,?,?)",
                         (ip, float(v), now))
        cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 7 * 86400))
        conn.execute("DELETE FROM ip_scores WHERE updated_at < ?", (cutoff,))
        conn.commit()
        conn.close()
    except Exception as e:
        print("[warn] 写 ip_scores 失败: %s" % e, flush=True)


def make_probe(sni, timeout):
    def probe(ip):
        t0 = time.monotonic()
        try:
            s = socket.create_connection((ip, 443), timeout=timeout)
            ctx = ssl.create_default_context()
            ss = ctx.wrap_socket(s, server_hostname=sni)
            tls_ms = round((time.monotonic() - t0) * 1000, 1)
            req = ("HEAD / HTTP/1.1\r\nHost: %s\r\nUser-Agent: cf-pool-probe\r\n"
                   "Connection: close\r\n\r\n" % sni).encode()
            ss.sendall(req)
            data = ss.recv(4096).decode("latin1", "replace")
            ss.close()
            low = data.lower()
            ok = ("server: cloudflare" in low) and ("cf-ray" in low)
            m = re.search(r"(?im)^cf-ray:\s*\S+-([a-z0-9]+)\s*$", data)
            return {"ip": ip, "ok": ok, "ms": round((time.monotonic() - t0) * 1000, 1),
                    "tls_ms": tls_ms, "colo": m.group(1).upper() if m else ""}
        except Exception as e:
            return {"ip": ip, "ok": False, "err": type(e).__name__}
    return probe


def make_speed_test(max_time, nbytes):
    """在 max_time 秒内反复下载（每次 nbytes 字节），累计字节 / 实际耗时 = 持续速度。
    注意：Cloudflare __down 的 bytes 必须 < 100000000，否则直接 403。"""
    url = "https://speed.cloudflare.com/__down?bytes=%d" % nbytes

    def speed_test(ip):
        t0 = time.monotonic()
        deadline = t0 + max_time
        total = 0.0
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0.3:
                break
            cmd = ["curl", "-s", "-o", os.devnull, "--max-time", "%.2f" % remain,
                   "--resolve", "speed.cloudflare.com:443:" + ip,
                   "-w", "%{http_code} %{size_download}", url]
            try:
                out = subprocess.run(cmd, capture_output=True, text=True,
                                     timeout=remain + 5).stdout.strip().split()
                code = out[0] if out else ""
                size = float(out[1]) if len(out) > 1 else 0.0
            except Exception:
                code, size = "", 0.0
            total += size
            if code != "200" or size < nbytes - 1:   # 时间到了 / 出错 → 结束
                break
        elapsed = time.monotonic() - t0
        if elapsed <= 0:
            elapsed = 1e-6
        bps = total / elapsed
        return {"speed_bps": bps, "size": total, "mbps": round(bps / 1048576.0, 2)}
    return speed_test


def cf(method, path, token, body=None):
    url = "https://api.cloudflare.com/client/v4" + path
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", "Bearer " + token)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                payload = json.loads(r.read().decode())
            break
        except urllib.error.HTTPError as e:
            raise SystemExit("CF API %s %s -> %s %s" % (method, path, e.code, e.read().decode()[:300]))
        except Exception as e:
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise SystemExit("CF API %s %s 网络错误: %s" % (method, path, e))
    if not payload.get("success"):
        raise SystemExit("CF API 失败: %s" % payload.get("errors"))
    return payload["result"]


def update_dns(token, zone, record, ttl, ips):
    import urllib.parse
    recs = cf("GET", "/zones/%s/dns_records?type=A&name=%s&per_page=100"
              % (zone, urllib.parse.quote(record)), token)
    if any(r.get("type") == "CNAME" for r in recs):
        raise SystemExit("%s 上存在 CNAME，无法写 A 记录" % record)
    existing = {r["content"]: r["id"] for r in recs}
    desired = set(ips)
    # 先加新记录，再删旧记录：中途失败也不会留下“什么 IP 都没有”的窗口
    for ip in desired:
        if ip not in existing:
            cf("POST", "/zones/%s/dns_records" % zone, token,
               {"type": "A", "name": record, "content": ip, "ttl": ttl, "proxied": False})
            log("  ADD  %s %s" % (record, ip))
    for ip, rid in existing.items():
        if ip not in desired:
            cf("DELETE", "/zones/%s/dns_records/%s" % (zone, rid), token)
            log("  DEL  %s %s" % (record, ip))


def load_grace():
    """候补池 → {ip: {"rounds_left": n, "added_at": ts, "score": float|None}}"""
    try:
        conn = sqlite3.connect(DB, timeout=10)
        conn.execute("""CREATE TABLE IF NOT EXISTS grace(
            ip TEXT PRIMARY KEY, rounds_left INTEGER NOT NULL, added_at TEXT, score REAL)""")
        try:
            conn.execute("ALTER TABLE grace ADD COLUMN score REAL")
        except Exception:
            pass
        rows = conn.execute(
            "SELECT ip, rounds_left, added_at, score FROM grace WHERE rounds_left > 0").fetchall()
        conn.close()
        return {r[0]: {"rounds_left": int(r[1]), "added_at": r[2] or "", "score": r[3]}
                for r in rows}
    except Exception:
        return {}


def save_grace(g):
    try:
        conn = sqlite3.connect(DB, timeout=10)
        conn.execute("""CREATE TABLE IF NOT EXISTS grace(
            ip TEXT PRIMARY KEY, rounds_left INTEGER NOT NULL, added_at TEXT, score REAL)""")
        try:
            conn.execute("ALTER TABLE grace ADD COLUMN score REAL")
        except Exception:
            pass
        conn.execute("DELETE FROM grace")
        for ip, v in g.items():
            conn.execute("INSERT INTO grace(ip, rounds_left, added_at, score) VALUES (?,?,?,?)",
                         (ip, int(v["rounds_left"]), v["added_at"], v.get("score")))
        conn.commit()
        conn.close()
    except Exception as e:
        print("[warn] 写 grace 失败: %s" % e, flush=True)


def next_grace(grace, prev_set, pool_ips, top_ips, now=None, score_by_ip=None):
    """算下一轮候补池：
    - 进 top5 的 → 移出候补（回归成功）
    - 候补但本轮没进 → rounds_left - 1，<=0 删除
    - 上轮的 IP 本轮进了测速池却没进 top5（被挤掉）→ 新增候补，3 轮（记下被淘汰时的 score）
    - 超过 GRACE_MAX 按 rounds_left 降序截断
    """
    now = now or time.strftime("%Y-%m-%d %H:%M:%S")
    out = {}
    for ip, v in grace.items():
        if ip in top_ips:
            continue
        rl = v["rounds_left"] - 1
        if rl > 0:
            out[ip] = {"rounds_left": rl, "added_at": v["added_at"], "score": v.get("score")}
    for ip in prev_set:
        if ip in top_ips or ip in grace:
            continue
        if ip in pool_ips:
            out[ip] = {"rounds_left": GRACE_ROUNDS, "added_at": now,
                       "score": (score_by_ip or {}).get(ip)}
    if len(out) > GRACE_MAX:
        out = dict(sorted(out.items(), key=lambda kv: (-kv[1]["rounds_left"], kv[0]))[:GRACE_MAX])
    return out


def pick_top(pool, prev_set, top_n, margin=0.05):
    """从已按分数降序的 pool 里选 top_n 个。
    上一轮 IP 享有“保留席位”：新候选的分数要高于本轮重测的上轮 IP 分数 * (1+margin) 才能替换。
    """
    inc = [r for r in pool if r["ip"] in prev_set]
    if not inc:
        return pool[:top_n]
    chal = [r for r in pool if r["ip"] not in prev_set]
    seats = inc[:top_n]
    j = 0
    while len(seats) < top_n and j < len(chal):
        seats.append(chal[j]); j += 1
    while j < len(chal) and seats:
        low = min(seats, key=lambda x: x["score"])
        if chal[j]["score"] > low["score"] * (1 + margin):
            seats.remove(low); seats.append(chal[j]); j += 1
        else:
            break
    seats.sort(key=lambda r: -r["score"])
    return seats[:top_n]


def main():
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    lockf = acquire_lock()
    if lockf is None:
        log("[%s] 已有另一个实例在运行，本轮跳过" % time.strftime("%F %T"))
        sys.exit(3)
    st, sources = load_settings_sources()
    env = {}
    try:
        with open(os.path.join(BASE, ".env"), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    token = os.environ.get("CF_API_TOKEN") or env.get("CF_API_TOKEN", "")
    zone = os.environ.get("CF_ZONE_ID") or env.get("CF_ZONE_ID", "")

    log("[%s] 拉取数据源..." % time.strftime("%F %T"))
    cands = set()
    for name, url in sources:
        if url == RANDOM_SCAN_URL:
            got = random_cf_ips(st["scan_count"])
            log("  %-8s 随机扫段 -> %d 个 IP" % (name, len(got)))
            cands |= got
            continue
        try:
            text = fetch_retry(url)
            got = parse_ips(text)
            log("  %-8s %d 条 -> %d 个 IP" % (name, len(text.splitlines()), len(got)))
            cands |= got
        except Exception as e:
            log("  %-8s 拉取失败: %s" % (name, e))
    prev_ips = last_selected_ips()
    if prev_ips:
        cands |= set(prev_ips)
        log("上轮选出的 %d 个 IP 并入候选: %s" % (len(prev_ips), " ".join(prev_ips)))
    grace = load_grace()
    if grace:
        cands |= set(grace)
        log("候补池 %d 个 IP 并入候选: %s" % (len(grace), " ".join(sorted(grace))))
    log("合并去重: %d 个候选 IP，开始探测..." % len(cands))

    probe = make_probe(st["sni"], st["probe_timeout"])
    with ThreadPoolExecutor(max_workers=24) as pool:
        results = list(pool.map(probe, sorted(cands)))
    ok = sorted([r for r in results if r["ok"]], key=lambda r: r["ms"])
    log("探测完成: %d 个通过 / %d 个候选" % (len(ok), len(cands)))
    if len(ok) < st["min_ok"]:
        log("通过数量不足 (%d < %d)，不修改 DNS" % (len(ok), st["min_ok"]))
        save_run(started, time.strftime("%Y-%m-%d %H:%M:%S"), "skip", len(cands), len(ok), [])
        sys.exit(2)

    # 上一轮 5 个 + 候补池 强制进入本轮带宽测速池（前提仍是 probe 活着），其余名额按延迟补新候选
    prev_set = set(prev_ips)
    grace_set = set(grace)
    prev_ok = [r for r in ok if r["ip"] in prev_set]
    grace_ok = [r for r in ok if r["ip"] in grace_set and r["ip"] not in prev_set]
    others = [r for r in ok if r["ip"] not in prev_set and r["ip"] not in grace_set]
    n_new = max(0, st["speed_candidates"] - len(prev_ok) - len(grace_ok))
    cand = prev_ok + grace_ok + others[:n_new]
    log("测速池: 上轮保留 %d + 候补 %d + 新候选 %d = %d（上限 %d）"
        % (len(prev_ok), len(grace_ok), len(cand) - len(prev_ok) - len(grace_ok),
           len(cand), st["speed_candidates"]))

    # 延迟再测 2 次（共 3 次采样）：取中位数，并统计丢包（并发探测）
    with ThreadPoolExecutor(max_workers=12) as ex:
        p1 = list(ex.map(lambda r: probe(r["ip"]), cand))
        p2 = list(ex.map(lambda r: probe(r["ip"]), cand))
    fail_total = 0
    for r, a, b in zip(cand, p1, p2):
        samples = [r["ms"]]
        fails = 0
        for r2 in (a, b):
            if r2.get("ok"):
                samples.append(r2["ms"])
                if r2["tls_ms"] < r.get("tls_ms", r2["tls_ms"]):
                    r["tls_ms"] = r2["tls_ms"]
                r["colo"] = r2["colo"] or r["colo"]
            else:
                fails += 1
        r["loss"] = round(fails / 3.0, 2)
        r["ms"] = round(statistics.median(samples), 1)
        fail_total += fails
    log("延迟复测: 3 次采样取中位数，失败 %d 次（丢包记入 loss）" % fail_total)

    # 打乱测序，避免顺序/瞬时波动偏置
    random.shuffle(cand)
    log("带宽测试 (%d 个, 每个最多 %ss, 顺序已打乱)..." % (len(cand), st["speed_max_time"]))
    speed_test = make_speed_test(st["speed_max_time"], st["speed_bytes"])
    for r in cand:
        r.update(speed_test(r["ip"]))

    # 丢包过滤：3 次延迟采样里有失败的直接不进评分池（不足 top_n 时放宽）
    no_loss = [r for r in cand if r.get("loss", 0) == 0]
    if len(no_loss) < st["top_n"]:
        log("无丢包候选仅 %d 个（< top_n=%d），本轮不剔除丢包候选" % (len(no_loss), st["top_n"]))
        no_loss = cand
    else:
        log("丢包过滤: %d/%d 无丢包" % (len(no_loss), len(cand)))

    # 带宽硬门槛：< 1.0 MB/s 淘汰（达标不足 top_n 时本轮不启用门槛）
    gate = SPEED_GATE_MBPS * 1048576.0
    fast = [r for r in no_loss if r["speed_bps"] >= gate]
    if len(fast) >= st["top_n"]:
        pool = fast
        log("带宽门槛 %.1f MB/s: %d/%d 达标" % (SPEED_GATE_MBPS, len(fast), len(no_loss)))
    else:
        pool = no_loss
        log("带宽门槛 %.1f MB/s: 仅 %d 个达标（< top_n=%d），本轮不设门槛"
            % (SPEED_GATE_MBPS, len(fast), st["top_n"]))

    # 绝对刻度评分（不依赖本轮 max/min → 跨轮可比）：
    #   speed_term = min(1, sqrt(mbps / speed_ref_mbps))
    #   lat_term   = min(1, latency_ref_ms / ms)
    # 再做 EWMA 平滑（历史权重 1-α），降低单轮噪声带来的换血
    scores_prev = load_scores()
    ref_mbps = st["speed_ref_mbps"]
    ref_ms = st["latency_ref_ms"]
    alpha = st["ewma_alpha"]
    for r in pool:
        mbps = r["speed_bps"] / 1048576.0
        speed_term = min(1.0, (mbps / ref_mbps) ** 0.5) if ref_mbps > 0 else 0.0
        lat_term = min(1.0, ref_ms / max(r["ms"], 1e-6)) if ref_ms > 0 else 0.0
        r["raw_score"] = round(st["bandwidth_weight"] * speed_term
                               + st["latency_weight"] * lat_term, 4)
        r["ewma"] = ewma_score(scores_prev.get(r["ip"]), r["raw_score"], alpha)
        r["score"] = r["ewma"]
    pool.sort(key=lambda r: -r["score"])
    save_scores({r["ip"]: r["ewma"] for r in pool})

    # 上一轮 IP 的“保留席位”：新候选分数需高出本轮重测的上轮 IP 分数 X% 才替换（X=retain_margin）
    margin = st["retain_margin"] / 100.0
    inc_count = sum(1 for r in pool if r["ip"] in prev_set)
    top = pick_top(pool, prev_set, st["top_n"], margin)
    if inc_count:
        log("保留阈值 %s%%: 上轮 %d 个在本轮池中 → 最终保留 %d 个"
            % (st["retain_margin"], inc_count, sum(1 for r in top if r["ip"] in prev_set)))
    for r in top:
        log("  %-16s %7.1f ms  %6.2f MB/s  score=%.3f  %s"
            % (r["ip"], r["ms"], r["mbps"], r["score"], r["colo"]))

    # 候补池：被挤掉的进候补(3轮)，回归的移出，每轮减 1，到期删
    top_ips = {r["ip"] for r in top}
    pool_ips = {r["ip"] for r in pool}
    score_by_ip = {r["ip"]: r.get("score") for r in pool}
    grace_next = next_grace(grace, prev_set, pool_ips, top_ips, score_by_ip=score_by_ip)
    save_grace(grace_next)
    added = sorted(set(grace_next) - set(grace))
    if added:
        log("新增候补: " + ", ".join(added))
    if grace_next:
        log("候补池: " + ", ".join("%s(剩%d轮)" % (ip, v["rounds_left"])
                                   for ip, v in grace_next.items()))
    else:
        log("候补池: 空")

    # 全量测速明细（29 个候选：ip/ms/mbps/score + 身份标记）→ 存进 runs.measured 供面板查看/审计
    measured = sorted(
        [{"ip": r["ip"], "ms": r["ms"], "tls_ms": r.get("tls_ms"), "colo": r.get("colo"),
          "mbps": r.get("mbps"), "score": r.get("score"), "raw_score": r.get("raw_score"),
          "loss": r.get("loss", 0),
          "prev": r["ip"] in prev_set, "grace": r["ip"] in grace_set,
          "top": r["ip"] in top_ips} for r in cand],
        key=lambda x: (x["score"] is None, -(x["score"] or 0)))
    log("写入 DNS:")
    try:
        update_dns(token, zone, st["record"], st["ttl"], [r["ip"] for r in top])
    except BaseException as e:
        log("写入 DNS 失败: %s" % e)
        save_run(started, time.strftime("%Y-%m-%d %H:%M:%S"), "error",
                 len(cands), len(ok), top, measured)
        raise SystemExit(1)
    save_run(started, time.strftime("%Y-%m-%d %H:%M:%S"), "ok",
             len(cands), len(ok), top, measured)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        log("运行异常: %s" % e)
        try:
            save_run(time.strftime("%Y-%m-%d %H:%M:%S"), time.strftime("%Y-%m-%d %H:%M:%S"),
                     "error", 0, 0, [])
        except Exception:
            pass
        raise
