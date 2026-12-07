"""Offline, single-session OMS. No network, broker calls or paper-ledger writes."""
import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


ZERO = Decimal(0)
VENUES = {"CN": ("CNY", "Asia/Shanghai", r"CN:[0-9]{6}"),
          "US": ("USD", "America/New_York", r"US:[A-Z][A-Z0-9.-]{0,15}")}
TERMINAL = {"FILLED", "CANCELED", "REJECTED"}
MAX_QTY = 10**9


def need(condition, message):
    if not condition:
        raise ValueError(message)


def fields(obj, required, optional=()):
    need(isinstance(obj, dict), "expected an object")
    missing, extra = set(required) - obj.keys(), obj.keys() - set(required) - set(optional)
    need(not (missing or extra), f"missing fields {sorted(missing)}; unexpected fields {sorted(extra)}")


def ident(value):
    need(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value),
         "invalid identifier")
    return value


def qty(value, minimum=0):
    need(type(value) is int and minimum <= value <= MAX_QTY, "invalid whole-share quantity")
    return value


def money(value, positive=False):
    need(isinstance(value, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,6})?", value),
         "money must be a nonnegative decimal string with at most six fractional digits")
    n = Decimal(value)
    need(not positive or n > ZERO, "price/limit must be positive")
    return n


def amount(value):
    return format(Decimal(value), "f")


def moment(value):
    need(isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value),
         "expected UTC timestamp YYYY-MM-DDTHH:MM:SSZ")
    return datetime.fromisoformat(value[:-1]).replace(tzinfo=timezone.utc)


def json_object(pairs):
    result = {}
    for key, value in pairs:
        need(key not in result, f"duplicate JSON key: {key}")
        result[key] = value
    return result


@dataclass
class Order:
    symbol: str
    side: str
    size: int
    limit: Decimal
    fee_cap: Decimal
    state: str = "AWAITING_ACK"
    reported_filled: int | None = None

    @property
    def intent(self):
        return (self.symbol, self.side, self.size, self.limit, self.fee_cap)


@dataclass(frozen=True)
class Fill:
    order: str
    family: str
    revision: int
    size: int
    price: Decimal


@dataclass(frozen=True)
class Fee:
    currency: str
    value: Decimal


class Journal:
    def __init__(self, source):
        fields(source, ("schema", "account", "market", "session", "opening", "limits", "events"))
        need(type(source["schema"]) is int and source["schema"] == 1, "unsupported OMS schema")
        self.account = ident(source["account"])
        self.market = ident(source["market"])
        need(self.market in VENUES, "market must be CN or US")
        self.currency, zone, self.pattern = VENUES[self.market]
        try:
            self.zone = ZoneInfo(zone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"timezone data unavailable for {zone}") from exc
        need(isinstance(source["session"], str), "invalid trading date")
        self.session = date.fromisoformat(source["session"])
        need(self.session.isoformat() == source["session"], "session must be YYYY-MM-DD")
        opening = source["opening"]
        fields(opening, ("as_of", "settled_cash", "positions", "sellable"))
        self.opening_at = self.now = self.last_evidence = moment(opening["as_of"])
        need(self.now.astimezone(self.zone).date() == self.session, "opening is outside the journal session date")
        self.opening_cash = money(opening["settled_cash"])
        self.opening_positions = self.positions(opening["positions"])
        self.opening_sellable = self.positions(opening["sellable"])
        need(all(q <= self.opening_positions.get(s, 0) for s, q in self.opening_sellable.items()),
             "opening sellable exceeds opening position")
        limits = source["limits"]
        fields(limits, ("max_order_notional", "max_symbol_notional", "max_daily_notional",
                        "max_quote_age_seconds"))
        self.order_limit, self.symbol_limit, self.daily_limit = (
            money(limits[k], positive=True) for k in ("max_order_notional", "max_symbol_notional",
                                                     "max_daily_notional")
        )
        self.age = timedelta(seconds=qty(limits["max_quote_age_seconds"], 1))
        self.quotes = {}
        self.orders = {}
        self.intents = {}
        self.fills = {}
        self.active = {}
        self.revisions = set()
        self.fees = {}
        self.hard_issues = set()
        self.connected = True
        self.needs_reconcile = False
        self.reconciliation = None
        self.committed = ZERO
        self.audit = []
        need(isinstance(source["events"], list), "events must be an array")

    def symbol(self, value):
        need(isinstance(value, str) and re.fullmatch(self.pattern, value),
             "symbol does not belong to the journal market")
        return value

    def positions(self, data):
        need(isinstance(data, dict), "positions must be an object")
        return +Counter({self.symbol(k): qty(v) for k, v in data.items()})

    def issue(self, code, id_):
        self.last_evidence = self.now
        self.hard_issues.add(f"{code}:{id_}")
        return code

    def book(self):
        """Project economics from the latest valid revision per execution family."""
        positions, sellable = self.opening_positions.copy(), self.opening_sellable.copy()
        counts, gross, fees, pending = Counter(), Counter(), Counter(), Counter()
        issues = set(self.hard_issues)
        cash = self.opening_cash
        for eid in self.fees:
            if eid not in self.fills:
                issues.add(f"ORPHAN_FEE:{eid}")
        for eid in self.active.values():
            fill = self.fills[eid]
            o = self.orders[fill.order]
            cost = fill.price * fill.size
            counts[fill.order] += fill.size
            gross[fill.order] += cost
            if (o.side == "BUY" and fill.price > o.limit) or (o.side == "SELL" and fill.price < o.limit):
                issues.add(f"FILL_OUTSIDE_LIMIT:{eid}")
            if o.side == "BUY":
                positions[o.symbol] += fill.size
                cash -= cost
            else:
                positions[o.symbol] -= fill.size
                sellable[o.symbol] -= fill.size
            fee = self.fees.get(eid)
            if fee is None or fee.currency != self.currency:
                pending[fill.order] += 1
            else:
                fees[fill.order] += fee.value
                cash -= fee.value
        reserved_cash, reserved_qty = ZERO, Counter()
        by_order = {}
        for oid, o in self.orders.items():
            n = counts[oid]
            if n > o.size:
                issues.add(f"OVERFILL:{oid}")
            if o.reported_filled is not None and n != o.reported_filled:
                issues.add(f"TERMINAL_QUANTITY_MISMATCH:{oid}")
            if fees[oid] > o.fee_cap:
                issues.add(f"FEE_CAP_EXCEEDED:{oid}")
            if pending[oid] and o.fee_cap <= fees[oid]:
                issues.add(f"FEE_RESERVE_EXHAUSTED:{oid}")
            # A terminal status cannot release the remainder until actual executions agree.
            uncertain = o.state not in TERMINAL or n != o.reported_filled
            remaining = max(o.size - n, 0) if uncertain else 0
            hold_fee = max(o.fee_cap - fees[oid], ZERO) if uncertain or pending[oid] else ZERO
            hold_cash = hold_fee + (o.limit * remaining if o.side == "BUY" else ZERO)
            reserved_cash += hold_cash
            if o.side == "SELL":
                reserved_qty[o.symbol] += remaining
            state = o.state
            if state == "SUBMITTED" and 0 < n < o.size:
                state = "PARTIALLY_FILLED"
            by_order[oid] = {
                "symbol": o.symbol, "side": o.side, "status": state,
                "ordered_qty": o.size, "filled_qty": n, "reserved_qty": remaining,
                "reported_terminal_filled_qty": o.reported_filled,
                "terminal_confirmed": o.state in TERMINAL and n == o.reported_filled,
                "gross": amount(gross[oid]), "known_fees": amount(fees[oid]),
                "missing_fee_count": pending[oid],
                "net": None if pending[oid] else amount(
                    gross[oid] + fees[oid] if o.side == "BUY" else gross[oid] - fees[oid]),
                "reserved_cash": amount(hold_cash),
            }
        if any(v < 0 for v in positions.values()) or any(
                sellable[s] < reserved_qty[s] for s in sellable.keys() | reserved_qty.keys()):
            issues.add("INSUFFICIENT_SELLABLE")
        if cash < reserved_cash:
            issues.add("INSUFFICIENT_SETTLED_CASH")
        return (positions, sellable, cash, reserved_cash, reserved_qty, by_order, issues)

    def gate(self, o):
        positions, sellable, cash, reserve, reserved_qty, orders, issues = self.book()
        reasons = []
        if not self.connected:
            reasons.append("DISCONNECTED")
        if self.needs_reconcile or issues or any(
                prior.state in {"AWAITING_ACK", "UNKNOWN"} for prior in self.orders.values()):
            reasons.append("RECONCILIATION_REQUIRED")
        q = self.quotes.get(o.symbol)
        if q is None or self.now - q[0] > self.age:
            reasons.append("MISSING_OR_STALE_QUOTE")
        notional = o.size * o.limit
        if notional > self.order_limit:
            reasons.append("ORDER_LIMIT")
        if self.committed + notional > self.daily_limit:
            reasons.append("DAILY_LIMIT")
        if o.side == "BUY":
            prior = [(self.orders[k].limit, row["reserved_qty"]) for k, row in orders.items()
                     if row["symbol"] == o.symbol and row["side"] == "BUY" and row["reserved_qty"]]
            mark = max([o.limit, q[1] if q else ZERO] + [price for price, _ in prior])
            exposure = (positions[o.symbol] + o.size + sum(n for _, n in prior)) * mark
            if exposure > self.symbol_limit:
                reasons.append("SYMBOL_LIMIT")
        elif o.size > sellable[o.symbol] - reserved_qty[o.symbol]:
            reasons.append("SELLABLE_LIMIT")
        required = (notional if o.side == "BUY" else ZERO) + o.fee_cap
        if required > cash - reserve:
            reasons.append("CASH_LIMIT")
        return reasons

    def intent(self, e):
        fields(e, ("at", "type", "order_id", "symbol", "side", "qty", "limit", "fee_reserve"))
        oid = ident(e["order_id"])
        need(e["side"] in ("BUY", "SELL"), "side must be BUY or SELL")
        need(self.now.astimezone(self.zone).date() == self.session, "intent outside session date")
        o = Order(self.symbol(e["symbol"]), e["side"], qty(e["qty"], 1), money(e["limit"], True),
                  money(e["fee_reserve"], True))
        if oid in self.intents:
            need(o.intent == self.intents[oid], f"conflicting duplicate intent: {oid}")
            return "DUPLICATE_INTENT"
        self.intents[oid] = o.intent
        reasons = self.gate(o)
        if reasons:
            return {"result": "BLOCKED", "reasons": reasons}
        self.committed += o.size * o.limit
        self.orders[oid] = o
        return "INTENT_RESERVED"

    def status(self, e):
        fields(e, ("at", "type", "order_id", "status"), ("filled_qty",))
        oid = ident(e["order_id"])
        state = ident(e["status"])
        need(state in TERMINAL | {"SUBMITTED", "PENDING_CANCEL", "UNKNOWN"}, "unsupported status")
        need((state in TERMINAL) == ("filled_qty" in e), "only terminal statuses require filled_qty")
        n = qty(e["filled_qty"]) if state in TERMINAL else None
        o = self.orders.get(oid)
        if o is None:
            return self.issue("ORPHAN_STATUS", oid)
        if state == "FILLED":
            need(n == o.size, "FILLED status must report the complete order quantity")
        elif n is not None:
            need(n <= o.size and (state != "REJECTED" or n == 0), "invalid terminal quantity")
        if state == o.state and n == o.reported_filled:
            return "DUPLICATE_STATUS"
        if o.state in TERMINAL:
            if state in TERMINAL and (state != o.state or n != o.reported_filled):
                return self.issue("CONFLICTING_TERMINAL_STATUS", oid)
            return "IGNORED_AFTER_TERMINAL"
        if o.state == "PENDING_CANCEL" and state == "SUBMITTED":
            return "IGNORED_REGRESSION"
        if state == "UNKNOWN":
            self.needs_reconcile = True
            if o.state == "PENDING_CANCEL":
                return "CANCEL_OUTCOME_UNKNOWN"
        o.state, o.reported_filled = state, n
        return "STATUS_RECORDED"

    def execution(self, e):
        keys = ("at", "type", "order_id", "execution_id", "family", "revision", "qty", "price")
        fields(e, keys)
        eid = ident(e["execution_id"])
        f = Fill(ident(e["order_id"]), ident(e["family"]), qty(e["revision"], 1),
                 qty(e["qty"], 1), money(e["price"], True))
        if eid in self.fills:
            if self.fills[eid] == f:
                return "DUPLICATE_EXECUTION"
            return self.issue("CONFLICTING_EXECUTION_ID", eid)
        if f.order not in self.orders:
            return self.issue("ORPHAN_EXECUTION", eid)
        current_id = self.active.get(f.family)
        if current_id:
            current = self.fills[current_id]
            if current.order != f.order:
                return self.issue("EXECUTION_FAMILY_ORDER_CONFLICT", eid)
            if (f.family, f.revision) in self.revisions:
                return self.issue("CONFLICTING_EXECUTION_REVISION", eid)
        self.fills[eid] = f
        self.revisions.add((f.family, f.revision))
        if current_id and self.fills[current_id].revision > f.revision:
            return "SUPERSEDED_EXECUTION"
        self.active[f.family] = eid
        return "EXECUTION_CORRECTED" if current_id else "EXECUTION_RECORDED"

    def fee(self, e):
        fields(e, ("at", "type", "execution_id", "currency", "amount"))
        eid = ident(e["execution_id"])
        fee = Fee(ident(e["currency"]), money(e["amount"]))
        if eid in self.fees:
            if self.fees[eid] == fee:
                return "DUPLICATE_FEE"
            return self.issue("CONFLICTING_FEE", eid)
        self.fees[eid] = fee
        if fee.currency != self.currency:
            return self.issue("FEE_CURRENCY_MISMATCH", eid)
        return "FEE_RECORDED" if eid in self.fills else "FEE_AWAITING_EXECUTION"

    def reconcile(self, e):
        fields(e, ("at", "type", "account", "market", "since", "through", "coverage", "orders",
                   "executions", "fees", "settled_cash", "positions", "sellable"))
        need(isinstance(e["coverage"], dict), "coverage must be an object")
        cover = ("open_orders", "completed_orders", "executions", "fees", "account")
        fields(e["coverage"], cover)
        need(all(type(v) is bool for v in e["coverage"].values()), "coverage values must be boolean")
        since, through = moment(e["since"]), moment(e["through"])
        need(since <= through <= self.now, "invalid coverage window")
        need(isinstance(e["orders"], dict) and isinstance(e["executions"], dict)
             and isinstance(e["fees"], dict), "reconciliation maps must be objects")
        positions, sellable, cash, _, _, summary, issues = self.book()
        findings = set(issues)
        if not self.connected:
            findings.add("DISCONNECTED")
        if e["account"] != self.account or e["market"] != self.market:
            findings.add("SCOPE_MISMATCH")
        if since > self.opening_at or through < self.last_evidence or not all(e["coverage"].values()):
            findings.add("INCOMPLETE_COVERAGE")
        expected = {k: (o.state, summary[k]["filled_qty"]) for k, o in self.orders.items()}
        observed = {}
        for oid, row in e["orders"].items():
            fields(row, ("status", "filled_qty"))
            observed[ident(oid)] = (ident(row["status"]), qty(row["filled_qty"]))
        for oid in expected.keys() | observed.keys():
            if expected.get(oid) != observed.get(oid):
                findings.add(f"ORDER_MISMATCH:{oid}")
            if oid in self.orders and self.orders[oid].state in {"AWAITING_ACK", "UNKNOWN"}:
                findings.add(f"ORDER_OUTCOME_UNKNOWN:{oid}")
        actual = {}
        for eid, row in e["executions"].items():
            fields(row, ("order_id", "qty", "price"))
            actual[ident(eid)] = (ident(row["order_id"]), qty(row["qty"], 1), money(row["price"], True))
        exp_fills = {eid: (self.fills[eid].order, self.fills[eid].size, self.fills[eid].price)
                     for eid in self.active.values()}
        for eid in exp_fills.keys() | actual.keys():
            if exp_fills.get(eid) != actual.get(eid):
                findings.add(f"EXECUTION_MISMATCH:{eid}")
        actual_fees = {ident(eid): money(v) for eid, v in e["fees"].items()}
        expected_fees = {eid: self.fees[eid].value for eid in exp_fills
                         if eid in self.fees and self.fees[eid].currency == self.currency}
        for eid in exp_fills.keys() | actual_fees.keys():
            if eid not in expected_fees or actual_fees.get(eid) != expected_fees.get(eid):
                findings.add(f"FEE_UNRECONCILED:{eid}")
        if positions != self.positions(e["positions"]):
            findings.add("POSITIONS_MISMATCH")
        if sellable != self.positions(e["sellable"]):
            findings.add("SELLABLE_MISMATCH")
        if cash != money(e["settled_cash"]):
            findings.add("CASH_MISMATCH")
        self.needs_reconcile = bool(findings)
        self.reconciliation = {"at": e["at"], "through": e["through"],
                               "status": "UNRECONCILED" if findings else "MATCHED",
                               "findings": sorted(findings)}
        return self.reconciliation["status"]

    def apply(self, e):
        need(isinstance(e, dict) and "at" in e and "type" in e, "event needs at and type")
        at = moment(e["at"])
        need(at >= self.now, "event receipt timestamps must be nondecreasing")
        self.now = at
        kind = ident(e["type"])
        if kind == "quote":
            fields(e, ("at", "type", "symbol", "as_of", "price"))
            symbol, as_of = self.symbol(e["symbol"]), moment(e["as_of"])
            need(as_of <= at, "quote timestamp is in the future")
            value = money(e["price"], True)
            if symbol in self.quotes and as_of <= self.quotes[symbol][0]:
                if self.quotes[symbol] == (as_of, value) or as_of < self.quotes[symbol][0]:
                    return "IGNORED_OLD_QUOTE"
                return self.issue("CONFLICTING_QUOTE", symbol)
            self.quotes[symbol] = (as_of, value)
            return "QUOTE_RECORDED"
        if kind == "link":
            fields(e, ("at", "type", "connected"))
            need(type(e["connected"]) is bool, "connected must be boolean")
            if self.connected == e["connected"]:
                return "DUPLICATE_LINK"
            self.last_evidence = at
            self.connected = e["connected"]
            self.needs_reconcile = True
            return "LINK_UP_RECONCILE_FIRST" if self.connected else "LINK_DOWN"
        actions = {"intent": self.intent, "status": self.status, "execution": self.execution,
                   "fee": self.fee, "reconcile": self.reconcile}
        need(kind in actions, f"unsupported event type: {kind}")
        outcome = actions[kind](e)
        changed = kind in {"status", "execution", "fee"} and not outcome.startswith(
            ("DUPLICATE", "IGNORED"))
        if changed or outcome == "INTENT_RESERVED":
            self.last_evidence = at
        return outcome

    def report(self):
        positions, sellable, cash, reserve, reserved_qty, orders, issues = self.book()
        unresolved = [k for k, o in self.orders.items() if o.state in {"UNKNOWN", "AWAITING_ACK"}]
        reconciliation = self.reconciliation
        if reconciliation and moment(reconciliation["through"]) < self.last_evidence:
            reconciliation = dict(reconciliation, status="STALE")
        return {
            "schema": 1, "mode": "offline", "account": self.account, "market": self.market,
            "currency": self.currency, "session": self.session.isoformat(),
            "cash_basis": "opening_settled_less_buy_gross_and_known_fees_no_sale_credit",
            "settled_cash_after_known_costs": amount(cash), "reserved_cash": amount(reserve),
            "available_cash": amount(cash - reserve),
            "daily_committed_notional": amount(self.committed), "positions": dict(+positions) |
            {k: v for k, v in positions.items() if v < 0},
            "sellable_before_reservation": dict(sellable),
            "sellable_available": {k: sellable[k] - reserved_qty[k]
                                   for k in sellable.keys() | reserved_qty.keys()},
            "connected": self.connected, "risk_interlock": (
                self.needs_reconcile or not self.connected or bool(issues) or bool(unresolved)),
            "unknown_orders": sorted(unresolved), "orders": orders,
            "active_execution_ids": sorted(self.active.values()),
            "executions": {eid: {"order_id": f.order, "family": f.family, "revision": f.revision,
                                 "qty": f.size, "price": amount(f.price),
                                 "active": self.active[f.family] == eid}
                           for eid, f in self.fills.items()},
            "fees": {eid: {"currency": f.currency, "amount": amount(f.value)}
                     for eid, f in self.fees.items()},
            "issues": sorted(issues),
            "reconciliation": reconciliation, "audit": self.audit,
        }


def replay(source):
    with localcontext() as context:
        context.prec = 50
        return _replay(source)


def _replay(source):
    journal = Journal(source)
    for i, event in enumerate(source["events"], 1):
        try:
            outcome = journal.apply(event)
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"event {i}: {exc}") from exc
        record = outcome if isinstance(outcome, dict) else {"result": outcome}
        journal.audit.append({"event": i, "at": event["at"], "type": event["type"],
                              **{k: event[k] for k in ("order_id", "execution_id", "symbol") if k in event},
                              **record})
    return journal.report()


def add_parser(commands):
    oms = commands.add_parser("oms", help="离线订单管理、风控和对账")
    verbs = oms.add_subparsers(dest="oms_cmd", required=True)
    parser = verbs.add_parser("replay", help="重放本地 JSON 事件，不联网或修改账本")
    parser.add_argument("journal", type=Path)
    parser.add_argument("--require-matched", action="store_true", help="最终对账未匹配时返回退出码 2")


def main(args):
    with args.journal.open("rb") as f:
        raw = f.read(16 * 1024 * 1024 + 1)
    need(len(raw) <= 16 * 1024 * 1024, "OMS journal exceeds 16 MiB")
    report = replay(json.loads(raw.decode("utf-8"), object_pairs_hook=json_object))
    report["journal_sha256"] = hashlib.sha256(raw).hexdigest()
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    if args.require_matched and ((report["reconciliation"] or {}).get("status") != "MATCHED"
                                 or report["risk_interlock"]):
        return 2
    return 0
