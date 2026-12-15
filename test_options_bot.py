"""Unit tests for the options paper-trading bot (no network required).

Run with:  ./venv/bin/python -m unittest -v test_options_bot
"""
import copy
import json
import math
import os
import tempfile
import unittest

import options_strategy as strat
from options_config import DEFAULT_CONFIG, load_config, save_config
from options_paper import PaperBroker

DAY_MS = 86_400_000
NOW = 1_800_000_000_000


def cfg_with(**overrides):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg.update(overrides)
    return cfg


def make_chain(spot=100.0, iv=0.30, dte=35.0, rel_spread=0.03,
               strikes=(70, 75, 80, 85, 90, 95, 100, 105, 110, 115, 120, 125, 130),
               min_price=0.03):
    """Synthetic Black-Scholes chain resembling the guide's XYZ example."""
    t = dte / 365.0
    expiry_ms = NOW + int(dte * DAY_MS)
    chain = []
    for strike in strikes:
        for side in ("PUT", "CALL"):
            price = strat.bs_price(spot, strike, t, iv, side)
            if price < min_price:
                continue
            delta = strat.bs_delta(spot, strike, t, iv, side)
            half = max(price * rel_spread / 2.0, min(0.005, spot * 0.0001))
            chain.append({
                "symbol": f"XYZ-{strike}-{side[0]}", "underlying": "XYZUSDT",
                "side": side, "strike": float(strike), "expiry_ms": expiry_ms,
                "dte_days": dte, "mark": price, "mark_iv": iv, "delta": delta,
                "theta": -1.0, "gamma": 0.01, "vega": 1.0,
                "bid": round(price - half, 4), "ask": round(price + half, 4),
                "last": price, "unit": 1.0, "step_size": 0.01, "min_qty": 0.01,
            })
    return chain


def quotes_from_chain(chain):
    return {o["symbol"]: {"bid": o["bid"], "ask": o["ask"], "mark": o["mark"]}
            for o in chain}


class TestPricingAndVol(unittest.TestCase):
    def test_expected_move_matches_guide(self):
        # Guide section 8: 100 * 0.30 * sqrt(35/365) = 9.29
        self.assertAlmostEqual(strat.expected_move(100, 0.30, 35), 9.29, places=2)

    def test_put_call_parity_and_delta(self):
        t, iv = 35 / 365.0, 0.30
        call = strat.bs_price(100, 95, t, iv, "CALL")
        put = strat.bs_price(100, 95, t, iv, "PUT")
        self.assertAlmostEqual(call - put, 100 - 95, places=8)
        dc = strat.bs_delta(100, 95, t, iv, "CALL")
        dp = strat.bs_delta(100, 95, t, iv, "PUT")
        self.assertAlmostEqual(dc - dp, 1.0, places=8)
        self.assertLess(dp, 0)
        self.assertGreater(dc, 0)

    def test_guide_put_delta_values(self):
        t, iv = 35 / 365.0, 0.30
        self.assertAlmostEqual(strat.bs_delta(100, 95, t, iv, "PUT"), -0.275, places=2)
        self.assertAlmostEqual(strat.bs_delta(100, 90, t, iv, "PUT"), -0.119, places=2)

    def test_realized_vol(self):
        self.assertEqual(strat.realized_vol([100.0] * 31, 30), 0.0)
        closes = [100.0 * (1.01 if i % 2 else 0.99) for i in range(31)]
        rv = strat.realized_vol(closes, 30)
        self.assertIsNotNone(rv)
        self.assertGreater(rv, 0.1)
        self.assertIsNone(strat.realized_vol([100.0] * 5, 30))

    def test_iv_rank_and_percentile_guide_example(self):
        values = [0.18] * 10 + [0.48] * 10 + [0.30]  # low 18, high 48, now 30
        m = strat.compute_iv_metrics(values)
        self.assertAlmostEqual(m["iv_rank"], 40.0, places=6)
        self.assertEqual(m["low"], 0.18)
        self.assertEqual(m["high"], 0.48)
        self.assertEqual(m["n"], 21)
        self.assertAlmostEqual(m["iv_percentile"], 10 / 21 * 100, places=6)
        single = strat.compute_iv_metrics([0.30])
        self.assertIsNone(single["iv_rank"])
        self.assertEqual(single["n"], 1)


class TestStructuresAndGates(unittest.TestCase):
    def test_put_spread_matches_guide_shape(self):
        chain = make_chain()
        cfg = cfg_with()
        spread, err = strat.build_spread(chain, "PUT", 100.0, 0.30, 35.0, cfg)
        self.assertIsNone(err)
        self.assertEqual(spread["short_strike"], 95.0)
        self.assertEqual(spread["long_strike"], 90.0)
        self.assertEqual(spread["width"], 5.0)
        self.assertAlmostEqual(spread["breakeven"], 95.0 - spread["credit"], places=8)
        # ~21% of width like the guide's 1.09/5 example, positive EV shape
        self.assertGreater(spread["credit_to_width"], 0.19)
        self.assertLess(spread["credit_to_width"], 0.25)
        self.assertAlmostEqual(spread["max_loss_per_unit"], 5.0 - spread["credit"], places=8)
        self.assertTrue(spread["short_inside_expected_move"])  # 95 inside 1-sigma (9.29)
        self.assertAlmostEqual(spread["short_em_multiple"], 5.0 / 9.29, places=2)
        self.assertEqual(spread["short_em_multiple"] < 1.0, True)

    def test_multi_unit_contract_math(self):
        # XRP-style contract: unit=100 underlying per contract, quote prices
        # normalized to per-underlying-unit (same units as strikes).
        strikes = [0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85, 0.90]
        chain = make_chain(spot=0.75, iv=0.65, dte=9.0, rel_spread=0.05,
                           strikes=strikes, min_price=0.0005)
        for o in chain:
            o["unit"] = 100.0
        s, err = strat.build_structure(chain, 0.75, 0.65, 9.0, cfg_with())
        self.assertIsNone(err)
        self.assertEqual(s["unit"], 100.0)
        self.assertGreater(s["credit"], 0.0)
        self.assertGreater(s["max_loss_per_unit"], 0.0)
        self.assertLess(s["credit_to_width"], 1.0)
        self.assertAlmostEqual(s["credit_to_width"], s["credit"] / s["width"], places=8)
        self.assertAlmostEqual(s["max_loss_per_unit"], s["width"] - s["credit"], places=8)
        # Per-contract max loss is (width - credit) * unit (not width - credit).
        self.assertAlmostEqual(s["max_loss_per_unit"] * s["unit"],
                               (s["width"] - s["credit"]) * 100.0, places=8)

    def test_auto_prefers_iron_condor(self):
        chain = make_chain()
        cfg = cfg_with(strategy="auto")
        s, err = strat.build_structure(chain, 100.0, 0.30, 35.0, cfg)
        self.assertIsNone(err)
        self.assertEqual(s["kind"], "iron_condor")
        self.assertEqual(len(s["legs"]), 4)
        self.assertEqual(len(s["spreads"]), 2)
        put, call = s["put_spread"], s["call_spread"]
        self.assertAlmostEqual(s["credit"], put["credit"] + call["credit"], places=8)
        self.assertEqual(s["width"], max(put["width"], call["width"]))
        self.assertAlmostEqual(s["max_loss_per_unit"], s["width"] - s["credit"], places=8)
        self.assertAlmostEqual(s["credit_to_width"], s["credit"] / s["width"], places=8)
        self.assertEqual(s["breakevens"][0], put["short_strike"] - s["credit"])
        self.assertEqual(s["breakevens"][1], call["short_strike"] + s["credit"])
        actions = [leg["action"] for leg in s["legs"]]
        self.assertEqual(actions.count("SELL"), 2)
        self.assertEqual(actions.count("BUY"), 2)
        # entry prices are conservative: short legs at bid, long legs at ask
        chain_by_symbol = {o["symbol"]: o for o in chain}
        for leg in s["legs"]:
            expected_px = (chain_by_symbol[leg["symbol"]]["bid"] if leg["action"] == "SELL"
                           else chain_by_symbol[leg["symbol"]]["ask"])
            self.assertEqual(leg["entry_price"], expected_px)

    def test_explicit_strategies(self):
        chain = make_chain()
        put, _ = strat.build_structure(chain, 100.0, 0.30, 35.0,
                                       cfg_with(strategy="put_spread"))
        self.assertEqual(put["kind"], "put_credit_spread")
        self.assertEqual(len(put["legs"]), 2)
        call, _ = strat.build_structure(chain, 100.0, 0.30, 35.0,
                                        cfg_with(strategy="call_spread"))
        self.assertEqual(call["kind"], "call_credit_spread")
        puts_only = [o for o in chain if o["side"] == "PUT"]
        none, err = strat.build_structure(puts_only, 100.0, 0.30, 35.0,
                                          cfg_with(strategy="iron_condor"))
        self.assertIsNone(none)
        self.assertIn("condor needs both sides", err)

    def test_credit_width_filter_rejects_cheap_spread(self):
        chain = make_chain()
        cfg = cfg_with(min_credit_to_width=0.50)
        spread, err = strat.build_spread(chain, "PUT", 100.0, 0.30, 35.0, cfg)
        self.assertIsNone(spread)
        self.assertIn("credit/width", err)

    def test_edge_gates(self):
        cfg = cfg_with(min_vrp=0.02, min_iv_rank=25.0, min_iv_history_days=20,
                       require_iv_rank=True)
        m = {"iv_rank": 40.0, "iv_percentile": 60.0, "n": 30}
        ok = strat.evaluate_edge_gates(0.30, 0.25, m, cfg)
        self.assertTrue(ok["passed"])
        self.assertTrue(ok["iv_rank_applied"])
        self.assertAlmostEqual(ok["vrp"], 0.05, places=8)

        weak = strat.evaluate_edge_gates(0.22, 0.25, m, cfg)
        self.assertFalse(weak["passed"])
        self.assertTrue(any("VRP" in r for r in weak["reasons"]))

        low_rank = strat.evaluate_edge_gates(0.30, 0.25, {"iv_rank": 10.0, "n": 30}, cfg)
        self.assertFalse(low_rank["passed"])
        self.assertTrue(any("IV rank" in r for r in low_rank["reasons"]))

        young = strat.evaluate_edge_gates(0.30, 0.25, {"iv_rank": 10.0, "n": 5}, cfg)
        self.assertTrue(young["passed"])
        self.assertFalse(young["iv_rank_applied"])

        relaxed = strat.evaluate_edge_gates(0.30, 0.25, {"iv_rank": 10.0, "n": 30},
                                            cfg_with(require_iv_rank=False))
        self.assertTrue(relaxed["passed"])

        missing = strat.evaluate_edge_gates(0.30, None, None, cfg)
        self.assertFalse(missing["passed"])


class TestExecutionMath(unittest.TestCase):
    def test_closing_debit_uses_ask_for_shorts_bid_for_longs(self):
        chain = make_chain()
        s, _ = strat.build_structure(chain, 100.0, 0.30, 35.0, cfg_with(strategy="put_spread"))
        quotes = quotes_from_chain(chain)
        credit = strat.entry_credit(s, quotes)
        self.assertAlmostEqual(credit, s["credit"], places=8)
        debit = strat.closing_debit(s, quotes)
        # buying back at ask / selling long at bid costs more than entry credit
        self.assertGreater(debit, credit)
        self.assertAlmostEqual(debit, s["put_spread"]["legs"][0]["entry_price"]
                               - s["put_spread"]["legs"][1]["entry_price"]
                               + (quotes[s["legs"][0]["symbol"]]["ask"]
                                  - quotes[s["legs"][0]["symbol"]]["bid"])
                               + (quotes[s["legs"][1]["symbol"]]["ask"]
                                  - quotes[s["legs"][1]["symbol"]]["bid"]), places=6)

    def test_closing_debit_falls_back_to_mark(self):
        chain = make_chain()
        s, _ = strat.build_structure(chain, 100.0, 0.30, 35.0, cfg_with(strategy="put_spread"))
        quotes = quotes_from_chain(chain)
        for leg in s["legs"]:
            quotes[leg["symbol"]]["bid"] = 0.0
            quotes[leg["symbol"]]["ask"] = 0.0
        debit = strat.closing_debit(s, quotes, allow_mark_fallback=True)
        self.assertIsNotNone(debit)
        # without fallback it is unavailable
        self.assertIsNone(strat.closing_debit(s, quotes, allow_mark_fallback=False))

    def test_fees_formula_cap(self):
        cfg = cfg_with(taker_fee_rate=0.0003, fee_cap_premium_pct=0.10)
        legs = [{"symbol": "A"}, {"symbol": "B"}]
        prices = {"A": 1.65, "B": 0.10}
        fees = strat.estimate_leg_fees(legs, prices, 2.0, 100.0, cfg)
        # A: min(0.03, 0.165) * 2 = 0.06 ; B: min(0.03, 0.01) * 2 = 0.02
        self.assertAlmostEqual(fees, 0.08, places=8)

    def test_settlement_payoffs(self):
        chain = make_chain()
        cfg = cfg_with()
        put, _ = strat.build_structure(chain, 100.0, 0.30, 35.0, cfg_with(strategy="put_spread"))
        call, _ = strat.build_structure(chain, 100.0, 0.30, 35.0, cfg_with(strategy="call_spread"))
        condor, _ = strat.build_structure(chain, 100.0, 0.30, 35.0, cfg)
        self.assertEqual(strat.settlement_loss_per_unit(put, 97.0), 0.0)
        self.assertAlmostEqual(strat.settlement_loss_per_unit(put, 92.0), 3.0)
        self.assertAlmostEqual(strat.settlement_loss_per_unit(put, 85.0), 5.0)
        self.assertAlmostEqual(strat.settlement_loss_per_unit(put, 70.0), 5.0)
        self.assertEqual(strat.settlement_loss_per_unit(call, 103.0), 0.0)
        self.assertAlmostEqual(strat.settlement_loss_per_unit(call, 107.0), 2.0)
        self.assertAlmostEqual(strat.settlement_loss_per_unit(call, 125.0), 5.0)
        self.assertEqual(strat.settlement_loss_per_unit(condor, 100.0), 0.0)
        self.assertAlmostEqual(strat.settlement_loss_per_unit(condor, 85.0), 5.0)
        self.assertAlmostEqual(strat.settlement_loss_per_unit(condor, 125.0), 5.0)

    def test_size_helpers_and_guide_example(self):
        self.assertEqual(strat.floor_to_step(0.199, 0.01), 0.19)
        self.assertEqual(strat.floor_to_step(1.278, 1.0), 1.0)
        # Guide section 13: $25,000 * 2% = $500 -> one 95/90 spread with $391 max loss
        self.assertEqual(strat.size_position(25000, 2.0, 391, step_size=1.0, min_qty=1.0), 1.0)
        self.assertAlmostEqual(
            strat.size_position(25000, 2.0, 391, step_size=0.01, min_qty=0.01), 1.27)
        self.assertEqual(strat.size_position(100, 2.0, 500, step_size=0.01, min_qty=0.01), 0.0)
        self.assertEqual(strat.size_position_by_dollars(0, 100), 0.0)

    def test_exit_rules_guide_section_16_17(self):
        cfg = cfg_with(take_profit_pct=50.0, stop_loss_credit_multiple=2.0, close_before_dte=7.0)
        credit = 1.09
        self.assertEqual(strat.exit_reason(credit, 0.545, 20, cfg), "take_profit")
        self.assertIsNone(strat.exit_reason(credit, 0.60, 20, cfg))
        self.assertEqual(strat.exit_reason(credit, 3.27, 20, cfg), "stop_loss")  # loss = 2x credit
        self.assertEqual(strat.exit_reason(credit, 0.80, 6, cfg), "time_exit")
        self.assertEqual(strat.exit_reason(credit, 0.50, 6, cfg), "take_profit")
        self.assertEqual(strat.exit_reason(credit, 3.50, 6, cfg), "stop_loss")
        self.assertEqual(strat.exit_reason(credit, 0.80, 7, cfg), "time_exit")


class TestPerformanceStats(unittest.TestCase):
    def test_ev_kelly_and_se_match_guide(self):
        # Guide section 5: 80 wins of $165, 20 losses of $700 -> EV -$8
        trades = [{"realized_pnl": 165.0}] * 80 + [{"realized_pnl": -700.0}] * 20
        s = strat.summarize_trades(trades)
        self.assertEqual(s["n"], 100)
        self.assertAlmostEqual(s["win_rate"], 0.80)
        self.assertAlmostEqual(s["avg_win"], 165.0)
        self.assertAlmostEqual(s["avg_loss"], 700.0)
        self.assertAlmostEqual(s["ev_per_trade"], -8.0)
        self.assertAlmostEqual(s["break_even_win_rate"], 700 / 865, places=8)
        self.assertAlmostEqual(s["kelly_fraction"], 0.8 - 0.2 / (165 / 700), places=8)
        self.assertAlmostEqual(s["standard_error"], 0.04, places=8)
        self.assertAlmostEqual(s["win_rate_ci_low"], 0.7216, places=4)
        self.assertAlmostEqual(s["win_rate_ci_high"], 0.8784, places=4)

    def test_95_90_spread_kelly_guide(self):
        trades = [{"realized_pnl": 109.0}] * 80 + [{"realized_pnl": -391.0}] * 20
        s = strat.summarize_trades(trades)
        b = 109.0 / 391.0
        self.assertAlmostEqual(s["kelly_fraction"], 0.8 - 0.2 / b, places=8)
        self.assertAlmostEqual(s["kelly_fraction"] * 100, 8.3, places=1)
        self.assertAlmostEqual(s["half_kelly"], s["kelly_fraction"] / 2)
        self.assertAlmostEqual(s["quarter_kelly"], s["kelly_fraction"] / 4)

    def test_empty_stats(self):
        s = strat.summarize_trades([])
        self.assertEqual(s["n"], 0)
        self.assertIsNone(s["win_rate"])
        self.assertIsNone(s["kelly_fraction"])


class TestPaperBroker(unittest.TestCase):
    def _broker(self, tmp, **overrides):
        cfg = cfg_with(paper_starting_balance=10000.0, **overrides)
        return PaperBroker(os.path.join(tmp, "paper_state.json"),
                           os.path.join(tmp, "iv_history.json"),
                           cfg, clock=lambda: NOW, logger=lambda m: None)

    def test_open_take_profit_close_accounting(self):
        with tempfile.TemporaryDirectory() as tmp:
            broker = self._broker(tmp)
            chain = make_chain()
            cfg = broker.cfg
            structure, _ = strat.build_structure(chain, 100.0, 0.30, 35.0, cfg)
            quotes = quotes_from_chain(chain)
            expiry_ms = NOW + 35 * DAY_MS
            qty = 10.0
            meta = {"underlying": "XYZUSDT", "now_ms": NOW, "expiry_ms": expiry_ms,
                    "dte_days": 35.0, "atm_iv": 0.30, "iv_rank": 40.0,
                    "iv_percentile": 60.0, "vrp": 0.05, "rv30": 0.25, "equity": 10000.0}
            pos = broker.open_position(structure, qty, 100.0, quotes, meta)

            entry_fees = strat.estimate_leg_fees(
                structure["legs"],
                {leg["symbol"]: leg["entry_price"] for leg in structure["legs"]},
                qty, 100.0, cfg)
            credit_total = structure["credit"] * qty
            self.assertAlmostEqual(pos["entry_fees"], entry_fees, places=8)
            self.assertAlmostEqual(broker.state["cash"], 10000.0 + credit_total - entry_fees, places=6)
            initial_debit = strat.closing_debit(structure, quotes)
            self.assertAlmostEqual(
                broker.equity(),
                10000.0 + credit_total - entry_fees - initial_debit * qty, places=6)
            self.assertEqual(len(broker.state["positions"]), 1)
            self.assertTrue(os.path.exists(os.path.join(tmp, "paper_state.json")))

            # Prices collapse to 20% -> take-profit threshold reached
            cheap_quotes = {sym: {k: v * 0.2 for k, v in q.items()}
                            for sym, q in quotes.items()}
            new_debit = strat.closing_debit(structure, cheap_quotes)
            self.assertEqual(
                strat.exit_reason(pos["credit_per_unit"], new_debit, 25.0, cfg), "take_profit")
            rec = broker.close_position(pos, cheap_quotes, "take_profit", NOW + 1000, spot=101.0)
            exit_fees = strat.estimate_leg_fees(
                structure["legs"], strat.closing_leg_prices(structure, cheap_quotes),
                qty, 101.0, cfg)
            expected_pnl = credit_total - new_debit * qty - entry_fees - exit_fees
            self.assertAlmostEqual(rec["realized_pnl"], expected_pnl, places=6)
            self.assertAlmostEqual(broker.state["cash"], 10000.0 + expected_pnl, places=6)
            self.assertAlmostEqual(broker.equity(), broker.state["cash"], places=8)
            self.assertEqual(len(broker.state["positions"]), 0)
            self.assertEqual(len(broker.state["closed_trades"]), 1)
            self.assertEqual(broker.state["last_exit_ts"]["XYZUSDT"], NOW + 1000)
            self.assertEqual(broker.state["closed_trades"][0]["exit_reason"], "take_profit")

    def test_expiry_settlement_and_equity_curve(self):
        with tempfile.TemporaryDirectory() as tmp:
            broker = self._broker(tmp)
            chain = make_chain()
            cfg = broker.cfg
            structure, _ = strat.build_structure(chain, 100.0, 0.30, 35.0,
                                                 cfg_with(strategy="put_spread"))
            quotes = quotes_from_chain(chain)
            expiry_ms = NOW + 35 * DAY_MS
            qty = 4.0
            meta = {"underlying": "XYZUSDT", "now_ms": NOW, "expiry_ms": expiry_ms,
                    "dte_days": 35.0, "equity": 10000.0}
            pos = broker.open_position(structure, qty, 100.0, quotes, meta)
            entry_fees = pos["entry_fees"]
            credit_total = pos["credit_total"]
            # Settlement at 70 -> short 95 put vs long 90 put loses full 5-wide width
            rec = broker.settle_position(pos, 70.0, expiry_ms + 1000)
            expected_pnl = credit_total - 5.0 * qty - entry_fees
            self.assertAlmostEqual(rec["realized_pnl"], expected_pnl, places=6)
            self.assertEqual(rec["exit_reason"], "expired")
            self.assertAlmostEqual(broker.state["cash"], 10000.0 + expected_pnl, places=6)
            self.assertEqual(len(broker.state["positions"]), 0)
            eq = broker.snapshot_equity(expiry_ms + 2000, force=True)
            self.assertAlmostEqual(eq, 10000.0 + expected_pnl, places=6)
            self.assertEqual(len(broker.state["equity_history"]), 1)
            self.assertGreater(broker.state["max_drawdown_pct"], 0.0)

    def test_risk_aggregation_and_cooldown_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            broker = self._broker(tmp, correlated_groups={"crypto": ["BTCUSDT", "ETHUSDT"]})
            chain = make_chain()
            structure, _ = strat.build_structure(chain, 100.0, 0.30, 35.0, cfg_with(strategy="put_spread"))
            quotes = quotes_from_chain(chain)
            expiry_ms = NOW + 35 * DAY_MS
            meta1 = {"underlying": "BTCUSDT", "now_ms": NOW, "expiry_ms": expiry_ms,
                     "dte_days": 35.0, "equity": 10000.0}
            p1 = broker.open_position(structure, 1.0, 100.0, quotes, meta1)
            meta2 = dict(meta1, underlying="ETHUSDT")
            p2 = broker.open_position(structure, 2.0, 100.0, quotes, meta2)
            self.assertAlmostEqual(broker.total_open_risk(),
                                   p1["max_loss_total"] + p2["max_loss_total"], places=8)
            self.assertAlmostEqual(broker.group_open_risk("BTCUSDT"),
                                   p1["max_loss_total"] + p2["max_loss_total"], places=8)
            self.assertAlmostEqual(broker.group_open_risk("ETHUSDT"),
                                   p1["max_loss_total"] + p2["max_loss_total"], places=8)
            self.assertEqual(broker.group_open_risk("SOLUSDT"), 0.0)

    def test_iv_history_recording_and_same_day_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            broker = self._broker(tmp, min_iv_history_days=2, require_iv_rank=False,
                                  iv_history_days=365)
            m1 = broker.iv_metrics("BTCUSDT", 0.30, NOW, record=True)
            self.assertEqual(m1["n"], 1)
            self.assertIsNone(m1["iv_rank"])
            m2 = broker.iv_metrics("BTCUSDT", 0.40, NOW + DAY_MS, record=True)
            self.assertEqual(m2["n"], 2)
            self.assertAlmostEqual(m2["iv_rank"], 100.0)
            # same day overwrite (no duplicate row)
            m3 = broker.iv_metrics("BTCUSDT", 0.35, NOW + DAY_MS + 3600_000, record=True)
            self.assertEqual(m3["n"], 2)
            self.assertAlmostEqual(m3["low"], 0.30)
            self.assertAlmostEqual(m3["high"], 0.35)
            self.assertAlmostEqual(m3["iv_rank"], 100.0)
            self.assertAlmostEqual(m3["iv_percentile"], 50.0)
            # scan mode (record=False) must not persist a new day
            broker.iv_metrics("BTCUSDT", 0.25, NOW + 2 * DAY_MS, record=False)
            self.assertEqual(len(broker.iv_history["BTCUSDT"]), 2)
            # persisted file has the recorded history
            with open(os.path.join(tmp, "iv_history.json")) as f:
                saved = json.load(f)
            self.assertEqual(len(saved["BTCUSDT"]), 2)


class TestDashboard(unittest.TestCase):
    def test_dashboard_renders_all_sections(self):
        import options_bot
        with tempfile.TemporaryDirectory() as tmp:
            cfg = cfg_with(paper_starting_balance=10000.0, underlyings=["BTCUSDT"])
            broker = PaperBroker(os.path.join(tmp, "state.json"),
                                 os.path.join(tmp, "iv.json"), cfg,
                                 clock=lambda: NOW, logger=lambda m: None)
            chain = make_chain()
            structure, _ = strat.build_structure(chain, 100.0, 0.30, 35.0, cfg)
            quotes = quotes_from_chain(chain)
            expiry_ms = NOW + 35 * DAY_MS
            meta = {"underlying": "BTCUSDT", "now_ms": NOW, "expiry_ms": expiry_ms,
                    "dte_days": 35.0, "atm_iv": 0.30, "iv_rank": 40.0,
                    "iv_percentile": 60.0, "vrp": 0.05, "rv30": 0.25, "equity": 10000.0}
            broker.open_position(structure, 5.0, 100.0, quotes, meta)
            analysis = {
                "underlying": "BTCUSDT", "spot": 100.0, "expiry": expiry_ms,
                "dte_days": (expiry_ms - (NOW + 1000)) / DAY_MS, "atm_iv": 0.30,
                "iv_metrics": {"iv_rank": 40.0, "iv_percentile": 60.0, "n": 21},
                "rv30": 0.25, "gates": {"passed": True, "vrp": 0.05, "reasons": [],
                                        "iv_rank": 40.0, "iv_percentile": 60.0, "n": 21},
                "structure": structure, "build_error": None, "decision": "in position",
            }
            res = {"now_ms": NOW + 1000, "analyses": {"BTCUSDT": analysis},
                   "events": ["[ENTRY] BTCUSDT test"]}
            dash = options_bot.render_dashboard(cfg, broker, res, 3,
                                                started_ms=NOW - 5000, loop_seconds=60)
            for text in ["OPTIONS PAPER BOT", "PAPER ONLY", "ACCOUNT", "OPEN POSITIONS (1)",
                         "MARKET WATCH", "RECENT CLOSED TRADES (0)", "THIS CYCLE",
                         "[ENTRY] BTCUSDT test", "iron_condor", "Cycle #3",
                         "IN POSITION", "TP debit ≤"]:
                self.assertIn(text, dash)
            # closed-trade and no-position rendering path
            broker2 = PaperBroker(os.path.join(tmp, "state2.json"),
                                  os.path.join(tmp, "iv2.json"), cfg,
                                  clock=lambda: NOW, logger=lambda m: None)
            res2 = {"now_ms": NOW, "analyses": {}, "events": []}
            dash2 = options_bot.render_dashboard(cfg, broker2, res2, 1, started_ms=NOW)
            self.assertIn("OPEN POSITIONS (0)", dash2)
            self.assertIn("data unavailable", dash2)
            self.assertIn("no entries or exits", dash2)


class TestMarketAdapter(unittest.TestCase):
    def _fake_market(self):
        from options_market import BinanceOptionsMarket
        expiry = NOW + 10 * DAY_MS
        sym = "XRP-261225-0.75-C"
        info = {
            "serverTime": NOW,
            "optionSymbols": [{
                "symbol": sym, "underlying": "XRPUSDT", "side": "CALL",
                "strikePrice": "0.75", "expiryDate": expiry, "status": "TRADING",
                "unit": 100,
                "filters": [{"filterType": "LOT_SIZE", "minQty": "0.01", "stepSize": "0.01"}],
            }],
        }
        marks = [{"symbol": sym, "markPrice": "3.0", "markIV": "0.6",
                  "delta": "0.5", "theta": "-0.1", "gamma": "0.01", "vega": "0.1",
                  "bidIV": "0.59", "askIV": "0.61"}]
        tickers = [{"symbol": sym, "bidPrice": "2.9", "askPrice": "3.1",
                    "lastPrice": "3.0", "volume": "10"}]

        class FakeMarket(BinanceOptionsMarket):
            def _get(self, base, path, params=None):
                if path == "/eapi/v1/exchangeInfo":
                    return info
                if path == "/eapi/v1/mark":
                    return marks
                if path == "/eapi/v1/ticker":
                    return tickers
                raise AssertionError(f"unexpected GET {path}")

        m = FakeMarket()
        m.begin_cycle()
        return m, expiry, sym

    def test_quotes_normalized_by_contract_unit(self):
        m, _, sym = self._fake_market()
        q = m.get_quotes("XRPUSDT")[sym]
        self.assertEqual(q["unit"], 100.0)
        self.assertAlmostEqual(q["mark"], 0.03, places=10)
        self.assertAlmostEqual(q["bid"], 0.029, places=10)
        self.assertAlmostEqual(q["ask"], 0.031, places=10)
        self.assertAlmostEqual(q["last"], 0.03, places=10)
        self.assertAlmostEqual(q["mark_iv"], 0.6)

    def test_get_retries_on_rate_limit(self):
        from unittest import mock
        from options_market import BinanceOptionsMarket, MarketDataError

        class Limited:
            status_code = 429
            headers = {"Retry-After": "0.01"}

        class Ok:
            status_code = 200
            headers = {}

            def json(self):
                return {"ok": True}

        m = BinanceOptionsMarket(timeout=1)
        with mock.patch("options_market.requests.get",
                        side_effect=[Limited(), Ok()]) as patched, \
                mock.patch("options_market.time.sleep") as sleeper:
            self.assertEqual(m._get("https://x", "/eapi/v1/index"), {"ok": True})
            self.assertEqual(patched.call_count, 2)
            sleeper.assert_called_once()
        with mock.patch("options_market.requests.get", return_value=Limited()), \
                mock.patch("options_market.time.sleep"):
            with self.assertRaises(MarketDataError):
                m._get("https://x", "/eapi/v1/index", max_retries=1)

    def test_short_dated_fallback_expiry_selection(self):
        m, expiry, sym = self._fake_market()
        e, chain, exps = m.get_chain("XRPUSDT", NOW, 30.0, 45.0, fallback_min_dte=8.0)
        self.assertEqual(e, expiry)
        self.assertEqual(exps, [expiry])
        self.assertEqual(len(chain), 1)
        o = chain[0]
        self.assertEqual(o["unit"], 100.0)
        self.assertAlmostEqual(o["dte_days"], 10.0, places=6)
        self.assertAlmostEqual(o["bid"], 0.029, places=10)
        self.assertEqual(o["min_qty"], 0.01)
        self.assertEqual(o["step_size"], 0.01)
        # Without the fallback there is no expiry in the 30-45 DTE window.
        m2, _, _ = self._fake_market()
        e2, chain2, exps2 = m2.get_chain("XRPUSDT", NOW, 30.0, 45.0)
        self.assertIsNone(e2)
        self.assertEqual(chain2, [])
        self.assertEqual(exps2, [expiry])


class TestBalanceAndFX(unittest.TestCase):
    def test_resolve_inr_balance_and_state_metadata(self):
        import options_bot
        cfg = cfg_with(paper_starting_balance=10000.0, paper_starting_currency="INR",
                       usd_inr_fallback=92.0, underlyings=["BTCUSDT"])

        class FakeMarket:
            def get_usd_inr_rate(self, fallback=92.0):
                return 80.0, "test-fx"

        info = options_bot.resolve_starting_balance(cfg, FakeMarket())
        self.assertAlmostEqual(cfg["paper_starting_balance"], 125.0)
        self.assertEqual(info["currency"], "INR")
        self.assertEqual(info["inr"], 10000.0)
        self.assertEqual(info["source"], "test-fx")
        with tempfile.TemporaryDirectory() as tmp:
            broker = PaperBroker(os.path.join(tmp, "state.json"),
                                 os.path.join(tmp, "iv.json"), cfg,
                                 clock=lambda: NOW, logger=lambda m: None)
            self.assertEqual(broker.state["starting_balance"], 125.0)
            self.assertEqual(broker.state["starting_balance_inr"], 10000.0)
            self.assertEqual(broker.state["usd_inr_rate"], 80.0)
            self.assertAlmostEqual(broker.equity(), 125.0)
            res = {"now_ms": NOW, "analyses": {}, "events": []}
            dash = options_bot.render_dashboard(cfg, broker, res, 1, started_ms=NOW)
            self.assertIn("₹10,000 INR", dash)
            self.assertIn("$125.00", dash)
            self.assertIn("80.0000 USD/INR", dash)
            self.assertIn("test-fx", dash)

    def test_resolve_usd_balance(self):
        import options_bot
        cfg = cfg_with(paper_starting_balance=500.0, paper_starting_currency="USD")
        info = options_bot.resolve_starting_balance(cfg, object())
        self.assertEqual(cfg["paper_starting_balance"], 500.0)
        self.assertIsNone(cfg["usd_inr_rate"])
        self.assertIsNone(cfg["paper_starting_balance_inr"])
        self.assertEqual(info["currency"], "USD")

    def test_get_usd_inr_rate_endpoints_and_fallback(self):
        from unittest import mock
        from options_market import BinanceOptionsMarket

        class Resp:
            def __init__(self, data):
                self._data = data

            def raise_for_status(self):
                return None

            def json(self):
                return self._data

        m = BinanceOptionsMarket(timeout=1)
        with mock.patch("options_market.requests.get",
                        return_value=Resp({"rates": {"INR": 95.5}})) as patched:
            rate, src = m.get_usd_inr_rate(fallback=92.0)
            self.assertAlmostEqual(rate, 95.5)
            self.assertEqual(src, "open.er-api.com")
            self.assertEqual(patched.call_args[0][0],
                             "https://open.er-api.com/v6/latest/USD")

        calls = {"n": 0}

        def flaky_get(url, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("first endpoint down")
            return Resp({"rates": {"INR": 91.0}})

        with mock.patch("options_market.requests.get", side_effect=flaky_get):
            rate, src = m.get_usd_inr_rate(fallback=92.0)
            self.assertAlmostEqual(rate, 91.0)
            self.assertEqual(src, "frankfurter.app")

        with mock.patch("options_market.requests.get", side_effect=RuntimeError("offline")):
            rate, src = m.get_usd_inr_rate(fallback=92.0)
            self.assertEqual(rate, 92.0)
            self.assertEqual(src, "fallback")


class TestWebUI(unittest.TestCase):
    def _fixture(self, tmp):
        cfg = cfg_with(paper_starting_balance=10000.0, paper_starting_currency="USD",
                       underlyings=["BTCUSDT", "ETHUSDT"], ui_refresh_seconds=2)
        broker = PaperBroker(os.path.join(tmp, "state.json"),
                             os.path.join(tmp, "iv.json"), cfg,
                             clock=lambda: NOW, logger=lambda m: None)
        chain = make_chain()
        structure, _ = strat.build_structure(chain, 100.0, 0.30, 35.0, cfg)
        quotes = quotes_from_chain(chain)
        expiry_ms = NOW + 35 * DAY_MS
        meta = {"underlying": "BTCUSDT", "now_ms": NOW, "expiry_ms": expiry_ms,
                "dte_days": 35.0, "atm_iv": 0.30, "iv_rank": 40.0,
                "iv_percentile": 60.0, "vrp": 0.05, "rv30": 0.25, "equity": 10000.0}
        broker.open_position(structure, 5.0, 100.0, quotes, meta)
        btc = {
            "underlying": "BTCUSDT", "spot": 100.0, "expiry": expiry_ms,
            "dte_days": (expiry_ms - (NOW + 1000)) / DAY_MS, "atm_iv": 0.30,
            "iv_metrics": {"iv_rank": 40.0, "iv_percentile": 60.0, "n": 21},
            "rv30": 0.25, "gates": {"passed": True, "vrp": 0.05, "reasons": [],
                                    "iv_rank": 40.0, "iv_percentile": 60.0, "n": 21},
            "structure": structure, "build_error": None, "decision": "in position",
        }
        eth = {
            "underlying": "ETHUSDT", "spot": 50.0, "expiry": expiry_ms,
            "dte_days": 35.0, "atm_iv": 0.20,
            "iv_metrics": {"iv_rank": None, "iv_percentile": None, "n": 1},
            "rv30": 0.35, "gates": {"passed": False, "vrp": -0.15,
                                    "reasons": ["VRP -15.0 pts < min 2.0 pts"],
                                    "iv_rank": None, "iv_percentile": None,
                                    "iv_rank_applied": False, "n": 1},
            "structure": None, "build_error": None,
            "decision": "skipped: edge gate not met",
        }
        res = {"now_ms": NOW + 1000,
               "analyses": {"BTCUSDT": btc, "ETHUSDT": eth},
               "events": ["[ENTRY] BTCUSDT test", "noise line"]}
        return cfg, broker, res, structure, expiry_ms

    def test_snapshot_contains_account_positions_market_meta(self):
        import options_ui
        with tempfile.TemporaryDirectory() as tmp:
            cfg, broker, res, structure, expiry_ms = self._fixture(tmp)
            snap = options_ui.build_ui_snapshot(cfg, broker, res, 3,
                                                started_ms=NOW - 5000, loop_seconds=10)
            json.dumps(snap)  # must be JSON-serializable
            meta = snap["meta"]
            self.assertTrue(meta["paper_only"])
            self.assertEqual(meta["cycle"], 3)
            self.assertAlmostEqual(meta["loop_seconds"], 10.0)
            self.assertAlmostEqual(meta["poll_seconds"], 2.0)
            self.assertEqual(meta["config"]["underlyings"], ["BTCUSDT", "ETHUSDT"])

            acc = snap["account"]
            self.assertEqual(acc["open_positions"], 1)
            self.assertEqual(acc["closed_trades"], 0)
            self.assertIsNone(acc["win_rate"])
            self.assertIsNone(acc["ev_per_trade"])
            self.assertAlmostEqual(acc["equity"], broker.equity())
            self.assertAlmostEqual(acc["total_pnl"], broker.equity() - 10000.0)
            self.assertGreater(acc["open_risk"], 0)
            self.assertEqual(acc["starting_balance"], 10000.0)

            self.assertEqual(len(snap["positions"]), 1)
            pos = snap["positions"][0]
            self.assertEqual(pos["underlying"], "BTCUSDT")
            self.assertEqual(pos["kind"], "iron_condor")
            self.assertIn("Iron condor", pos["label"])
            self.assertAlmostEqual(pos["credit_total"], structure["credit"] * 5.0)
            self.assertAlmostEqual(pos["dte"], (expiry_ms - (NOW + 1000)) / DAY_MS)
            self.assertAlmostEqual(pos["unrealized"],
                                   (pos["credit_total"] - pos["debit_now"]) - broker.state["positions"][pos["id"]]["entry_fees"])

            m = {r["underlying"]: r for r in snap["market"]}
            self.assertEqual(m["BTCUSDT"]["status"], "in_position")
            self.assertTrue(m["BTCUSDT"]["gate_passed"])
            self.assertIn("Iron condor", m["BTCUSDT"]["candidate"]["label"])
            self.assertEqual(m["ETHUSDT"]["status"], "skipped")
            self.assertEqual(m["ETHUSDT"]["status_detail"], "Edge gate not met")
            self.assertFalse(m["ETHUSDT"]["gate_passed"])
            self.assertEqual(m["ETHUSDT"]["gate_reasons"],
                             ["VRP -15.0 pts < min 2.0 pts"])
            # Only actionable event lines reach the UI.
            self.assertEqual(snap["events"], ["[ENTRY] BTCUSDT test"])

            path = options_ui.write_ui_snapshot(tmp, snap)
            self.assertEqual(path, os.path.join(tmp, "dashboard.json"))
            with open(path) as f:
                self.assertEqual(json.load(f)["meta"]["cycle"], 3)

    def test_snapshot_handles_cycle_error_and_closed_trades(self):
        import options_ui
        with tempfile.TemporaryDirectory() as tmp:
            cfg, broker, res, structure, expiry_ms = self._fixture(tmp)
            pos = next(iter(broker.state["positions"].values()))
            broker.close_position(pos, quotes_from_chain(make_chain()), "take_profit",
                                  NOW + 2000, spot=100.0)
            res_err = {"now_ms": NOW + 3000, "analyses": {}, "events": [],
                       "error": "MarketDataError('boom')"}
            snap = options_ui.build_ui_snapshot(cfg, broker, res_err, 4,
                                                started_ms=NOW - 9000, loop_seconds=10)
            self.assertEqual(snap["account"]["closed_trades"], 1)
            self.assertEqual(len(snap["closed_trades"]), 1)
            self.assertEqual(snap["closed_trades"][0]["exit_reason"], "take_profit")
            self.assertEqual(snap["positions"], [])
            self.assertEqual({r["underlying"] for r in snap["market"]},
                             {"BTCUSDT", "ETHUSDT"})
            for r in snap["market"]:
                self.assertEqual(r["status"], "unavailable")
            self.assertTrue(any("ERROR cycle failed" in e for e in snap["events"]))

    def test_http_server_serves_page_and_state(self):
        import urllib.error
        import urllib.request
        import options_ui
        with tempfile.TemporaryDirectory() as tmp:
            snap_path = os.path.join(tmp, "dashboard.json")
            options_ui.write_ui_snapshot(tmp, {"hello": "world"})
            html = os.path.join(tmp, "page.html")
            with open(html, "w") as f:
                f.write("<html>ok</html>")
            server, _ = options_ui.start_ui_server("127.0.0.1", 0, snap_path,
                                                   html_path=html)
            try:
                port = server.server_address[1]
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                    self.assertEqual(r.status, 200)
                    self.assertIn("text/html", r.headers["Content-Type"])
                    self.assertIn(b"<html>ok</html>", r.read())
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as r:
                    self.assertEqual(r.status, 200)
                    self.assertEqual(json.loads(r.read()), {"hello": "world"})
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/nope", timeout=5)
                self.assertEqual(ctx.exception.code, 404)
                ctx.exception.close()
                os.remove(snap_path)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as r:
                    self.assertEqual(json.loads(r.read()),
                                     {"waiting": True, "paper_only": True})
            finally:
                server.shutdown()
                server.server_close()

    def test_ui_html_is_self_contained(self):
        import options_ui
        self.assertTrue(os.path.exists(options_ui.UI_HTML_PATH))
        with open(options_ui.UI_HTML_PATH) as f:
            html = f.read()
        for banned in ("http://", "https://", "//cdn"):
            self.assertNotIn(banned, html)
        for elem_id in ("equity", "pnl", "positions", "market-rows",
                        "closed-rows", "activity-lines", "cycle-meta"):
            self.assertIn(f'id="{elem_id}"', html)


class TestConfig(unittest.TestCase):
    def test_load_creates_and_merges(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cfg.json")
            cfg = load_config(path, create=True)
            self.assertTrue(os.path.exists(path))
            self.assertEqual(cfg["risk_per_trade_pct"], 2.0)
            save_config({"risk_per_trade_pct": 1.0, "unknown_key": 5}, path)
            cfg2 = load_config(path)
            self.assertEqual(cfg2["risk_per_trade_pct"], 1.0)
            self.assertEqual(cfg2["max_dte"], 45.0)
            self.assertNotIn("unknown_key", cfg2)


if __name__ == "__main__":
    unittest.main()
