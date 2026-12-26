#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cf-pool-update.py — 用 CloudflareSpeedTest 的 result*.csv 维护自建 Cloudflare 优选 IP 池。

做法：读测速结果 -> 取最快的 N 个 IPv4 和 N 个 IPv6 -> 和 Cloudflare 上
      `pool.example.com` 现有的 A / AAAA 记录做差量 -> 删旧、增新（TTL=60，DNS only）。

用法：
  python cf-pool-update.py --csv4 result4.csv --csv6 result6.csv --name pool.example.com
  python cf-pool-update.py --csv4 result4.csv --name pool.example.com --dry-run
  python cf-pool-update.py --csv4 result4.csv --name pool.example.com --print-only

环境变量：
  CF_API_TOKEN   Cloudflare API Token（权限仅需 Zone / DNS / Edit，作用域 example.com）
  CF_ZONE_ID     example.com 的 zone id；也可用 --zone 传入
"""

import argparse
import csv
import json
import os
import sys
import urllib.error
import urllib.request

API = "https://api.cloudflare.com/client/v4"


# ---------- 读 CSV ----------

def load_csv(path):
    """返回 [{'ip':..., 'latency':..., 'speed':...}]，兼容 CloudflareSpeedTest 的结果表。"""
    rows = []
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        next(reader, None)  # 表头
        for line in reader:
            if not line or len(line) < 2:
                continue
            ip = line[0].strip()
            if not ip:
                continue
            latency = _num(line[4]) if len(line) > 4 else 0.0
            speed = _num(line[5]) if len(line) > 5 else 0.0
            loss = _num(line[3]) if len(line) > 3 else 0.0
            rows.append({"ip": ip, "latency": latency, "speed": speed, "loss": loss})
    return rows


def _num(s):
    s = str(s).strip().lower()
    for suffix in ("mb/s", "ms", "%", " "):
        s = s.replace(suffix, "")
    try:
        return float(s)
    except ValueError:
        return 0.0


def pick(rows, n, want_v6):
    """按 下载速度降序、延迟升序 取前 n 个；丢包 > 20% 的丢掉。"""
    cand = [r for r in rows if (":" in r["ip"]) == want_v6 and r["loss"] <= 0.2]
    cand.sort(key=lambda r: (-round(r["speed"], 2), r["latency"]))
    out, seen = [], set()
    for r in cand:
        if r["ip"] in seen:
            continue
        seen.add(r["ip"])
        out.append(r)
        if len(out) >= n:
            break
    return out


# ---------- Cloudflare API ----------

def cf(method, path, token, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise SystemExit("Cloudflare API %s %s -> %s %s" % (method, path, e.code, e.read().decode()[:500]))
    if not payload.get("success"):
        raise SystemExit("Cloudflare API 失败: %s" % payload.get("errors"))
    return payload["result"]


def list_records(zone, name, token):
    import urllib.parse
    q = urllib.parse.quote(name)
    return cf("GET", "/zones/%s/dns_records?name=%s&per_page=100" % (zone, q), token)


# ---------- 主逻辑 ----------

def main():
    ap = argparse.ArgumentParser(description="维护自建 Cloudflare 优选 IP 池")
    ap.add_argument("--csv4", help="CloudflareSpeedTest IPv4 结果 result.csv")
    ap.add_argument("--csv6", help="CloudflareSpeedTest IPv6 结果 result6.csv")
    ap.add_argument("--name", default="pool.example.com", help="池子的 DNS 名（不能已有 CNAME）")
    ap.add_argument("--zone", default=os.environ.get("CF_ZONE_ID"), help="zone id，默认取 $CF_ZONE_ID")
    ap.add_argument("--ttl", type=int, default=60, help="TTL 秒，Cloudflare 最低 60")
    ap.add_argument("--count4", type=int, default=5)
    ap.add_argument("--count6", type=int, default=5)
    ap.add_argument("--dry-run", action="store_true", help="只打印 diff，不改 DNS")
    ap.add_argument("--print-only", action="store_true", help="只打印选出的 IP，不碰 API")
    args = ap.parse_args()

    if not args.csv4 and not args.csv6:
        ap.error("至少给 --csv4 或 --csv6")

    want = {"A": [], "AAAA": []}
    if args.csv4:
        want["A"] = pick(load_csv(args.csv4), args.count4, want_v6=False)
    if args.csv6:
        want["AAAA"] = pick(load_csv(args.csv6), args.count6, want_v6=True)

    print("选中 IP：")
    for rtype in ("A", "AAAA"):
        for r in want[rtype]:
            print("  %-5s %-40s latency=%sms speed=%sMB/s" % (rtype, r["ip"], r["latency"], r["speed"]))
    if args.print_only:
        return

    token = os.environ.get("CF_API_TOKEN", "")
    if not token:
        raise SystemExit("没有 CF_API_TOKEN 环境变量")
    if not args.zone:
        raise SystemExit("缺少 zone：--zone 或 CF_ZONE_ID")

    recs = list_records(args.zone, args.name, token)
    if any(r["type"] == "CNAME" for r in recs):
        raise SystemExit("%s 上已有 CNAME，Cloudflare 不允许 CNAME 和 A/AAAA 同名，请换个名字（如 pool.example.com）" % args.name)

    changed = 0
    for rtype in ("A", "AAAA"):
        existing = {r["content"]: r for r in recs if r["type"] == rtype}
        targets = {r["ip"] for r in want[rtype]}
        for ip, rec in existing.items():
            if ip not in targets:
                changed += 1
                print("DELETE %s %s %s" % (rtype, args.name, ip))
                if not args.dry_run:
                    cf("DELETE", "/zones/%s/dns_records/%s" % (args.zone, rec["id"]), token)
        for ip in targets:
            if ip not in existing:
                changed += 1
                print("CREATE %s %s %s ttl=%d" % (rtype, args.name, ip, args.ttl))
                if not args.dry_run:
                    cf("POST", "/zones/%s/dns_records" % args.zone, token, {
                        "type": rtype, "name": args.name, "content": ip,
                        "ttl": args.ttl, "proxied": False,
                    })
    print("完成：%s 条变更%s" % (changed, "（dry-run，未改）" if args.dry_run else ""))


if __name__ == "__main__":
    main()
