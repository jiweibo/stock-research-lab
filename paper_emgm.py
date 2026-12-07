"""Offline East Money GoldMiner paper observations (not a broker session)."""
from decimal import Decimal
import re
import struct
from zoneinfo import ZoneInfo

import oms


SOURCE = "emgm-sdk-normalized"
CHANNELS = ("orders", "executions", "fees", "positions", "sellable", "cash")
ORDER_STATUS = {1: "SUBMITTED", 2: "PARTIALLY_FILLED", 3: "FILLED", 5: "CANCELED", 8: "REJECTED"}
SELLABLE_BASIS = "settlement_sellable_before_reservation"


def cn_symbol(value):
    oms.need(isinstance(value, str) and re.fullmatch(r"(?:SHSE|SZSE)\.[0-9]{6}", value),
             "expected an SHSE/SZSE symbol")
    exchange, code = value.split(".")
    # Narrow v1 to ordinary A-share code families, not ETFs or other securities.
    oms.need(code.startswith(("60", "688") if exchange == "SHSE" else ("00", "30")),
             "unsupported A-share symbol")
    return f"CN:{code}"


def compare(journal, capture):
    book = oms.replay(journal)
    oms.fields(capture, ("schema", "source", "environment", "account_alias", "market", "session",
                         "as_of", "coverage", "order_links", "orders", "executions", "fees",
                         "positions", "sellable", "cash", "link_gap"), ("sdk_export_sha256",))
    oms.need(type(capture["schema"]) is int and capture["schema"] == 1, "unsupported capture schema")
    oms.need(capture["source"] == SOURCE, "unsupported EMGM source")
    oms.need(capture["environment"] in ("synthetic", "paper"), "only synthetic or paper input")
    oms.need(book["market"] == capture["market"] == "CN", "EMGM supports A-share (CN) journals only")
    oms.need(oms.ident(capture["account_alias"]) == book["account"]
             and capture["session"] == book["session"], "capture account alias or session mismatch")
    oms.need(type(capture["link_gap"]) is bool, "link_gap must be a boolean")
    zone = ZoneInfo("Asia/Shanghai")
    as_of = oms.moment(capture["as_of"])
    oms.need(as_of.astimezone(zone).date().isoformat() == book["session"], "wrong Shanghai session date")
    opening = oms.moment(journal["opening"]["as_of"])
    latest = oms.moment(journal["events"][-1]["at"]) if journal["events"] else opening
    incomplete = False
    findings = []

    def add(code, key=None, *, uncertain=False):
        nonlocal incomplete
        incomplete |= uncertain
        findings.append({"code": code} if key is None else {"code": code, "key": key})

    if capture["link_gap"]:
        add("LINK_GAP_UNRESOLVED", uncertain=True)
    coverage = capture["coverage"]
    oms.fields(coverage, CHANNELS)
    sdk_hash = capture.get("sdk_export_sha256")
    if "sdk_export_sha256" in capture:
        oms.need(isinstance(sdk_hash, str) and re.fullmatch(r"[a-f0-9]{64}", sdk_hash),
                 "invalid SDK export SHA-256")
        oms.need(all(isinstance(c, dict) and c.get("state") != "complete" for c in coverage.values()),
                 "SDK export cannot assert complete coverage")
    for channel, item in coverage.items():
        oms.fields(item, ("state", "since", "through"))
        state = item["state"]
        oms.need(state in ("complete", "partial", "unavailable"), "invalid coverage state")
        since, through = None, None
        if state == "unavailable":
            oms.need(item["since"] is item["through"] is None, "unavailable coverage has no interval")
        else:
            since, through = oms.moment(item["since"]), oms.moment(item["through"])
            oms.need(since <= through <= as_of
                     and since.astimezone(zone).date().isoformat() == book["session"],
                     "invalid coverage window")
        needs_history = channel in ("orders", "executions", "fees")
        if (state != "complete" or through != as_of or as_of < latest
                or (needs_history and (since is None or since > opening))):
            add("COVERAGE_INCOMPLETE", channel, uncertain=True)

    links = capture["order_links"]
    oms.need(isinstance(links, dict), "order_links must be an object")
    inverse = {}
    for local, remote in links.items():
        local, remote = oms.ident(local), oms.ident(remote)
        oms.need(remote not in inverse, "order_links must be one-to-one")
        inverse[remote] = local
        if local not in book["orders"]:
            add("LINK_WITHOUT_LOCAL_ORDER", local)
    for local in sorted(book["orders"].keys() - links.keys()):
        add("UNLINKED_LOCAL_ORDER", local, uncertain=True)
    for local in book["unknown_orders"]:
        add("LOCAL_ORDER_OUTCOME_UNKNOWN", local, uncertain=True)
    for issue in book["issues"]:
        add("LOCAL_OMS_ISSUE", issue)

    def normalize_rows(bucket, convert):
        rows = capture[bucket]
        oms.need(isinstance(rows, list), "observations must be an array")
        out, blocked = {}, set()
        for i, row in enumerate(rows, 1):
            item = convert(row, str(i))
            if item is None:
                continue
            key, normalized = item
            if out.setdefault(key, normalized) != normalized:
                blocked.add(key)
        for key in blocked:
            add("CONFLICTING_" + bucket.upper().removesuffix("S") + "_ROWS", key, uncertain=True)
            del out[key]
        return out, blocked

    def broker_side(value):
        oms.need(type(value) is int and value in (1, 2), "unsupported order side")
        return "BUY" if value == 1 else "SELL"

    def order(row, index):
        oms.fields(row, ("order_id", "symbol", "side", "order_type", "status", "volume", "filled_volume", "price"))
        if row["order_id"] == "":
            add("MISSING_COUNTER_ORDER_ID", index, uncertain=True)
            return None
        key = oms.ident(row["order_id"])
        if type(row["status"]) is not int or row["status"] not in ORDER_STATUS:
            add("UNSUPPORTED_OR_PENDING_ORDER_STATUS", key, uncertain=True)
            return None
        if type(row["order_type"]) is not int or row["order_type"] != 1:
            add("UNSUPPORTED_ORDER_TYPE", key, uncertain=True)
            return None
        size, filled = oms.qty(row["volume"], 1), oms.qty(row["filled_volume"])
        oms.need(filled <= size, "cumulative fill exceeds order quantity")
        return key, (cn_symbol(row["symbol"]), broker_side(row["side"]), size, filled,
                     oms.money(row["price"], True), ORDER_STATUS[row["status"]])

    def execution(row, index):
        oms.fields(row, ("order_id", "exec_id", "symbol", "side", "exec_type", "volume", "price"))
        # A cancel rejection is evidence of a rejected cancel, not of a fill or terminal cancellation.
        if type(row["exec_type"]) is int and row["exec_type"] == 19:
            add("CANCEL_REJECTION_NEEDS_REVIEW", index, uncertain=True)
            return None
        if type(row["exec_type"]) is not int or row["exec_type"] != 15:
            add("UNSUPPORTED_EXECUTION_REPORT", index, uncertain=True)
            return None
        if "" in (row["order_id"], row["exec_id"]):
            add("MISSING_EXECUTION_IDENTITY", index, uncertain=True)
            return None
        key, ref = oms.ident(row["exec_id"]), oms.ident(row["order_id"])
        return key, (ref, cn_symbol(row["symbol"]), broker_side(row["side"]),
                     oms.qty(row["volume"], 1), oms.money(row["price"], True))

    def fee(row, index):
        oms.fields(row, ("exec_id", "currency", "amount"))
        if row["exec_id"] == "":
            add("MISSING_FEE_EXECUTION_ID", index, uncertain=True)
            return None
        key, ccy = oms.ident(row["exec_id"]), oms.ident(row["currency"])
        if ccy != "CNY":
            add("FEE_CURRENCY_MISMATCH", key)
        return key, (ccy, oms.money(row["amount"]))

    def difference(kind, expected, actual, blocked):
        for key in sorted((expected.keys() | actual.keys()) - blocked):
            if key not in expected:
                add("UNEXPECTED_" + kind, key)
            elif key not in actual:
                add("MISSING_" + kind, key)
            elif expected[key] != actual[key]:
                add(kind + "_MISMATCH", key)

    actual_orders, blocked = normalize_rows("orders", order)
    intents = {e["order_id"]: e for e in journal["events"] if e["type"] == "intent"}
    expected_orders = {
        links[k]: (v["symbol"], v["side"], v["ordered_qty"], v["filled_qty"],
                   oms.money(intents[k]["limit"], True), v["status"])
        for k, v in book["orders"].items() if k in links
    }
    difference("ORDER", expected_orders, actual_orders, blocked)

    actual_execs, blocked = normalize_rows("executions", execution)
    expected_execs, expected_fees = {}, {}
    for key in book["active_execution_ids"]:
        row = book["executions"][key]
        broker_order = book["orders"][row["order_id"]]
        expected_execs[key] = (links.get(row["order_id"]), broker_order["symbol"], broker_order["side"],
                               row["qty"], oms.money(row["price"], True))
        if key not in book["fees"]:
            add("MISSING_LOCAL_FEE", key, uncertain=True)
        else:
            local_fee = book["fees"][key]
            expected_fees[key] = (local_fee["currency"], oms.money(local_fee["amount"]))
    for key, (ref, *_) in actual_execs.items():
        if ref not in actual_orders:
            add("EXECUTION_WITHOUT_OBSERVED_ORDER", key, uncertain=True)
    difference("EXECUTION", expected_execs, actual_execs, blocked)
    actual_fees, blocked = normalize_rows("fees", fee)
    for key in sorted(actual_fees.keys() - actual_execs.keys()):
        add("FEE_WITHOUT_OBSERVED_EXECUTION", key, uncertain=True)
    difference("FEE", expected_fees, actual_fees, blocked)

    def position_rows(rows):
        oms.need(isinstance(rows, list), "positions must be an array")
        out = {}
        for row in rows:
            oms.fields(row, ("symbol", "volume"))
            key, n = cn_symbol(row["symbol"]), oms.qty(row["volume"])
            if key in out:
                add("DUPLICATE_POSITION_ROW", key, uncertain=True)
            else:
                out[key] = n
        return {key: n for key, n in out.items() if n}

    observed_positions = None
    if capture["positions"] is None:
        add("POSITIONS_UNPROVEN", uncertain=True)
    else:
        observed_positions = position_rows(capture["positions"])
        if observed_positions != book["positions"]:
            add("POSITIONS_MISMATCH")

    sellable = capture["sellable"]
    if sellable is not None:
        oms.fields(sellable, ("basis", "rows"))
        values = position_rows(sellable["rows"])
    if sellable is None or sellable["basis"] != SELLABLE_BASIS:
        add("SELLABLE_BASIS_UNPROVEN", uncertain=True)
    else:
        if observed_positions is not None and any(n > observed_positions.get(k, 0) for k, n in values.items()):
            add("SELLABLE_EXCEEDS_POSITION")
        if values != {k: n for k, n in book["sellable_before_reservation"].items() if n}:
            add("SELLABLE_MISMATCH")

    cash = capture["cash"]
    if cash is not None:
        oms.fields(cash, ("basis", "currency", "amount"))
        if cash["basis"] == "sdk_available":
            sdk_cash_text(cash["amount"])
        else:
            amount = oms.money(cash["amount"])
        oms.need(cash["currency"] == "CNY", "EMGM cash currency must be CNY")
    if cash is None or cash["basis"] != book["cash_basis"]:
        add("CASH_BASIS_UNPROVEN", uncertain=True)
    elif amount != Decimal(book["settled_cash_after_known_costs"]):
        add("CASH_MISMATCH")

    return {
        "schema": 1, "mode": "offline-comparison", "source": SOURCE, "broker_session_verified": False,
        "declared_capture_environment": capture["environment"], "scope": {"market": "CN", "session": book["session"]},
        "as_of": capture["as_of"], "coverage": coverage, "local_oms_interlock": book["risk_interlock"],
        "status": "INCOMPLETE" if incomplete else ("MISMATCH" if findings else "MATCHED_OFFLINE"),
        "observed_order_count": len(actual_orders), "observed_execution_count": len(actual_execs),
        "findings": sorted(findings, key=lambda d: (d["code"], d.get("key", ""))),
        **({"sdk_export_sha256": sdk_hash} if sdk_hash else {}),
    }


def sdk_cash_text(value):
    """Keep SDK available cash as diagnostic text, never as OMS settled cash."""
    oms.need(type(value) in (str, Decimal, int), "expected SDK cash decimal")
    if isinstance(value, Decimal):
        oms.need(value.is_finite() and -30 <= value.as_tuple().exponent <= 11,
                 "unsupported SDK cash precision")
        value = format(value, "f")
    text = str(value)
    oms.need(re.fullmatch(r"-?(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,30})?", text),
             "invalid SDK available cash")
    return text


def sdk_price_decimal(value):
    """Undo only exact float32 encoding of a unique cent-grid stock price."""
    if type(value) is not Decimal or not value.is_finite() or not 0 < value < 100_000:
        return value
    nearest = value.quantize(Decimal("0.01"))
    rounded32, = struct.unpack("!f", struct.pack("!f", float(nearest)))
    # Below 100,000 the float32 spacing is smaller than a cent. Accept its
    # exact Python/SDK decimal serialization, not an arbitrary tolerance.
    if nearest > 0 and nearest != value and Decimal(str(rounded32)) == value:
        return nearest
    return value


def normalize_sdk_export(raw, digest):
    """Project manually saved, account-scoped SDK results; no SDK import or broker calls."""
    oms.fields(raw, ("schema", "environment", "account_id", "account_alias", "currency",
                     "order_links", "link_gap", "queries"), ("capture_started_at",))
    oms.need(type(raw["schema"]) is int and raw["schema"] == 1, "unsupported SDK export schema")
    oms.need(raw["environment"] in ("synthetic", "paper"), "only synthetic or paper input")
    oms.need(raw["currency"] == "CNY", "SDK export must declare a CNY account")
    account = oms.ident(raw["account_id"])
    alias = oms.ident(raw["account_alias"])
    oms.need(account != alias, "use an account alias, not the raw account ID")
    oms.need(type(raw["link_gap"]) is bool, "link_gap must be a boolean")
    queries = raw["queries"]
    oms.fields(queries, (), ("orders", "executions", "positions", "cash"))
    oms.need(bool(queries), "at least one SDK query observation is required")
    coverage = {c: {"state": "unavailable", "since": None, "through": None} for c in CHANNELS}
    times = []

    def decimal_text(value):
        oms.need(type(value) in (int, Decimal, str), "expected losslessly decoded SDK numeric value")
        if isinstance(value, Decimal):
            oms.need(value.is_finite() and -6 <= value.as_tuple().exponent <= 11,
                     "unsupported SDK money precision")
            text = format(value, "f")
        else:
            text = str(value)
        oms.money(text)
        return text

    def select(row, names):
        oms.need(isinstance(row, dict) and row.keys() >= set(names), "missing documented SDK row field")
        return {k: row[k] for k in names}

    result = {c: [] if c in ("orders", "executions", "fees") else None for c in CHANNELS}
    for name, entry in queries.items():
        oms.fields(entry, ("received_at", "data"))
        at = entry["received_at"]
        times.append(oms.moment(at))
        coverage[name] = {"state": "partial", "since": at, "through": at}
        data = [entry["data"]] if name == "cash" else entry["data"]
        oms.need(isinstance(data, list), "SDK query data must be an array except cash")
        for row in data:
            oms.need(isinstance(row, dict) and row.get("account_id") == account,
                     "SDK observation has missing or different account identity")
            if name == "orders":
                item = select(row, ("order_id", "symbol", "side", "order_type", "status",
                                    "volume", "filled_volume", "price"))
                cn_symbol(item["symbol"])
                item["price"] = decimal_text(sdk_price_decimal(item["price"]))
                result[name].append(item)
            elif name == "executions":
                item = select(row, ("order_id", "exec_id", "symbol", "side", "exec_type", "volume", "price"))
                cn_symbol(item["symbol"])
                item["price"] = decimal_text(sdk_price_decimal(item["price"]))
                result[name].append(item)
            elif name == "positions":
                if result[name] is None:
                    result[name] = []
                oms.need(type(row.get("side")) is int and row["side"] == 1, "only long stock positions supported")
                result[name].append(select(row, ("symbol", "volume")))
            else:
                item = select(row, ("available",))
                result[name] = {"basis": "sdk_available", "currency": "CNY",
                                "amount": sdk_cash_text(item["available"])}
        if name == "positions" and not data:
            result[name] = []

    zone = ZoneInfo("Asia/Shanghai")
    dates = {at.astimezone(zone).date() for at in times}
    oms.need(len(dates) == 1, "SDK observations span more than one Shanghai date")
    if "capture_started_at" in raw:
        started = oms.moment(raw["capture_started_at"])
        oms.need(started <= min(times) and started.astimezone(zone).date() in dates,
                 "capture start precedes an incompatible observation window")
    return {
        "schema": 1, "source": SOURCE, "environment": raw["environment"], "account_alias": alias,
        "market": "CN", "session": dates.pop().isoformat(), "as_of": max(times).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "coverage": coverage, "order_links": raw["order_links"], "link_gap": raw["link_gap"],
        "sdk_export_sha256": digest, **result,
    }
