import hashlib
import hmac
import logging
import math
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode
import requests

logger = logging.getLogger("BinanceExecutor")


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

        # Fail-closed if credentials are missing in TESTNET or LIVE mode (H-5)
        if self.mode in ["LIVE", "TESTNET"] and (not self.api_key or not self.api_secret):
            raise ValueError(
                f"Binance API Key and Secret are required in {self.mode} mode. "
                "Refusing silent fallback to DRY_RUN."
            )

        self.session = requests.Session()
        if self.api_key:
            self.session.headers.update({"X-MBX-APIKEY": self.api_key})

        self.symbol_filters: Dict[str, Dict[str, float]] = {}
        self._load_exchange_filters()

        # DRY_RUN In-Memory Exchange Simulator
        self.mock_positions: Dict[str, Dict[str, Any]] = {}
        self.mock_open_orders: Dict[str, Dict[str, Any]] = {}
        self.mock_executed_client_ids: Dict[str, Dict[str, Any]] = {}
        self.mock_user_trades: Dict[str, List[Dict[str, Any]]] = {}
        self.mock_funding_income: Dict[str, List[Dict[str, Any]]] = {}
        self.uncertain_symbols: set = set()
        self.mock_order_counter = 100000

    @staticmethod
    def sanitize_client_order_id(raw_id: Optional[str]) -> Optional[str]:
        if not raw_id:
            return None
        cleaned = re.sub(r"[^a-zA-Z0-9_-]", "_", str(raw_id))
        return cleaned[:36]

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
            res = self.session.get(endpoint, timeout=10)
            if res.status_code != 200:
                logger.warning("exchangeInfo returned HTTP %s: %s", res.status_code, res.text)
                return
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
            logger.warning("Could not fetch exchange filters: %s", e)

    def _symbol_filter(self, symbol: str) -> Dict[str, float]:
        """
        Exchange filters for ``symbol``. If they were not loaded (e.g. the process started
        before the network was up), reload them now. Outside DRY_RUN a missing filter is an
        error: generic defaults (step 0.0001, tick 0.01) would produce orders the exchange
        rejects, e.g. a BTC stop with the wrong tick after the entry already filled.
        """
        filt = self.symbol_filters.get(symbol)
        if filt is None and self.mode != "DRY_RUN":
            self._load_exchange_filters()
            filt = self.symbol_filters.get(symbol)
            if filt is None:
                raise RuntimeError(f"Exchange filters unavailable for {symbol}; refusing to size or price orders.")
        return filt or {"step_size": 0.0001, "min_qty": 0.0001, "min_notional": 5.0, "tick_size": 0.01}

    def format_quantity(self, symbol: str, quantity: float) -> float:
        step = self._symbol_filter(symbol)["step_size"]
        precision = int(round(-math.log10(step))) if step < 1 else 0
        # +1e-9 so float division (0.58 / 0.01 = 57.999...) does not drop a whole step
        raw_qty = math.floor(quantity / step + 1e-9) * step
        return round(raw_qty, precision)

    def format_price(self, symbol: str, price: float) -> float:
        tick = self._symbol_filter(symbol)["tick_size"]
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
        price_risk_distance = 2.0 * atr if atr > 0 else current_price * 0.03
        if balance <= 0 or current_price <= 0 or price_risk_distance <= 0:
            return 0.0, price_risk_distance, 0.0

        risk_budget = balance * self.risk_per_trade_pct * risk_mult
        raw_qty = risk_budget / price_risk_distance

        effective_cap = max_cap if max_cap is not None else self.max_order_usdt
        total_cost = raw_qty * current_price
        if total_cost > effective_cap:
            raw_qty = effective_cap / current_price

        qty = self.format_quantity(symbol, raw_qty)
        filt = self._symbol_filter(symbol)
        if qty < filt["min_qty"] or (qty * current_price) < filt["min_notional"]:
            # Fail-closed instead of silently exceeding effective_cap (M-2)
            return 0.0, price_risk_distance, 0.0

        return qty, price_risk_distance, qty * current_price

    # -------------------------------------------------------------------------
    # Order Execution & Native Stop Loss Methods
    # -------------------------------------------------------------------------

    def query_order(
        self,
        symbol: str,
        order_id: Optional[str] = None,
        client_order_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Queries order status by orderId or origClientOrderId."""
        cid = self.sanitize_client_order_id(client_order_id)
        if self.mode == "DRY_RUN":
            if cid and cid in self.mock_executed_client_ids:
                return self.mock_executed_client_ids[cid]
            if order_id and str(order_id) in self.mock_open_orders:
                return self.mock_open_orders[str(order_id)]
            return None

        params: Dict[str, Any] = {"symbol": symbol}
        if order_id:
            params["orderId"] = order_id
        elif cid:
            params["origClientOrderId"] = cid
        else:
            return None

        try:
            signed = self._sign_params(params)
            url = f"{self.base_url}{self.api_prefix}/order"
            res = self.session.get(url, params=signed, timeout=10)
            if res.status_code == 200:
                return res.json()
            data = res.json() if res.text else {}
            if data.get("code") == -2013:
                return {"status": "NOT_FOUND", "code": -2013, "clientOrderId": cid}
            return {"status": "QUERY_ERROR", "http_status": res.status_code, **data}
        except Exception as e:
            logger.warning("query_order failed for %s: %s", symbol, e)
            return {"status": "QUERY_ERROR", "error": str(e)}

    def _submit_signed_order(
        self,
        params: Dict[str, Any],
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Submits an order with idempotency key and 4-way timeout recovery via GET /order."""
        cid = self.sanitize_client_order_id(client_order_id)
        if cid:
            params["newClientOrderId"] = cid

        symbol = params["symbol"]
        if symbol in self.uncertain_symbols and not params.get("reduceOnly"):
            return {
                "status": "ADMISSION_LOCKED_UNCERTAIN_TIMEOUT",
                "reconciliation_required": True,
                "symbol": symbol,
                "error": f"New orders for {symbol} are locked pending reconciliation after UNCERTAIN_TIMEOUT.",
            }
        try:
            signed = self._sign_params(dict(params))
            url = f"{self.base_url}{self.api_prefix}/order"
            res = self.session.post(url, data=signed, timeout=10)
            data = res.json()
            if res.status_code != 200:
                return {"status": "FAILED", "http_status": res.status_code, **data}
            return data
        except requests.exceptions.Timeout as exc:
            # C-1: 4-way timeout recovery: FILLED/PARTIAL, NEW, NOT_FOUND (-2013), or UNCERTAIN
            if cid:
                for _ in range(2):
                    recovered = self.query_order(symbol=symbol, client_order_id=cid)
                    if not recovered:
                        continue
                    st = recovered.get("status")
                    if st in ["FILLED", "PARTIALLY_FILLED", "NEW"]:
                        recovered["recovered_after_timeout"] = True
                        return recovered
                    if st == "NOT_FOUND":
                        return {
                            "status": "CONFIRMED_NOT_ON_EXCHANGE",
                            "clientOrderId": cid,
                            "reconciliation_required": False,
                        }
            self.uncertain_symbols.add(symbol)
            return {
                "status": "UNCERTAIN_TIMEOUT",
                "reconciliation_required": True,
                "error": str(exc),
                "clientOrderId": cid,
            }
        except Exception as e:
            return {"status": "ERROR", "error": str(e), "clientOrderId": cid}

    def place_market_buy(
        self, symbol: str, quantity: float, client_order_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Opens LONG position via Market BUY."""
        qty = self.format_quantity(symbol, quantity)
        cid = self.sanitize_client_order_id(client_order_id)
        if self.mode == "DRY_RUN":
            if cid and cid in self.mock_executed_client_ids:
                return {**self.mock_executed_client_ids[cid], "duplicate_prevented": True}
            self.mock_order_counter += 1
            order_id = str(self.mock_order_counter)
            res = {
                "status": "FILLED",
                "orderId": order_id,
                "clientOrderId": cid,
                "symbol": symbol,
                "side": "BUY",
                "type": "MARKET",
                "executedQty": str(qty),
                "is_dry_run": True
            }
            if cid:
                self.mock_executed_client_ids[cid] = res
            cur_pos = self.mock_positions.get(symbol, {"amount": 0.0, "entry_price": 50000.0})
            new_amt = cur_pos["amount"] + qty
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

        params: Dict[str, Any] = {
            "symbol": symbol,
            "side": "BUY",
            "type": "MARKET",
            "quantity": qty
        }
        if self.market_type == "FUTURES" and self.get_position_mode() == "HEDGE":
            params["positionSide"] = "LONG"
        return self._submit_signed_order(params, client_order_id=cid)

    def place_market_short(
        self, symbol: str, quantity: float, client_order_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Opens SHORT position via Market SELL."""
        qty = self.format_quantity(symbol, quantity)
        cid = self.sanitize_client_order_id(client_order_id)
        if self.mode == "DRY_RUN":
            if cid and cid in self.mock_executed_client_ids:
                return {**self.mock_executed_client_ids[cid], "duplicate_prevented": True}
            self.mock_order_counter += 1
            order_id = str(self.mock_order_counter)
            res = {
                "status": "FILLED",
                "orderId": order_id,
                "clientOrderId": cid,
                "symbol": symbol,
                "side": "SELL",
                "positionSide": "SHORT",
                "type": "MARKET",
                "executedQty": str(qty),
                "is_dry_run": True
            }
            if cid:
                self.mock_executed_client_ids[cid] = res
            cur_pos = self.mock_positions.get(symbol, {"amount": 0.0, "entry_price": 50000.0})
            new_amt = cur_pos["amount"] - qty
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

        params: Dict[str, Any] = {
            "symbol": symbol,
            "side": "SELL",
            "type": "MARKET",
            "quantity": qty
        }
        if self.market_type == "FUTURES" and self.get_position_mode() == "HEDGE":
            params["positionSide"] = "SHORT"
        return self._submit_signed_order(params, client_order_id=cid)

    def place_native_stop_loss(
        self,
        symbol: str,
        side: str,  # "LONG" or "SHORT"
        quantity: float,
        stop_price: float,
        position_side: Optional[str] = None,
        use_reduce_only: bool = False,
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Places a Native protective STOP_MARKET order on Exchange:
          - If LONG: Stop is SELL STOP_MARKET.
          - If SHORT: Stop is BUY STOP_MARKET.
          - Supports One-Way Mode (closePosition=true or reduceOnly=true for safe SL replacement).
          - Supports Hedge Mode (positionSide='LONG' or 'SHORT').
        """
        formatted_qty = self.format_quantity(symbol, quantity)
        formatted_stop = self.format_price(symbol, stop_price)
        stop_order_side = "SELL" if side.upper() == "LONG" else "BUY"
        cid = self.sanitize_client_order_id(client_order_id)

        if self.mode == "DRY_RUN":
            if cid and cid in self.mock_executed_client_ids:
                return {**self.mock_executed_client_ids[cid], "duplicate_prevented": True}
            self.mock_order_counter += 1
            order_id = str(self.mock_order_counter)
            is_close_pos = (self.cached_position_mode == "ONE_WAY" and not use_reduce_only)
            mock_order = {
                "orderId": order_id,
                "clientOrderId": cid,
                "symbol": symbol,
                "side": stop_order_side,
                "type": "STOP_MARKET",
                "stopPrice": str(formatted_stop),
                "origQty": str(formatted_qty),
                "executedQty": "0",
                "status": "NEW",
                "positionSide": position_side or ("LONG" if side.upper() == "LONG" else "SHORT"),
                "workingType": "MARK_PRICE" if self.market_type == "FUTURES" else None,
                "closePosition": is_close_pos,
                "reduceOnly": use_reduce_only if self.cached_position_mode == "ONE_WAY" else False,
                "time": int(time.time() * 1000)
            }
            self.mock_open_orders[order_id] = mock_order
            if cid:
                self.mock_executed_client_ids[cid] = mock_order
            return mock_order

        if self.market_type == "FUTURES":
            algo_params: Dict[str, Any] = {
                "algoType": "CONDITIONAL",
                "symbol": symbol,
                "side": stop_order_side,
                "type": "STOP_MARKET",
                "triggerPrice": formatted_stop,
                "workingType": "MARK_PRICE",
            }
            if cid:
                algo_params["clientAlgoId"] = cid
            pos_mode = self.get_position_mode()
            if pos_mode == "ONE_WAY":
                if use_reduce_only:
                    algo_params["reduceOnly"] = "true"
                    algo_params["quantity"] = formatted_qty
                else:
                    algo_params["closePosition"] = "true"
            else:
                algo_params["positionSide"] = position_side or ("LONG" if side.upper() == "LONG" else "SHORT")
                algo_params["quantity"] = formatted_qty

            try:
                signed = self._sign_params(algo_params)
                res = self.session.post(f"{self.base_url}/fapi/v1/algoOrder", data=signed, timeout=10)
                data = res.json()
                if res.status_code != 200:
                    return {"status": "FAILED", "http_status": res.status_code, **data}
                if "algoId" in data and "orderId" not in data:
                    data["orderId"] = str(data["algoId"])
                if "algoStatus" in data and "status" not in data:
                    data["status"] = data["algoStatus"]
                if "triggerPrice" in data and "stopPrice" not in data:
                    data["stopPrice"] = data["triggerPrice"]
                return data
            except Exception as e:
                return {"status": "ERROR", "error": str(e), "clientAlgoId": cid}

        params: Dict[str, Any] = {
            "symbol": symbol,
            "side": stop_order_side,
            "type": "STOP_LOSS_LIMIT",
            "stopPrice": formatted_stop,
            "quantity": formatted_qty,
            "price": formatted_stop,
            "timeInForce": "GTC",
        }
        return self._submit_signed_order(params, client_order_id=cid)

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
            if res.status_code == 200:
                return data
            # If not a standard order, try Futures Algo Order cancel
            if self.market_type == "FUTURES":
                algo_params = self._sign_params({"symbol": symbol, "algoId": order_id})
                ares = self.session.delete(f"{self.base_url}/fapi/v1/algoOrder", params=algo_params, timeout=10)
                adata = ares.json()
                if ares.status_code == 200:
                    adata.setdefault("status", "CANCELED")
                    return adata
                return adata
            return data
        except Exception as e:
            return {"status": "ERROR", "error": str(e)}

    def verify_order_status(self, symbol: str, order_id: str, placed_ok: bool = False,
                            attempts: int = 3, delay_s: float = 0.5) -> bool:
        """
        Verifies if order exists and is currently active ('NEW' or 'UNTRIGGERED') on Exchange.

        A failed *read* is not proof that the order is gone: the lookup is retried, and if the
        exchange stays unreadable the result falls back to ``placed_ok`` (the caller holds a
        successful placement response). Otherwise one timeout right after placing a stop made
        the caller emergency-close a protected position. Reconciliation re-verifies stops.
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
                    for ao in self.get_open_orders(symbol):  # raises if unreadable
                        if str(ao.get("orderId")) == str(order_id) or str(ao.get("algoId")) == str(order_id):
                            return ao.get("status") in ["NEW", "UNTRIGGERED"]
                return False  # exchange answered and the order is not open
            except Exception as e:
                last_err = e
                if attempt + 1 < attempts:
                    time.sleep(delay_s * (2 ** attempt))

        logger.warning("Order verification unavailable for %s %s after %d attempts: %s. "
                       "Falling back to placement result (%s).", symbol, order_id, attempts, last_err,
                       "live" if placed_ok else "not live")
        return placed_ok

    def close_position_market(
        self,
        symbol: str,
        side: str,
        quantity: float,
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Closes active position immediately via Market order."""
        if side.upper() == "LONG":
            return self.place_market_sell(symbol, quantity, client_order_id=client_order_id)
        return self.close_market_short(symbol, quantity, client_order_id=client_order_id)

    def place_market_sell(
        self, symbol: str, quantity: float, client_order_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Closes LONG position via Market SELL."""
        qty = self.format_quantity(symbol, quantity)
        cid = self.sanitize_client_order_id(client_order_id)
        if self.mode == "DRY_RUN":
            if cid and cid in self.mock_executed_client_ids:
                return {**self.mock_executed_client_ids[cid], "duplicate_prevented": True}
            self.mock_order_counter += 1
            order_id = str(self.mock_order_counter)
            res = {
                "status": "FILLED",
                "orderId": order_id,
                "clientOrderId": cid,
                "symbol": symbol,
                "side": "SELL",
                "type": "MARKET",
                "executedQty": str(qty),
                "is_dry_run": True
            }
            if cid:
                self.mock_executed_client_ids[cid] = res
            if symbol in self.mock_positions:
                cur = self.mock_positions[symbol]["amount"]
                self.mock_positions[symbol]["amount"] = max(0.0, cur - qty)
            return res

        params: Dict[str, Any] = {
            "symbol": symbol,
            "side": "SELL",
            "type": "MARKET",
            "quantity": qty
        }
        if self.market_type == "FUTURES":
            if self.get_position_mode() == "HEDGE":
                params["positionSide"] = "LONG"
            else:
                params["reduceOnly"] = "true"
        return self._submit_signed_order(params, client_order_id=cid)

    def close_market_short(
        self, symbol: str, quantity: float, client_order_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Closes SHORT position via Market BUY (Cover)."""
        qty = self.format_quantity(symbol, quantity)
        cid = self.sanitize_client_order_id(client_order_id)
        if self.mode == "DRY_RUN":
            if cid and cid in self.mock_executed_client_ids:
                return {**self.mock_executed_client_ids[cid], "duplicate_prevented": True}
            self.mock_order_counter += 1
            order_id = str(self.mock_order_counter)
            res = {
                "status": "FILLED",
                "orderId": order_id,
                "clientOrderId": cid,
                "symbol": symbol,
                "side": "BUY",
                "type": "MARKET",
                "executedQty": str(qty),
                "is_dry_run": True
            }
            if cid:
                self.mock_executed_client_ids[cid] = res
            if symbol in self.mock_positions:
                cur = self.mock_positions[symbol]["amount"]
                self.mock_positions[symbol]["amount"] = min(0.0, cur + qty)
            return res

        params: Dict[str, Any] = {
            "symbol": symbol,
            "side": "BUY",
            "type": "MARKET",
            "quantity": qty
        }
        if self.market_type == "FUTURES":
            if self.get_position_mode() == "HEDGE":
                params["positionSide"] = "SHORT"
            else:
                params["reduceOnly"] = "true"
        return self._submit_signed_order(params, client_order_id=cid)

    def safe_close_position(
        self,
        symbol: str,
        side: str,
        quantity: float,
        sl_order_id: Optional[str] = None,
        client_order_id: Optional[str] = None,
        max_attempts: int = 3,
    ) -> Dict[str, Any]:
        """
        C-4: Market-close with partial-fill retry & verification BEFORE canceling protective SL.
        Only cancels sl_order_id once remaining_qty <= 0 (or position verified flat).
        """
        remaining = self.format_quantity(symbol, quantity)
        total_closed = 0.0
        orders: List[Dict[str, Any]] = []
        base_cid = self.sanitize_client_order_id(client_order_id) or f"cls_{symbol}_{int(time.time())}"

        for attempt in range(max_attempts):
            if remaining <= 0:
                break
            # Check live exchange position if available (handles position changing mid-close)
            if self.mode in ["TESTNET", "LIVE"]:
                try:
                    ex_pos_map = self.get_exchange_positions()
                    pos_mode = self.get_position_mode()
                    ex_p = ex_pos_map.get(f"{symbol}:{side.upper()}") if pos_mode == "HEDGE" else ex_pos_map.get(symbol)
                    if ex_p is not None:
                        ex_rem = self.format_quantity(symbol, abs(float(ex_p.get("amount", 0.0))))
                        if ex_rem <= 0:
                            remaining = 0.0
                            break
                        remaining = min(remaining, ex_rem)
                except Exception:
                    pass
            attempt_cid = self.sanitize_client_order_id(f"{base_cid}_{attempt}")
            res = self.close_position_market(symbol, side, remaining, client_order_id=attempt_cid)
            orders.append(res)
            filled_qty = float(res.get("executedQty") or 0.0)
            if res.get("status") in ["FILLED", "PARTIALLY_FILLED"] and filled_qty > 0:
                total_closed += filled_qty
                remaining = self.format_quantity(symbol, max(0.0, remaining - filled_qty))
            if remaining <= 0:
                break
            # Check live exchange position if available (handles position changing mid-close)
            if self.mode in ["TESTNET", "LIVE"]:
                try:
                    ex_pos_map = self.get_exchange_positions()
                    pos_mode = self.get_position_mode()
                    ex_p = ex_pos_map.get(f"{symbol}:{side.upper()}") if pos_mode == "HEDGE" else ex_pos_map.get(symbol)
                    if ex_p is not None:
                        ex_rem = self.format_quantity(symbol, abs(float(ex_p.get("amount", 0.0))))
                        if ex_rem <= 0:
                            remaining = 0.0
                            break
                        remaining = min(remaining, ex_rem)
                except Exception:
                    pass

        fully_closed = remaining <= 0
        sl_canceled = False
        if fully_closed and sl_order_id:
            cancel_res = self.cancel_order(symbol, str(sl_order_id))
            sl_canceled = cancel_res.get("status") in ["CANCELED", "NOT_FOUND"]

        return {
            "success": fully_closed,
            "closed_qty": total_closed,
            "remaining_qty": remaining,
            "sl_canceled": sl_canceled,
            "orders": orders,
        }

    def replace_stop_loss_safe(
        self,
        symbol: str,
        side: str,
        quantity: float,
        new_stop_price: float,
        old_sl_order_id: Optional[str] = None,
        position_side: Optional[str] = None,
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        C-2: Place-Before-Cancel protective stop replacement (e.g. Breakeven lock).
        Places and verifies the NEW stop order BEFORE canceling old_sl_order_id.
        If new stop placement or verification fails, keeps old_sl_order_id active!
        """
        pos_mode = self.get_position_mode()
        new_stop_res = self.place_native_stop_loss(
            symbol=symbol,
            side=side,
            quantity=quantity,
            stop_price=new_stop_price,
            position_side=position_side if pos_mode == "HEDGE" else None,
            use_reduce_only=True,
            client_order_id=client_order_id,
        )
        new_sl_id = new_stop_res.get("orderId")
        verified = False
        if new_stop_res.get("status") in ["NEW", "UNTRIGGERED", "FILLED"] and new_sl_id:
            verified = self.verify_order_status(symbol, str(new_sl_id), placed_ok=True)

        if not verified:
            return {
                "success": False,
                "kept_old_stop": True,
                "old_sl_order_id": old_sl_order_id,
                "new_stop_res": new_stop_res,
                "error": "New stop placement/verification failed; old protective stop kept active.",
            }

        if old_sl_order_id:
            self.cancel_order(symbol, str(old_sl_order_id))

        return {
            "success": True,
            "sl_order_id": new_sl_id,
            "stop_price": self.format_price(symbol, new_stop_price),
            "old_sl_canceled": bool(old_sl_order_id),
        }

    # -------------------------------------------------------------------------
    # Atomic Entry + Native Stop Loss with Emergency Panic Circuit
    # -------------------------------------------------------------------------

    def atomic_market_entry_with_stop(
        self,
        symbol: str,
        side: str,  # "LONG" or "SHORT"
        quantity: float,
        stop_price: float,
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Executes atomic entry + native stop:
          1. Market entry with deterministic clientOrderId (timeout-safe).
          2. Resolve actual executed quantity (handles PARTIALLY_FILLED & NEW).
          3. Submit native STOP_MARKET matching actual executedQty.
          4. Verify stop loss is active on exchange.
          5. Emergency Panic Circuit: If stop fails, close via safe_close_position and VERIFY closure.
        """
        entry_cid = self.sanitize_client_order_id(client_order_id) or f"ent_{symbol}_{uuid.uuid4().hex[:12]}"

        if side.upper() == "LONG":
            entry_res = self.place_market_buy(symbol, quantity, client_order_id=entry_cid)
        else:
            entry_res = self.place_market_short(symbol, quantity, client_order_id=entry_cid)

        if entry_res.get("status") not in ["FILLED", "PARTIALLY_FILLED", "NEW"]:
            err = entry_res.get("error") or entry_res.get("msg") or f"Entry order status={entry_res.get('status')}"
            return {
                "success": False,
                "error": f"Entry order rejected/unknown: {err}",
                "entry_order": entry_res,
                "stop_order": None,
                "executed_qty": 0.0,
            }

        actual_qty = float(entry_res.get("executedQty") or 0.0)
        if actual_qty <= 0 and entry_res.get("status") == "NEW":
            queried = self.query_order(symbol=symbol, order_id=entry_res.get("orderId"), client_order_id=entry_cid)
            if queried:
                entry_res = queried
                actual_qty = float(queried.get("executedQty") or 0.0)

        if actual_qty <= 0:
            return {
                "success": False,
                "error": "Entry order filled with 0 quantity",
                "entry_order": entry_res,
                "stop_order": None,
                "executed_qty": 0.0,
            }

        pos_mode = self.get_position_mode()
        stop_cid = self.sanitize_client_order_id(f"sl_{entry_cid}")
        stop_res = self.place_native_stop_loss(
            symbol=symbol,
            side=side,
            quantity=actual_qty,
            stop_price=stop_price,
            position_side=side if pos_mode == "HEDGE" else None,
            client_order_id=stop_cid,
        )

        sl_verified = False
        sl_order_id = stop_res.get("orderId")
        if stop_res.get("status") in ["NEW", "UNTRIGGERED", "FILLED"]:
            sl_verified = self.verify_order_status(symbol, str(sl_order_id), placed_ok=True)

        if not sl_verified:
            panic_close = self.safe_close_position(
                symbol=symbol,
                side=side,
                quantity=actual_qty,
                client_order_id=f"pnc_{entry_cid}",
            )
            return {
                "success": False,
                "error": "Stop loss failed verification on Exchange.",
                "entry_order": entry_res,
                "stop_order": stop_res,
                "panic_exit_order": panic_close,
                "executed_qty": actual_qty,
                "emergency_closed": panic_close["success"],
                "naked_position_alert": not panic_close["success"],
            }

        return {
            "success": True,
            "entry_order": entry_res,
            "stop_order": stop_res,
            "sl_order_id": sl_order_id,
            "executed_qty": actual_qty,
            "stop_price": stop_price,
            "verified": True,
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
                if res.status_code != 200:
                    raise ConnectionError(f"positionRisk HTTP {res.status_code}: {res.text}")
                pos_mode = self.get_position_mode()
                for p in res.json():
                    amt = float(p.get("positionAmt", 0.0))
                    sym = p.get("symbol")
                    raw_ps = str(p.get("positionSide", "BOTH")).upper()
                    side_label = "LONG" if amt > 0 else ("SHORT" if amt < 0 else "FLAT")
                    entry = {
                        "symbol": sym,
                        "side": side_label,
                        "positionSide": raw_ps,
                        "amount": amt,
                        "entry_price": float(p.get("entryPrice", 0.0)),
                        "mark_price": float(p.get("markPrice", 0.0)),
                        "unrealized_pnl": float(p.get("unRealizedProfit", 0.0)),
                        "leverage": int(p.get("leverage", 1))
                    }
                    # H-1: In HEDGE mode, key by symbol:positionSide so LONG/SHORT never overwrite each other
                    if pos_mode == "HEDGE" and raw_ps in ("LONG", "SHORT"):
                        positions_map[f"{sym}:{raw_ps}"] = entry
                    else:
                        if sym not in positions_map or abs(amt) > abs(positions_map[sym].get("amount", 0.0)):
                            positions_map[sym] = entry
            else:
                url = f"{self.base_url}/api/v3/account"
                res = self.session.get(url, params=params, timeout=10)
                if res.status_code != 200:
                    raise ConnectionError(f"spot account HTTP {res.status_code}: {res.text}")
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
                ap = {"symbol": symbol} if symbol else {}
                asigned = self._sign_params(ap)
                ares = self.session.get(f"{self.base_url}/fapi/v1/openAlgoOrders", params=asigned, timeout=10)
                if ares.status_code == 200:
                    raw_algo = ares.json()
                    algo_list = raw_algo if isinstance(raw_algo, list) else raw_algo.get("orders", [])
                    for ao in algo_list:
                        norm = dict(ao)
                        norm.setdefault("orderId", str(ao.get("algoId", "")))
                        norm.setdefault("type", ao.get("orderType", "STOP_MARKET"))
                        norm.setdefault("status", ao.get("algoStatus", "NEW"))
                        norm.setdefault("stopPrice", ao.get("triggerPrice", "0"))
                        orders.append(norm)
            return orders
        except Exception as e:
            raise ConnectionError(f"Failed to query exchange open orders: {e}")

    def clear_uncertain_lock(self, symbol: str) -> None:
        """Clears UNCERTAIN_TIMEOUT admission lock after exchange reconciliation."""
        self.uncertain_symbols.discard(symbol)

    def get_income_history(
        self, symbol: Optional[str] = None, income_type: Optional[str] = None, limit: int = 100
    ) -> List[Dict[str, Any]]:
        """Fetches Futures income ledger (/fapi/v1/income) for COMMISSION, REALIZED_PNL, FUNDING_FEE."""
        if self.mode == "DRY_RUN" or self.market_type != "FUTURES":
            return []
        params: Dict[str, Any] = {"limit": limit}
        if symbol:
            params["symbol"] = symbol
        if income_type:
            params["incomeType"] = income_type
        signed = self._sign_params(params)
        res = self.session.get(f"{self.base_url}/fapi/v1/income", params=signed, timeout=10)
        if res.status_code != 200:
            raise ConnectionError(f"income HTTP {res.status_code}: {res.text}")
        return res.json()

    def get_funding_income(self, symbol: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        """Fetches actual Futures funding fee settlements (/fapi/v1/income?incomeType=FUNDING_FEE)."""
        if self.mode == "DRY_RUN":
            if symbol:
                return list(self.mock_funding_income.get(symbol, []))
            all_inc: List[Dict[str, Any]] = []
            for rows in self.mock_funding_income.values():
                all_inc.extend(rows)
            return all_inc
        if self.market_type != "FUTURES":
            return []
        params: Dict[str, Any] = {"incomeType": "FUNDING_FEE", "limit": limit}
        if symbol:
            params["symbol"] = symbol
        signed = self._sign_params(params)
        res = self.session.get(f"{self.base_url}/fapi/v1/income", params=signed, timeout=10)
        if res.status_code != 200:
            raise ConnectionError(f"income HTTP {res.status_code}: {res.text}")
        return res.json()

    def get_recent_user_trades(self, symbol: str, limit: int = 20) -> List[Dict[str, Any]]:
        """Fetches recent account fills (/fapi/v1/userTrades) for actual offline close price reconciliation."""
        if self.mode == "DRY_RUN":
            return list(self.mock_user_trades.get(symbol, []))
        try:
            params = self._sign_params({"symbol": symbol, "limit": limit})
            endpoint = f"{self.base_url}/fapi/v1/userTrades" if self.market_type == "FUTURES" else f"{self.base_url}/api/v3/myTrades"
            res = self.session.get(endpoint, params=params, timeout=10)
            if res.status_code == 200:
                return res.json()
            raise ConnectionError(f"userTrades HTTP {res.status_code}: {res.text}")
        except Exception as e:
            logger.warning("get_recent_user_trades failed for %s: %s", symbol, e)
            return []
