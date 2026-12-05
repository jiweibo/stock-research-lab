"""Redacted preflight for terminal captures and an optional manual UI witness."""
from collections import Counter
from decimal import Decimal
import json
from zoneinfo import ZoneInfo

import oms
from paper_emgm import ORDER_STATUS, cn_symbol, normalize_sdk_export
from paper_observe import read_input


QUERIES = ("orders", "executions", "positions", "cash")


def check(raw, witness=None):
    zone = ZoneInfo("Asia/Shanghai")
    oms.fields(raw, ("schema", "environment", "account_id", "account_alias", "currency",
                     "order_links", "link_gap", "queries"), ("capture_started_at",))
    # Validate invariants even if all SDK channels are absent. The normalized
    # snapshot is deliberately not promoted by this evidence-shape check.
    oms.need(type(raw["schema"]) is int and raw["schema"] == 1, "invalid schema")
    oms.need(raw["environment"] in ("paper", "synthetic") and raw["currency"] == "CNY",
             "invalid scope")
    account, alias = oms.ident(raw["account_id"]), oms.ident(raw["account_alias"])
    oms.need(account != alias and type(raw["link_gap"]) is bool, "invalid scope")
    links = raw["order_links"]
    oms.need(isinstance(links, dict), "invalid order links")
    for k, v in links.items():
        oms.ident(k)
        oms.ident(v)
    oms.need(len(set(links.values())) == len(links), "non-unique order links")
    oms.fields(raw["queries"], (), QUERIES)
    start = oms.moment(raw["capture_started_at"]) if "capture_started_at" in raw else None
    channels, samples, moments = {}, {}, {}
    findings = set()

    for name in QUERIES:
        if name not in raw["queries"]:
            channels[name] = {"state": "NOT_CAPTURED", "row_count": None}
            continue
        entry = raw["queries"][name]
        scope = dict(raw, queries={name: entry})
        # In-memory projection reuses the actual importer; its digest is unused.
        try:
            normalized = normalize_sdk_export(scope, "0" * 64)
        except (ValueError, TypeError, KeyError, OverflowError):
            channels[name] = {"state": "UNUSABLE", "row_count": None}
            findings.add("CHANNEL_SCHEMA_OR_ACCOUNT_UNUSABLE")
            continue
        moments[name] = oms.moment(entry["received_at"])
        rows = normalized[name] if name != "cash" else [normalized[name]]
        samples[name] = rows
        channels[name] = {"state": "ROWS_CAPTURED" if rows else "EMPTY_QUERY_NOT_PROOF_OF_ABSENCE",
                          "row_count": len(rows)}

    timing = "START_NOT_RECORDED"
    if moments:
        ordered = list(moments.values())
        mixed_date = len({m.astimezone(zone).date() for m in ordered}) != 1
        if mixed_date or ordered != sorted(ordered) or (start is not None and
                (start > ordered[0] or start.astimezone(zone).date() != ordered[0].astimezone(zone).date())):
            timing = "INVALID_CAPTURE_WINDOW"
            findings.add(timing)
        elif start is not None and not mixed_date:
            timing = "START_AND_RECEIPTS_RECORDED"
    if raw["link_gap"]:
        findings.add("LINK_GAP_UNRESOLVED")

    def index(name, key):
        indexed, ambiguous, unusable = {}, set(), set()
        for row in samples.get(name, []):
            identity = None
            try:
                identity = oms.ident(row[key])
                cn_symbol(row["symbol"])
                oms.need(type(row["side"]) is int and row["side"] in (1, 2), "unsupported side")
                size = oms.qty(row["volume"], 1)
                price = oms.money(row["price"], True)
                if name == "orders":
                    oms.need(type(row["order_type"]) is int and row["order_type"] == 1
                             and type(row["status"]) is int and row["status"] in ORDER_STATUS
                             and oms.qty(row["filled_volume"]) <= size, "unsupported order shape")
                else:
                    oms.need(type(row["exec_type"]) is int and row["exec_type"] == 15,
                             "non-fill execution report")
                    oms.ident(row["order_id"])
            except (KeyError, TypeError, ValueError):
                findings.add("ORDER_ROW_NOT_COMPARABLE" if name == "orders" else "EXECUTION_ROW_NOT_COMPARABLE")
                if identity is not None:
                    unusable.add(identity)
                continue
            normalized_row = dict(row, price=price)
            if indexed.setdefault(identity, normalized_row) != normalized_row:
                ambiguous.add(identity)
        ambiguous.update(indexed.keys() & unusable)
        for identity in ambiguous:
            del indexed[identity]
        if ambiguous:
            findings.add("CONFLICTING_ORDER_ROWS" if name == "orders" else "CONFLICTING_EXECUTION_ROWS")
        return indexed, ambiguous

    orders, order_conflicts = index("orders", "order_id")
    fills, exec_conflicts = index("executions", "exec_id")
    linked = 0
    linked_quantities = Counter()
    for row in fills.values():
        parent = orders.get(row["order_id"])
        if parent is None:
            findings.add("EXECUTION_WITHOUT_COMPARABLE_ORDER")
        elif (row["symbol"], row["side"]) != (parent["symbol"], parent["side"]):
            findings.add("EXECUTION_ORDER_IDENTITY_DIFFERS")
        else:
            linked += 1
            linked_quantities[row["order_id"]] += row["volume"]
    if any(row["filled_volume"] != linked_quantities[oid] for oid, row in orders.items()):
        findings.add("CUMULATIVE_FILL_DIFFERS_FROM_CAPTURED_FILLS")
    if not linked:
        findings.add("NO_LINKED_ORDER_FILL_SAMPLE")
    if any(c["state"] in ("NOT_CAPTURED", "UNUSABLE") for c in channels.values()):
        findings.add("QUERY_SET_NOT_READY")
    positions = samples.get("positions", [])
    try:
        symbols = [cn_symbol(row["symbol"]) for row in positions]
        for row in positions:
            oms.qty(row["volume"])
        oms.need(len(symbols) == len(set(symbols)), "duplicate positions")
    except ValueError:
        findings.add("POSITION_ROWS_NOT_COMPARABLE")
    readiness = "READY_FOR_OFFLINE_REVIEW" if not findings else "INCOMPLETE"

    witness_result = "NOT_PROVIDED"
    if witness is not None:
        oms.fields(witness, ("schema", "source", "account_alias", "observed_at", "order_id",
                             "symbol", "status", "filled_volume", "exec_ids"))
        oms.need(type(witness["schema"]) is int and witness["schema"] == 1
                 and witness["source"] == "terminal-ui", "invalid witness source")
        alias_expected = oms.ident(witness["account_alias"])
        observed_at = oms.moment(witness["observed_at"])
        oid, symbol = oms.ident(witness["order_id"]), cn_symbol(witness["symbol"])
        status = witness["status"]
        oms.need(isinstance(status, str) and status in ORDER_STATUS.values(), "unsupported witness status")
        filled = oms.qty(witness["filled_volume"])
        ids = witness["exec_ids"]
        oms.need(isinstance(ids, list), "invalid witness exec IDs")
        ids = {oms.ident(i) for i in ids}
        if alias_expected != alias:
            witness_result = "SCOPE_DOES_NOT_MATCH"
        elif (timing != "START_AND_RECEIPTS_RECORDED" or raw["link_gap"]
              or observed_at.astimezone(zone).date() != start.astimezone(zone).date()
              or observed_at >= start):
            witness_result = "TIMING_UNPROVEN"
        elif "orders" not in samples:
            witness_result = "ORDERS_NOT_USABLE"
        elif oid in order_conflicts or ids & exec_conflicts:
            witness_result = "CONFLICTING_SAMPLE"
        elif oid not in orders:
            witness_result = ("ORDER_NOT_COMPARABLE" if any(r["order_id"] == oid for r in samples["orders"])
                              else "ORDER_NOT_SEEN_IN_CAPTURE")
        else:
            row = orders[oid]
            if (cn_symbol(row["symbol"]), ORDER_STATUS[row["status"]], row["filled_volume"]) != (symbol, status, filled):
                witness_result = "ORDER_DETAILS_DIFFER"
            elif ids and "executions" not in samples:
                witness_result = "EXECUTIONS_NOT_USABLE"
            elif any(i not in fills for i in ids):
                witness_result = "EXECUTION_NOT_SEEN_OR_NOT_COMPARABLE"
            elif any((fills[i]["order_id"], fills[i]["symbol"], fills[i]["side"])
                     != (oid, row["symbol"], row["side"]) for i in ids):
                witness_result = "EXECUTION_LINK_DIFFERS"
            elif sum(fills[i]["volume"] for i in ids) > filled or (filled == 0 and linked_quantities[oid]):
                witness_result = "CAPTURED_FILLS_CONTRADICT_ORDER"
            else:
                witness_result = "ORDER_AND_REQUESTED_FILLS_SEEN" if ids else "ORDER_SEEN_ONLY"

    return {
        "schema": 1, "mode": "redacted-emgm-preflight", "declared_environment": raw["environment"],
        "broker_session_verified": False, "complete_reconciliation": False,
        "readiness": readiness, "timing": timing, "queries": channels,
        "comparable_order_count": len(orders), "linked_execution_count": linked,
        "manual_witness": witness_result,
        "unproven": ["confirmed_fees", "comparable_cash_basis", "t_plus_one_sellable", "broker_history_coverage"],
        "findings": sorted(findings),
    }


def main(args):
    try:
        raw, _ = read_input(args.sdk_export, parse_float=Decimal)
        witness = read_input(args.witness)[0] if args.witness is not None else None
        report = check(raw, witness)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        # Do not echo arbitrary JSON keys, IDs or even file paths on stderr.
        print(json.dumps({"schema": 1, "mode": "redacted-emgm-preflight", "error": "INVALID_LOCAL_INPUT"}))
        return 1
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    seen = report["manual_witness"] in ("ORDER_SEEN_ONLY", "ORDER_AND_REQUESTED_FILLS_SEEN")
    if (args.require_ready and report["readiness"] != "READY_FOR_OFFLINE_REVIEW"
            or args.require_witness and not seen):
        return 2
    return 0
