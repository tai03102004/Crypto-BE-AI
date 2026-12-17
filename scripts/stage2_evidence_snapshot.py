#!/usr/bin/env python3
"""Read-only evidence snapshot of the Stage 2 testnet account + bot state.

Only signed GET requests to https://testnet.binancefuture.com. Never places,
cancels or modifies orders. API keys are read from .env and never written out.

Usage: .venv/bin/python scripts/stage2_evidence_snapshot.py [--since 2026-12-15] [--symbols BTCUSDT,ETHUSDT,BNBUSDT]
Output: stage2_dev/evidence/<UTC timestamp>/
"""
import argparse
import hashlib
import hmac
import json
import shutil
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
BASE = "https://testnet.binancefuture.com"  # hard-coded: never LIVE


def load_env(path):
    env = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


class Client:
    def __init__(self, key, secret):
        self.s = requests.Session()
        self.s.headers["X-MBX-APIKEY"] = key
        self.secret = secret.encode()

    def get(self, path, **params):
        params["timestamp"] = int(time.time() * 1000)
        params["recvWindow"] = 10000
        q = urllib.parse.urlencode(params)
        sig = hmac.new(self.secret, q.encode(), hashlib.sha256).hexdigest()
        for attempt in range(3):
            try:
                r = self.s.get(f"{BASE}{path}?{q}&signature={sig}", timeout=15)
                r.raise_for_status()
                return r.json()
            except requests.RequestException as e:
                if attempt == 2:
                    return {"_error": f"{type(e).__name__}: {str(e)[:200]}"}
                time.sleep(2 * (attempt + 1))


def paged_income(c, start_ms):
    rows, cursor = [], start_ms
    while True:
        page = c.get("/fapi/v1/income", startTime=cursor, limit=1000)
        if not isinstance(page, list):
            return rows, page
        rows.extend(page)
        if len(page) < 1000:
            return rows, None
        cursor = int(page[-1]["time"]) + 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-12-14")
    ap.add_argument("--symbols", default="BTCUSDT,ETHUSDT,BNBUSDT,SOLUSDT")
    a = ap.parse_args()
    env = load_env(ROOT / ".env")
    c = Client(env["FUTURES_TESTNET_API_KEY"], env["FUTURES_TESTNET_API_SECRET"])
    since_ms = int(datetime.fromisoformat(a.since).replace(tzinfo=timezone.utc).timestamp() * 1000)
    symbols = a.symbols.split(",")

    out = ROOT / "stage2_dev" / "evidence" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out.mkdir(parents=True)

    acct = c.get("/fapi/v2/account")
    exchange = {
        "captured_at_utc": str(datetime.now(timezone.utc)),
        "base_url": BASE,
        "account_summary": {k: acct.get(k) for k in ("totalWalletBalance", "totalUnrealizedProfit",
                                                     "totalMarginBalance", "availableBalance")} if "_error" not in acct else acct,
        "open_positions": [p for p in c.get("/fapi/v2/positionRisk") or [] if isinstance(p, dict) and float(p.get("positionAmt", 0)) != 0],
        "open_orders": c.get("/fapi/v1/openOrders"),
        "open_algo_orders": c.get("/fapi/v1/openAlgoOrders"),
    }
    income, income_err = paged_income(c, since_ms)
    exchange["income_since"] = a.since
    exchange["income"] = income
    exchange["income_error"] = income_err
    exchange["per_symbol"] = {}
    for s in symbols:
        exchange["per_symbol"][s] = {
            "all_orders": c.get("/fapi/v1/allOrders", symbol=s, startTime=since_ms),
            "user_trades": c.get("/fapi/v1/userTrades", symbol=s, startTime=since_ms),
        }
    (out / "exchange_snapshot.json").write_text(json.dumps(exchange, indent=2))

    # Internal bot state (copies, untouched originals)
    logs = ROOT / "stage2_dev" / "logs"
    for name in ("stage2_3b_state.json", "stage2_3b_heartbeat.json", "stage2_3b_meta.json"):
        if (logs / name).exists():
            shutil.copy2(logs / name, out / name)
    metrics = logs / "stage2_3b_metrics.jsonl"
    if metrics.exists():
        (out / "metrics_tail.jsonl").write_text("".join(metrics.read_text().splitlines(True)[-50:]))

    # Summary
    by_type = {}
    for r in income:
        k = (r.get("symbol") or "-", r.get("incomeType"))
        by_type[k] = by_type.get(k, 0.0) + float(r.get("income", 0))
    summary = {
        "wallet": exchange["account_summary"],
        "open_positions": len(exchange["open_positions"]),
        "open_orders": len(exchange["open_orders"]) if isinstance(exchange["open_orders"], list) else exchange["open_orders"],
        "open_algo_orders": exchange["open_algo_orders"] if not isinstance(exchange["open_algo_orders"], list) else len(exchange["open_algo_orders"]),
        "income_rows": len(income),
        "income_by_symbol_type": {f"{k[0]}:{k[1]}": round(v, 6) for k, v in sorted(by_type.items())},
        "income_total": round(sum(by_type.values()), 6),
        "fills": {s: [
            {k: t.get(k) for k in ("time", "orderId", "side", "price", "qty", "realizedPnl", "commission", "buyer", "maker")}
            for t in (exchange["per_symbol"][s]["user_trades"] if isinstance(exchange["per_symbol"][s]["user_trades"], list) else [])
        ] for s in symbols},
    }
    files = {}
    for f in sorted(out.iterdir()):
        files[f.name] = hashlib.sha256(f.read_bytes()).hexdigest()
    summary["sha256"] = files
    (out / "SUMMARY.json").write_text(json.dumps(summary, indent=2))
    print(out)
    print(json.dumps({k: summary[k] for k in ("wallet", "open_positions", "open_orders", "open_algo_orders", "income_rows", "income_total")}, indent=1))


if __name__ == "__main__":
    main()
