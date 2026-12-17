import time
import hmac
import hashlib
import math
from typing import Dict, Any, Optional, Tuple, List
from urllib.parse import urlencode
import requests


def credentials_from_env(mode: str, market_type: str = "FUTURES", env=None) -> Tuple[str, str]:
    """
    Picks the API key pair that matches the target venue.
    Binance Futures testnet (testnet.binancefuture.com) needs keys issued there,
    which are different from Spot-testnet or live keys. If FUTURES_TESTNET_API_KEY/
    SECRET are set they are used for TESTNET+FUTURES; otherwise BINANCE_API_KEY/SECRET.
    """
    import os
    env = os.environ if env is None else env
    if mode.upper() == "TESTNET" and market_type.upper() == "FUTURES":
        k, s = env.get("FUTURES_TESTNET_API_KEY", ""), env.get("FUTURES_TESTNET_API_SECRET", "")
        if k and s:
            return k, s
    return env.get("BINANCE_API_KEY", ""), env.get("BINANCE_API_SECRET", "")


class BinanceExecutor:
    """
    Production-grade Binance Execution Engine supporting USDⓈ-M Futures & Spot.
    Features:
      - Native STOP_MARKET orders with exchange-side verification.
      - Full support for both One-Way Mode and Hedge Mode.
      - Partial fill handling (matches stop size to executedQty).
      - Emergency Panic Exit: auto-closes position at market if stop loss is rejected.
      - Exchange Position & Open Order inspection for state reconciliation.
      - Deterministic DRY_RUN local simulator with full mock exchange engine.
    """

    FUTURES_LIVE_URL = "https://fapi.binance.com"
    FUTURES_TESTNET_URL = "https://testnet.binancefuture.com"
    SPOT_LIVE_URL = "https://api.binance.com"
    SPOT_TESTNET_URL = "https://testnet.binance.vision"

    def __init__(
        self,
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        mode: str = "DRY_RUN",
        market_type: str = "FUTURES",
        risk_per_trade_pct: float = 0.01,
        max_order_usdt: float = 500.0,
        default_dry_run_equity: float = 1000.0,
        position_mode: str = "ONE_WAY"
    ):
        self.api_key = api_key or ""
        self.api_secret = api_secret or ""
        self.mode = mode.upper()
        self.market_type = market_type.upper()
        self.risk_per_trade_pct = risk_per_trade_pct
        self.max_order_usdt = max_order_usdt
        self.dry_run_balance = default_dry_run_equity
        self.cached_position_mode = position_mode.upper()

        # Set Base URLs
        if self.market_type == "FUTURES":
            self.base_url = self.FUTURES_TESTNET_URL if self.mode == "TESTNET" else self.FUTURES_LIVE_URL
            self.api_prefix = "/fapi/v1"
        else:
            self.base_url = self.SPOT_TESTNET_URL if self.mode == "TESTNET" else self.SPOT_LIVE_URL
            self.api_prefix = "/api/v3"

        # Fail-closed: never silently change execution mode.
        if self.mode not in ("DRY_RUN", "TESTNET", "LIVE"):
            raise ValueError(f"Unknown BINANCE_MODE '{mode}'. Use DRY_RUN, TESTNET or LIVE.")
        if self.mode in ["LIVE", "TESTNET"] and (not self.api_key or not self.api_secret):
            raise ValueError(
                f"Binance API Key and Secret are required in {self.mode} mode. "
                "Refusing silent fallback to DRY_RUN (set BINANCE_MODE=DRY_RUN explicitly)."
            )

        self.session = requests.Session()
        if self.api_key:
            self.session.headers.update({"X-MBX-APIKEY": self.api_key})

        self.symbol_filters: Dict[str, Dict[str, float]] = {}
        self._load_exchange_filters()

        # DRY_RUN In-Memory Exchange Simulator
        self.mock_positions: Dict[str, Dict[str, Any]] = {}
        self.mock_open_orders: Dict[str, Dict[str, Any]] = {}
        self.mock_order_counter = 100000

    def _sign_params(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Appends timestamp, recvWindow, and cryptographic HMAC-SHA256 signature."""
        params["timestamp"] = int(time.time() * 1000)
        params["recvWindow"] = 5000
        query_string = urlencode(params)
        signature = hmac.new(
            self.api_secret.encode("utf-8"),
            query_string.encode("utf-8"),
            hashlib.sha256
        ).hexdigest()
        params["signature"] = signature
        return params

    def _load_exchange_filters(self):
        """Fetches symbol lot size and price filters."""
        if self.mode == "DRY_RUN":
            # Standard crypto filters
            defaults = {
                "BTCUSDT": {"step_size": 0.001, "min_qty": 0.001, "min_notional": 5.0, "tick_size": 0.1},
                "ETHUSDT": {"step_size": 0.01, "min_qty": 0.01, "min_notional": 5.0, "tick_size": 0.01},
                "SOLUSDT": {"step_size": 0.1, "min_qty": 0.1, "min_notional": 5.0, "tick_size": 0.01},
                "BNBUSDT": {"step_size": 0.01, "min_qty": 0.01, "min_notional": 5.0, "tick_size": 0.01}
            }
            self.symbol_filters.update(defaults)
            return

        try:
            endpoint = f"{self.base_url}{self.api_prefix}/exchangeInfo"
            res = requests.get(endpoint, timeout=10)
            if res.status_code == 200:
                data = res.json()
                for s in data.get("symbols", []):
                    symbol = s["symbol"]
                    filters = s.get("filters", [])
                    step_size = 0.0001
                    min_qty = 0.0001
                    min_notional = 5.0
                    tick_size = 0.01

                    for f in filters:
                        if f["filterType"] == "LOT_SIZE":
                            step_size = float(f.get("stepSize", 0.0001))
                            min_qty = float(f.get("minQty", 0.0001))
                        elif f["filterType"] in ["NOTIONAL", "MIN_NOTIONAL"]:
                            min_notional = float(f.get("notional", f.get("minNotional", 5.0)))
                        elif f["filterType"] == "PRICE_FILTER":
                            tick_size = float(f.get("tickSize", 0.01))

                    self.symbol_filters[symbol] = {
                        "step_size": step_size,
                        "min_qty": min_qty,
                        "min_notional": min_notional,
                        "tick_size": tick_size
                    }
        except Exception as e:
            print(f"⚠️ [ExchangeInfo Warning] Could not fetch filters: {e}")

    def format_quantity(self, symbol: str, quantity: float) -> float:
        filt = self.symbol_filters.get(symbol, {"step_size": 0.0001, "min_qty": 0.0001})
        step = filt["step_size"]
        precision = int(round(-math.log10(step))) if step < 1 else 0
        # +1e-9 so float division (0.58 / 0.01 = 57.999...) does not drop a whole step
        raw_qty = math.floor(quantity / step + 1e-9) * step
        return round(raw_qty, precision)

    def format_price(self, symbol: str, price: float) -> float:
        filt = self.symbol_filters.get(symbol, {"tick_size": 0.01})
        tick = filt["tick_size"]
        precision = int(round(-math.log10(tick))) if tick < 1 else 0
        raw_price = math.floor(price / tick + 1e-9) * tick
        return round(raw_price, precision)

    def get_position_mode(self) -> str:
        """Returns 'ONE_WAY' or 'HEDGE'."""
        if self.mode == "DRY_RUN":
            return self.cached_position_mode

        if self.market_type == "FUTURES":
            try:
                params = self._sign_params({})
                res = self.session.get(f"{self.base_url}/fapi/v1/positionSide/dual", params=params, timeout=10)
                if res.status_code == 200:
                    dual = res.json().get("dualSidePosition", False)
                    self.cached_position_mode = "HEDGE" if dual else "ONE_WAY"
                    return self.cached_position_mode
            except Exception as e:
                print(f"⚠️ [PositionMode Warning] Failed to query mode: {e}")

        return self.cached_position_mode

    def get_usdt_balance(self) -> float:
        """Returns available USDT balance."""
        if self.mode == "DRY_RUN":
            return self.dry_run_balance

        try:
            params = self._sign_params({})
            if self.market_type == "FUTURES":
                res = self.session.get(f"{self.base_url}/fapi/v2/account", params=params, timeout=10)
                if res.status_code == 200:
                    return float(res.json().get("availableBalance", 0.0))
            else:
                res = self.session.get(f"{self.base_url}/api/v3/account", params=params, timeout=10)
                if res.status_code == 200:
                    for b in res.json().get("balances", []):
                        if b["asset"] == "USDT":
                            return float(b["free"])
        except Exception as e:
            print(f"⚠️ [Balance Warning] Get balance failed: {e}")

        return 0.0

    def get_account_equity(self) -> float:
        """
        Total account equity (wallet balance + unrealized PnL) in USDT.
        Raises on any API error so risk checks fail closed instead of seeing 0.
        """
        if self.mode == "DRY_RUN":
            unrealized = sum(float(p.get("unrealized_pnl", 0.0)) for p in self.mock_positions.values())
            return float(self.dry_run_balance) + unrealized

        if self.market_type != "FUTURES":
            raise NotImplementedError("Account equity is only implemented for FUTURES")

        res = self.session.get(f"{self.base_url}/fapi/v2/account", params=self._sign_params({}), timeout=10)
        if res.status_code != 200:
            raise ConnectionError(f"HTTP {res.status_code}: {res.text[:200]}")
        data = res.json()
        if "totalMarginBalance" not in data:
            raise ConnectionError("Account response missing totalMarginBalance")
        return float(data["totalMarginBalance"])

    def calculate_position_size(
        self,
        symbol: str,
        current_price: float,
        atr: float,
        max_cap: Optional[float] = None,
        risk_mult: float = 1.0
    ) -> Tuple[float, float, float]:
        """
        Calculates position size:
          price_risk_distance (USD/unit) = 2.0 * ATR
          risk_budget (USDT) = Balance * risk_per_trade_pct * risk_mult
          Quantity = risk_budget / price_risk_distance
        """
        balance = self.get_usdt_balance()
        # Execution sizing facts for callers (shadow records keep the legacy fallback below).
        self.last_sizing = {"balance_ok": balance > 0, "balance": balance}
        if balance <= 0:
            balance = 100.0

        price_risk_distance = 2.0 * atr if atr > 0 else current_price * 0.03
        risk_budget = balance * self.risk_per_trade_pct * risk_mult
        raw_qty = risk_budget / price_risk_distance

        effective_cap = max_cap if max_cap is not None else self.max_order_usdt
        total_cost = raw_qty * current_price
        if total_cost > effective_cap:
            raw_qty = effective_cap / current_price

        qty = self.format_quantity(symbol, raw_qty)
        filt = self.symbol_filters.get(symbol, {"min_qty": 0.0001, "min_notional": 5.0})
        if qty < filt["min_qty"] or (qty * current_price) < filt["min_notional"]:
            min_required = filt["min_notional"] / current_price * 1.05
            qty = self.format_quantity(symbol, max(min_required, filt["min_qty"]))

        self.last_sizing.update({
            "risk_budget": risk_budget,
            "actual_risk": qty * price_risk_distance,
        })
        return qty, price_risk_distance, qty * current_price

    def sizing_block_reason(self, max_risk_overshoot: float = 1.5) -> Optional[str]:
        """
        Why the last calculate_position_size() result must not be executed, or None.
          * balance could not be read (the size was based on a $100 placeholder), or
          * the exchange minimum forced a size whose risk exceeds the budget by > overshoot.
        """
        info = getattr(self, "last_sizing", None)
        if not info:
            return "SIZING_NOT_COMPUTED"
        if self.mode != "DRY_RUN" and not info.get("balance_ok"):
            return "BALANCE_UNAVAILABLE"
        budget, risk = info.get("risk_budget", 0.0), info.get("actual_risk", 0.0)
        if budget > 0 and risk > budget * max_risk_overshoot:
            return f"MIN_ORDER_RISK_TOO_HIGH (risk ${risk:.2f} > {max_risk_overshoot}x budget ${budget:.2f})"
        return None

    # -------------------------------------------------------------------------
    # Order Execution & Native Stop Loss Methods
    # -------------------------------------------------------------------------

    def place_market_buy(self, symbol: str, quantity: float) -> Dict[str, Any]:
        """Opens LONG position via Market BUY."""
        qty = self.format_quantity(symbol, quantity)
        if self.mode == "DRY_RUN":
            self.mock_order_counter += 1
            order_id = str(self.mock_order_counter)
            res = {
                "status": "FILLED",
                "orderId": order_id,
                "symbol": symbol,
                "side": "BUY",
                "type": "MARKET",
                "executedQty": str(qty),
                "is_dry_run": True
            }
            # Record in mock positions
            cur_pos = self.mock_positions.get(symbol, {"amount": 0.0, "entry_price": 50000.0})
            new_amt = round(cur_pos["amount"] + qty, 10)
            self.mock_positions[symbol] = {
                "symbol": symbol,
                "side": "LONG" if new_amt >= 0 else "SHORT",
                "amount": new_amt,
                "entry_price": 50000.0,
                "mark_price": 50000.0,
                "unrealized_pnl": 0.0,
                "leverage": 1
            }
            return res

        try:
            params = {
                "symbol": symbol,
                "side": "BUY",
                "type": "MARKET",
                "newOrderRespType": "RESULT",  # include executedQty (futures default ACK returns 0)
                "quantity": qty
            }
            if self.market_type == "FUTURES" and self.get_position_mode() == "HEDGE":
                params["positionSide"] = "LONG"

            signed = self._sign_params(params)
            url = f"{self.base_url}{self.api_prefix}/order"
            res = self.session.post(url, data=signed, timeout=10)
            return res.json()
        except Exception as e:
            return {"status": "ERROR", "error": str(e)}

    def place_market_short(self, symbol: str, quantity: float) -> Dict[str, Any]:
        """Opens SHORT position via Market SELL."""
        qty = self.format_quantity(symbol, quantity)
        if self.mode == "DRY_RUN":
            self.mock_order_counter += 1
            order_id = str(self.mock_order_counter)
            res = {
                "status": "FILLED",
                "orderId": order_id,
                "symbol": symbol,
                "side": "SELL",
                "positionSide": "SHORT",
                "type": "MARKET",
                "executedQty": str(qty),
                "is_dry_run": True
            }
            cur_pos = self.mock_positions.get(symbol, {"amount": 0.0, "entry_price": 50000.0})
            new_amt = round(cur_pos["amount"] - qty, 10)
            self.mock_positions[symbol] = {
                "symbol": symbol,
                "side": "SHORT" if new_amt <= 0 else "LONG",
                "amount": new_amt,
                "entry_price": 50000.0,
                "mark_price": 50000.0,
                "unrealized_pnl": 0.0,
                "leverage": 1
            }
            return res

        try:
            params = {
                "symbol": symbol,
                "side": "SELL",
                "type": "MARKET",
                "newOrderRespType": "RESULT",  # include executedQty (futures default ACK returns 0)
                "quantity": qty
            }
            if self.market_type == "FUTURES":
                if self.get_position_mode() == "HEDGE":
                    params["positionSide"] = "SHORT"
            signed = self._sign_params(params)
            url = f"{self.base_url}{self.api_prefix}/order"
            res = self.session.post(url, data=signed, timeout=10)
            return res.json()
        except Exception as e:
            return {"status": "ERROR", "error": str(e)}

    def place_native_stop_loss(
        self,
        symbol: str,
        side: str,  # "LONG" or "SHORT"
        quantity: float,
        stop_price: float,
        position_side: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Places a Native protective STOP_MARKET order on Exchange:
          - If LONG: Stop is SELL STOP_MARKET.
          - If SHORT: Stop is BUY STOP_MARKET.
          - Supports One-Way Mode (closePosition=true or reduceOnly=true).
          - Supports Hedge Mode (positionSide='LONG' or 'SHORT').
        """
        formatted_qty = self.format_quantity(symbol, quantity)
        formatted_stop = self.format_price(symbol, stop_price)
        stop_order_side = "SELL" if side.upper() == "LONG" else "BUY"

        if self.mode == "DRY_RUN":
            self.mock_order_counter += 1
            order_id = str(self.mock_order_counter)
            mock_order = {
                "orderId": order_id,
                "symbol": symbol,
                "side": stop_order_side,
                "type": "STOP_MARKET",
                "stopPrice": str(formatted_stop),
                "origQty": str(formatted_qty),
                "executedQty": "0",
                "status": "NEW",
                "positionSide": position_side or ("LONG" if side.upper() == "LONG" else "SHORT"),
                "workingType": "MARK_PRICE",
                "closePosition": True if self.cached_position_mode == "ONE_WAY" else False,
                "time": int(time.time() * 1000)
            }
            self.mock_open_orders[order_id] = mock_order
            print(f"🛡️ [DRY RUN NATIVE STOP] Placed {stop_order_side} STOP_MARKET for {formatted_qty} {symbol} at ${formatted_stop:.2f} (OrderID: {order_id})")
            return mock_order

        if self.market_type == "FUTURES":
            return self._place_algo_stop(symbol, side, stop_order_side, formatted_qty, formatted_stop, position_side)

        try:
            params = {
                "symbol": symbol,
                "side": stop_order_side,
                "type": "STOP_MARKET" if self.market_type == "FUTURES" else "STOP_LOSS_LIMIT",
                "stopPrice": formatted_stop,
                "workingType": "MARK_PRICE"
            }

            pos_mode = self.get_position_mode()
            if self.market_type == "FUTURES":
                if pos_mode == "ONE_WAY":
                    params["closePosition"] = "true"
                else:
                    params["positionSide"] = position_side or ("LONG" if side.upper() == "LONG" else "SHORT")
                    params["quantity"] = formatted_qty
            else:
                params["quantity"] = formatted_qty
                params["price"] = formatted_stop
                params["timeInForce"] = "GTC"

            signed = self._sign_params(params)
            url = f"{self.base_url}{self.api_prefix}/order"
            res = self.session.post(url, data=signed, timeout=10)
            res_data = res.json()
            if res.status_code == 200:
                print(f"🛡️ [EXCHANGE NATIVE STOP PLACED] {symbol} {stop_order_side} Stop at ${formatted_stop} | OrderID: {res_data.get('orderId')}")
                return res_data
            else:
                print(f"❌ [STOP PLACEMENT ERROR] {res_data}")
                return {"status": "FAILED", "error": res_data}
        except Exception as e:
            print(f"❌ [STOP PLACEMENT EXCEPTION] {e}")
            return {"status": "ERROR", "error": str(e)}

    def cancel_order(self, symbol: str, order_id: str) -> Dict[str, Any]:
        """Cancels an existing order by orderId."""
        if self.mode == "DRY_RUN":
            if order_id in self.mock_open_orders:
                canceled = self.mock_open_orders.pop(order_id)
                canceled["status"] = "CANCELED"
                print(f"🗑️ [DRY RUN] Canceled order {order_id} on {symbol}")
                return canceled
            return {"status": "NOT_FOUND", "orderId": order_id}

        try:
            params = self._sign_params({"symbol": symbol, "orderId": order_id})
            url = f"{self.base_url}{self.api_prefix}/order"
            res = self.session.delete(url, params=params, timeout=10)
            data = res.json()
            if res.status_code == 200 or self.market_type != "FUTURES":
                return data
            # Futures stops live in the Algo Order service (separate id space).
            aparams = self._sign_params({"symbol": symbol, "algoId": order_id})
            ares = self.session.delete(f"{self.base_url}/fapi/v1/algoOrder", params=aparams, timeout=10)
            adata = ares.json()
            if ares.status_code == 200:
                adata.setdefault("status", "CANCELED")
                return adata
            return {"status": "FAILED", "error": adata, "standard_error": data}
        except Exception as e:
            return {"status": "ERROR", "error": str(e)}

    def verify_order_status(self, symbol: str, order_id: str, placed_ok: bool = False,
                            attempts: int = 3, delay_s: float = 0.5) -> bool:
        """
        Verifies if order exists and is currently active ('NEW' or 'UNTRIGGERED') on Exchange.

        A failed *read* is not proof that the order is gone: the lookup is retried, and if the
        exchange stays unreadable the result falls back to ``placed_ok`` (the caller already
        holds a successful placement response). Without this a transient timeout right after
        placing a stop made the caller emergency-close a position that was protected.
        Periodic reconciliation re-verifies stops within minutes.
        """
        if not order_id:
            return False

        if self.mode == "DRY_RUN":
            ord_info = self.mock_open_orders.get(str(order_id))
            return bool(ord_info and ord_info.get("status") in ["NEW", "UNTRIGGERED"])

        last_err: Optional[Exception] = None
        for attempt in range(max(1, attempts)):
            try:
                params = self._sign_params({"symbol": symbol, "orderId": order_id})
                url = f"{self.base_url}{self.api_prefix}/order"
                res = self.session.get(url, params=params, timeout=10)
                if res.status_code == 200:
                    data = res.json()
                    return data.get("status") in ["NEW", "UNTRIGGERED"]
                if self.market_type == "FUTURES":
                    for ao in self._get_open_algo_orders(symbol):  # raises if unreadable
                        if str(ao.get("orderId")) == str(order_id):
                            return ao.get("status") in ["NEW", "UNTRIGGERED"]
                return False  # exchange answered and the order is not open
            except Exception as e:
                last_err = e
                if attempt + 1 < attempts:
                    time.sleep(delay_s * (2 ** attempt))

        print(f"⚠️ Order verification unavailable for {symbol} {order_id} after {attempts} attempts: {last_err}. "
              f"Falling back to placement result ({'live' if placed_ok else 'not live'}).")
        return placed_ok

    def close_position_market(self, symbol: str, side: str, quantity: float) -> Dict[str, Any]:
        """Closes active position immediately via Market order."""
        if side.upper() == "LONG":
            return self.place_market_sell(symbol, quantity)
        else:
            return self.close_market_short(symbol, quantity)

    def place_market_sell(self, symbol: str, quantity: float) -> Dict[str, Any]:
        """Closes LONG position via Market SELL."""
        qty = self.format_quantity(symbol, quantity)
        if self.mode == "DRY_RUN":
            self.mock_order_counter += 1
            order_id = str(self.mock_order_counter)
            res = {
                "status": "FILLED",
                "orderId": order_id,
                "symbol": symbol,
                "side": "SELL",
                "type": "MARKET",
                "executedQty": str(qty),
                "is_dry_run": True
            }
            if symbol in self.mock_positions:
                cur = self.mock_positions[symbol]["amount"]
                self.mock_positions[symbol]["amount"] = max(0.0, round(cur - qty, 10))
            return res

        try:
            params = {
                "symbol": symbol,
                "side": "SELL",
                "type": "MARKET",
                "newOrderRespType": "RESULT",  # include executedQty (futures default ACK returns 0)
                "quantity": qty
            }
            if self.market_type == "FUTURES":
                if self.get_position_mode() == "HEDGE":
                    params["positionSide"] = "LONG"
                else:
                    params["reduceOnly"] = "true"

            signed = self._sign_params(params)
            url = f"{self.base_url}{self.api_prefix}/order"
            res = self.session.post(url, data=signed, timeout=10)
            return res.json()
        except Exception as e:
            return {"status": "ERROR", "error": str(e)}

    def close_market_short(self, symbol: str, quantity: float) -> Dict[str, Any]:
        """Closes SHORT position via Market BUY (Cover)."""
        qty = self.format_quantity(symbol, quantity)
        if self.mode == "DRY_RUN":
            self.mock_order_counter += 1
            order_id = str(self.mock_order_counter)
            res = {
                "status": "FILLED",
                "orderId": order_id,
                "symbol": symbol,
                "side": "BUY",
                "type": "MARKET",
                "executedQty": str(qty),
                "is_dry_run": True
            }
            if symbol in self.mock_positions:
                cur = self.mock_positions[symbol]["amount"]
                self.mock_positions[symbol]["amount"] = min(0.0, round(cur + qty, 10))
            return res

        try:
            params = {
                "symbol": symbol,
                "side": "BUY",
                "type": "MARKET",
                "newOrderRespType": "RESULT",  # include executedQty (futures default ACK returns 0)
                "quantity": qty
            }
            if self.market_type == "FUTURES":
                if self.get_position_mode() == "HEDGE":
                    params["positionSide"] = "SHORT"
                else:
                    params["reduceOnly"] = "true"

            signed = self._sign_params(params)
            url = f"{self.base_url}{self.api_prefix}/order"
            res = self.session.post(url, data=signed, timeout=10)
            return res.json()
        except Exception as e:
            return {"status": "ERROR", "error": str(e)}

    # -------------------------------------------------------------------------
    # Atomic Entry + Native Stop Loss with Emergency Panic Circuit
    # -------------------------------------------------------------------------

    def _position_amount(self, symbol: str) -> Optional[float]:
        """Signed position amount on the exchange, or None if it cannot be read."""
        try:
            pos = self.get_exchange_positions().get(symbol)
            return float(pos.get("amount", 0.0)) if pos else 0.0
        except Exception:
            return None

    def _confirm_fill_qty(self, symbol: str, side: str, order_id: Any, pre_amount: Optional[float],
                          attempts: int = 5, delay_s: float = 0.5) -> float:
        """
        Resolves the filled quantity of a market entry whose response reported 0:
          1. poll the order status;
          2. otherwise use the change in the exchange position since before the entry.
        Returns 0.0 only when the exchange confirms nothing was filled.
        """
        for _ in range(attempts):
            if order_id:
                try:
                    res = self.session.get(f"{self.base_url}{self.api_prefix}/order",
                                           params=self._sign_params({"symbol": symbol, "orderId": order_id}), timeout=10)
                    if res.status_code == 200:
                        data = res.json()
                        qty = float(data.get("executedQty") or 0.0)
                        if qty > 0 and data.get("status") in ("FILLED", "PARTIALLY_FILLED"):
                            return qty
                        if data.get("status") in ("CANCELED", "EXPIRED", "REJECTED"):
                            break
                except Exception as e:
                    print(f"⚠️ [Fill Check] order query failed: {e}")
            time.sleep(delay_s)

        post_amount = self._position_amount(symbol)
        if post_amount is not None and pre_amount is not None:
            delta = post_amount - pre_amount
            qty = delta if side.upper() == "LONG" else -delta
            return self.format_quantity(symbol, qty) if qty > 0 else 0.0
        if post_amount:
            # Cannot tell what was there before: protect the whole open position on our side.
            if (post_amount > 0) == (side.upper() == "LONG"):
                return self.format_quantity(symbol, abs(post_amount))
        return 0.0

    def atomic_market_entry_with_stop(
        self,
        symbol: str,
        side: str,  # "LONG" or "SHORT"
        quantity: float,
        stop_price: float
    ) -> Dict[str, Any]:
        """
        Executes atomic entry + native stop:
          1. Market entry.
          2. Check filled quantity (handles partial fills).
          3. Submit native STOP_MARKET.
          4. Verify stop loss is active on exchange.
          5. Emergency Panic Circuit: If stop loss fails, closes position immediately at Market!
        """
        # Position before entry, so the real fill can be derived from the exchange if
        # the order response does not report it.
        pre_amount = self._position_amount(symbol)

        # Step 1: Market Entry
        if side.upper() == "LONG":
            entry_res = self.place_market_buy(symbol, quantity)
        else:
            entry_res = self.place_market_short(symbol, quantity)

        if entry_res.get("status") not in ["FILLED", "NEW"]:
            err = entry_res.get("error") or entry_res.get("msg") or "Entry order not filled"
            return {
                "success": False,
                "error": f"Entry order rejected: {err}",
                "entry_order": entry_res,
                "stop_order": None,
                "executed_qty": 0.0
            }

        # Step 2: Handle actual executed quantity. A 0 here must never be trusted blindly:
        # the order may have filled (ACK response) and leaving it would be a naked position.
        actual_qty = float(entry_res.get("executedQty") or 0.0)
        if actual_qty <= 0 and self.mode != "DRY_RUN":
            actual_qty = self._confirm_fill_qty(symbol, side, entry_res.get("orderId"), pre_amount)
        if actual_qty <= 0:
            return {
                "success": False,
                "error": "Entry order filled with 0 quantity",
                "entry_order": entry_res,
                "stop_order": None,
                "executed_qty": 0.0
            }

        # Step 3: Place Native Stop Loss
        pos_mode = self.get_position_mode()
        stop_res = self.place_native_stop_loss(
            symbol=symbol,
            side=side,
            quantity=actual_qty,
            stop_price=stop_price,
            position_side=side if pos_mode == "HEDGE" else None
        )

        # Step 4: Verify Protective Stop Order on Exchange
        sl_verified = False
        sl_order_id = stop_res.get("orderId")
        if stop_res.get("status") in ["NEW", "UNTRIGGERED", "FILLED"]:
            sl_verified = self.verify_order_status(symbol, sl_order_id, placed_ok=True)

        # Step 5: Emergency Panic Circuit
        if not sl_verified:
            print(f"🚨 [EMERGENCY PANIC] Stop loss placement or verification failed on {symbol}! Initiating immediate Market Close!")
            panic_res = self.close_position_market(symbol, side, actual_qty)
            return {
                "success": False,
                "error": "Stop loss failed verification on Exchange. Position emergency closed at Market to preserve capital.",
                "entry_order": entry_res,
                "stop_order": stop_res,
                "panic_exit_order": panic_res,
                "executed_qty": actual_qty,
                "emergency_closed": True
            }

        return {
            "success": True,
            "entry_order": entry_res,
            "stop_order": stop_res,
            "sl_order_id": sl_order_id,
            "executed_qty": actual_qty,
            "stop_price": stop_price,
            "verified": True
        }

    # -------------------------------------------------------------------------
    # Reconciliation Inspection Endpoints
    # -------------------------------------------------------------------------

    def get_exchange_positions(self) -> Dict[str, Dict[str, Any]]:
        """
        Inspects actual positions held on Binance.
        Returns: { symbol: { symbol, side, amount, entry_price, mark_price, unrealized_pnl } }
        """
        if self.mode == "DRY_RUN":
            return dict(self.mock_positions)

        positions_map: Dict[str, Dict[str, Any]] = {}
        try:
            params = self._sign_params({})
            if self.market_type == "FUTURES":
                url = f"{self.base_url}/fapi/v2/positionRisk"
                res = self.session.get(url, params=params, timeout=10)
                # Fail loudly: an empty map on an API error would make reconciliation
                # treat every live position as closed and cancel its protective stops.
                if res.status_code != 200:
                    raise ConnectionError(f"HTTP {res.status_code}: {res.text[:200]}")
                if res.status_code == 200:
                    for p in res.json():
                        amt = float(p.get("positionAmt", 0.0))
                        sym = p.get("symbol")
                        positions_map[sym] = {
                            "symbol": sym,
                            "side": "LONG" if amt > 0 else ("SHORT" if amt < 0 else "FLAT"),
                            "amount": amt,
                            "entry_price": float(p.get("entryPrice", 0.0)),
                            "mark_price": float(p.get("markPrice", 0.0)),
                            "unrealized_pnl": float(p.get("unRealizedProfit", 0.0)),
                            "leverage": int(p.get("leverage", 1))
                        }
            else:
                url = f"{self.base_url}/api/v3/account"
                res = self.session.get(url, params=params, timeout=10)
                if res.status_code != 200:
                    raise ConnectionError(f"HTTP {res.status_code}: {res.text[:200]}")
                if res.status_code == 200:
                    for b in res.json().get("balances", []):
                        amt = float(b.get("free", 0.0)) + float(b.get("locked", 0.0))
                        asset = b.get("asset")
                        if asset != "USDT" and amt > 0:
                            sym = f"{asset}USDT"
                            positions_map[sym] = {
                                "symbol": sym,
                                "side": "LONG",
                                "amount": amt,
                                "entry_price": 0.0,
                                "mark_price": 0.0,
                                "unrealized_pnl": 0.0,
                                "leverage": 1
                            }
        except Exception as e:
            raise ConnectionError(f"Failed to query exchange positions: {e}")

        return positions_map

    # -------------------------------------------------------------------------
    # Futures Algo Order service (conditional orders: STOP_MARKET etc.)
    # Binance rejects STOP_MARKET on /fapi/v1/order with -4120 and requires
    # /fapi/v1/algoOrder. Responses are normalised to the classic order shape
    # (orderId/status/type/stopPrice) so callers and reconciliation are unchanged.
    # -------------------------------------------------------------------------

    @staticmethod
    def _normalise_algo_order(ao: Dict[str, Any]) -> Dict[str, Any]:
        norm = dict(ao)
        if "algoId" in ao:
            norm["orderId"] = str(ao["algoId"])
        norm.setdefault("type", ao.get("orderType", "STOP_MARKET"))
        norm.setdefault("status", ao.get("algoStatus", "NEW"))
        norm.setdefault("stopPrice", ao.get("triggerPrice", "0"))
        norm["is_algo"] = True
        return norm

    def _place_algo_stop(self, symbol: str, side: str, stop_order_side: str, formatted_qty: float,
                         formatted_stop: float, position_side: Optional[str]) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "algoType": "CONDITIONAL",
            "symbol": symbol,
            "side": stop_order_side,
            "type": "STOP_MARKET",
            "triggerPrice": formatted_stop,
            "workingType": "MARK_PRICE",
        }
        if self.get_position_mode() == "ONE_WAY":
            params["closePosition"] = "true"
        else:
            params["positionSide"] = position_side or ("LONG" if side.upper() == "LONG" else "SHORT")
            params["quantity"] = formatted_qty
        try:
            res = self.session.post(f"{self.base_url}/fapi/v1/algoOrder", data=self._sign_params(params), timeout=10)
            data = res.json()
            if res.status_code != 200:
                print(f"❌ [STOP PLACEMENT ERROR] {data}")
                return {"status": "FAILED", "error": data}
            norm = self._normalise_algo_order(data)
            print(f"🛡️ [EXCHANGE NATIVE STOP PLACED] {symbol} {stop_order_side} Stop at ${formatted_stop} | AlgoID: {norm.get('orderId')}")
            return norm
        except Exception as e:
            print(f"❌ [STOP PLACEMENT EXCEPTION] {e}")
            return {"status": "ERROR", "error": str(e)}

    def _get_open_algo_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        """Open futures algo orders. Raises on API error (callers must fail closed)."""
        params = {"symbol": symbol} if symbol else {}
        res = self.session.get(f"{self.base_url}/fapi/v1/openAlgoOrders",
                               params=self._sign_params(params), timeout=10)
        if res.status_code != 200:
            raise ConnectionError(f"Error querying open algo orders: {res.text[:200]}")
        raw = res.json()
        items = raw if isinstance(raw, list) else raw.get("orders", [])
        return [self._normalise_algo_order(ao) for ao in items]

    def get_open_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Inspects all open orders currently active on Binance matching engine.
        """
        if self.mode == "DRY_RUN":
            orders = list(self.mock_open_orders.values())
            if symbol:
                orders = [o for o in orders if o.get("symbol") == symbol]
            return orders

        try:
            params = {}
            if symbol:
                params["symbol"] = symbol
            signed = self._sign_params(params)
            url = f"{self.base_url}{self.api_prefix}/openOrders"
            res = self.session.get(url, params=signed, timeout=10)
            if res.status_code != 200:
                raise ConnectionError(f"Error querying open orders: {res.text}")
            orders = res.json()
            if self.market_type == "FUTURES":
                # Stops are algo orders and do not appear in /openOrders.
                orders = orders + self._get_open_algo_orders(symbol)
            return orders
        except Exception as e:
            raise ConnectionError(f"Failed to query exchange open orders: {e}")
