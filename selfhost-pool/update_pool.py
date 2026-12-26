#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""update_pool.py — 多源 Cloudflare 优选 IP 池更新（部署在 mini 主机 /opt/cf-pool）

数据源：cleanip.io(HK) + bestcf.pages.dev(all)
流程：拉列表 → 合并去重 → 并发 TLS 探测（SNI=blog.example.org）→ 取延迟最快 12 个
     → 下载测带宽 → 综合分 = 0.7×带宽分 + 0.3×延迟分 → 取前 5
     → 写 Cloudflare A 记录 pool.example.com（TTL 60、DNS only）

环境变量从同目录 .env 读取：CF_API_TOKEN / CF_ZONE_ID
"""

import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.path.dirname(os.path.abspath(__file__))
SOURCES = [
    ("cleanip", "https://cleanip.io/api/cf-best-ip?region=HK&count=50&format=txt"),
    ("bestcf", "https://bestcf.pages.dev/uouin/all.txt"),
]
SNI = os.environ.get("CF_POOL_SNI", "blog.example.org")
RECORD = os.environ.get("CF_POOL_RECORD", "pool.example.com")
TTL = 60
TOP_N = 5
PROBE_TIMEOUT = 4.0
MIN_OK = 3
SPEED_CANDIDATES = 12      # 延迟前 12 名才做带宽测试
SPEED_MAX_TIME = 4         # 每个 IP 最多测 4 秒
SPEED_BYTES = 8000000      # 下载 8MB（够了会自动提前结束）
SPEED_URL = "https://speed.cloudflare.com/__down?bytes=%d" % SPEED_BYTES
BANDWIDTH_WEIGHT = 0.7
LATENCY_WEIGHT = 0.3
STATE = os.path.join(BASE, "last-run.json")


def load_env(path):
    env = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return env


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (cf-pool)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def parse_ips(text):
    """解析 IP:port#标签 格式，返回 IPv4 集合"""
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


def probe(ip):
    """TLS 握手 + 读响应头；验证 server: cloudflare / cf-ray"""
    t0 = time.monotonic()
    try:
        s = socket.create_connection((ip, 443), timeout=PROBE_TIMEOUT)
        ctx = ssl.create_default_context()
        ss = ctx.wrap_socket(s, server_hostname=SNI)
        tls_ms = round((time.monotonic() - t0) * 1000, 1)
        req = ("HEAD / HTTP/1.1\r\nHost: %s\r\nUser-Agent: cf-pool-probe\r\n"
               "Connection: close\r\n\r\n" % SNI).encode()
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


def speed_test(ip):
    """经该 IP 下载测带宽（curl --resolve，SNI=speed.cloudflare.com）"""
    cmd = ["curl", "-s", "-o", "/dev/null", "--max-time", str(SPEED_MAX_TIME),
           "--resolve", "speed.cloudflare.com:443:" + ip,
           "-w", "%{speed_download} %{size_download}", SPEED_URL]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=SPEED_MAX_TIME + 5).stdout.strip().split()
        bps = float(out[0]) if out else 0.0
        size = float(out[1]) if len(out) > 1 else 0.0
    except Exception:
        bps, size = 0.0, 0.0
    return {"speed_bps": bps, "size": size, "mbps": round(bps / 1048576.0, 2)}


def cf(method, path, token, body=None):
    url = "https://api.cloudflare.com/client/v4" + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            payload = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise SystemExit("CF API %s %s -> %s %s" % (method, path, e.code, e.read().decode()[:300]))
    if not payload.get("success"):
        raise SystemExit("CF API 失败: %s" % payload.get("errors"))
    return payload["result"]


def update_dns(token, zone, ips):
    import urllib.parse
    recs = cf("GET", "/zones/%s/dns_records?type=A&name=%s&per_page=100" % (zone, urllib.parse.quote(RECORD)), token)
    if any(r.get("type") == "CNAME" for r in recs):
        raise SystemExit("%s 上存在 CNAME，无法写 A 记录" % RECORD)
    existing = {r["content"]: r["id"] for r in recs}
    desired = set(ips)
    for ip, rid in existing.items():
        if ip not in desired:
            cf("DELETE", "/zones/%s/dns_records/%s" % (zone, rid), token)
            print("  DEL  %s %s" % (RECORD, ip))
    for ip in desired:
        if ip not in existing:
            cf("POST", "/zones/%s/dns_records" % zone, token,
               {"type": "A", "name": RECORD, "content": ip, "ttl": TTL, "proxied": False})
            print("  ADD  %s %s" % (RECORD, ip))


def main():
    env = load_env(os.path.join(BASE, ".env"))
    token = os.environ.get("CF_API_TOKEN") or env.get("CF_API_TOKEN", "")
    zone = os.environ.get("CF_ZONE_ID") or env.get("CF_ZONE_ID", "")
    if not token or not zone:
        raise SystemExit("缺少 CF_API_TOKEN / CF_ZONE_ID")

    print("[%s] 拉取数据源..." % time.strftime("%F %T"))
    cands = set()
    for name, url in SOURCES:
        try:
            text = fetch(url)
            got = parse_ips(text)
            print("  %-8s %d 条 -> %d 个 IP" % (name, len(text.splitlines()), len(got)))
            cands |= got
        except Exception as e:
            print("  %-8s 拉取失败: %s" % (name, e))
    print("合并去重: %d 个候选 IP，开始探测..." % len(cands))

    with ThreadPoolExecutor(max_workers=24) as pool:
        results = list(pool.map(probe, sorted(cands)))
    ok = sorted([r for r in results if r["ok"]], key=lambda r: r["ms"])
    print("探测完成: %d 个通过 / %d 个候选" % (len(ok), len(cands)))
    if len(ok) < MIN_OK:
        print("通过数量不足 (%d < %d)，不修改 DNS" % (len(ok), MIN_OK))
        sys.exit(2)

    # 延迟前 12 名做带宽测试
    cand = ok[:SPEED_CANDIDATES]
    print("带宽测试 (%d 个, 每个最多 %ds)..." % (len(cand), SPEED_MAX_TIME))
    for r in cand:
        r.update(speed_test(r["ip"]))
    max_speed = max(r["speed_bps"] for r in cand) or 1.0
    min_ms = min(r["ms"] for r in cand) or 1.0
    for r in cand:
        r["score"] = round(BANDWIDTH_WEIGHT * (r["speed_bps"] / max_speed)
                           + LATENCY_WEIGHT * (min_ms / r["ms"]), 4)
    cand.sort(key=lambda r: -r["score"])

    for r in cand[:TOP_N]:
        print("  %-16s %7.1f ms  %6.2f MB/s  score=%.3f  %s"
              % (r["ip"], r["ms"], r["mbps"], r["score"], r["colo"]))

    top = cand[:TOP_N]
    print("写入 DNS:")
    update_dns(token, zone, [r["ip"] for r in top])

    with open(STATE, "w", encoding="utf-8") as f:
        json.dump({"time": time.strftime("%F %T"), "candidates": len(cands),
                   "ok": len(ok), "selected": top}, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
