"""Reconcile a normalized IBKR paper capture without loading an SDK or contacting TWS."""
import hashlib
import json
import re
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import oms
import paper_revisions


SOURCE = "ibkr-tws-normalized"
CASH_BASIS = "opening_settled_less_buy_gross_and_known_fees_no_sale_credit"
CHANNELS = ("open_orders", "completed_orders", "executions", "fees", "account")
OPEN_STATUS = {"Submitted": "SUBMITTED", "PendingCancel": "PENDING_CANCEL"}
COMPLETED_STATUS = {"Filled": "FILLED", "Cancelled": "CANCELED", "ApiCancelled": "CANCELED"}
MISSING = object()


def perm_id(value):
    oms.need(isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value)
             and int(value) <= 2**63 - 1, "perm_id must be a positive int64 encoded as a string")
    return value


def unique_rows(rows, field, key):
    """Deduplicate identical normalized callbacks, identify conflicting repeated records."""
    oms.need(isinstance(rows, list), "capture rows must be an array")
    result, conflicts = {}, set()
    for row in rows:
        oms.need(isinstance(row, dict) and field in row, f"capture row needs {field}")
        key_ = key(row[field])
        if key_ in result and result[key_] != row:
            conflicts.add(key_)
        result.setdefault(key_, row)
    return result, conflicts


def positions(data, market):
    oms.need(isinstance(data, dict), "positions must be an object")
    out = {}
    pattern = oms.VENUES[market][2]
    for symbol, n in data.items():
        oms.need(isinstance(symbol, str) and re.fullmatch(pattern, symbol), "invalid market symbol")
        n = oms.qty(n)
        if n:
            out[symbol] = n
    return out


def compare(journal, capture):
    # Replaying local evidence never appends capture data or changes OMS state.
    book = oms.replay(journal)
    oms.fields(capture, ("schema", "source", "environment", "account_alias", "market", "session",
                         "as_of", "coverage", "order_links", "open_orders", "completed_orders",
                         "executions", "fees", "account_snapshot"))
    oms.need(type(capture["schema"]) is int and capture["schema"] == 1, "unsupported capture schema")
    oms.need(capture["source"] == SOURCE, "unsupported source")
    oms.need(capture["environment"] in ("synthetic", "paper"), "only synthetic or paper capture is supported")
    oms.need(book["market"] == capture["market"] == "US", "IBKR v0.13 currently supports US stock journals only")
    alias = oms.ident(capture["account_alias"])
    oms.need(alias == book["account"] and capture["session"] == book["session"],
             "capture account alias or session does not match local journal")
    as_of = oms.moment(capture["as_of"])
    oms.need(as_of.astimezone(ZoneInfo("America/New_York")).date().isoformat() == book["session"],
             "capture as_of must belong to the same New York session date")
    opening = oms.moment(journal["opening"]["as_of"])
    latest = oms.moment(journal["events"][-1]["at"]) if journal["events"] else opening
    findings = []
    incomplete = False

    def add(code, key=None, fields=()):
        item = {"code": code}
        if key is not None:
            item["key"] = key
        if fields:
            item["fields"] = sorted(fields)
        findings.append(item)

    def difference(code, key, expected, actual):
        if expected is MISSING:
            add("UNEXPECTED_" + code, key)
        elif actual is MISSING:
            add("MISSING_" + code, key)
        else:
            changed = [k for k in expected.keys() | actual.keys() if expected.get(k) != actual.get(k)]
            if changed:
                add(code + "_MISMATCH", key, changed)

    coverage = capture["coverage"]
    oms.fields(coverage, CHANNELS)
    for channel in CHANNELS:
        item = coverage[channel]
        oms.fields(item, ("state", "since", "through"))
        oms.need(item["state"] in ("complete", "partial", "unavailable"), "invalid coverage state")
        since = oms.moment(item["since"]) if item["since"] is not None else None
        through = oms.moment(item["through"]) if item["through"] is not None else None
        oms.need((since is None and through is None)
                 or (since is not None and through is not None and since <= through <= as_of),
                 f"invalid coverage interval for {channel}")
        if item["state"] != "complete" or through != as_of or as_of < latest or (
                channel != "account" and (since is None or since > opening)):
            incomplete = True
            add("COVERAGE_INCOMPLETE", channel)

    links = capture["order_links"]
    oms.need(isinstance(links, dict), "order_links must be an object")
    inverse = {}
    for local, value in links.items():
        local, value = oms.ident(local), perm_id(value)
        oms.need(value not in inverse, "order_links must be one-to-one")
        inverse[value] = local
        if local not in book["orders"]:
            add("LINK_WITHOUT_LOCAL_ORDER", local)
    for local in sorted(book["orders"].keys() - links.keys()):
        add("UNLINKED_LOCAL_ORDER", local)

    actual_orders = {}
    for bucket, statuses in (("open_orders", OPEN_STATUS), ("completed_orders", COMPLETED_STATUS)):
        rows, conflicts = unique_rows(capture[bucket], "perm_id", perm_id)
        for key in sorted(conflicts):
            add("CONFLICTING_ORDER_ROWS", key)
        for key, row in rows.items():
            oms.fields(row, ("perm_id", "symbol", "side", "qty", "limit", "filled_qty", "status"))
            if key in actual_orders:
                add("ORDER_IN_OPEN_AND_COMPLETED", key)
                continue
            n, filled = oms.qty(row["qty"], 1), oms.qty(row["filled_qty"])
            oms.need(filled <= n, "captured cumulative fill exceeds order quantity")
            state = oms.ident(row["status"])
            if state not in statuses:
                add("UNSUPPORTED_OR_UNCERTAIN_STATUS", key)
            actual_orders[key] = {"symbol": symbol(row["symbol"]), "side": side(row["side"]),
                                  "qty": n, "limit": oms.money(row["limit"], True),
                                  "filled_qty": filled, "status": statuses.get(state, "UNSUPPORTED")}
    intents = {event["order_id"]: event for event in journal["events"] if event["type"] == "intent"}
    expected_orders = {}
    for local, row in book["orders"].items():
        if row["status"] in ("UNKNOWN", "AWAITING_ACK"):
            add("LOCAL_ORDER_OUTCOME_UNKNOWN", local)
        if local not in links:
            continue
        expected_orders[links[local]] = {
            "symbol": row["symbol"], "side": row["side"], "qty": row["ordered_qty"],
            "limit": oms.money(intents[local]["limit"], True), "filled_qty": row["filled_qty"],
            "status": "SUBMITTED" if row["status"] == "PARTIALLY_FILLED" else row["status"],
        }
    for key in sorted(expected_orders.keys() | actual_orders.keys()):
        difference("ORDER", key, expected_orders.get(key, MISSING), actual_orders.get(key, MISSING))

    # Validate every supplied version, including archived and duplicate rows.
    rows = capture["executions"]
    oms.need(isinstance(rows, list), "capture rows must be an array")
    validated = []
    for row in rows:
        oms.fields(row, ("exec_id", "perm_id", "symbol", "side", "qty", "price"))
        validated.append({"exec_id": oms.ident(row["exec_id"]), "perm_id": perm_id(row["perm_id"]),
                          "symbol": symbol(row["symbol"]), "side": side(row["side"]),
                          "qty": oms.qty(row["qty"], 1), "price": oms.money(row["price"], True)})
    active, revisions, revision_findings = paper_revisions.project(validated)
    unresolved = set(revisions["unresolved_ids"])
    if revision_findings:
        incomplete = True
        for code, key in revision_findings:
            add(code, key)
    actual_fills = {key: {k: v for k, v in row.items() if k != "exec_id"} for key, row in active.items()}
    for key, row in actual_fills.items():
        if row["perm_id"] not in actual_orders:
            add("EXECUTION_WITHOUT_OBSERVED_ORDER", key)
    expected_fills = {}
    for key in book["active_execution_ids"]:
        row = book["executions"][key]
        ref = row["order_id"]
        order = book["orders"][ref]
        expected_fills[key] = {"perm_id": links.get(ref), "symbol": order["symbol"], "side": order["side"],
                               "qty": row["qty"], "price": oms.money(row["price"], True)}
    for key in sorted((expected_fills.keys() | actual_fills.keys()) - unresolved):
        difference("EXECUTION", key, expected_fills.get(key, MISSING), actual_fills.get(key, MISSING))

    observed_fees = {}
    rows, conflicts = unique_rows(capture["fees"], "exec_id", oms.ident)
    for key in sorted(conflicts):
        add("CONFLICTING_FEE_ROWS", key)
    for key, row in rows.items():
        oms.fields(row, ("exec_id", "currency", "amount"))
        ccy = oms.ident(row["currency"])
        fee = {"currency": ccy, "amount": oms.money(row["amount"])}
        if key in revisions["superseded_by"] or key in unresolved:
            continue
        if ccy != book["currency"]:
            add("FEE_CURRENCY_MISMATCH", key)
        observed_fees[key] = fee
        if key not in actual_fills:
            add("FEE_WITHOUT_OBSERVED_EXECUTION", key)
    for key in sorted((expected_fills.keys() | observed_fees.keys()) - unresolved):
        local = book["fees"].get(key)
        if key in expected_fills and local is None:
            add("MISSING_LOCAL_FEE", key)
            if key not in observed_fees:
                add("MISSING_FEE", key)
            continue
        expected = {"currency": local["currency"], "amount": oms.money(local["amount"])} if (
            local is not None and key in expected_fills) else MISSING
        difference("FEE", key, expected, observed_fees.get(key, MISSING))

    snapshot = capture["account_snapshot"]
    if snapshot is None:
        incomplete = True
        add("MISSING_ACCOUNT_SNAPSHOT")
    else:
        oms.fields(snapshot, ("as_of", "cash_basis", "settled_cash", "positions", "sellable"))
        if oms.moment(snapshot["as_of"]) != as_of:
            incomplete = True
            add("ACCOUNT_SNAPSHOT_TIME_MISMATCH")
        a = positions(snapshot["positions"], "US")
        s = positions(snapshot["sellable"], "US")
        oms.need(all(n <= a.get(k, 0) for k, n in s.items()), "captured sellable exceeds position")
        if a != book["positions"]:
            add("POSITIONS_MISMATCH")
        if s != {k: v for k, v in book["sellable_before_reservation"].items() if v != 0}:
            add("SELLABLE_MISMATCH")
        if snapshot["cash_basis"] != CASH_BASIS:
            incomplete = True
            add("CASH_BASIS_UNSUPPORTED")
        elif oms.money(snapshot["settled_cash"]) != Decimal(book["settled_cash_after_known_costs"]):
            add("CASH_MISMATCH")

    for issue in book["issues"]:
        add("LOCAL_OMS_ISSUE", issue)
    # A paper comparison is not an authoritative event to release the v0.12 interlock.
    findings = sorted(findings, key=lambda a: (a["code"], a.get("key", "")))
    return {
        "schema": 1, "mode": "offline-comparison", "source": SOURCE,
        "declared_capture_environment": capture["environment"], "broker_session_verified": False,
        "local_oms_interlock": book["risk_interlock"],
        "scope": {"market": "US", "session": book["session"]},
        "as_of": capture["as_of"],
        "status": "INCOMPLETE" if incomplete else ("MISMATCH" if findings else "MATCHED_OFFLINE"),
        "coverage": coverage,
        "local_order_count": len(book["orders"]), "observed_order_count": len(actual_orders),
        "local_execution_count": len(expected_fills), "observed_execution_count": len(actual_fills),
        "execution_revisions": revisions, "findings": findings,
    }


def symbol(value):
    oms.need(isinstance(value, str) and re.fullmatch(oms.VENUES["US"][2], value), "invalid US symbol")
    return value


def side(value):
    oms.need(value in ("BUY", "SELL"), "side must be BUY or SELL")
    return value


def read_input(path, *, parse_float=None):
    with path.open("rb") as f:
        raw = f.read(16 * 1024 * 1024 + 1)
    oms.need(len(raw) <= 16 * 1024 * 1024, "input exceeds 16 MiB")
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=oms.json_object, parse_float=parse_float)
    return obj, hashlib.sha256(raw).hexdigest()


def add_parser(commands):
    root = commands.add_parser("paper-observe", help="从本地文件只读比对券商模拟账户记录")
    cmds = root.add_subparsers(dest="observe_cmd", required=True)
    tiger = cmds.add_parser("tiger", allow_abbrev=False, help="离线检查老虎模拟采集文件，默认隐藏金额")
    tiger.add_argument("capture", type=Path)
    tiger.add_argument("--show-amounts", action="store_true", help="在本机显示资产和持仓明细")
    for name, help_text in (("ibkr", "比对 IBKR 归一化文件和本地 OMS 日志"),
                            ("emgm", "比对东财掘金仿真归一化文件和 A 股 OMS 日志")):
        p = cmds.add_parser(name, help=help_text)
        p.add_argument("journal", type=Path)
        p.add_argument("capture", type=Path)
        p.add_argument("--require-match", action="store_true", help="未完成离线匹配时返回退出码 2")
    p = cmds.add_parser("emgm-check", help="仅本地检查终端采集证据，输出脱敏验收报告")
    p.add_argument("sdk_export", type=Path)
    p.add_argument("--witness", type=Path, help="可选的本地终端界面参照文件")
    p.add_argument("--require-ready", action="store_true", help="结构和样本不可用时返回退出码 2")
    p.add_argument("--require-witness", action="store_true", help="未看到参照样本时返回退出码 2")


def main(args):
    if args.observe_cmd == "tiger":
        from tiger_paper import review
        return review(args.capture, args.show_amounts)
    if args.observe_cmd == "emgm-check":
        import paper_emgm_check
        return paper_emgm_check.main(args)
    journal, journal_hash = read_input(args.journal)
    capture, capture_hash = read_input(args.capture)
    if args.observe_cmd == "emgm":
        import paper_emgm
        report = paper_emgm.compare(journal, capture)
    else:
        if isinstance(capture, dict) and "format" in capture:
            from paper_collect import unpack
            capture = unpack(capture)
        report = compare(journal, capture)
    report["input_sha256"] = {"journal": journal_hash, "capture": capture_hash}
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    return 2 if args.require_match and report["status"] != "MATCHED_OFFLINE" else 0
