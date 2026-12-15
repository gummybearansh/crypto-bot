"""Pure strategy, pricing, sizing and performance math for the options paper bot.

Maps @MikeTheTrader's "How to Trade Options to Make Consistent Income" rules to
deterministic functions: expected move, IV rank/percentile, short-delta strike
selection, defined-risk credit spreads / iron condors, max-loss sizing, exit
rules, settlement payoffs, EV, Kelly and standard-error statistics.
"""
import math
from decimal import Decimal, ROUND_FLOOR


# --------------------------------------------------------------------------
# Black-Scholes helpers (zero rate; sanity checks & tests)
# --------------------------------------------------------------------------
def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(spot, strike, t_years, iv, option_side, rate=0.0):
    if t_years <= 0 or iv <= 0:
        return max(0.0, spot - strike) if option_side == "CALL" else max(0.0, strike - spot)
    vol = iv * math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * iv * iv) * t_years) / vol
    d2 = d1 - vol
    disc = math.exp(-rate * t_years)
    if option_side == "CALL":
        return spot * norm_cdf(d1) - strike * disc * norm_cdf(d2)
    return strike * disc * norm_cdf(-d2) - spot * norm_cdf(-d1)


def bs_delta(spot, strike, t_years, iv, option_side, rate=0.0):
    if t_years <= 0 or iv <= 0:
        if option_side == "CALL":
            return 1.0 if spot > strike else 0.0
        return -1.0 if spot < strike else 0.0
    vol = iv * math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * iv * iv) * t_years) / vol
    return norm_cdf(d1) if option_side == "CALL" else norm_cdf(d1) - 1.0


def expected_move(spot, atm_iv, dte_days):
    """Guide section 8: expected move = S * IV * sqrt(DTE / 365)."""
    if spot <= 0 or atm_iv <= 0 or dte_days <= 0:
        return 0.0
    return spot * atm_iv * math.sqrt(dte_days / 365.0)


def realized_vol(closes, lookback=30, periods_per_year=365):
    """Annualized sample stdev of daily log returns over the last `lookback` days."""
    if not closes or len(closes) < lookback + 1:
        return None
    window = closes[-(lookback + 1):]
    rets = [math.log(window[i] / window[i - 1])
            for i in range(1, len(window)) if window[i - 1] > 0 and window[i] > 0]
    if len(rets) < 2:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(max(0.0, var * periods_per_year))


# --------------------------------------------------------------------------
# IV rank / percentile (guide section 7)
# --------------------------------------------------------------------------
def compute_iv_metrics(iv_values, max_days=365):
    """iv_values is a daily series ending with today's ATM IV."""
    vals = [float(v) for v in list(iv_values)[-int(max_days):] if v and v > 0]
    if not vals:
        return {"iv_rank": None, "iv_percentile": None, "low": None, "high": None, "n": 0}
    current = vals[-1]
    low, high = min(vals), max(vals)
    rank = None if high <= low else (current - low) / (high - low) * 100.0
    percentile = sum(1 for v in vals if v < current) / len(vals) * 100.0
    return {"iv_rank": rank, "iv_percentile": percentile,
            "low": low, "high": high, "n": len(vals), "current": current}


def atm_iv_from_chain(chain, spot):
    """Average mark IV of the nearest-strike call and put around spot."""
    calls = [o for o in chain if o["side"] == "CALL" and o.get("mark_iv", 0) > 0]
    puts = [o for o in chain if o["side"] == "PUT" and o.get("mark_iv", 0) > 0]
    ivs = []
    if calls:
        ivs.append(min(calls, key=lambda o: abs(o["strike"] - spot))["mark_iv"])
    if puts:
        ivs.append(min(puts, key=lambda o: abs(o["strike"] - spot))["mark_iv"])
    if not ivs:
        return None
    return sum(ivs) / len(ivs)


def evaluate_edge_gates(atm_iv, rv30, iv_metrics, cfg):
    """Guide sections 3 & 7: demand a volatility risk premium, and IV rank once known."""
    reasons = []
    vrp = None
    if atm_iv is None or atm_iv <= 0:
        reasons.append("ATM IV unavailable")
    if rv30 is None:
        reasons.append("realized volatility unavailable")
    if atm_iv and atm_iv > 0 and rv30 is not None:
        vrp = atm_iv - rv30
        if vrp < cfg["min_vrp"]:
            reasons.append(
                f"VRP {vrp * 100:+.1f} pts < min {cfg['min_vrp'] * 100:.1f} pts "
                f"(IV {atm_iv * 100:.1f}% vs RV30 {rv30 * 100:.1f}%)")
    iv_rank = iv_metrics.get("iv_rank") if iv_metrics else None
    iv_pct = iv_metrics.get("iv_percentile") if iv_metrics else None
    n = iv_metrics.get("n", 0) if iv_metrics else 0
    rank_applied = bool(iv_rank is not None and n >= cfg["min_iv_history_days"]
                        and cfg["require_iv_rank"])
    if rank_applied and iv_rank < cfg["min_iv_rank"]:
        reasons.append(f"IV rank {iv_rank:.1f} < min {cfg['min_iv_rank']:.0f}")
    return {"vrp": vrp, "iv_rank": iv_rank, "iv_percentile": iv_pct, "iv_n": n,
            "iv_rank_applied": rank_applied, "passed": not reasons, "reasons": reasons}


# --------------------------------------------------------------------------
# Quoting / execution math
# --------------------------------------------------------------------------
def entry_credit(structure, quotes):
    """Conservative entry credit: sell shorts at bid, buy longs at ask."""
    total = 0.0
    for leg in structure["legs"]:
        q = quotes.get(leg["symbol"])
        if not q:
            return None
        bid = float(q.get("bid") or 0.0)
        ask = float(q.get("ask") or 0.0)
        if bid <= 0 or ask <= 0:
            return None
        total += bid if leg["action"] == "SELL" else -ask
    return total


def closing_leg_prices(structure, quotes, allow_mark_fallback=True):
    """Per-leg cost to close: buy back shorts at ask, sell longs at bid."""
    prices = {}
    for leg in structure["legs"]:
        q = quotes.get(leg["symbol"])
        if not q:
            return None
        bid = float(q.get("bid") or 0.0)
        ask = float(q.get("ask") or 0.0)
        mark = float(q.get("mark") or 0.0)
        if leg["action"] == "SELL":
            px = ask if ask > 0 else (mark if allow_mark_fallback else 0.0)
        else:
            px = bid if bid > 0 else (mark if allow_mark_fallback else 0.0)
        if px <= 0:
            return None
        prices[leg["symbol"]] = px
    return prices


def closing_debit(structure, quotes, allow_mark_fallback=True):
    prices = closing_leg_prices(structure, quotes, allow_mark_fallback)
    if prices is None:
        return None
    total = 0.0
    for leg in structure["legs"]:
        total += prices[leg["symbol"]] if leg["action"] == "SELL" else -prices[leg["symbol"]]
    return max(0.0, total)


def estimate_leg_fees(legs, prices, qty_units, spot, cfg):
    """Binance-style options fee per leg: min(rate * index * qty, cap * premium * qty)."""
    rate = cfg["taker_fee_rate"]
    cap = cfg["fee_cap_premium_pct"]
    total = 0.0
    for leg in legs:
        px = float(prices.get(leg["symbol"], 0.0) or 0.0)
        if px <= 0:
            continue
        total += min(rate * spot, cap * px) * qty_units
    return total


def intrinsic(option_side, strike, settlement_price):
    if option_side == "PUT":
        return max(0.0, strike - settlement_price)
    return max(0.0, settlement_price - strike)


def settlement_loss_per_unit(structure, settlement_price):
    """What the seller owes per underlying unit at cash settlement (>= 0)."""
    loss = 0.0
    for leg in structure["legs"]:
        val = intrinsic(leg["side"], leg["strike"], settlement_price)
        loss += val if leg["action"] == "SELL" else -val
    return max(0.0, loss)


# --------------------------------------------------------------------------
# Structure selection (guide sections 4, 8, 11, 12)
# --------------------------------------------------------------------------
def _leg_quote_spread_ok(option, cfg):
    bid, ask = option.get("bid", 0.0), option.get("ask", 0.0)
    if bid <= 0 or ask <= 0:
        return False
    mid = (bid + ask) / 2.0
    return mid > 0 and (ask - bid) / mid <= cfg["max_leg_spread_pct"]


def pick_short_option(chain, option_side, spot, target_delta, max_delta):
    """Chain is expected to be pre-filtered to clean two-sided quotes."""
    cands = [o for o in chain
             if o["side"] == option_side and o.get("mark_iv", 0) > 0
             and o.get("bid", 0) > 0 and o.get("ask", 0) > 0
             and o.get("delta", 0) != 0]
    if option_side == "PUT":
        cands = [o for o in cands if o["strike"] < spot and o["delta"] < 0]
    else:
        cands = [o for o in cands if o["strike"] > spot and o["delta"] > 0]
    if not cands:
        return None
    cands.sort(key=lambda o: abs(abs(o["delta"]) - target_delta))
    pick = cands[0]
    return pick if abs(pick["delta"]) <= max_delta else None


def pick_long_option(chain, option_side, short_strike, target_width):
    if option_side == "PUT":
        cands = [o for o in chain if o["side"] == "PUT" and o["strike"] < short_strike]
        target = short_strike - target_width
    else:
        cands = [o for o in chain if o["side"] == "CALL" and o["strike"] > short_strike]
        target = short_strike + target_width
    cands = [o for o in cands if o["bid"] > 0 and o["ask"] > 0]
    if not cands:
        return None
    cands.sort(key=lambda o: (abs(o["strike"] - target), abs(o["strike"] - short_strike)))
    return cands[0]


def build_spread(chain, option_side, spot, atm_iv, dte_days, cfg):
    """Build one defined-risk vertical credit spread. Returns (spread, None) or (None, reason)."""
    if not atm_iv or atm_iv <= 0:
        return None, "ATM IV unavailable"
    # Filter to clean, live two-sided quotes before selection.
    clean = [o for o in chain if _leg_quote_spread_ok(o, cfg)]
    short = pick_short_option(clean, option_side, spot,
                              cfg["target_short_delta"], cfg["max_short_delta"])
    if short is None:
        return None, f"no OTM {option_side.lower()} near {cfg['target_short_delta']:.2f} delta with a clean quote"
    target_width = spot * cfg["target_width_pct"]
    long = pick_long_option(clean, option_side, short["strike"], target_width)
    if long is None:
        return None, "no further-OTM long strike available"
    width = abs(long["strike"] - short["strike"])
    credit = short["bid"] - long["ask"]
    if credit <= 0:
        return None, "no positive credit at bid/ask"
    cw = credit / width
    if cw < cfg["min_credit_to_width"]:
        return None, (f"credit/width {cw:.1%} below minimum {cfg['min_credit_to_width']:.0%}")
    em = expected_move(spot, atm_iv, dte_days)
    dist = abs(short["strike"] - spot)
    spread_type = "put_spread" if option_side == "PUT" else "call_spread"
    be = short["strike"] - credit if option_side == "PUT" else short["strike"] + credit
    spread = {
        "type": spread_type,
        "legs": [
            {"action": "SELL", "symbol": short["symbol"], "side": short["side"],
             "strike": short["strike"], "entry_price": short["bid"],
             "mark": short["mark"], "mark_iv": short["mark_iv"],
             "delta": short["delta"], "theta": short.get("theta")},
            {"action": "BUY", "symbol": long["symbol"], "side": long["side"],
             "strike": long["strike"], "entry_price": long["ask"],
             "mark": long["mark"], "mark_iv": long["mark_iv"],
             "delta": long["delta"], "theta": long.get("theta")},
        ],
        "short_symbol": short["symbol"], "long_symbol": long["symbol"],
        "short_strike": short["strike"], "long_strike": long["strike"],
        "short_delta": short["delta"], "long_delta": long["delta"],
        "credit": credit, "width": width, "credit_to_width": cw,
        "max_loss_per_unit": width - credit,
        "breakeven": be, "risk_reward": (width - credit) / credit,
        "pop_est": max(0.0, 1.0 - abs(short["delta"])),
        "expected_move": em, "short_em_multiple": (dist / em) if em > 0 else None,
        "short_inside_expected_move": (dist < em) if em > 0 else None,
        "unit": short.get("unit", 1.0), "step_size": short.get("step_size", 0.01),
        "min_qty": short.get("min_qty", 0.01),
    }
    return spread, None


def _make_condor(put, call, dte_days):
    credit = put["credit"] + call["credit"]
    width = max(put["width"], call["width"])
    max_loss = width - credit
    return {
        "kind": "iron_condor",
        "legs": put["legs"] + call["legs"],
        "spreads": [
            {"type": "put_spread", "short_strike": put["short_strike"],
             "long_strike": put["long_strike"], "width": put["width"], "credit": put["credit"]},
            {"type": "call_spread", "short_strike": call["short_strike"],
             "long_strike": call["long_strike"], "width": call["width"], "credit": call["credit"]},
        ],
        "credit": credit, "width": width, "credit_to_width": credit / width,
        "max_loss_per_unit": max_loss,
        "breakevens": [put["short_strike"] - credit, call["short_strike"] + credit],
        "expected_move": put["expected_move"], "dte_days": dte_days,
        "short_strikes_em_multiple": {"put": put["short_em_multiple"], "call": call["short_em_multiple"]},
        "short_strikes_inside_em": {"put": put["short_inside_expected_move"], "call": call["short_inside_expected_move"]},
        "pop_est": max(0.0, 1.0 - abs(put["short_delta"]) - abs(call["short_delta"])),
        "risk_reward": max_loss / credit,
        "unit": put["unit"], "step_size": put["step_size"], "min_qty": put["min_qty"],
        "put_spread": put, "call_spread": call,
    }


def _wrap_spread(spread, dte_days):
    key = "put" if spread["type"] == "put_spread" else "call"
    kind = "put_credit_spread" if key == "put" else "call_credit_spread"
    return {
        "kind": kind,
        "legs": spread["legs"],
        "spreads": [{"type": spread["type"], "short_strike": spread["short_strike"],
                     "long_strike": spread["long_strike"], "width": spread["width"],
                     "credit": spread["credit"]}],
        "credit": spread["credit"], "width": spread["width"],
        "credit_to_width": spread["credit_to_width"],
        "max_loss_per_unit": spread["max_loss_per_unit"],
        "breakevens": [spread["breakeven"]],
        "expected_move": spread["expected_move"], "dte_days": dte_days,
        "short_strikes_em_multiple": {key: spread["short_em_multiple"]},
        "short_strikes_inside_em": {key: spread["short_inside_expected_move"]},
        "pop_est": spread["pop_est"], "risk_reward": spread["risk_reward"],
        "unit": spread["unit"], "step_size": spread["step_size"], "min_qty": spread["min_qty"],
        key + "_spread": spread,
    }


def build_structure(chain, spot, atm_iv, dte_days, cfg):
    """Pick the structure for this underlying. Returns (structure, error_reason)."""
    strategy = cfg.get("strategy", "auto")
    if strategy not in ("auto", "iron_condor", "put_spread", "call_spread"):
        return None, f"unknown strategy '{strategy}'"
    put, put_err = build_spread(chain, "PUT", spot, atm_iv, dte_days, cfg)
    call, call_err = build_spread(chain, "CALL", spot, atm_iv, dte_days, cfg)

    if strategy == "put_spread":
        return (_wrap_spread(put, dte_days), None) if put else (None, put_err)
    if strategy == "call_spread":
        return (_wrap_spread(call, dte_days), None) if call else (None, call_err)
    if strategy == "iron_condor":
        if not put or not call:
            return None, f"condor needs both sides (put: {put_err or 'ok'}; call: {call_err or 'ok'})"
        condor = _make_condor(put, call, dte_days)
        if condor["credit_to_width"] < cfg["min_credit_to_width"]:
            return None, f"condor credit/width {condor['credit_to_width']:.1%} below minimum"
        return condor, None
    # auto: prefer the defined-risk iron condor when both sides qualify
    if put and call:
        condor = _make_condor(put, call, dte_days)
        if condor["credit_to_width"] >= cfg["min_credit_to_width"]:
            return condor, None
    if put and call:
        best = put if put["credit_to_width"] >= call["credit_to_width"] else call
        return _wrap_spread(best, dte_days), None
    if put:
        return _wrap_spread(put, dte_days), None
    if call:
        return _wrap_spread(call, dte_days), None
    return None, f"put: {put_err}; call: {call_err}"


# --------------------------------------------------------------------------
# Position sizing & exits (guide sections 13, 14, 16, 17)
# --------------------------------------------------------------------------
def floor_to_step(value, step):
    if step <= 0:
        return float(value)
    d, s = Decimal(str(value)), Decimal(str(step))
    return float((d / s).to_integral_value(rounding=ROUND_FLOOR) * s)


def size_position_by_dollars(risk_dollars, max_loss_per_contract, step_size=0.01, min_qty=0.01):
    if risk_dollars <= 0 or max_loss_per_contract <= 0:
        return 0.0
    qty = floor_to_step(risk_dollars / max_loss_per_contract, step_size)
    qty = round(qty, 8)
    return qty if qty >= min_qty else 0.0


def size_position(equity, risk_pct, max_loss_per_contract, step_size=0.01, min_qty=0.01):
    return size_position_by_dollars(equity * risk_pct / 100.0, max_loss_per_contract,
                                    step_size, min_qty)


def exit_reason(credit, debit, dte_days, cfg):
    """Return exit reason or None. TP first, then stop loss, then time exit."""
    if credit <= 0:
        return None
    if debit <= credit * (1.0 - cfg["take_profit_pct"] / 100.0) + 1e-12:
        return "take_profit"
    if (debit - credit) >= credit * cfg["stop_loss_credit_multiple"] - 1e-12:
        return "stop_loss"
    if dte_days <= cfg["close_before_dte"]:
        return "time_exit"
    return None


# --------------------------------------------------------------------------
# Performance stats (guide sections 5, 14, 20)
# --------------------------------------------------------------------------
def summarize_trades(closed):
    pnls = [float(t["realized_pnl"]) for t in closed]
    n = len(pnls)
    base = {"n": n, "wins": 0, "losses": 0, "win_rate": None, "avg_win": 0.0,
            "avg_loss": 0.0, "ev_per_trade": 0.0, "total_pnl": 0.0,
            "gross_win": 0.0, "gross_loss": 0.0, "profit_factor": None,
            "break_even_win_rate": None, "kelly_fraction": None,
            "half_kelly": None, "quarter_kelly": None,
            "standard_error": None, "win_rate_ci_low": None, "win_rate_ci_high": None}
    if n == 0:
        return base
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    win_rate = len(wins) / n
    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = abs(sum(losses) / len(losses)) if losses else 0.0
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    ev = sum(pnls) / n
    be = (avg_loss / (avg_win + avg_loss)) if (avg_win + avg_loss) > 0 else None
    b = (avg_win / avg_loss) if avg_loss > 0 else None
    kelly = (win_rate - (1.0 - win_rate) / b) if b else None
    se = math.sqrt(win_rate * (1.0 - win_rate) / n)
    out = dict(base)
    out.update({
        "wins": len(wins), "losses": len(losses), "win_rate": win_rate,
        "avg_win": avg_win, "avg_loss": avg_loss, "ev_per_trade": ev,
        "total_pnl": sum(pnls), "gross_win": gross_win, "gross_loss": gross_loss,
        "profit_factor": (gross_win / gross_loss) if gross_loss > 0 else None,
        "break_even_win_rate": be, "kelly_fraction": kelly,
        "half_kelly": (kelly / 2.0) if kelly is not None else None,
        "quarter_kelly": (kelly / 4.0) if kelly is not None else None,
        "standard_error": se,
        "win_rate_ci_low": max(0.0, win_rate - 1.96 * se),
        "win_rate_ci_high": min(1.0, win_rate + 1.96 * se),
    })
    return out
