"""Default configuration for the Binance options premium-selling paper bot.

On first run a copy is written to options_config.json so thresholds can be
tuned without editing code. Keys missing from the JSON fall back to defaults.
"""
import copy
import json
import os

DEFAULT_CONFIG = {
    # --- universe / data ---
    # Every top-10 coin that currently has Binance options listed (Binance
    # offers crypto options only on these six; XAU/XAG are commodities).
    "underlyings": ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"],
    # Paper balance. "INR" converts this amount to USD using a live USD/INR
    # rate at startup (fallback usd_inr_fallback if the FX lookup fails).
    # Set paper_starting_currency to "USD" to use paper_starting_balance as USD.
    "paper_starting_balance": 10000.0,
    "paper_starting_currency": "INR",
    "usd_inr_fallback": 92.0,
    "data_dir": "paper_data",
    "loop_seconds": 10,
    "kline_lookback_days": 30,

    # --- entry window & structure selection (guide sections 6, 8, 11, 12) ---
    "min_dte": 30.0,
    "max_dte": 45.0,
    # BNB/SOL/XRP/DOGE only list weeklies on Binance (no 30-45 DTE monthly).
    # Allow the longest expiry in [fallback_min_dte, min_dte) if no monthly
    # exists, as long as it is still outside the final-week exit window.
    "allow_short_dated_fallback": True,
    "fallback_min_dte": 8.0,
    "target_short_delta": 0.25,       # guide uses ~0.27 delta puts (~76% P(profit))
    "max_short_delta": 0.35,
    "target_width_pct": 0.05,         # long leg ~5% of spot away (guide: $5 wide on $100)
    "min_credit_to_width": 0.15,      # reject spreads paying too little for the risk
    "max_leg_spread_pct": 0.25,       # skip legs with bid/ask wider than 25% of mid
    "strategy": "auto",               # auto | iron_condor | put_spread | call_spread

    # --- edge gates (guide sections 3, 7: volatility risk premium + IV rank) ---
    "min_vrp": 0.02,                  # ATM IV must exceed 30d realized vol by >= 2 pts
    "min_iv_rank": 25.0,
    "min_iv_history_days": 20,        # apply IV-rank gate once history has this many days
    "require_iv_rank": True,
    "iv_history_days": 365,

    # --- risk & sizing (guide sections 13, 14, 15, 19) ---
    "risk_per_trade_pct": 2.0,        # % of equity risked to max loss per trade (1-5%)
    "max_portfolio_risk_pct": 6.0,    # cap on sum of open max losses
    "max_group_risk_pct": 4.0,        # cap on correlated bucket
    "correlated_groups": {
        "crypto": ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT",
                   "DOGEUSDT", "XAUUSDT", "XAGUSDT"],
    },
    "max_open_positions": 3,
    "reentry_cooldown_hours": 24.0,

    # --- exits (guide sections 6, 16, 17) ---
    "take_profit_pct": 50.0,          # close when 50% of credit is captured
    "stop_loss_credit_multiple": 2.0, # close when loss >= 2x credit (debit >= 3x credit)
    "close_before_dte": 7.0,          # close before the final week

    # --- paper execution assumptions ---
    "taker_fee_rate": 0.0003,         # 0.03% of underlying notional per leg
    "fee_cap_premium_pct": 0.10,      # fee capped at 10% of option premium per leg
    "equity_snapshot_seconds": 900,

    # --- optional local web UI (`options_bot.py ui`) ---
    "ui_host": "127.0.0.1",           # localhost only; no auth, do not expose publicly
    "ui_port": 8787,
    "ui_refresh_seconds": 3,          # how often the page polls /api/state
}


def load_config(path="options_config.json", create=True):
    """Load options_config.json, merging over defaults; optionally create it."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if os.path.exists(path):
        with open(path, "r") as f:
            user = json.load(f)
        if not isinstance(user, dict):
            raise ValueError(f"{path} must contain a JSON object")
        for k, v in user.items():
            if k in cfg:
                cfg[k] = v
    elif create:
        with open(path, "w") as f:
            json.dump(cfg, f, indent=2)
            f.write("\n")
    return cfg


def save_config(cfg, path="options_config.json"):
    with open(path, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
