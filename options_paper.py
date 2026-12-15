"""Paper-trading broker and state persistence for the options premium-selling bot.

Simulates defined-risk option structures using live public bid/ask/mark quotes.
No orders are ever placed. State is stored as JSON under cfg["data_dir"]:
  * paper_state.json  - cash, open positions, closed trades, equity curve
  * iv_history.json   - daily ATM IV snapshots per underlying (for IV rank)
"""
import copy
import json
import os
import time
from datetime import datetime, timezone

from options_strategy import (
    closing_debit, closing_leg_prices, compute_iv_metrics, estimate_leg_fees,
    settlement_loss_per_unit,
)

DAY_MS = 86_400_000


def iso_utc(ms):
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def day_utc(ms):
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def _atomic_write_json(path, data):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


class PaperBroker:
    def __init__(self, state_path, iv_history_path, cfg, clock=None, logger=print):
        self.state_path = state_path
        self.iv_history_path = iv_history_path
        self.cfg = cfg
        self.clock = clock or (lambda: int(time.time() * 1000))
        self.log = logger
        self.state = self._load_state()
        self.iv_history = self._load_iv_history()

    # -- persistence -------------------------------------------------------
    def _default_state(self):
        bal = float(self.cfg["paper_starting_balance"])
        state = {
            "starting_balance": bal,
            "cash": bal,
            "positions": {},
            "closed_trades": [],
            "equity_history": [],
            "peak_equity": bal,
            "max_drawdown_pct": 0.0,
            "last_exit_ts": {},
            "last_equity_snapshot_ts": 0,
            "created_at": iso_utc(self.clock()),
        }
        if self.cfg.get("usd_inr_rate") and self.cfg.get("paper_starting_balance_inr"):
            state["starting_balance_inr"] = float(self.cfg["paper_starting_balance_inr"])
            state["usd_inr_rate"] = float(self.cfg["usd_inr_rate"])
            if self.cfg.get("fx_source"):
                state["fx_source"] = self.cfg["fx_source"]
        return state

    def _load_state(self):
        if os.path.exists(self.state_path):
            with open(self.state_path, "r") as f:
                state = json.load(f)
            defaults = self._default_state()
            for k, v in defaults.items():
                state.setdefault(k, v)
            return state
        return self._default_state()

    def _save_state(self):
        _atomic_write_json(self.state_path, self.state)

    def _load_iv_history(self):
        if os.path.exists(self.iv_history_path):
            with open(self.iv_history_path, "r") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        return {}

    def _save_iv(self):
        _atomic_write_json(self.iv_history_path, self.iv_history)

    def reset_state(self):
        self.state = self._default_state()
        self._save_state()

    # -- IV history (guide section 7) --------------------------------------
    def iv_metrics(self, underlying, current_iv, now_ms, record=False):
        """Compute IV rank/percentile using daily snapshots; persist when record=True."""
        rows = [dict(r) for r in self.iv_history.get(underlying, [])]
        if current_iv and current_iv > 0:
            date = day_utc(now_ms)
            rows = [r for r in rows if r.get("date") != date]
            rows.append({"date": date, "iv": float(current_iv)})
            rows.sort(key=lambda r: r.get("date", ""))
            if record:
                rows = rows[-int(self.cfg["iv_history_days"]):]
                self.iv_history[underlying] = rows
                self._save_iv()
        vals = [float(r["iv"]) for r in rows if r.get("iv", 0) > 0]
        return compute_iv_metrics(vals, max_days=self.cfg["iv_history_days"])

    # -- account views -----------------------------------------------------
    def positions_for(self, underlying):
        return [p for p in self.state["positions"].values() if p["underlying"] == underlying]

    def equity(self):
        liability = sum(p["last_debit_per_unit"] * p["unit"] * p["qty"]
                        for p in self.state["positions"].values())
        return float(self.state["cash"]) - liability

    def total_open_risk(self):
        return sum(p["max_loss_total"] for p in self.state["positions"].values())

    def _group_members(self, underlying):
        for members in self.cfg.get("correlated_groups", {}).values():
            if underlying in members:
                return set(members)
        return {underlying}

    def group_open_risk(self, underlying):
        members = self._group_members(underlying)
        return sum(p["max_loss_total"] for p in self.state["positions"].values()
                   if p["underlying"] in members)

    # -- opening -----------------------------------------------------------
    def open_position(self, structure, qty, spot, quotes, meta):
        now_ms = int(meta.get("now_ms") or self.clock())
        unit = float(structure.get("unit", 1.0))
        qty_units = float(qty) * unit
        credit_per_unit = float(structure["credit"])
        credit_total = credit_per_unit * qty_units
        entry_prices = {leg["symbol"]: float(leg["entry_price"]) for leg in structure["legs"]}
        entry_fees = estimate_leg_fees(structure["legs"], entry_prices, qty_units, spot, self.cfg)
        initial_debit = closing_debit(structure, quotes, allow_mark_fallback=True)
        if initial_debit is None:
            initial_debit = credit_per_unit
        max_loss_total = float(structure["max_loss_per_unit"]) * qty_units
        equity_before = float(meta.get("equity", self.equity()))
        expiry_ms = int(meta["expiry_ms"])
        pos_id = f"{meta['underlying']}-{structure['kind']}-{day_utc(expiry_ms).replace('-', '')}-{now_ms}"
        pos = {
            "id": pos_id,
            "underlying": meta["underlying"],
            "kind": structure["kind"],
            "structure": copy.deepcopy(structure),
            "qty": float(qty),
            "unit": unit,
            "opened_at_ms": now_ms,
            "opened_at": iso_utc(now_ms),
            "expiry_ms": expiry_ms,
            "expiry": iso_utc(expiry_ms),
            "dte_at_entry": float(meta.get("dte_days", (expiry_ms - now_ms) / DAY_MS)),
            "credit_per_unit": credit_per_unit,
            "credit_total": credit_total,
            "entry_fees": entry_fees,
            "max_loss_total": max_loss_total,
            "equity_at_entry": equity_before,
            "risk_pct": (max_loss_total / equity_before * 100.0) if equity_before > 0 else None,
            "spot_at_entry": float(spot),
            "atm_iv": meta.get("atm_iv"),
            "iv_rank": meta.get("iv_rank"),
            "iv_percentile": meta.get("iv_percentile"),
            "vrp": meta.get("vrp"),
            "rv30": meta.get("rv30"),
            "expected_move": structure.get("expected_move"),
            "breakevens": structure.get("breakevens"),
            "entry_debit_per_unit": initial_debit,
            "last_debit_per_unit": initial_debit,
            "last_mark_ms": now_ms,
            "take_profit_debit": credit_per_unit * (1.0 - self.cfg["take_profit_pct"] / 100.0),
            "stop_loss_debit": credit_per_unit * (1.0 + self.cfg["stop_loss_credit_multiple"]),
            "close_before_dte": self.cfg["close_before_dte"],
        }
        self.state["positions"][pos_id] = pos
        self.state["cash"] = float(self.state["cash"]) + credit_total - entry_fees
        self._save_state()
        return pos

    # -- marking / closing / settlement ------------------------------------
    def update_mark(self, pos, quotes, now_ms):
        debit = closing_debit(pos["structure"], quotes, allow_mark_fallback=True)
        if debit is None:
            return None
        pos["last_debit_per_unit"] = debit
        pos["last_mark_ms"] = now_ms
        return debit

    def _record_close(self, pos, exit_debit_per_unit, exit_fees, reason, now_ms,
                      spot_at_close=None, settlement_price=None):
        unit, qty = pos["unit"], pos["qty"]
        exit_total = float(exit_debit_per_unit) * unit * qty
        realized = pos["credit_total"] - exit_total - pos["entry_fees"] - float(exit_fees)
        dte_close = max(0.0, (pos["expiry_ms"] - now_ms) / DAY_MS)
        record = {
            "id": pos["id"], "underlying": pos["underlying"], "kind": pos["kind"],
            "structure": pos["structure"], "qty": qty, "unit": unit,
            "opened_at_ms": pos["opened_at_ms"], "opened_at": pos["opened_at"],
            "closed_at_ms": now_ms, "closed_at": iso_utc(now_ms),
            "expiry_ms": pos["expiry_ms"], "expiry": pos["expiry"],
            "dte_at_entry": pos["dte_at_entry"], "dte_at_close": dte_close,
            "credit_per_unit": pos["credit_per_unit"], "credit_total": pos["credit_total"],
            "exit_debit_per_unit": float(exit_debit_per_unit), "exit_total": exit_total,
            "entry_fees": pos["entry_fees"], "exit_fees": float(exit_fees),
            "realized_pnl": realized, "max_loss_total": pos["max_loss_total"],
            "return_on_risk_pct": (realized / pos["max_loss_total"] * 100.0
                                   if pos["max_loss_total"] > 0 else None),
            "exit_reason": reason,
            "spot_at_entry": pos["spot_at_entry"],
            "spot_at_close": spot_at_close,
            "atm_iv": pos.get("atm_iv"), "iv_rank": pos.get("iv_rank"),
            "iv_percentile": pos.get("iv_percentile"), "vrp": pos.get("vrp"),
            "rv30": pos.get("rv30"), "expected_move": pos.get("expected_move"),
            "breakevens": pos.get("breakevens"),
        }
        if settlement_price is not None:
            record["settlement_price"] = float(settlement_price)
        self.state["closed_trades"].append(record)
        self.state["positions"].pop(pos["id"], None)
        self.state["last_exit_ts"][pos["underlying"]] = now_ms
        return record

    def close_position(self, pos, quotes, reason, now_ms, spot=None):
        debit = closing_debit(pos["structure"], quotes, allow_mark_fallback=True)
        if debit is None:
            return None
        prices = closing_leg_prices(pos["structure"], quotes, allow_mark_fallback=True)
        if prices is None:
            return None
        qty_units = pos["qty"] * pos["unit"]
        spot_ref = spot if spot is not None else pos["spot_at_entry"]
        exit_fees = estimate_leg_fees(pos["structure"]["legs"], prices, qty_units, spot_ref, self.cfg)
        exit_total = debit * qty_units
        self.state["cash"] = float(self.state["cash"]) - exit_total - exit_fees
        record = self._record_close(pos, debit, exit_fees, reason, now_ms, spot_at_close=spot)
        self._save_state()
        return record

    def settle_position(self, pos, settlement_price, now_ms, spot=None):
        loss_per_unit = settlement_loss_per_unit(pos["structure"], settlement_price)
        qty_units = pos["qty"] * pos["unit"]
        loss_total = loss_per_unit * qty_units
        self.state["cash"] = float(self.state["cash"]) - loss_total
        record = self._record_close(pos, loss_per_unit, 0.0, "expired", now_ms,
                                    spot_at_close=(spot if spot is not None else settlement_price),
                                    settlement_price=settlement_price)
        self._save_state()
        return record

    # -- equity curve ------------------------------------------------------
    def snapshot_equity(self, now_ms, force=False):
        eq = self.equity()
        peak = max(float(self.state.get("peak_equity", eq)), eq)
        self.state["peak_equity"] = peak
        if peak > 0:
            dd = (peak - eq) / peak * 100.0
            self.state["max_drawdown_pct"] = max(float(self.state.get("max_drawdown_pct", 0.0)), dd)
        last = int(self.state.get("last_equity_snapshot_ts", 0))
        if (force or not self.state["equity_history"]
                or now_ms - last >= self.cfg["equity_snapshot_seconds"] * 1000):
            self.state["equity_history"].append({
                "ts": now_ms, "equity": round(eq, 4), "cash": round(self.state["cash"], 4),
                "open_positions": len(self.state["positions"]),
                "open_risk": round(self.total_open_risk(), 4),
            })
            self.state["equity_history"] = self.state["equity_history"][-5000:]
            self.state["last_equity_snapshot_ts"] = now_ms
        self._save_state()
        return eq
