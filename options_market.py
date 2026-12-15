"""Public Binance market data adapter for the options paper bot.

Uses only unauthenticated endpoints (no API keys, no orders):
  * https://eapi.binance.com/eapi/v1/*    options exchangeInfo/index/mark/ticker
  * https://api.binance.com/api/v3/klines  spot klines for realized vol / settlement
"""
import time

import requests

DAY_MS = 86_400_000


class MarketDataError(RuntimeError):
    pass


class BinanceOptionsMarket:
    def __init__(self, base_url="https://eapi.binance.com",
                 spot_url="https://api.binance.com", timeout=15,
                 spot_closes_ttl=1800):
        self.base_url = base_url.rstrip("/")
        self.spot_url = spot_url.rstrip("/")
        self.timeout = timeout
        self.spot_closes_ttl = spot_closes_ttl
        self._exchange_info = None
        self._exchange_info_ts = 0.0
        self._cycle_cache = {}
        self._spot_closes_cache = {}

    # -- low level ---------------------------------------------------------
    def _get(self, base, path, params=None, max_retries=3):
        """GET JSON with exponential backoff on 429/418/5xx (Binance eAPI limit:
        400 weight/min; bulk /ticker costs 40, bulk /mark costs 5)."""
        for attempt in range(max_retries + 1):
            try:
                r = requests.get(base + path, params=params or {}, timeout=self.timeout)
            except requests.RequestException as e:
                if attempt < max_retries:
                    time.sleep(0.5 * (2 ** attempt))
                    continue
                raise MarketDataError(f"GET {path} failed: {e}") from e
            if r.status_code in (418, 429, 500, 502, 503, 504) and attempt < max_retries:
                retry_after = r.headers.get("Retry-After")
                try:
                    wait = float(retry_after) if retry_after else 0.75 * (2 ** attempt)
                except (TypeError, ValueError):
                    wait = 0.75 * (2 ** attempt)
                time.sleep(min(max(wait, 0.25), 8.0))
                continue
            if r.status_code >= 400:
                detail = f" (rate limited — backing off)" if r.status_code == 429 else ""
                raise MarketDataError(f"GET {path} failed: HTTP {r.status_code}{detail}")
            try:
                return r.json()
            except ValueError as e:
                raise MarketDataError(f"GET {path} invalid JSON: {e}") from e
        raise MarketDataError(f"GET {path} failed after retries")

    def begin_cycle(self):
        """Clear per-cycle caches; call at the start of each scan/status pass."""
        self._cycle_cache = {}

    # -- options endpoints -------------------------------------------------
    def get_exchange_info(self, max_age=3600):
        now = time.time()
        if self._exchange_info is None or now - self._exchange_info_ts > max_age:
            self._exchange_info = self._get(self.base_url, "/eapi/v1/exchangeInfo")
            self._exchange_info_ts = now
        return self._exchange_info

    def get_index(self, underlying):
        key = ("index", underlying)
        if key not in self._cycle_cache:
            data = self._get(self.base_url, "/eapi/v1/index", {"underlying": underlying})
            self._cycle_cache[key] = float(data["indexPrice"])
        return self._cycle_cache[key]

    def _all_marks(self):
        """Fetch every option mark once per cycle (bulk /mark weight=5 vs 5 per underlying)."""
        if "all_marks" not in self._cycle_cache:
            rows = self._get(self.base_url, "/eapi/v1/mark")
            marks = {}
            for r in rows:
                marks[r["symbol"]] = {
                    "mark": float(r.get("markPrice") or 0.0),
                    "mark_iv": float(r.get("markIV") or 0.0),
                    "delta": float(r.get("delta") or 0.0),
                    "theta": float(r.get("theta") or 0.0),
                    "gamma": float(r.get("gamma") or 0.0),
                    "vega": float(r.get("vega") or 0.0),
                    "bid_iv": float(r.get("bidIV") or 0.0),
                    "ask_iv": float(r.get("askIV") or 0.0),
                }
            self._cycle_cache["all_marks"] = marks
        return self._cycle_cache["all_marks"]

    def _all_tickers(self):
        """Fetch every option ticker once per cycle (bulk /ticker weight=40 vs 40 per underlying)."""
        if "all_tickers" not in self._cycle_cache:
            rows = self._get(self.base_url, "/eapi/v1/ticker")
            tickers = {}
            for r in rows:
                tickers[r["symbol"]] = {
                    "bid": float(r.get("bidPrice") or 0.0),
                    "ask": float(r.get("askPrice") or 0.0),
                    "last": float(r.get("lastPrice") or 0.0),
                    "volume": float(r.get("volume") or 0.0),
                }
            self._cycle_cache["all_tickers"] = tickers
        return self._cycle_cache["all_tickers"]

    def _symbols_for(self, underlying):
        info = self.get_exchange_info()
        return [s["symbol"] for s in info.get("optionSymbols", [])
                if s.get("underlying") == underlying]

    def get_marks(self, underlying):
        key = ("marks", underlying)
        if key not in self._cycle_cache:
            all_marks = self._all_marks()
            self._cycle_cache[key] = {sym: all_marks[sym] for sym in self._symbols_for(underlying)
                                      if sym in all_marks}
        return self._cycle_cache[key]

    def get_tickers(self, underlying):
        key = ("tickers", underlying)
        if key not in self._cycle_cache:
            all_tickers = self._all_tickers()
            self._cycle_cache[key] = {sym: all_tickers[sym] for sym in self._symbols_for(underlying)
                                      if sym in all_tickers}
        return self._cycle_cache[key]

    def get_quotes(self, underlying):
        """Combined mark/greeks/bid/ask map for every live option symbol of underlying.

        Binance quotes multi-unit contracts (XRP unit=100, DOGE unit=1000) in
        USDT per contract, while strikes are in USDT per underlying unit. All
        prices here are normalized to USDT per underlying unit (divided by the
        symbol's contract `unit`), so credit/width/max-loss math is uniform
        across underlyings (BTC/ETH/BNB/SOL have unit=1).
        """
        key = ("quotes", underlying)
        if key not in self._cycle_cache:
            info = self.get_exchange_info()
            units = {s["symbol"]: float(s.get("unit") or 1.0)
                     for s in info.get("optionSymbols", [])
                     if s.get("underlying") == underlying}
            marks = self.get_marks(underlying)
            tickers = self.get_tickers(underlying)
            quotes = {}
            for sym, mk in marks.items():
                tk = tickers.get(sym, {})
                unit = units.get(sym, 1.0) or 1.0
                q = dict(mk)
                q["symbol"] = sym
                q["unit"] = unit
                q["mark"] = mk["mark"] / unit
                q["bid"] = tk.get("bid", 0.0) / unit
                q["ask"] = tk.get("ask", 0.0) / unit
                q["last"] = tk.get("last", 0.0) / unit
                quotes[sym] = q
            self._cycle_cache[key] = quotes
        return self._cycle_cache[key]

    def get_chain(self, underlying, now_ms, min_dte, max_dte, fallback_min_dte=None):
        """Return (expiry_ms, chain, available_expiries_ms) for the qualifying expiry
        closest to the middle of the [min_dte, max_dte] window.

        If no expiry falls in the guide window and fallback_min_dte is set, pick
        the longest expiry in [fallback_min_dte, min_dte) (short-dated fallback
        for coins that only list weeklies)."""
        info = self.get_exchange_info()
        quotes = self.get_quotes(underlying)
        symbols = [s for s in info["optionSymbols"]
                   if s["underlying"] == underlying and s["status"] == "TRADING"
                   and s["expiryDate"] > now_ms]
        exps = sorted({s["expiryDate"] for s in symbols})
        eligible = [e for e in exps if min_dte <= (e - now_ms) / DAY_MS <= max_dte]
        use_fallback = False
        if not eligible and fallback_min_dte is not None:
            eligible = [e for e in exps
                        if fallback_min_dte <= (e - now_ms) / DAY_MS < min_dte]
            use_fallback = bool(eligible)
        if not eligible:
            return None, [], exps
        if use_fallback:
            expiry = max(eligible, key=lambda e: e)
        else:
            mid = (min_dte + max_dte) / 2.0
            expiry = min(eligible, key=lambda e: abs((e - now_ms) / DAY_MS - mid))
        chain = []
        for s in symbols:
            if s["expiryDate"] != expiry:
                continue
            q = quotes.get(s["symbol"])
            if not q or q["mark_iv"] <= 0:
                continue
            lot = next((f for f in s.get("filters", []) if f["filterType"] == "LOT_SIZE"), {})
            chain.append({
                "symbol": s["symbol"], "underlying": underlying, "side": s["side"],
                "strike": float(s["strikePrice"]), "expiry_ms": expiry,
                "dte_days": (expiry - now_ms) / DAY_MS,
                "mark": q["mark"], "mark_iv": q["mark_iv"],
                "delta": q["delta"], "theta": q["theta"],
                "gamma": q["gamma"], "vega": q["vega"],
                "bid": q["bid"], "ask": q["ask"], "last": q["last"],
                "unit": float(s.get("unit", 1)),
                "step_size": float(lot.get("stepSize", 0.01)),
                "min_qty": float(lot.get("minQty", 0.01)),
            })
        chain.sort(key=lambda o: (o["strike"], o["side"]))
        return expiry, chain, exps

    # -- FX (paper starting balance in INR -> USD) -------------------------
    def get_usd_inr_rate(self, fallback=92.0):
        """Return (usd_inr_rate, source) from a free public FX endpoint, else fallback."""
        endpoints = [
            ("open.er-api.com", "https://open.er-api.com/v6/latest/USD"),
            ("frankfurter.app", "https://api.frankfurter.app/latest?from=USD&to=INR"),
        ]
        for name, url in endpoints:
            try:
                r = requests.get(url, timeout=min(self.timeout, 10),
                                 headers={"User-Agent": "options-paper-bot"})
                r.raise_for_status()
                data = r.json()
                rate = float((data.get("rates") or {}).get("INR") or 0.0)
                if rate > 0:
                    return rate, name
            except Exception:
                continue
        return float(fallback), "fallback"

    # -- spot endpoints (realized vol & expiry settlement) -----------------
    def get_spot_closes(self, symbol, interval="1d", limit=31):
        """Daily closes for realized vol; cached in memory (RV30 changes daily)."""
        key = (symbol, interval, int(limit))
        now = time.time()
        cached = self._spot_closes_cache.get(key)
        if cached and now - cached[0] < self.spot_closes_ttl:
            return list(cached[1])
        rows = self._get(self.spot_url, "/api/v3/klines",
                         {"symbol": symbol, "interval": interval, "limit": int(limit)})
        closes = [float(r[4]) for r in rows]
        self._spot_closes_cache[key] = (now, closes)
        return list(closes)

    def get_settlement_price(self, symbol, expiry_ms):
        """Approximate Binance's cash-settlement index price at expiry using 1m spot klines."""
        try:
            rows = self._get(self.spot_url, "/api/v3/klines",
                             {"symbol": symbol, "interval": "1m",
                              "startTime": int(expiry_ms), "limit": 1})
            if rows:
                return float(rows[0][1])
        except MarketDataError:
            pass
        try:
            rows = self._get(self.spot_url, "/api/v3/klines",
                             {"symbol": symbol, "interval": "1m",
                              "endTime": int(expiry_ms) - 1, "limit": 1})
            if rows:
                return float(rows[0][4])
        except MarketDataError:
            pass
        return None
