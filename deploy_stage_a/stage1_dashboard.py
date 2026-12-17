#!/usr/bin/env python3
"""
Strictly Read-Only Operational Dashboard for Stage 1 Prospective Shadow Telemetry
================================================================================
- Serves on http://127.0.0.1:8502 (GET-only; all mutating HTTP methods return 405).
- Reads state/heartbeat/telemetry/gaps exclusively via stage1_healthcheck.collect_stage1_status().
- Computes Donchian Lower 55 using the exact same window as Stage1ShadowObserver (iloc[-56:-1]).
- Never writes to Stage 1 state, never controls the observer, never loads .env or order APIs.
"""

import json
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List, Optional

import pandas as pd

from deploy_stage_a.stage1_healthcheck import collect_stage1_status


SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
MARKET_CACHE_TTL_SEC = 45
_MARKET_CACHE: Dict[str, Any] = {"fetched_at": 0.0, "data": None, "error": None}


def compute_donchian_lower_55(df: pd.DataFrame) -> Dict[str, Any]:
    """
    Matches Stage1ShadowObserver's exact Donchian 55 calculation on closed 4H bars:
      prior_lows = df["low"].iloc[-56:-1]
      lower_55 = float(prior_lows.min())
      close_t = float(df.iloc[-1]["close"])
    """
    if df is None or len(df) < 56:
        raise ValueError("Need at least 56 closed 4H candles to compute Donchian Lower 55.")
    prior_lows = df["low"].iloc[-56:-1]
    lower_55 = float(prior_lows.min())
    close_t = float(df.iloc[-1]["close"])
    bar_ts = str(df.iloc[-1]["timestamp"])
    diff_usd = close_t - lower_55
    diff_pct = (diff_usd / lower_55 * 100.0) if lower_55 > 0 else 0.0
    return {
        "candle_timestamp": bar_ts,
        "close": round(close_t, 4),
        "donchian_lower_55": round(lower_55, 4),
        "distance_usd": round(diff_usd, 4),
        "distance_pct": round(diff_pct, 2),
        "breakdown": bool(close_t < lower_55),
    }


def fetch_market_monitor(force_refresh: bool = False) -> Dict[str, Any]:
    now = time.time()
    if not force_refresh and _MARKET_CACHE["data"] is not None and (now - _MARKET_CACHE["fetched_at"]) < MARKET_CACHE_TTL_SEC:
        return {"assets": _MARKET_CACHE["data"], "error": _MARKET_CACHE["error"], "cached": True}

    assets: Dict[str, Any] = {}
    error_msg: Optional[str] = None
    try:
        for sym in SYMBOLS:
            url = f"https://fapi.binance.com/fapi/v1/klines?symbol={sym}&interval=4h&limit=70"
            req = urllib.request.Request(url, headers={"User-Agent": "Stage1ReadOnlyDashboard/1.0"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            rows = []
            for item in raw[:-1]:  # exclude currently open candle
                open_t = datetime.fromtimestamp(item[0] / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                rows.append({
                    "timestamp": open_t,
                    "low": float(item[3]),
                    "close": float(item[4]),
                })
            df = pd.DataFrame(rows)
            assets[sym] = compute_donchian_lower_55(df)
        _MARKET_CACHE["data"] = assets
        _MARKET_CACHE["error"] = None
        _MARKET_CACHE["fetched_at"] = now
    except Exception as exc:
        error_msg = str(exc)
        _MARKET_CACHE["error"] = error_msg
        if _MARKET_CACHE["data"] is not None:
            assets = _MARKET_CACHE["data"]

    return {"assets": assets, "error": error_msg, "cached": False}


def build_dashboard_payload(include_market: bool = True) -> Dict[str, Any]:
    status = collect_stage1_status()
    hb = status.get("heartbeat") or {}
    wallet = float(hb.get("wallet_balance_usd", 1000.0))
    active_positions = status.get("active_positions_detail") or {}

    market = fetch_market_monitor() if include_market else {"assets": {}, "error": None, "cached": False}
    unrealized_pnl = 0.0
    for sym, pos in active_positions.items():
        asset_info = market["assets"].get(sym)
        if asset_info:
            close_curr = float(asset_info["close"])
            size = float(pos.get("size", 0.0))
            entry = float(pos.get("entry_price", close_curr))
            unrealized_pnl += size * (entry - close_curr) - size * close_curr * 0.0005

    status["portfolio"] = {
        "wallet_balance_usd": round(wallet, 2),
        "unrealized_pnl_usd": round(unrealized_pnl, 2),
        "equity_mtm_usd": round(wallet + unrealized_pnl, 2),
        "active_positions_count": len(active_positions),
        "active_positions": active_positions,
    }
    status["safety"] = {
        "circuit_breaker": hb.get("circuit_breaker", "UNKNOWN"),
        "order_api_status": "DISABLED (0 calls / Read-Only Public Klines)",
        "reconciliation_status": hb.get("reconciliation_status", "UNKNOWN"),
    }
    status["market_monitor"] = market
    return status


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Stage 1 — Prospective Shadow Telemetry Dashboard (Read-Only)</title>
  <style>
    :root { --bg:#0d1117; --card:#161b22; --border:#30363d; --text:#e6edf3; --muted:#8b949e; --green:#3fb950; --yellow:#d29922; --red:#f85149; --blue:#58a6ff; }
    body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); padding:24px; }
    .wrap { max-width:1160px; margin:0 auto; }
    .hdr { display:flex; justify-content:space-between; align-items:center; margin-bottom:20px; border-bottom:1px solid var(--border); padding-bottom:14px; }
    .hdr h1 { margin:0; font-size:20px; }
    .badge { padding:4px 10px; border-radius:999px; font-size:12px; font-weight:600; background:#1f2937; border:1px solid var(--border); }
    .ok { color:var(--green); border-color:var(--green); }
    .warn { color:var(--red); border-color:var(--red); }
    .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(230px,1fr)); gap:14px; margin-bottom:18px; }
    .card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:16px; }
    .lbl { font-size:12px; color:var(--muted); text-transform:uppercase; letter-spacing:.04em; margin-bottom:6px; }
    .val { font-size:26px; font-weight:700; }
    .sub { font-size:12px; color:var(--muted); margin-top:4px; }
    h2 { font-size:15px; margin:0 0 12px 0; color:var(--blue); }
    table { width:100%; border-collapse:collapse; font-size:13px; }
    th,td { text-align:left; padding:9px 10px; border-bottom:1px solid var(--border); }
    th { color:var(--muted); font-weight:600; }
    .two { display:grid; grid-template-columns:1fr 1fr; gap:14px; margin-bottom:18px; }
    @media (max-width:860px) { .two { grid-template-columns:1fr; } }
    .kv { display:flex; justify-content:space-between; padding:6px 0; border-bottom:1px solid #21262d; font-size:13px; }
    .kv:last-child { border-bottom:none; }
    code { background:#21262d; padding:2px 6px; border-radius:4px; font-size:12px; }
  </style>
</head>
<body>
<div class="wrap">
  <div class="hdr">
    <div>
      <h1>Stage 1 — Operational Dashboard (Read-Only)</h1>
      <div class="sub" id="subtitle">Loading...</div>
    </div>
    <span class="badge" id="verdictBadge">LOADING</span>
  </div>

  <div class="grid">
    <div class="card"><div class="lbl">Observation Period</div><div class="val" id="daysVal">-</div><div class="sub" id="candlesSub">-</div></div>
    <div class="card"><div class="lbl">SHORT Signals</div><div class="val" id="sigVal">-</div><div class="sub">Target min: 30 prospective events</div></div>
    <div class="card"><div class="lbl">Active Shadow Positions</div><div class="val" id="posVal">-</div><div class="sub" id="portSub">-</div></div>
    <div class="card"><div class="lbl">Data Integrity</div><div class="val" id="intVal">-</div><div class="sub" id="hashSub">-</div></div>
  </div>

  <div class="card" style="margin-bottom:18px;">
    <h2>Market Monitor — Donchian Lower 55 (Closed 4H Bars)</h2>
    <table>
      <thead><tr><th>Symbol</th><th>Closed Candle (UTC)</th><th>Close</th><th>Donchian Lower 55</th><th>Distance ($)</th><th>Distance (%)</th><th>Breakdown</th></tr></thead>
      <tbody id="mktBody"><tr><td colspan="7">Loading...</td></tr></tbody>
    </table>
  </div>

  <div class="two">
    <div class="card">
      <h2>Heartbeat &amp; Safety</h2>
      <div id="hbBox"></div>
    </div>
    <div class="card">
      <h2>Data Integrity &amp; Incident History</h2>
      <div id="incBox"></div>
    </div>
  </div>
</div>
<script>
function kv(k, v) { return `<div class="kv"><span style="color:var(--muted)">${k}</span><span><code>${v}</code></span></div>`; }
async function refresh() {
  const res = await fetch('/api/stage1/status');
  const d = await res.json();
  const hb = d.heartbeat || {};
  document.getElementById('subtitle').textContent = `T0: ${d.t0_observation_start_utc} | Checked: ${d.checked_at_utc} | Auto-refresh 30s`;
  const vb = document.getElementById('verdictBadge');
  vb.textContent = d.verdict;
  vb.className = 'badge ' + (d.verdict === 'HEALTHY' ? 'ok' : 'warn');

  document.getElementById('daysVal').textContent = `${d.days_elapsed} / ${d.target_days}d`;
  document.getElementById('candlesSub').textContent = `${d.prospective_candles} prospective 4H candles (anchor: ${d.anchor_candle || '-'})`;
  document.getElementById('sigVal').textContent = `${d.telemetry_count} / ${d.target_short_signals}`;
  document.getElementById('posVal').textContent = `${d.portfolio.active_positions_count}`;
  document.getElementById('portSub').textContent = `Wallet $${d.portfolio.wallet_balance_usd.toFixed(2)} | MtM $${d.portfolio.equity_mtm_usd.toFixed(2)}`;
  document.getElementById('intVal').textContent = d.verdict;
  document.getElementById('hashSub').textContent = `Manifest v${d.manifest_version}: ${d.hashes_matched}/${d.hashes_checked} SHA256 MATCH`;

  const assets = (d.market_monitor && d.market_monitor.assets) || {};
  const rows = Object.keys(assets).map(sym => {
    const a = assets[sym];
    return `<tr><td><b>${sym}</b></td><td>${a.candle_timestamp}</td><td>$${a.close.toLocaleString()}</td><td>$${a.donchian_lower_55.toLocaleString()}</td><td>+$${a.distance_usd.toLocaleString()}</td><td>+${a.distance_pct}%</td><td>${a.breakdown ? 'TRUE' : 'False'}</td></tr>`;
  }).join('');
  document.getElementById('mktBody').innerHTML = rows || '<tr><td colspan="7">Market data unavailable</td></tr>';

  document.getElementById('hbBox').innerHTML =
    kv('Running PID(s)', JSON.stringify(d.running_pids)) +
    kv('Cycle / Age', `${hb.cycles_completed ?? '-'} / ${d.heartbeat_age_sec ?? '-'}s`) +
    kv('Observer Status', hb.observer_status ?? '-') +
    kv('Reconciliation', d.safety.reconciliation_status) +
    kv('Circuit Breaker', d.safety.circuit_breaker) +
    kv('Order API', d.safety.order_api_status);

  document.getElementById('incBox').innerHTML =
    kv('Latest Candle', d.latest_candle ?? '-') +
    kv('Non-4h Gaps / Duplicates', `${d.non_4h_gaps} / ${d.duplicates}`) +
    kv('Gap Log Summary', JSON.stringify(d.data_gaps_summary)) +
    kv('Last Gap Timestamp', d.last_gap_timestamp ?? 'None') +
    kv('Previous PIDs', JSON.stringify(d.previous_daemon_pids)) +
    kv('Last Incident', d.reconciled_after_incident ?? 'None');
}
refresh();
setInterval(refresh, 30000);
</script>
</body>
</html>
"""


class Stage1DashboardHandler(BaseHTTPRequestHandler):
    def _reject_mutation(self):
        self.send_response(405)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"error": "Method Not Allowed: Read-Only Dashboard"}).encode("utf-8"))

    def do_POST(self):
        self._reject_mutation()

    def do_PUT(self):
        self._reject_mutation()

    def do_DELETE(self):
        self._reject_mutation()

    def do_GET(self):
        if self.path == "/api/stage1/status":
            payload = build_dashboard_payload(include_market=True)
            body = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/" or self.path == "/index.html":
            body = DASHBOARD_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        return


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Stage 1 Read-Only Operational Dashboard")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8502)
    args = parser.parse_args()

    server = HTTPServer((args.host, args.port), Stage1DashboardHandler)
    print(f"Stage 1 Read-Only Dashboard listening on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == "__main__":
    main()
