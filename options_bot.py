#!/usr/bin/env python3
"""Binance options premium-selling PAPER bot.

Implements the framework from @MikeTheTrader's "How to Trade Options to Make
Consistent Income": sell defined-risk option premium (credit spreads / iron
condors) at 30-45 DTE when implied vol is rich versus realized vol, size by max
loss, take profit around 50% of credit, cut losses at 2x credit, close before
the final week, and track EV / win rate / Kelly / confidence intervals.

PAPER ONLY: this script never sends orders. It simulates fills from live public
Binance options bid/ask quotes and stores state under paper_data/.

Commands:
  python options_bot.py run [--once]   run paper loop (or a single cycle)
  python options_bot.py ui             run loop + minimal local web dashboard
  python options_bot.py scan           read-only view of current candidates
  python options_bot.py status         paper account + open positions
  python options_bot.py report         performance stats / Kelly / drawdown
  python options_bot.py reset --yes    reset paper account (keeps IV history)
"""
import argparse
import os
import sys
import time
from datetime import datetime, timezone

from options_config import load_config
from options_market import BinanceOptionsMarket, MarketDataError
from options_paper import PaperBroker
import options_strategy as strat

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DAY_MS = 86_400_000


# --------------------------------------------------------------------------
# formatting / logging helpers
# --------------------------------------------------------------------------
def fmt_money(x, digits=2):
    if x is None:
        return "n/a"
    return f"${x:,.{digits}f}"


def fmt_pct(x, digits=1):
    if x is None:
        return "n/a"
    return f"{x * 100:.{digits}f}%"


def signed_money(x):
    if x is None:
        return "n/a"
    return f"{'+' if x >= 0 else '-'}${abs(x):,.2f}"


def fmt_duration(seconds):
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def fmt_ts(ms):
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def fmt_date(ms):
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def resolve_paths(cfg):
    data_dir = cfg["data_dir"]
    if not os.path.isabs(data_dir):
        data_dir = os.path.join(BASE_DIR, data_dir)
    return {
        "data_dir": data_dir,
        "state_path": os.path.join(data_dir, "paper_state.json"),
        "iv_history_path": os.path.join(data_dir, "iv_history.json"),
        "log_path": os.path.join(data_dir, "options_bot.log"),
    }


def make_file_logger(data_dir):
    """Append timestamped event lines to paper_data/options_bot.log (no console output)."""
    os.makedirs(data_dir, exist_ok=True)
    log_path = os.path.join(data_dir, "options_bot.log")

    def log(msg):
        line = f"[{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
        try:
            with open(log_path, "a") as f:
                f.write(line + "\n")
        except OSError:
            pass

    return log


def resolve_starting_balance(cfg, market):
    """Convert paper_starting_balance to USD if paper_starting_currency is INR."""
    currency = str(cfg.get("paper_starting_currency", "USD")).upper()
    amount = float(cfg["paper_starting_balance"])
    if currency == "INR":
        rate, source = market.get_usd_inr_rate(
            fallback=float(cfg.get("usd_inr_fallback", 92.0)))
        usd = round(amount / rate, 2)
        cfg["paper_starting_balance"] = usd
        cfg["paper_starting_balance_inr"] = amount
        cfg["usd_inr_rate"] = rate
        cfg["fx_source"] = source
        return {"currency": "INR", "inr": amount, "usd": usd,
                "rate": rate, "source": source}
    cfg["paper_starting_balance"] = amount
    cfg["usd_inr_rate"] = None
    cfg["paper_starting_balance_inr"] = None
    return {"currency": currency, "usd": amount, "rate": None, "source": "explicit"}


def structure_compact(s):
    be = " / ".join(f"{b:,.0f}" if b >= 100 else f"{b:,.2f}" for b in s.get("breakevens", []))
    unit = float(s.get("unit", 1.0))
    return (f"{structure_label(s)} | credit {fmt_money(s['credit'] * unit)}/contract | "
            f"max loss {fmt_money(s['max_loss_per_unit'] * unit)}/contract | "
            f"c/w {s['credit_to_width'] * 100:.0f}% | BE {be}")


def structure_label(s):
    parts = []
    for sp in s.get("spreads", []):
        suffix = "P" if sp["type"] == "put_spread" else "C"
        parts.append(f"{sp['short_strike']:g}{suffix}/{sp['long_strike']:g}{suffix}")
    return f"{s['kind']} " + " + ".join(parts)


def structure_summary(s):
    em_mult = ", ".join(
        f"{k}={v:.2f}x" if v is not None else f"{k}=n/a"
        for k, v in s.get("short_strikes_em_multiple", {}).items())
    inside = ", ".join(f"{k}={'inside' if v else 'outside'}"
                       for k, v in s.get("short_strikes_inside_em", {}).items())
    be = " / ".join(f"{b:,.2f}" for b in s.get("breakevens", []))
    unit = float(s.get("unit", 1.0))
    unit_note = f" | unit={unit:g}" if unit != 1 else ""
    return (f"{structure_label(s)} | credit={fmt_money(s['credit'] * unit)}/contract | "
            f"width={s['width']:g} | max_loss={fmt_money(s['max_loss_per_unit'] * unit)}/contract | "
            f"credit/width={s['credit_to_width'] * 100:.1f}% | BE={be}{unit_note} | "
            f"EM_multiple: {em_mult} ({inside}) | guide PoP~{s.get('pop_est', 0) * 100:.0f}%")


# --------------------------------------------------------------------------
# per-underlying analysis
# --------------------------------------------------------------------------
def analyze_underlying(underlying, cfg, market, broker, now_ms, record_iv):
    spot = market.get_index(underlying)
    min_dte, max_dte = float(cfg["min_dte"]), float(cfg["max_dte"])
    fallback_min = None
    if cfg.get("allow_short_dated_fallback"):
        fallback_min = max(float(cfg.get("fallback_min_dte", 8.0)),
                           float(cfg["close_before_dte"]) + 0.01)
    expiry, chain, exps = market.get_chain(
        underlying, now_ms, min_dte, max_dte, fallback_min_dte=fallback_min)
    if not chain or expiry is None:
        avail = ", ".join(f"{(e - now_ms) / DAY_MS:.1f}d" for e in exps) or "none"
        if fallback_min is not None:
            err = (f"no expiry in {min_dte:.0f}-{max_dte:.0f} DTE or "
                   f"{fallback_min:g}+ DTE fallback (available: {avail})")
        else:
            err = (f"no expiry in {min_dte:.0f}-{max_dte:.0f} DTE window "
                   f"(available: {avail})")
        return {"underlying": underlying, "spot": spot, "error": err}
    dte_days = (expiry - now_ms) / DAY_MS
    expiry_fallback = dte_days < min_dte - 1e-9
    atm_iv = strat.atm_iv_from_chain(chain, spot)
    iv_metrics = broker.iv_metrics(underlying, atm_iv, now_ms, record=record_iv)
    rv30, rv_err = None, None
    try:
        closes = market.get_spot_closes(underlying, "1d", int(cfg["kline_lookback_days"]) + 1)
        rv30 = strat.realized_vol(closes, int(cfg["kline_lookback_days"]))
    except MarketDataError as e:
        rv_err = str(e)
    gates = strat.evaluate_edge_gates(atm_iv, rv30, iv_metrics, cfg)
    structure, build_error = None, None
    try:
        structure, build_error = strat.build_structure(chain, spot, atm_iv, dte_days, cfg)
    except Exception as e:  # keep one bad chain from crashing the cycle
        build_error = f"strategy error: {e!r}"
    return {
        "underlying": underlying, "spot": spot, "expiry": expiry, "dte_days": dte_days,
        "expiry_fallback": expiry_fallback,
        "chain": chain, "atm_iv": atm_iv, "iv_metrics": iv_metrics, "rv30": rv30,
        "rv_err": rv_err, "gates": gates, "structure": structure, "build_error": build_error,
    }


def log_analysis(a, cfg, log):
    u = a["underlying"]
    if a.get("error"):
        log(f"[{u}] {a['error']}")
        return
    im = a["iv_metrics"]
    g = a["gates"]
    em = strat.expected_move(a["spot"], a["atm_iv"] or 0.0, a["dte_days"])
    rank_s = "n/a" if im["iv_rank"] is None else f"{im['iv_rank']:.1f}"
    pct_s = "n/a" if im["iv_percentile"] is None else f"{im['iv_percentile']:.1f}%"
    vrp_s = "n/a" if g["vrp"] is None else f"{g['vrp'] * 100:+.1f} pts"
    fallback_s = " [short-dated fallback]" if a.get("expiry_fallback") else ""
    log(f"[{u}] spot={a['spot']:,.2f} expiry={fmt_date(a['expiry'])} "
        f"({a['dte_days']:.1f} DTE{fallback_s}) | "
        f"ATM_IV={fmt_pct(a['atm_iv'])} RV30={fmt_pct(a['rv30'])} VRP={vrp_s} | "
        f"IV_rank={rank_s} IV_pct={pct_s} ({im['n']}d history) | expected_move=±{em:,.2f}")
    if g["iv_rank_applied"]:
        log(f"   IV-rank gate applied: rank {im['iv_rank']:.1f} vs min {cfg['min_iv_rank']:.0f} "
            f"(history {im['n']}d >= {cfg['min_iv_history_days']}d)")
    elif cfg["require_iv_rank"]:
        log(f"   IV-rank gate not yet active: {im['n']}d history < {cfg['min_iv_history_days']}d "
            f"required (VRP gate only)")
    if a["structure"]:
        log(f"   candidate: {structure_summary(a['structure'])}")
    else:
        log(f"   no structure: {a['build_error']}")
    if g["passed"]:
        log("   edge gate: PASS")
    else:
        log(f"   edge gate: FAIL — {'; '.join(g['reasons'])}")


# --------------------------------------------------------------------------
# cycle
# --------------------------------------------------------------------------
def run_cycle(cfg, market, broker, execute, log):
    now_ms = int(time.time() * 1000)
    market.begin_cycle()
    equity = broker.equity()
    mode = "RUN" if execute else "SCAN"
    log(f"--- {mode} {fmt_ts(now_ms)} | paper equity {fmt_money(equity)} | "
        f"open positions {len(broker.state['positions'])} ---")

    held = [p["underlying"] for p in broker.state["positions"].values()]
    underlyings = list(dict.fromkeys(list(cfg["underlyings"]) + held))

    # 1) manage open positions (execute mode only)
    if execute:
        for u in underlyings:
            positions = broker.positions_for(u)
            if not positions:
                continue
            try:
                quotes = market.get_quotes(u)
                spot = market.get_index(u)
            except MarketDataError as e:
                log(f"[{u}] WARN market data failed during position management: {e} — holding")
                continue
            for pos in list(positions):
                if now_ms >= pos["expiry_ms"]:
                    settle_px = None
                    try:
                        settle_px = market.get_settlement_price(u, pos["expiry_ms"])
                    except MarketDataError:
                        pass
                    if settle_px is None:
                        settle_px = spot
                    rec = broker.settle_position(pos, settle_px, now_ms, spot=spot)
                    log(f"[EXIT] {rec['id']} expired settlement={settle_px:,.2f} "
                        f"pnl={fmt_money(rec['realized_pnl'])} "
                        f"({rec['return_on_risk_pct']:+.1f}% of risk) reason=expired")
                    continue
                debit = broker.update_mark(pos, quotes, now_ms)
                if debit is None:
                    log(f"[{u}] WARN no quotes to mark {pos['id']} — holding")
                    continue
                dte = (pos["expiry_ms"] - now_ms) / DAY_MS
                reason = strat.exit_reason(pos["credit_per_unit"], debit, dte, cfg)
                if reason:
                    credit = pos["credit_per_unit"]
                    rec = broker.close_position(pos, quotes, reason, now_ms, spot=spot)
                    if rec:
                        log(f"[EXIT] {rec['id']} reason={reason} debit={debit:.2f} credit={credit:.2f} "
                            f"dte={dte:.1f} pnl={fmt_money(rec['realized_pnl'])} "
                            f"({rec['return_on_risk_pct']:+.1f}% of risk)")

    # 2) analyze configured underlyings
    analyses = {}
    for u in cfg["underlyings"]:
        try:
            analyses[u] = analyze_underlying(
                u, cfg, market, broker, now_ms, record_iv=execute)
        except MarketDataError as e:
            log(f"[{u}] WARN market data failed during scan: {e}")
            analyses[u] = {"underlying": u, "error": f"market data failed: {e}"}

    # 3a) scan mode: read-only preview
    if not execute:
        equity = broker.equity()
        for u, a in analyses.items():
            log_analysis(a, cfg, log)
            s = a.get("structure")
            if s:
                qty = strat.size_position_by_dollars(
                    equity * cfg["risk_per_trade_pct"] / 100.0,
                    s["max_loss_per_unit"] * s["unit"], s["step_size"], s["min_qty"])
                risk_amt = qty * s["max_loss_per_unit"] * s["unit"]
                if not a["gates"]["passed"]:
                    verdict = "would SKIP (edge gate)"
                elif qty <= 0:
                    verdict = "would SKIP (risk budget too small for min lot)"
                else:
                    verdict = "would ENTER"
                log(f"   preview size: qty={qty:g} contracts | risk={fmt_money(risk_amt)} "
                    f"({cfg['risk_per_trade_pct']:.1f}% of {fmt_money(equity)} equity) | {verdict}")
        log(f"--- scan complete | paper equity {fmt_money(broker.equity())} | no state changed ---")
        return {"now_ms": now_ms, "analyses": analyses, "events": []}

    # 3b) execute mode: entries
    equity = broker.equity()
    for u, a in analyses.items():
        log_analysis(a, cfg, log)
        if a.get("error"):
            a["decision"] = "skipped: no qualifying expiry"
            continue
        g, s = a["gates"], a.get("structure")
        if not g["passed"]:
            a["decision"] = "skipped: edge gate not met"
            log(f"   SKIP: edge gate — {'; '.join(g['reasons'])}")
            continue
        if not s:
            a["decision"] = "skipped: no qualifying structure"
            log(f"   SKIP: no qualifying structure — {a.get('build_error')}")
            continue
        if broker.positions_for(u):
            a["decision"] = "in position"
            log(f"   SKIP: already have an open position in {u}")
            continue
        last_exit = broker.state["last_exit_ts"].get(u)
        cooldown_ms = float(cfg["reentry_cooldown_hours"]) * 3_600_000.0
        if last_exit and now_ms - last_exit < cooldown_ms:
            rem_h = (cooldown_ms - (now_ms - last_exit)) / 3_600_000.0
            a["decision"] = f"skipped: re-entry cooldown ({rem_h:.1f}h left)"
            log(f"   SKIP: re-entry cooldown after last exit ({rem_h:.1f}h remaining)")
            continue
        if len(broker.state["positions"]) >= int(cfg["max_open_positions"]):
            a["decision"] = "skipped: max open positions reached"
            log(f"   SKIP: max open positions reached ({cfg['max_open_positions']})")
            continue
        total_risk = broker.total_open_risk()
        group_risk = broker.group_open_risk(u)
        max_total = equity * cfg["max_portfolio_risk_pct"] / 100.0
        max_group = equity * cfg["max_group_risk_pct"] / 100.0
        allowed = min(equity * cfg["risk_per_trade_pct"] / 100.0,
                      max_total - total_risk, max_group - group_risk)
        if allowed <= 0:
            a["decision"] = "skipped: risk cap reached"
            log(f"   SKIP: risk cap reached (portfolio risk {fmt_money(total_risk)}/"
                f"{fmt_money(max_total)}, correlated group risk {fmt_money(group_risk)}/"
                f"{fmt_money(max_group)})")
            continue
        max_loss_per_contract = s["max_loss_per_unit"] * s["unit"]
        qty = strat.size_position_by_dollars(
            allowed, max_loss_per_contract, s["step_size"], s["min_qty"])
        if qty <= 0:
            a["decision"] = "skipped: risk budget too small for min lot"
            log(f"   SKIP: risk budget {fmt_money(allowed)} too small for min lot "
                f"(max loss/contract {fmt_money(max_loss_per_contract)}, min qty {s['min_qty']:g})")
            continue
        meta = {
            "underlying": u, "now_ms": now_ms, "expiry_ms": a["expiry"],
            "dte_days": a["dte_days"], "atm_iv": a["atm_iv"],
            "iv_rank": g["iv_rank"], "iv_percentile": g["iv_percentile"],
            "vrp": g["vrp"], "rv30": a["rv30"], "equity": equity,
        }
        try:
            quotes = market.get_quotes(u)
            pos = broker.open_position(s, qty, a["spot"], quotes, meta)
        except MarketDataError as e:
            a["decision"] = "skipped: market data failed while opening"
            log(f"   SKIP: market data failed while opening: {e}")
            continue
        a["decision"] = "entered"
        tp_total = pos["take_profit_debit"] * pos["unit"] * pos["qty"]
        sl_total = pos["stop_loss_debit"] * pos["unit"] * pos["qty"]
        log(f"[ENTRY] {u} {pos['id']} qty={qty:g} credit={fmt_money(pos['credit_total'])} "
            f"fees={fmt_money(pos['entry_fees'])} max_loss={fmt_money(pos['max_loss_total'])} "
            f"({pos['risk_pct']:.2f}% equity) | TP debit<={fmt_money(tp_total)} | "
            f"SL debit>={fmt_money(sl_total)} | time exit<={cfg['close_before_dte']:g} DTE")

    eq = broker.snapshot_equity(now_ms)
    log(f"--- cycle done | paper equity {fmt_money(eq)} | cash {fmt_money(broker.state['cash'])} | "
        f"open risk {fmt_money(broker.total_open_risk())} ---")
    return {"now_ms": now_ms, "analyses": analyses, "events": []}


# --------------------------------------------------------------------------
# live dashboard
# --------------------------------------------------------------------------
def render_dashboard(cfg, broker, res, cycle_no, started_ms=None, loop_seconds=None):
    st = broker.state
    now_ms = res.get("now_ms", int(time.time() * 1000))
    analyses = res.get("analyses", {})
    events = res.get("events", [])
    stats = strat.summarize_trades(st["closed_trades"])
    start = float(st["starting_balance"])
    eq = broker.equity()
    cash = float(st["cash"])
    positions = list(st["positions"].values())
    realized = sum(float(t["realized_pnl"]) for t in st["closed_trades"])
    unrealized = sum(
        (p["credit_per_unit"] - p["last_debit_per_unit"]) * p["unit"] * p["qty"]
        - p["entry_fees"] for p in positions)
    total_pnl = eq - start
    ret_pct = (total_pnl / start * 100.0) if start > 0 else 0.0
    open_risk = broker.total_open_risk()
    risk_pct = (open_risk / eq * 100.0) if eq > 0 else 0.0
    peak = float(st.get("peak_equity", eq))
    dd = float(st.get("max_drawdown_pct", 0.0))
    recov = (dd / (100.0 - dd) * 100.0) if dd < 100 else None
    taken = len(st["closed_trades"]) + len(positions)
    W = 92
    lines = []
    lines.append("═" * W)
    lines.append("  OPTIONS PAPER BOT  ·  premium-selling framework  ·  PAPER ONLY — no orders placed")
    uptime = fmt_duration((now_ms - started_ms) / 1000.0) if started_ms else "—"
    interval_s = f"{loop_seconds:g}s" if loop_seconds else f"{float(cfg.get('loop_seconds', 60)):g}s"
    lines.append(f"  Cycle #{cycle_no}  |  {fmt_ts(now_ms)}  |  every {interval_s}  |  up {uptime}")
    lines.append("═" * W)

    # ---- account ----
    lines.append(" ACCOUNT")
    pnl_s = signed_money(total_pnl) + f" ({ret_pct:+.2f}%)"
    lines.append(f"   {'Equity':<15}{fmt_money(eq):>13}      {'Starting balance':<19}{fmt_money(start):>13}")
    lines.append(f"   {'Cash':<15}{fmt_money(cash):>13}      {'Total P/L':<19}{pnl_s:>19}")
    lines.append(f"   {'Realized P/L':<15}{signed_money(realized):>13}      {'Unrealized P/L':<19}{signed_money(unrealized):>19}")
    dd_s = f"{dd:.2f}%" + (f" (recover +{recov:.2f}%)" if recov is not None else "")
    lines.append(f"   {'Open risk':<15}{fmt_money(open_risk):>13}      {'Open risk %':<19}{(f'{risk_pct:.1f}% of equity'):>19}")
    lines.append(f"   {'Peak equity':<15}{fmt_money(peak):>13}      {'Max drawdown':<19}{dd_s:>19}")
    if st.get("starting_balance_inr") and st.get("usd_inr_rate"):
        src_s = f" ({st['fx_source']})" if st.get("fx_source") else ""
        lines.append(f"   Balance: ₹{st['starting_balance_inr']:,.0f} INR = {fmt_money(start)} USD "
                     f"@ {st['usd_inr_rate']:.4f} USD/INR{src_s}")
    if stats["n"] > 0:
        wr_s = (f"{stats['win_rate'] * 100:.1f}% (95% CI {stats['win_rate_ci_low'] * 100:.1f}–"
                f"{stats['win_rate_ci_high'] * 100:.1f}%)")
        ev_s = signed_money(stats["ev_per_trade"])
    else:
        wr_s, ev_s = "n/a", "n/a"
    pf_s = f"{stats['profit_factor']:.2f}" if stats["profit_factor"] is not None else "n/a"
    lines.append(f"   Trades taken {taken}  |  open {len(positions)}  |  closed {stats['n']}  |  "
                 f"Win rate {wr_s}  |  EV/trade {ev_s}  |  PF {pf_s}")
    lines.append(f"   Plan: risk {cfg['risk_per_trade_pct']:g}% equity/trade "
                 f"(caps {cfg['max_portfolio_risk_pct']:g}% portfolio / {cfg['max_group_risk_pct']:g}% correlated)  |  "
                 f"TP {cfg['take_profit_pct']:g}% credit  |  SL {cfg['stop_loss_credit_multiple']:g}x credit  |  "
                 f"exit ≤{cfg['close_before_dte']:g} DTE")

    # ---- open positions ----
    lines.append("")
    if positions:
        lines.append(f" OPEN POSITIONS ({len(positions)})  ·  open risk {fmt_money(open_risk)} "
                     f"({risk_pct:.1f}% of equity)")
        for i, p in enumerate(sorted(positions, key=lambda x: (x["underlying"], x["opened_at_ms"])), 1):
            s = p["structure"]
            dte = max(0.0, (p["expiry_ms"] - now_ms) / DAY_MS)
            unreal = ((p["credit_per_unit"] - p["last_debit_per_unit"]) * p["unit"] * p["qty"]
                      - p["entry_fees"])
            ror = (unreal / p["max_loss_total"] * 100.0) if p["max_loss_total"] > 0 else 0.0
            debit_total = p["last_debit_per_unit"] * p["unit"] * p["qty"]
            unit_s = f", unit {p['unit']:g}" if float(p.get("unit", 1.0)) != 1 else ""
            lines.append(f"   {i}) {p['underlying']}  {structure_label(s)}   [qty {p['qty']:g}{unit_s}]")
            lines.append(f"      expiry {fmt_date(p['expiry_ms'])} ({dte:.1f} DTE left)  |  "
                         f"credit {fmt_money(p['credit_total'])}  |  debit now {fmt_money(debit_total)}  |  "
                         f"unrealized {signed_money(unreal)} ({ror:+.1f}% of risk)")
            tp_total = p["take_profit_debit"] * p["unit"] * p["qty"]
            sl_total = p["stop_loss_debit"] * p["unit"] * p["qty"]
            lines.append(f"      TP debit ≤ {fmt_money(tp_total)} (capture {cfg['take_profit_pct']:g}% of credit)  |  "
                         f"SL debit ≥ {fmt_money(sl_total)} (loss {cfg['stop_loss_credit_multiple']:g}x credit)  |  "
                         f"time exit ≤ {p['close_before_dte']:g} DTE  |  max loss {fmt_money(p['max_loss_total'])}"
                         + (f" ({p['risk_pct']:.2f}% equity)" if p.get("risk_pct") is not None else ""))
            vrp_s = "n/a" if p.get("vrp") is None else f"{p['vrp'] * 100:+.1f} pts"
            ivr_s = "n/a" if p.get("iv_rank") is None else f"{p['iv_rank']:.1f}"
            be_s = " / ".join(f"{b:,.2f}" for b in p.get("breakevens", []))
            lines.append(f"      entry: spot {p['spot_at_entry']:,.2f}  |  ATM IV {fmt_pct(p.get('atm_iv'))}  |  "
                         f"VRP {vrp_s}  |  IV rank {ivr_s}  |  BE {be_s}")
    else:
        lines.append(" OPEN POSITIONS (0)  ·  flat — waiting for the next qualified setup")

    # ---- market watch ----
    lines.append("")
    lines.append(" MARKET WATCH")
    for u in cfg["underlyings"]:
        a = analyses.get(u)
        if not a:
            lines.append(f"   {u:<8} data unavailable this cycle (see THIS CYCLE / log)")
            continue
        if a.get("error"):
            lines.append(f"   {u:<8} {a['error']}")
            continue
        im, g = a["iv_metrics"], a["gates"]
        em = strat.expected_move(a["spot"], a["atm_iv"] or 0.0, a["dte_days"])
        ivr_s = "n/a" if im["iv_rank"] is None else f"{im['iv_rank']:.1f}"
        vrp_s = "n/a" if g["vrp"] is None else f"{g['vrp'] * 100:+.1f} pts"
        fallback_s = " short-dated fallback" if a.get("expiry_fallback") else ""
        lines.append(f"   {u:<8} {a['spot']:>10,.2f}  |  expiry {fmt_date(a['expiry'])} "
                     f"({a['dte_days']:.1f} DTE{fallback_s})  |  "
                     f"ATM IV {fmt_pct(a['atm_iv'])}  RV30 {fmt_pct(a['rv30'])}  VRP {vrp_s}  |  "
                     f"IV rank {ivr_s} ({im['n']}d)  |  EM ±{em:,.2f}")
        lines.append("      gate: " + ("PASS" if g["passed"]
                                      else f"FAIL — {'; '.join(g['reasons'])}"))
        if a.get("expiry_fallback"):
            lines.append(f"      note: no {cfg['min_dte']:.0f}-{cfg['max_dte']:.0f} DTE expiry listed; "
                         f"using nearest weekly > {cfg['close_before_dte']:g} DTE (short-dated fallback)")
        s = a.get("structure")
        if s:
            lines.append(f"      candidate: {structure_compact(s)}")
        else:
            lines.append(f"      candidate: none — {a.get('build_error')}")
        if any(p["underlying"] == u for p in positions):
            status = "IN POSITION — managing exits"
        else:
            d = a.get("decision")
            if d == "entered":
                status = "ENTERED this cycle — see open positions"
            elif d and d.startswith("skipped:"):
                status = "SKIPPED — " + d[len("skipped:"):].strip()
            elif g["passed"] and s:
                status = "ELIGIBLE — evaluating entry"
            elif not g["passed"]:
                status = "WATCHING — edge gate not met (no trade)"
            elif not s:
                status = "WATCHING — no qualifying structure"
            else:
                status = "WATCHING"
        lines.append(f"      status: {status}")

    # ---- recent closed trades ----
    lines.append("")
    closed = st["closed_trades"]
    if closed:
        recent = closed[-5:]
        lines.append(f" RECENT CLOSED TRADES (last {len(recent)} of {len(closed)})")
        for t in reversed(recent):
            lines.append(f"   {t['closed_at']}  {t['underlying']:<8} {t['kind']:<16} qty {t['qty']:g} | "
                         f"credit {fmt_money(t['credit_total'])} → exit {fmt_money(t['exit_total'])} | "
                         f"P/L {signed_money(t['realized_pnl'])} ({(t.get('return_on_risk_pct') or 0):+.1f}% risk) | "
                         f"{t['exit_reason']}")
    else:
        lines.append(" RECENT CLOSED TRADES (0) — none yet")

    # ---- this cycle ----
    lines.append("")
    lines.append(" THIS CYCLE")
    key_events = [e for e in events
                  if e.startswith("[EXIT]") or e.startswith("[ENTRY]")
                  or "WARN" in e or "ERROR" in e or "FATAL" in e]
    if res.get("error"):
        key_events.append(f"ERROR cycle failed: {res['error']}")
    if key_events:
        for e in key_events[-12:]:
            lines.append(f"   {e}")
    else:
        lines.append("   no entries or exits — exits monitored, entries scanned")

    lines.append("")
    lines.append("═" * W)
    lines.append(f"  Ctrl-C to stop  ·  scan / status / report  ·  log: {cfg['data_dir']}/options_bot.log")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# status / report / reset
# --------------------------------------------------------------------------
def cmd_status(cfg, market, broker, log):
    market.begin_cycle()
    log("=== Paper account status ===")
    eq = broker.equity()
    log(f"Equity {fmt_money(eq)} | cash {fmt_money(broker.state['cash'])} | "
        f"open risk {fmt_money(broker.total_open_risk())} | "
        f"max drawdown {broker.state.get('max_drawdown_pct', 0.0):.2f}%")
    positions = list(broker.state["positions"].values())
    if not positions:
        log("No open positions.")
        return
    now_ms = int(time.time() * 1000)
    for pos in sorted(positions, key=lambda p: p["underlying"]):
        u = pos["underlying"]
        debit = pos["last_debit_per_unit"]
        try:
            quotes = market.get_quotes(u)
            fresh = strat.closing_debit(pos["structure"], quotes, allow_mark_fallback=True)
            if fresh is not None:
                debit = fresh
        except MarketDataError as e:
            log(f"[{u}] WARN could not refresh quotes: {e}")
        dte = max(0.0, (pos["expiry_ms"] - now_ms) / DAY_MS)
        qty_units = pos["unit"] * pos["qty"]
        unreal = (pos["credit_per_unit"] - debit) * qty_units - pos["entry_fees"]
        tp_total = pos["take_profit_debit"] * qty_units
        sl_total = pos["stop_loss_debit"] * qty_units
        unit_s = f" unit={pos['unit']:g}" if float(pos.get("unit", 1.0)) != 1 else ""
        log(f"[{u}] {pos['id']} qty={pos['qty']:g}{unit_s} credit={fmt_money(pos['credit_per_unit'] * qty_units)} "
            f"debit={fmt_money(debit * qty_units)} unrealized={signed_money(unreal)} dte={dte:.1f} | "
            f"TP<={fmt_money(tp_total)} SL>={fmt_money(sl_total)} "
            f"close<={pos['close_before_dte']:g}DTE")
        log(f"   {structure_summary(pos['structure'])}")


def cmd_report(cfg, broker, log):
    st = broker.state
    stats = strat.summarize_trades(st["closed_trades"])
    eq = broker.equity()
    start = float(st["starting_balance"])
    log("=== Paper performance report ===")
    if start > 0:
        log(f"Starting balance {fmt_money(start)} | Equity {fmt_money(eq)} | "
            f"Total P/L {signed_money(eq - start)} ({(eq / start - 1.0) * 100:+.2f}%)")
    else:
        log(f"Starting balance {fmt_money(start)} | Equity {fmt_money(eq)}")
    log(f"Cash {fmt_money(st['cash'])} | Open positions {len(st['positions'])} | "
        f"Open risk {fmt_money(broker.total_open_risk())}")
    dd = float(st.get("max_drawdown_pct", 0.0))
    if dd < 100:
        rec = dd / (100.0 - dd) * 100.0
        log(f"Max drawdown {dd:.2f}% | Gain needed to recover {rec:.2f}%")
    else:
        log(f"Max drawdown {dd:.2f}%")
    n = stats["n"]
    if n == 0:
        log("Closed trades: 0 — no win-rate stats yet. EV/Kelly/CI need closed trades "
            "before they mean anything (guide section 20).")
    else:
        log(f"Closed trades: {n} (wins {stats['wins']}, losses {stats['losses']}) | "
            f"Win rate {stats['win_rate'] * 100:.1f}% | 95% CI "
            f"{stats['win_rate_ci_low'] * 100:.1f}%–{stats['win_rate_ci_high'] * 100:.1f}% "
            f"(SE {stats['standard_error'] * 100:.1f} pts)")
        pf = stats["profit_factor"]
        pf_s = f"{pf:.2f}" if pf is not None else "n/a"
        log(f"Avg win {fmt_money(stats['avg_win'])} | Avg loss {fmt_money(stats['avg_loss'])} | "
            f"EV/trade {fmt_money(stats['ev_per_trade'])} | Total P/L {fmt_money(stats['total_pnl'])} | "
            f"Profit factor {pf_s}")
        be = stats["break_even_win_rate"]
        be_s = f"{be * 100:.1f}%" if be is not None else "n/a"
        k = stats["kelly_fraction"]
        if k is None:
            k_s = "n/a (no losses yet)"
        else:
            k_s = (f"{k * 100:+.1f}% (half {stats['half_kelly'] * 100:+.1f}%, "
                   f"quarter {stats['quarter_kelly'] * 100:+.1f}%)")
        log(f"Break-even win rate {be_s} | Kelly fraction {k_s} — treat full Kelly as a ceiling")
    if st["closed_trades"]:
        reasons = {}
        for t in st["closed_trades"]:
            reasons[t["exit_reason"]] = reasons.get(t["exit_reason"], 0) + 1
        log("Exit reasons: " + ", ".join(f"{k}={v}" for k, v in sorted(reasons.items())))
    parts = [f"{u}: {len(rows)}d" for u, rows in broker.iv_history.items()]
    log("IV history coverage: " + (", ".join(parts) if parts else "none yet"))
    if st["positions"]:
        log("Open positions:")
        for p in st["positions"].values():
            qty_units = p["unit"] * p["qty"]
            log(f"  {p['id']} qty={p['qty']:g} "
                f"credit={fmt_money(p['credit_total'])} "
                f"debit={fmt_money(p['last_debit_per_unit'] * qty_units)} "
                f"max_loss={fmt_money(p['max_loss_total'])}")


def cmd_reset(broker, yes, log):
    if not yes:
        log("Refusing to reset without --yes (deletes paper trades/equity curve; keeps IV history).")
        return
    broker.reset_state()
    st = broker.state
    extra = ""
    if st.get("starting_balance_inr") and st.get("usd_inr_rate"):
        extra = (f" (₹{st['starting_balance_inr']:,.0f} INR @ "
                 f"{st['usd_inr_rate']:.4f} USD/INR)")
    log(f"Paper account reset to starting balance {fmt_money(st['starting_balance'])}{extra}. "
        "IV history kept.")


# --------------------------------------------------------------------------
# entrypoint
# --------------------------------------------------------------------------
def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Binance options premium-selling PAPER bot (never places orders)")
    parser.add_argument("command", nargs="?", default="run",
                        choices=["run", "ui", "scan", "status", "report", "reset"])
    parser.add_argument("--once", action="store_true", help="run a single cycle and exit")
    parser.add_argument("--config", default=os.path.join(BASE_DIR, "options_config.json"))
    parser.add_argument("--yes", action="store_true", help="confirm destructive reset")
    parser.add_argument("--interval", type=float, default=None,
                        help="override loop interval in seconds (default: config loop_seconds)")
    parser.add_argument("--plain", action="store_true",
                        help="do not clear/redraw the screen in loop mode")
    parser.add_argument("--host", default=None,
                        help="ui command: bind address (default config ui_host = 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None,
                        help="ui command: port (default config ui_port = 8787)")
    parser.add_argument("--no-open", action="store_true",
                        help="ui command: do not open the browser automatically")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    paths = resolve_paths(cfg)
    market = BinanceOptionsMarket()
    log = print
    balance_info = resolve_starting_balance(cfg, market)
    broker = PaperBroker(paths["state_path"], paths["iv_history_path"], cfg, logger=log)

    try:
        if args.command == "scan":
            run_cycle(cfg, market, broker, execute=False, log=log)
        elif args.command == "status":
            cmd_status(cfg, market, broker, log)
        elif args.command == "report":
            cmd_report(cfg, broker, log)
        elif args.command == "reset":
            cmd_reset(broker, args.yes, log)
        elif args.once:
            file_log = make_file_logger(paths["data_dir"])
            events = []
            started_ms = int(time.time() * 1000)

            def cycle_log(msg):
                events.append(msg)
                file_log(msg)

            res = run_cycle(cfg, market, broker, execute=True, log=cycle_log)
            res["events"] = events
            print(render_dashboard(cfg, broker, res, 1, started_ms))
            try:
                import options_ui
                snap = options_ui.build_ui_snapshot(
                    cfg, broker, res, 1, started_ms,
                    loop_seconds=cfg.get("loop_seconds"))
                options_ui.write_ui_snapshot(paths["data_dir"], snap)
            except Exception as e:
                file_log(f"WARN dashboard snapshot failed: {e!r}")
        else:
            loop_seconds = float(args.interval if args.interval is not None
                                 else cfg["loop_seconds"])
            if loop_seconds <= 0:
                parser.error("--interval must be > 0")
            file_log = make_file_logger(paths["data_dir"])
            started_ms = int(time.time() * 1000)
            cycle_no = 0
            ui_mode = (args.command == "ui")
            server = None
            url = None
            if ui_mode:
                import options_ui
                host = args.host or str(cfg.get("ui_host", "127.0.0.1"))
                port = int(args.port if args.port is not None else cfg.get("ui_port", 8787))
                snapshot_path = os.path.join(paths["data_dir"], "dashboard.json")
                options_ui.write_ui_snapshot(
                    paths["data_dir"], {"waiting": True, "paper_only": True})
                try:
                    server, _ = options_ui.start_ui_server(host, port, snapshot_path)
                except OSError as e:
                    print(f"Could not start web UI on http://{host}:{port}: {e}")
                    return 1
                url = f"http://{host}:{port}/"
            print("═" * 92)
            print("  OPTIONS PAPER BOT starting  ·  PAPER ONLY — no orders are placed")
            print(f"  Config: {args.config}")
            print(f"  Data:   {paths['data_dir']}  (state, IV history, log)")
            if balance_info.get("currency") == "INR":
                print(f"  Balance start: ₹{balance_info['inr']:,.0f} INR = "
                      f"${balance_info['usd']:,.2f} USD @ {balance_info['rate']:.4f} USD/INR "
                      f"({balance_info['source']})")
            print(f"  Watchlist: {', '.join(cfg['underlyings'])}")
            if ui_mode:
                print(f"  Web UI:  {url}  (local only, live dashboard)  ·  Ctrl-C to stop")
                print(f"  Loop every {loop_seconds:g}s  ·  terminal shows one summary line per cycle")
            else:
                print(f"  Loop every {loop_seconds:g}s  ·  Ctrl-C to stop  ·  --once for one snapshot")
            print("═" * 92)
            if ui_mode and not args.no_open:
                try:
                    import webbrowser
                    webbrowser.open(url)
                except Exception:
                    pass
            try:
                while True:
                    cycle_no += 1
                    events = []

                    def cycle_log(msg):
                        events.append(msg)
                        file_log(msg)

                    try:
                        res = run_cycle(cfg, market, broker, execute=True, log=cycle_log)
                    except Exception as e:
                        file_log(f"ERROR cycle failed: {e!r}")
                        res = {"now_ms": int(time.time() * 1000), "analyses": {},
                               "events": [], "error": repr(e)}
                    res["events"] = events
                    if ui_mode:
                        try:
                            snap = options_ui.build_ui_snapshot(
                                cfg, broker, res, cycle_no, started_ms,
                                loop_seconds=loop_seconds)
                            options_ui.write_ui_snapshot(paths["data_dir"], snap)
                        except Exception as e:
                            file_log(f"ERROR dashboard snapshot failed: {e!r}")
                        st = broker.state
                        eq = broker.equity()
                        print(f"[{fmt_ts(res.get('now_ms'))}] cycle #{cycle_no} · equity "
                              f"{fmt_money(eq)} · open {len(st['positions'])} · P/L "
                              f"{signed_money(eq - float(st['starting_balance']))} · {url}")
                        for ev in events:
                            if (ev.startswith("[ENTRY]") or ev.startswith("[EXIT]")
                                    or "WARN" in ev or "ERROR" in ev):
                                print("  " + ev)
                        sys.stdout.flush()
                    else:
                        dash = render_dashboard(cfg, broker, res, cycle_no, started_ms,
                                                loop_seconds=loop_seconds)
                        if sys.stdout.isatty() and not args.plain:
                            sys.stdout.write("\033[2J\033[H" + dash + "\n")
                        else:
                            print(dash + "\n")
                        sys.stdout.flush()
                    time.sleep(loop_seconds)
            except KeyboardInterrupt:
                file_log("Stopped by user (Ctrl-C).")
                if server is not None:
                    server.shutdown()
                    server.server_close()
                print(f"\nStopped. Paper state saved in {paths['data_dir']}  ·  "
                      f"review with: python options_bot.py report")
    except MarketDataError as e:
        log(f"FATAL market data error: {e}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
