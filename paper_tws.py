"""Optional localhost-only IBKR Paper reader. SDK imported only after opt-in."""
import datetime as dt
from decimal import Decimal, InvalidOperation
import os
import re
from threading import Event, Lock, Thread
import time

import oms
from paper_observe import perm_id, symbol


REQUESTS = {"open_orders": "open-snapshot", "completed_orders": "completed-snapshot",
            "executions": "9101", "fees": "async-fees", "summary": "9102",
            "positions": "positions-snapshot", "order_status": "async-status"}
REQUIRED_ENDS = {"open_orders", "completed_orders", "executions", "summary", "positions"}
US_EXCHANGES = {"NYSE", "NASDAQ", "ARCA", "AMEX", "NYSEAMER", "NYSEARCA",
                "ISLAND", "BATS", "IEX", "MEMX"}
GAPS = {1100: "DISCONNECTED", 1101: "RESTORED_DATA_LOST", 1102: "RESTORED_MARKET_DATA",
        1300: "DISCONNECTED"}
FARM_INFO = {2104, 2106, 2107, 2108, 2158}


def stamp():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def whole(value, minimum=0):
    n = Decimal(str(value))
    oms.need(n.is_finite() and minimum <= n <= oms.MAX_QTY and n == n.to_integral_value(),
             "unsupported share quantity")
    return int(n)


def decimal_text(value, positive=False):
    n = Decimal(str(value))
    oms.need(n.is_finite() and 0 <= n < 10**12, "unsupported monetary value")
    if n == 0:
        s = "0"
    else:
        _, digits, exponent = n.as_tuple()
        length = len(digits)
        while length > 1 and digits[length - 1] == 0:
            length -= 1
            exponent += 1
        oms.need(exponent >= -6, "unsupported monetary precision")
        s = format(Decimal((0, digits[:length], exponent)), "f")
    oms.money(s, positive)
    return s


def us_stock(contract):
    primary = getattr(contract, "primaryExchange", "") or getattr(contract, "exchange", "")
    oms.need(contract.secType == "STK" and contract.currency == "USD" and primary in US_EXCHANGES,
             "unsupported contract; need recognized US stock listing")
    return symbol("US:" + contract.symbol)


def direction(value):
    value = {"BOT": "BUY", "SLD": "SELL"}.get(value, value)
    oms.need(value in ("BUY", "SELL"), "unsupported direction")
    return value


def make_app(wrapper, client, account, *, clock=stamp):
    """Build the SDK wrapper against a real or mocked transport."""
    class Reader(wrapper, client):
        def __init__(self):
            wrapper.__init__(self)
            client.__init__(self, self)
            self.account = account
            self.ready = Event()
            self.halt = Event()
            self.initial_done = Event()
            self.observation_lock = Lock()
            self.events = []
            self.ends = set()
            self.issued = set()
            self.phase = "handshake"
            self.authorized = self.valid_id_seen = False

        def _log(self, kind, **data):
            self.events.append({"kind": kind, "at": clock(), **data})

        def _gap(self, code):
            with self.observation_lock:
                if self.phase != "closed":
                    self._log("link", code=code)
                    self.phase = "gap"
                    self.halt.set()
                    self.ready.set()

        def _issue(self, code):
            with self.observation_lock:
                if self.phase not in ("gap", "closed"):
                    self._log("issue", code=code)

        def set_failure(self, code):
            self._issue(code)
            self.halt.set()
            self.ready.set()

        def nextValidId(self, orderId):
            # Handshake only. No order identifier is stored or used.
            with self.observation_lock:
                self.valid_id_seen = True
                if self.authorized:
                    self.ready.set()

        def managedAccounts(self, accountsList):
            with self.observation_lock:
                if self.phase == "closed":
                    return
                ids = [a.strip() for a in accountsList.split(",") if a.strip()]
                if ids != [self.account]:
                    self.authorized = False
                    self._log("issue", code="PAPER_ACCOUNT_SCOPE_REJECTED")
                    self.halt.set()
                    self.ready.set()
                else:
                    self.authorized = True
                    if self.valid_id_seen:
                        self.ready.set()

        def start_requests(self, execution_filter):
            with self.observation_lock:
                if self.phase != "handshake" or not self.authorized or not self.valid_id_seen or self.halt.is_set():
                    return
                self.phase = "capture"
                for channel in ("fees", "order_status"):
                    self._log("request", channel=channel, request_id=REQUESTS[channel])
            wire_filter = execution_filter()
            wire_filter.acctCode = self.account
            # Read-only requests only. reqOpenOrders/reqAutoOpenOrders can bind manual orders.
            requests = (
                ("open_orders", self.reqAllOpenOrders, ()),
                ("completed_orders", self.reqCompletedOrders, (False,)),
                ("executions", self.reqExecutions, (9101, wire_filter)),
                ("summary", self.reqAccountSummary, (9102, "All", "TotalCashValue,SettledCash")),
                ("positions", self.reqPositions, ()),
            )
            for channel, call, args in requests:
                with self.observation_lock:
                    if self.halt.is_set():
                        break
                    self._log("request", channel=channel, request_id=REQUESTS[channel])
                if not self.halt.is_set():
                    self.issued.add(channel)
                    call(*args)

        def _row(self, channel, make):
            with self.observation_lock:
                if self.phase != "capture" or self.halt.is_set():
                    return
                try:
                    payload = make()
                except (ValueError, InvalidOperation, TypeError, AttributeError, OverflowError):
                    self._log("issue", code="UNSUPPORTED_OR_UNSCOPED_" + channel.upper())
                    return
                self._log("row", channel=channel, request_id=REQUESTS[channel], payload=payload)

        def _end(self, channel):
            with self.observation_lock:
                if self.phase != "capture" or self.halt.is_set():
                    return
                self._log("end", channel=channel, request_id=REQUESTS[channel])
                self.ends.add(channel)
                if REQUIRED_ENDS <= self.ends:
                    self.initial_done.set()

        def _scope(self, observed):
            oms.need(observed == self.account, "account scope mismatch")

        def _order(self, contract, order, orderState):
            self._scope(order.account)
            oms.need(order.orderType == "LMT", "only limit orders are supported")
            try:
                filled = whole(order.filledQuantity)
            except (ValueError, InvalidOperation, TypeError, AttributeError):
                filled = None
            status = getattr(orderState, "status", "") or getattr(orderState, "completedStatus", "")
            return {"perm_id": perm_id(str(order.permId)), "symbol": us_stock(contract),
                    "side": direction(order.action), "qty": whole(order.totalQuantity, 1),
                    "limit": decimal_text(order.lmtPrice, True), "status": oms.ident(status),
                    "filled_qty": filled}

        def openOrder(self, orderId, contract, order, orderState):
            self._row("open_orders", lambda: self._order(contract, order, orderState))

        def openOrderEnd(self):
            self._end("open_orders")

        def completedOrder(self, contract, order, orderState):
            self._row("completed_orders", lambda: self._order(contract, order, orderState))

        def completedOrdersEnd(self):
            self._end("completed_orders")

        def orderStatus(self, orderId, status, filled, remaining, avgFillPrice, permId, *args):
            self._row("order_status", lambda: {"perm_id": perm_id(str(permId)),
                                               "status": oms.ident(status), "filled_qty": whole(filled)})

        def execDetails(self, reqId, contract, execution):
            if reqId != 9101:
                # A streaming execution is evidence that the putative snapshot moved.
                self._issue("EXECUTION_OUTSIDE_SNAPSHOT_REQUEST")
                return

            def make():
                self._scope(execution.acctNumber)
                return {"exec_id": oms.ident(execution.execId), "perm_id": perm_id(str(execution.permId)),
                        "symbol": us_stock(contract), "side": direction(execution.side),
                        "qty": whole(execution.shares, 1), "price": decimal_text(execution.price, True)}
            self._row("executions", make)

        def execDetailsEnd(self, reqId):
            if reqId == 9101:
                self._end("executions")
            else:
                self._issue("UNSCOPED_EXECUTION_END")

        def _fee(self, report, key):
            self._row("fees", lambda: {"exec_id": oms.ident(report.execId),
                                       "currency": oms.ident(report.currency),
                                       "amount": decimal_text(getattr(report, key))})

        def commissionAndFeesReport(self, commissionAndFeesReport):
            self._fee(commissionAndFeesReport, "commissionAndFees")

        def commissionReport(self, commissionReport):
            self._fee(commissionReport, "commission")

        def accountSummary(self, reqId, account, tag, value, currency):
            if reqId != 9102 or tag not in ("TotalCashValue", "SettledCash") or currency != "USD":
                return

            def make():
                self._scope(account)
                return {"tag": tag, "currency": "USD", "value": decimal_text(value)}
            self._row("summary", make)

        def accountSummaryEnd(self, reqId):
            if reqId == 9102:
                self._end("summary")

        def position(self, account, contract, position, avgCost):
            def make():
                self._scope(account)
                return {"symbol": us_stock(contract), "qty": whole(position)}
            self._row("positions", make)

        def positionEnd(self):
            self._end("positions")

        def connectionClosed(self):
            self._gap("DISCONNECTED")

        def error(self, reqId, *args):
            # New wrappers prepend errorTime; older wrappers start with errorCode.
            code = args[1] if len(args) >= 2 and type(args[1]) is int else (args[0] if args else -1)
            if type(code) is not int or not 0 <= code <= 99999:
                self._issue("UNRECOGNIZED_TRANSPORT_ERROR")
            elif code in GAPS:
                self._gap(GAPS[code])
            elif code not in FARM_INFO:
                self._issue("IBKR_ERROR_" + str(code))
                if code in (326, 502, 503, 504):
                    self.halt.set()
                    self.ready.set()

        def finish(self):
            with self.observation_lock:
                self.phase = "closed"
                return list(self.events)

    return Reader()


def collect_local(*, port, client_id, alias, links, timeout, confirmed, sdk=None, account=None, clock=stamp):
    oms.need(confirmed, "confirm Paper login and Read-Only API with --confirm-paper-read-only")
    oms.need(type(port) is int and port in (7497, 4002), "only default Paper ports on 127.0.0.1")
    oms.need(type(client_id) is int and 1 <= client_id <= 2**31 - 1, "client-id must be nonzero")
    oms.need(type(timeout) is int and 2 <= timeout <= 60, "timeout must be 2–60 seconds")
    oms.ident(alias)
    account = os.environ.get("STOCKLAB_IBKR_PAPER_ACCOUNT", "") if account is None else account
    oms.need(isinstance(account, str) and re.fullmatch(r"DU[0-9]{3,16}", account),
             "provide the exact Paper account in STOCKLAB_IBKR_PAPER_ACCOUNT")
    oms.need(alias != account, "account alias must differ from broker account")
    oms.need(isinstance(links, dict), "order links must be an object")
    keys = [perm_id(v) for v in links.values()]
    oms.need(len(set(keys)) == len(keys), "order links must be one-to-one")
    for key in links:
        oms.ident(key)
    if sdk is None:
        try:
            from ibapi.client import EClient
            from ibapi.execution import ExecutionFilter
            from ibapi.wrapper import EWrapper
        except ImportError as exc:
            raise ValueError("install the official IBKR Python TWS API for this explicit local command") from exc
        sdk = EWrapper, EClient, ExecutionFilter

    start = clock()
    app = make_app(*sdk[:2], account, clock=clock)
    deadline = time.monotonic() + timeout

    def run():
        try:
            app.connect("127.0.0.1", port, client_id)
            if not app.halt.is_set():
                app.run()
                if not app.halt.is_set():
                    app._gap("DISCONNECTED")
            else:
                # If the handshake timed out while connect was blocked, clean up here too.
                app.disconnect()
        except Exception:
            app.set_failure("TRANSPORT_FAILURE")

    thread = Thread(target=run, daemon=True, name="stocklab-ibkr-reader")
    thread.start()
    try:
        if not app.ready.wait(max(0, deadline - time.monotonic())):
            app.set_failure("HANDSHAKE_TIMEOUT")
        if not app.halt.is_set() and app.authorized and app.valid_id_seen:
            try:
                app.start_requests(sdk[2])
            except Exception:
                app.set_failure("READ_REQUEST_FAILURE")
            # Give fees a bounded observation period even if initial markers all arrive.
            app.halt.wait(max(0, deadline - time.monotonic()))
            if not app.initial_done.is_set() and not app.halt.is_set():
                app._issue("INITIAL_MARKERS_TIMEOUT")
        with app.observation_lock:
            authorized = app.authorized and app.valid_id_seen
    finally:
        observations = app.finish()
        app.halt.set()
        if app.isConnected():
            # Subscription cleanup only. No order cancellation/placement APIs are used.
            for channel, cleanup in (("summary", lambda: app.cancelAccountSummary(9102)),
                                     ("positions", app.cancelPositions)):
                if channel in app.issued:
                    try:
                        cleanup()
                    except Exception:
                        pass
            app.disconnect()
        thread.join(timeout=0.25)
    oms.need(authorized, "no matching single Paper account handshake; no account observations exported")
    return {"schema": 1, "account_alias": alias, "environment": "paper", "order_links": links,
            "started_at": start, "ended_at": clock(), "events": observations}
