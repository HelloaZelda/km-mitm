#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import time
import urllib.request


def post_json(url: str, obj: dict) -> tuple[int, str]:
    data = json.dumps(obj).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=3) as resp:
        return resp.status, resp.read().decode("utf-8", "ignore")


def get_text(url: str) -> str:
    with urllib.request.urlopen(url, timeout=3) as resp:
        return resp.read().decode("utf-8", "ignore")


def main() -> int:
    ap = argparse.ArgumentParser(description="Minimal bench for POST /api/mouse/rel (kmNet-style pipeline).")
    ap.add_argument("--base-url", default="http://127.0.0.1:8787")
    ap.add_argument("--duration-s", type=float, default=2.0)
    ap.add_argument("--interval-ms", type=int, default=8)
    ap.add_argument("--dx", type=int, default=8)
    ap.add_argument("--dy", type=int, default=0)
    ap.add_argument("--mode", choices=["smooth", "human", "raw"], default="smooth")
    args = ap.parse_args()

    url = args.base_url.rstrip("/") + "/api/mouse/rel"
    t_end = time.perf_counter() + max(0.1, args.duration_s)
    interval_s = max(0.001, args.interval_ms / 1000.0)

    n = 0
    ok = 0
    lat_ms: list[float] = []

    next_t = time.perf_counter()
    while time.perf_counter() < t_end:
        now = time.perf_counter()
        if now < next_t:
            time.sleep(min(0.002, next_t - now))
            continue
        next_t += interval_s

        payload = {"dx": args.dx, "dy": args.dy, "mode": args.mode, "interval_ms": args.interval_ms}
        t0 = time.perf_counter()
        try:
            code, body = post_json(url, payload)
            dt = (time.perf_counter() - t0) * 1000.0
            lat_ms.append(dt)
            n += 1
            if code == 200 and '"ok": true' in body:
                ok += 1
        except Exception:
            n += 1

    lat_ms.sort()
    p50 = lat_ms[int(0.50 * len(lat_ms))] if lat_ms else 0.0
    p90 = lat_ms[int(0.90 * len(lat_ms))] if lat_ms else 0.0
    p99 = lat_ms[int(0.99 * len(lat_ms))] if lat_ms else 0.0
    worst = lat_ms[-1] if lat_ms else 0.0

    print(f"sent={n} ok={ok} interval_ms={args.interval_ms} mode={args.mode}")
    print(f"latency_ms p50={p50:.2f} p90={p90:.2f} p99={p99:.2f} worst={worst:.2f}")
    try:
        st = get_text(args.base_url.rstrip("/") + "/api/status")
        print("status:", st[:800])
    except Exception as exc:
        print("status: failed:", exc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

