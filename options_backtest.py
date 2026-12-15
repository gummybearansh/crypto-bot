#!/usr/bin/env python3
"""Model backtest for the options premium-selling paper bot.

IMPORTANT: this is a MODEL backtest, not real historical option fills.
Binance's public eAPI only exposes currently listed option symbols (expired
contracts return 400) and their kline history is too short/illiquid to rebuild
historical chains, so option prices are generated with Black-Scholes using:

  * real daily spot closes from Binance spot klines
  * real 30-day implied vol history (Deribit DVOL) for BTC/ETH
  * a fixed relative bid/ask spread per leg (default 0.5% half-spread)
  * flat vol across strikes (no skew), daily-close checks only (no intraday)

The entry gates, structure selection, sizing, fees, exits and settlement reuse
the exact functions in options_strategy.py used by the live paper bot.

Usage:
  ./venv/bin/python options_backtest.py
  ./venv/bin/python options_backtest.py --half-spread-pct 1.0 --dte 35
"""
import argparse
import copy
import datetime
import json
import math
import os
import time

import requests

import options_strategy as strat
from options_config import DEFAULT_CONFIG

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "paper_data", "backtest_cache")
DAY_MS = 86_400_000

# Binance options contract specs (from /eapi/v1/exchangeInfo).
CONTRACT_SPECS = {
    "BTCUSDT": {"unit": 1.0, "step_size": 0.01, "min_qty": 0.01},
    "ETHUSDT": {"unit": 1.0, "step_size": 0.01, "min_qty": 0.01},
    "BNBUSDT": {"unit": 1.0, "step_size": 0.01, "min_qty": 0.01},
    "SOLUSDT": {"unit": 1.0, "step_size": 0.01, "min_qty": 0.01},
    "XRPUSDT": {"unit": 100.0, "step_size": 0.01, "min_qty": 0.01},
    "DOGEUSDT": {"unit": 1000.0, "step_size": 0.01, "min_qty": 0.01},
}
DVOL_CURRENCY = {"BTCUSDT": "BTC", "ETHUSDT": "ETH"}


def _day(ms):
    return datetime.datetime.fromtimestamp(ms / 1000.0, tz=datetime.timezone.utc).date()


def _cached_json(name, fetch):
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, name)
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < 12 * 3600:
        with open(path) as f:
            return json.load(f)
    data = fetch()
    with open(path, "w") as f:
        json.dump(data, f)
    return data


def fetch_spot_daily(symbol, limit=1000):
    def fetch():
        r = requests.get("https://api.binance.com/api/v3/klines",
                         params={"symbol": symbol, "interval": "1d", "limit": limit},
                         timeout=20)
        r.raise_for_status()
        return r.json()
    rows = _cached_json(f"spot_{symbol}_1d.json", fetch)
    out = {}
    for r in rows:
        if r and len(r) >= 5:
            out[_day(r[0])] = float(r[4])
    return out


def fetch_dvol_daily(currency, days=1000):
    def fetch():
        now = int(time.time() * 1000)
        start = now - int(days * 86400 * 1000)
        r = requests.get("https://www.deribit.com/api/v2/public/get_volatility_index_data",
                         params={"currency": currency, "start_timestamp": start,
                                 "end_timestamp": now, "resolution": "1D"},
                         timeout=20)
        r.raise_for_status()
        return r.json()["result"]["data"]
    rows = _cached_json(f"dvol_{currency}_1d.json", fetch)
    return {_day(r[0]): float(r[4]) / 100.0 for r in rows if r and len(r) >= 5}


def build_synthetic_chain(underlying, spot, iv, dte_days, half_spread, unit,
                          step_size, min_qty, expiry_date):
    """Flat-vol BS chain with symmetric relative bid/ask spread around mid."""
    t = max(dte_days, 0.0) / 365.0
    chain = []
    factors = [0.60 + 0.025 * i for i in range(37)]  # 0.60S .. 1.50S
    for f in factors:
        strike = round(spot * f, 6)
        for side in ("PUT", "CALL"):
            mid = strat.bs_price(spot, strike, t, iv, side)
            if mid <= 1e-9:
                continue
            delta = strat.bs_delta(spot, strike, t, iv, side)
            bid = mid * (1.0 - half_spread)
            ask = mid * (1.0 + half_spread)
            chain.append({
                "symbol": f"{underlying}-{expiry_date.isoformat()}-{strike:g}-{side[0]}",
                "underlying": underlying, "side": side, "strike": strike,
                "expiry_ms": 0, "dte_days": dte_days, "mark": mid,
                "mark_iv": iv, "delta": delta, "theta": 0.0, "gamma": 0.0,
                "vega": 0.0, "bid": bid, "ask": ask, "last": mid,
                "unit": unit, "step_size": step_size, "min_qty": min_qty,
            })
    return chain


def leg_mid(leg, spot, iv, dte_days):
    return strat.bs_price(spot, leg["strike"], max(dte_days, 0.0) / 365.0,
                          iv, leg["side"])


def closing_quotes_at(legs, spot, iv, dte_days, half_spread):
    """Return (closing_prices_by_symbol, closing_debit_per_unit)."""
    prices = {}
    debit = 0.0
    for leg in legs:
        mid = leg_mid(leg, spot, iv, dte_days)
        if leg["action"] == "SELL":
            px = mid * (1.0 + half_spread)
            debit += px
        else:
            px = mid * (1.0 - half_spread)
            debit -= px
        prices[leg["symbol"]] = px
    return prices, max(0.0, debit)


def run_backtest(underlyings=("BTCUSDT", "ETHUSDT"), start_balance=108.37,
                 half_spread_pct=0.5, alt_half_spread_pct=4.0,
                 entry_dte=35.0, alt_entry_dte=9.0, start=None, end=None,
                 verbose=True):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["underlyings"] = list(underlyings)
    cfg["paper_starting_balance"] = float(start_balance)
    cfg["paper_starting_currency"] = "USD"
    half_spread = half_spread_pct / 100.0
    alt_half_spread = alt_half_spread_pct / 100.0

    def half_spread_for(u):
        return half_spread if u in DVOL_CURRENCY else alt_half_spread

    def dte_for(u):
        return entry_dte if u in DVOL_CURRENCY else alt_entry_dte

    # Always load BTC/ETH market IV so altcoins can use the market-width proxy.
    traded = list(underlyings)
    data_syms = list(dict.fromkeys(traded + ["BTCUSDT", "ETHUSDT"]))
    spot_series, rv_series, iv_series = {}, {}, {}
    dates_set = None
    for u in data_syms:
        spot = fetch_spot_daily(u)
        spot_series[u] = spot
        # trailing RV30 for each spot date
        s_dates = sorted(spot)
        closes = []
        rv = {}
        for d in s_dates:
            closes.append(spot[d])
            val = strat.realized_vol(closes, 30)
            if val is not None:
                rv[d] = val
        rv_series[u] = rv
        iv_series[u] = fetch_dvol_daily(DVOL_CURRENCY[u]) if u in DVOL_CURRENCY else None
        if u in traded:
            dates_set = set(s_dates) if dates_set is None else dates_set & set(s_dates)
    dates = sorted(dates_set)
    if start:
        dates = [d for d in dates if d >= datetime.date.fromisoformat(start)]
    if end:
        dates = [d for d in dates if d <= datetime.date.fromisoformat(end)]

    # For altcoins without DVOL: IV = RV30_alt * market implied/realized ratio
    # (average richness of BTC & ETH DVOL vs their RV30 on the same day).
    btc_rv, eth_rv = rv_series.get("BTCUSDT", {}), rv_series.get("ETHUSDT", {})
    btc_iv, eth_iv = iv_series.get("BTCUSDT"), iv_series.get("ETHUSDT")
    proxy_ratio = {}
    if btc_iv and eth_iv:
        for d in dates:
            rvs = [x for x in (btc_rv.get(d), eth_rv.get(d)) if x]
            ivs = [x for x in (btc_iv.get(d), eth_iv.get(d)) if x]
            if rvs and ivs:
                proxy_ratio[d] = (sum(ivs) / len(ivs)) / (sum(rvs) / len(rvs))

    def atm_iv_for(u, d):
        if iv_series.get(u):
            return iv_series[u].get(d)
        if proxy_ratio.get(d) and rv_series[u].get(d):
            return rv_series[u][d] * proxy_ratio[d]
        return None

    # Precompute trailing IV history per coin (up to each date).
    iv_hist = {u: [] for u in underlyings}
    gate_cache = {}
    for d in dates:
        for u in underlyings:
            iv = atm_iv_for(u, d)
            if iv:
                iv_hist[u].append(iv)
                gate_cache[(u, d)] = (iv, strat.compute_iv_metrics(iv_hist[u], 365))

    cash = float(start_balance)
    positions = {}
    trades = []
    equity_curve = []
    skip_counts = {}
    last_exit_day = {}

    def bump(d):
        skip_counts[d] = skip_counts.get(d, 0) + 1

    for d in dates:
        # 1) manage open positions (daily close)
        exited_today = set()
        for u in list(positions):
            pos = positions[u]
            spot = spot_series[u][d]
            iv = atm_iv_for(u, d) or pos["last_iv"]
            dte = (pos["expiry_date"] - d).days
            if dte <= 0:
                loss_unit = strat.settlement_loss_per_unit(pos["structure"], spot)
                loss_total = loss_unit * pos["unit"] * pos["qty"]
                cash -= loss_total
                pnl = pos["credit_total"] - loss_total - pos["entry_fees"]
                trades.append({
                    "underlying": u, "kind": pos["structure"]["kind"],
                    "entry_date": pos["entry_date"].isoformat(), "exit_date": d.isoformat(),
                    "dte_entry": pos["entry_dte"], "held_days": (d - pos["entry_date"]).days,
                    "qty": pos["qty"], "credit_total": pos["credit_total"],
                    "exit_total": loss_total, "entry_fees": pos["entry_fees"],
                    "exit_fees": 0.0, "realized_pnl": pnl,
                    "max_loss_total": pos["max_loss_total"],
                    "return_on_risk_pct": (pnl / pos["max_loss_total"] * 100.0
                                           if pos["max_loss_total"] > 0 else None),
                    "exit_reason": "expired", "entry_iv": pos["entry_iv"],
                    "entry_rv30": pos["entry_rv30"], "entry_vrp": pos["entry_vrp"],
                    "entry_iv_rank": pos["entry_iv_rank"], "entry_spot": pos["entry_spot"],
                    "exit_spot": spot,
                })
                del positions[u]
                exited_today.add(u)
                last_exit_day[u] = d
                continue

            prices, debit = closing_quotes_at(pos["structure"]["legs"], spot, iv, dte,
                                              half_spread_for(u))
            pos["last_debit"] = debit
            pos["last_iv"] = iv
            reason = strat.exit_reason(pos["credit_per_unit"], debit, dte, cfg)
            if reason:
                qty_units = pos["unit"] * pos["qty"]
                exit_fees = strat.estimate_leg_fees(pos["structure"]["legs"], prices,
                                                    qty_units, spot, cfg)
                exit_total = debit * qty_units
                cash -= exit_total + exit_fees
                pnl = pos["credit_total"] - exit_total - pos["entry_fees"] - exit_fees
                trades.append({
                    "underlying": u, "kind": pos["structure"]["kind"],
                    "entry_date": pos["entry_date"].isoformat(), "exit_date": d.isoformat(),
                    "dte_entry": pos["entry_dte"], "held_days": (d - pos["entry_date"]).days,
                    "qty": pos["qty"], "credit_total": pos["credit_total"],
                    "exit_total": exit_total, "entry_fees": pos["entry_fees"],
                    "exit_fees": exit_fees, "realized_pnl": pnl,
                    "max_loss_total": pos["max_loss_total"],
                    "return_on_risk_pct": (pnl / pos["max_loss_total"] * 100.0
                                           if pos["max_loss_total"] > 0 else None),
                    "exit_reason": reason, "entry_iv": pos["entry_iv"],
                    "entry_rv30": pos["entry_rv30"], "entry_vrp": pos["entry_vrp"],
                    "entry_iv_rank": pos["entry_iv_rank"], "entry_spot": pos["entry_spot"],
                    "exit_spot": spot,
                })
                del positions[u]
                exited_today.add(u)
                last_exit_day[u] = d

        def mark_equity():
            eq = cash
            for p in positions.values():
                eq += (p["credit_per_unit"] - p["last_debit"]) * p["unit"] * p["qty"] - p["entry_fees"]
            return eq

        # 2) scan for entries
        for u in underlyings:
            if u in positions or u in exited_today:
                continue
            spot = spot_series[u].get(d)
            rv30 = rv_series[u].get(d)
            if spot is None or rv30 is None or (u, d) not in gate_cache:
                bump("no data / warmup")
                continue
            if len(positions) >= int(cfg["max_open_positions"]):
                bump("max open positions")
                continue
            iv, im = gate_cache[(u, d)]
            gates = strat.evaluate_edge_gates(iv, rv30, im, cfg)
            if not gates["passed"]:
                bump("edge gate: " + gates["reasons"][0].split(" (")[0])
                continue
            spec = CONTRACT_SPECS[u]
            dte_u = dte_for(u)
            hs_u = half_spread_for(u)
            expiry_date = d + datetime.timedelta(days=int(round(dte_u)))
            chain = build_synthetic_chain(u, spot, iv, dte_u, hs_u,
                                          spec["unit"], spec["step_size"],
                                          spec["min_qty"], expiry_date)
            structure, err = strat.build_structure(chain, spot, iv, dte_u, cfg)
            if not structure:
                bump("no structure: " + (err or "unknown"))
                continue
            eq = mark_equity()
            total_risk = sum(p["max_loss_total"] for p in positions.values())
            group_risk = total_risk  # all crypto in one correlated group
            max_total = eq * cfg["max_portfolio_risk_pct"] / 100.0
            max_group = eq * cfg["max_group_risk_pct"] / 100.0
            allowed = min(eq * cfg["risk_per_trade_pct"] / 100.0,
                          max_total - total_risk, max_group - group_risk)
            if allowed <= 0:
                bump("risk cap reached")
                continue
            max_loss_contract = structure["max_loss_per_unit"] * structure["unit"]
            qty = strat.size_position_by_dollars(allowed, max_loss_contract,
                                                 structure["step_size"], structure["min_qty"])
            if qty <= 0:
                bump("risk budget too small for min lot")
                continue
            qty_units = qty * structure["unit"]
            entry_prices = {leg["symbol"]: leg["entry_price"] for leg in structure["legs"]}
            entry_fees = strat.estimate_leg_fees(structure["legs"], entry_prices,
                                                 qty_units, spot, cfg)
            credit_per_unit = structure["credit"]
            credit_total = credit_per_unit * qty_units
            max_loss_total = structure["max_loss_per_unit"] * qty_units
            _, initial_debit = closing_quotes_at(structure["legs"], spot, iv, dte_u, hs_u)
            cash += credit_total - entry_fees
            positions[u] = {
                "entry_date": d, "expiry_date": expiry_date, "entry_dte": dte_u,
                "structure": structure, "qty": qty, "unit": structure["unit"],
                "credit_per_unit": credit_per_unit, "credit_total": credit_total,
                "entry_fees": entry_fees, "max_loss_total": max_loss_total,
                "last_debit": initial_debit, "last_iv": iv,
                "entry_iv": iv, "entry_rv30": rv30, "entry_vrp": gates["vrp"],
                "entry_iv_rank": gates.get("iv_rank"), "entry_spot": spot,
            }
            if verbose:
                print(f"  ENTER {d} {u:<8} {structure['kind']:<18} qty={qty:g} "
                      f"credit=${credit_total:.3f} fees=${entry_fees:.3f} "
                      f"maxloss=${max_loss_total:.2f} IV={iv*100:.1f}% RV={rv30*100:.1f}% "
                      f"VRP={(gates['vrp'] or 0)*100:+.1f}pts")

        equity_curve.append((d, mark_equity()))

    # -- stats -------------------------------------------------------------
    final_eq = equity_curve[-1][1] if equity_curve else start_balance
    peak = start_balance
    max_dd = 0.0
    for _, eq in equity_curve:
        peak = max(peak, eq)
        if peak > 0:
            max_dd = max(max_dd, (peak - eq) / peak * 100.0)
    pnls = [t["realized_pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    by_reason = {}
    for t in trades:
        by_reason[t["exit_reason"]] = by_reason.get(t["exit_reason"], 0) + 1
    summary = {
        "period": [dates[0].isoformat() if dates else None,
                   dates[-1].isoformat() if dates else None],
        "days": len(dates),
        "underlyings": list(underlyings),
        "start_balance": start_balance,
        "final_equity": final_eq,
        "total_pnl": final_eq - start_balance,
        "return_pct": (final_eq - start_balance) / start_balance * 100.0 if start_balance else 0.0,
        "max_drawdown_pct": max_dd,
        "trades": len(trades),
        "open_positions_end": len(positions),
        "wins": len(wins), "losses": len(losses),
        "win_rate": (len(wins) / len(trades) * 100.0) if trades else None,
        "avg_win": (gross_win / len(wins)) if wins else 0.0,
        "avg_loss": (gross_loss / len(losses)) if losses else 0.0,
        "profit_factor": (gross_win / gross_loss) if gross_loss > 0 else None,
        "ev_per_trade": (sum(pnls) / len(pnls)) if pnls else 0.0,
        "total_fees": sum(t["entry_fees"] + t["exit_fees"] for t in trades),
        "by_exit_reason": by_reason,
        "by_underlying": {u: {
            "trades": sum(1 for t in trades if t["underlying"] == u),
            "pnl": sum(t["realized_pnl"] for t in trades if t["underlying"] == u),
        } for u in underlyings},
        "half_spread_pct": half_spread_pct,
        "alt_half_spread_pct": alt_half_spread_pct,
        "entry_dte": entry_dte,
        "alt_entry_dte": alt_entry_dte,
        "skips_during_period": skip_counts,
    }
    return summary, trades, equity_curve


def main():
    ap = argparse.ArgumentParser(description="Model backtest of the options paper bot")
    ap.add_argument("--underlyings", default="BTCUSDT,ETHUSDT")
    ap.add_argument("--start-balance", type=float, default=108.37)
    ap.add_argument("--half-spread-pct", type=float, default=0.5,
                    help="per-leg half bid/ask spread for BTC/ETH as %% of mid (default 0.5)")
    ap.add_argument("--alt-half-spread-pct", type=float, default=4.0,
                    help="per-leg half spread for altcoins %% of mid (default 4.0)")
    ap.add_argument("--dte", type=float, default=35.0)
    ap.add_argument("--alt-dte", type=float, default=9.0)
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    underlyings = tuple(x.strip().upper() for x in args.underlyings.split(",") if x.strip())
    summary, trades, _ = run_backtest(
        underlyings=underlyings, start_balance=args.start_balance,
        half_spread_pct=args.half_spread_pct,
        alt_half_spread_pct=args.alt_half_spread_pct,
        entry_dte=args.dte, alt_entry_dte=args.alt_dte,
        start=args.start, end=args.end, verbose=not args.quiet)
    print("\n=== BACKTEST SUMMARY ===")
    for k in ("period", "days", "underlyings", "start_balance", "final_equity",
              "total_pnl", "return_pct", "max_drawdown_pct", "trades",
              "open_positions_end", "wins", "losses", "win_rate", "avg_win",
              "avg_loss", "profit_factor", "ev_per_trade", "total_fees",
              "by_exit_reason", "by_underlying", "half_spread_pct",
              "alt_half_spread_pct", "entry_dte", "alt_entry_dte"):
        print(f"  {k}: {summary[k]}")


if __name__ == "__main__":
    main()
