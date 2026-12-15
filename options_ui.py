"""Minimal local web UI for the options paper bot.

Writes a compact JSON snapshot (paper_data/dashboard.json) after each cycle and
serves a single self-contained HTML page + /api/state using only the standard
library. No external assets, no extra dependencies, paper mode only.
"""
import json
import os
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import options_strategy as strat

DAY_MS = 86_400_000
UI_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "options_ui.html")


def _date_utc(ms):
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def _time_utc(ms):
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%H:%M:%S UTC")


KIND_LABELS = {
    "iron_condor": "Iron condor",
    "put_credit_spread": "Put spread",
    "call_credit_spread": "Call spread",
}


def _structure_label(s):
    parts = []
    for sp in s.get("spreads", []):
        suffix = "P" if sp["type"] == "put_spread" else "C"
        parts.append(f"{sp['short_strike']:g}{suffix}/{sp['long_strike']:g}{suffix}")
    kind = KIND_LABELS.get(s["kind"], s["kind"].replace("_", " "))
    return f"{kind} {' + '.join(parts)}"


def _compact_structure(s):
    if not s:
        return None
    unit = float(s.get("unit", 1.0))
    return {
        "kind": s["kind"],
        "label": _structure_label(s),
        "unit": unit,
        "credit": float(s["credit"]) * unit,              # per contract
        "max_loss": float(s["max_loss_per_unit"]) * unit,  # per contract
        "credit_to_width": float(s["credit_to_width"]),
        "breakevens": [float(b) for b in s.get("breakevens", [])],
        "pop_est": s.get("pop_est"),
    }


def build_ui_snapshot(cfg, broker, res, cycle_no, started_ms=None, loop_seconds=None):
    """Turn a completed cycle result + paper broker state into a JSON-safe snapshot."""
    st = broker.state
    now_ms = int(res.get("now_ms") or time.time() * 1000)
    analyses = res.get("analyses", {}) or {}
    stats = strat.summarize_trades(st["closed_trades"])
    start = float(st["starting_balance"])
    eq = float(broker.equity())
    cash = float(st["cash"])
    positions_raw = sorted(st["positions"].values(),
                           key=lambda x: (x["underlying"], x["opened_at_ms"]))
    held = {p["underlying"] for p in positions_raw}
    realized = sum(float(t["realized_pnl"]) for t in st["closed_trades"])
    unrealized = sum(
        (p["credit_per_unit"] - p["last_debit_per_unit"]) * p["unit"] * p["qty"]
        - p["entry_fees"] for p in positions_raw)
    total_pnl = eq - start
    open_risk = float(broker.total_open_risk())
    dd = float(st.get("max_drawdown_pct", 0.0))
    recov = (dd / (100.0 - dd) * 100.0) if dd < 100 else None

    account = {
        "equity": eq,
        "starting_balance": start,
        "starting_balance_inr": st.get("starting_balance_inr"),
        "usd_inr_rate": st.get("usd_inr_rate"),
        "fx_source": st.get("fx_source"),
        "cash": cash,
        "total_pnl": total_pnl,
        "total_pnl_pct": (total_pnl / start * 100.0) if start > 0 else 0.0,
        "realized_pnl": realized,
        "unrealized_pnl": unrealized,
        "open_risk": open_risk,
        "open_risk_pct": (open_risk / eq * 100.0) if eq > 0 else 0.0,
        "peak_equity": float(st.get("peak_equity", eq)),
        "max_drawdown_pct": dd,
        "recovery_pct": recov,
        "trades_taken": len(st["closed_trades"]) + len(positions_raw),
        "open_positions": len(positions_raw),
        "closed_trades": stats["n"],
        "win_rate": stats["win_rate"],
        "win_rate_ci_low": stats["win_rate_ci_low"],
        "win_rate_ci_high": stats["win_rate_ci_high"],
        "ev_per_trade": stats["ev_per_trade"] if stats["n"] else None,
        "profit_factor": stats["profit_factor"],
        "avg_win": stats["avg_win"] if stats["n"] else None,
        "avg_loss": stats["avg_loss"] if stats["n"] else None,
        "kelly_fraction": stats["kelly_fraction"],
        "break_even_win_rate": stats["break_even_win_rate"],
    }

    positions = []
    for p in positions_raw:
        qty_units = p["unit"] * p["qty"]
        dte = max(0.0, (p["expiry_ms"] - now_ms) / DAY_MS)
        unreal = (p["credit_per_unit"] - p["last_debit_per_unit"]) * qty_units - p["entry_fees"]
        positions.append({
            "id": p["id"],
            "underlying": p["underlying"],
            "label": _structure_label(p["structure"]),
            "kind": p["kind"],
            "qty": p["qty"],
            "unit": p["unit"],
            "opened_at": p["opened_at"],
            "expiry_label": _date_utc(p["expiry_ms"]),
            "dte": dte,
            "credit_total": p["credit_total"],
            "debit_now": p["last_debit_per_unit"] * qty_units,
            "unrealized": unreal,
            "unrealized_pct_risk": ((unreal / p["max_loss_total"] * 100.0)
                                    if p["max_loss_total"] > 0 else 0.0),
            "max_loss_total": p["max_loss_total"],
            "risk_pct": p.get("risk_pct"),
            "take_profit_total": p["take_profit_debit"] * qty_units,
            "stop_loss_total": p["stop_loss_debit"] * qty_units,
            "close_before_dte": p["close_before_dte"],
            "spot_at_entry": p["spot_at_entry"],
            "atm_iv": p.get("atm_iv"),
            "vrp": p.get("vrp"),
            "iv_rank": p.get("iv_rank"),
            "breakevens": p.get("breakevens") or [],
        })

    market = []
    for u in cfg["underlyings"]:
        a = analyses.get(u)
        if not a:
            market.append({
                "underlying": u, "error": "Data unavailable this cycle",
                "status": "unavailable", "status_detail": "Market data unavailable",
            })
            continue
        if a.get("error"):
            market.append({
                "underlying": u, "spot": a.get("spot"), "error": a["error"],
                "status": "unavailable", "status_detail": "No qualifying expiry",
            })
            continue
        im = a.get("iv_metrics") or {}
        g = a.get("gates") or {}
        expiry = a.get("expiry")
        em = strat.expected_move(a.get("spot") or 0.0, a.get("atm_iv") or 0.0,
                                 a.get("dte_days") or 0.0)
        structure = a.get("structure")
        decision = a.get("decision") or ""
        if u in held:
            status, detail = "in_position", "Managing exits"
        elif decision == "entered":
            status, detail = "entered", "Entered this cycle"
        elif decision.startswith("skipped:"):
            status, detail = "skipped", decision[len("skipped:"):].strip().capitalize()
        elif g.get("passed") and structure:
            status, detail = "eligible", "Evaluating entry"
        elif not g.get("passed"):
            status, detail = "watching", "Edge gate not met"
        elif not structure:
            status, detail = "watching", "No qualifying structure"
        else:
            status, detail = "watching", "Waiting"
        market.append({
            "underlying": u,
            "spot": a.get("spot"),
            "expiry": expiry,
            "expiry_label": _date_utc(expiry) if expiry else None,
            "dte": a.get("dte_days"),
            "expiry_fallback": bool(a.get("expiry_fallback")),
            "atm_iv": a.get("atm_iv"),
            "rv30": a.get("rv30"),
            "vrp": g.get("vrp"),
            "iv_rank": im.get("iv_rank"),
            "iv_percentile": im.get("iv_percentile"),
            "iv_n": im.get("n", 0),
            "iv_rank_applied": bool(g.get("iv_rank_applied")),
            "iv_history_days": int(cfg.get("min_iv_history_days", 20)),
            "expected_move": em,
            "gate_passed": bool(g.get("passed")),
            "gate_reasons": list(g.get("reasons") or []),
            "candidate": _compact_structure(structure),
            "build_error": a.get("build_error"),
            "status": status,
            "status_detail": detail,
            "error": None,
        })

    closed_recent = []
    for t in reversed(st["closed_trades"][-5:]):
        closed_recent.append({
            "id": t["id"],
            "underlying": t["underlying"],
            "label": _structure_label(t["structure"]),
            "kind": t["kind"],
            "qty": t["qty"],
            "unit": t["unit"],
            "closed_at": t["closed_at"],
            "credit_total": t["credit_total"],
            "exit_total": t["exit_total"],
            "realized_pnl": t["realized_pnl"],
            "return_on_risk_pct": t.get("return_on_risk_pct"),
            "exit_reason": t["exit_reason"],
        })

    events = [e for e in res.get("events", [])
              if e.startswith("[EXIT]") or e.startswith("[ENTRY]")
              or "WARN" in e or "ERROR" in e or "FATAL" in e]
    if res.get("error"):
        events.append(f"ERROR cycle failed: {res['error']}")

    meta = {
        "paper_only": True,
        "mode": "paper",
        "cycle": cycle_no,
        "now_ms": now_ms,
        "now_label": _time_utc(now_ms),
        "generated_at_ms": int(time.time() * 1000),
        "started_at_ms": started_ms,
        "loop_seconds": float(loop_seconds if loop_seconds is not None
                              else cfg.get("loop_seconds", 10)),
        "poll_seconds": float(cfg.get("ui_refresh_seconds", 3)),
        "config": {
            "underlyings": list(cfg["underlyings"]),
            "take_profit_pct": cfg["take_profit_pct"],
            "stop_loss_credit_multiple": cfg["stop_loss_credit_multiple"],
            "close_before_dte": cfg["close_before_dte"],
            "risk_per_trade_pct": cfg["risk_per_trade_pct"],
            "max_portfolio_risk_pct": cfg["max_portfolio_risk_pct"],
            "max_group_risk_pct": cfg["max_group_risk_pct"],
            "min_vrp": cfg["min_vrp"],
            "min_iv_rank": cfg["min_iv_rank"],
            "min_iv_history_days": cfg["min_iv_history_days"],
            "min_dte": cfg["min_dte"],
            "max_dte": cfg["max_dte"],
        },
    }
    return {
        "meta": meta,
        "account": account,
        "positions": positions,
        "market": market,
        "closed_trades": closed_recent,
        "events": events,
    }


def write_ui_snapshot(data_dir, snapshot):
    os.makedirs(data_dir, exist_ok=True)
    path = os.path.join(data_dir, "dashboard.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(snapshot, f, separators=(",", ":"))
    os.replace(tmp, path)
    return path


def _make_handler(snapshot_path, html_path):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, content_type):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path in ("/", "/index.html"):
                try:
                    with open(html_path, "rb") as f:
                        body = f.read()
                except OSError as e:
                    self._send(500, f"UI file missing: {e}".encode("utf-8"),
                               "text/plain; charset=utf-8")
                    return
                self._send(200, body, "text/html; charset=utf-8")
            elif path in ("/api/state", "/api/dashboard"):
                try:
                    with open(snapshot_path, "r") as f:
                        data = json.load(f)
                except (OSError, ValueError):
                    data = {"waiting": True, "paper_only": True}
                body = json.dumps(data).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            elif path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
            else:
                self._send(404, b'{"error":"not found"}', "application/json")

        def log_message(self, format, *args):
            pass

    return Handler


def start_ui_server(host, port, snapshot_path, html_path=None):
    """Start the local dashboard server in a daemon thread; returns (server, thread)."""
    handler = _make_handler(snapshot_path, html_path or UI_HTML_PATH)
    server = ThreadingHTTPServer((host, int(port)), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever,
                              kwargs={"poll_interval": 0.2}, daemon=True)
    thread.start()
    return server, thread
