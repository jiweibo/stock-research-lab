"""One-shot paper account observations. Completion markers do not certify coverage."""
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import oms
import paper_revisions
import tiger_observation
from paper_observe import CHANNELS, SOURCE, perm_id, read_input, side, symbol

FORMAT = "stocklab-ibkr-observation-v1"
WIRE = ("open_orders", "completed_orders", "executions", "fees", "summary", "positions", "order_status")
LINK = {"DISCONNECTED", "RESTORED_DATA_LOST", "RESTORED_MARKET_DATA"}

def validate_row(channel, row):
    if channel in ("open_orders", "completed_orders"):
        oms.fields(row, ("perm_id", "symbol", "side", "qty", "limit", "filled_qty", "status"))
        perm_id(row["perm_id"])
        symbol(row["symbol"])
        side(row["side"])
        oms.qty(row["qty"], 1)
        oms.money(row["limit"], True)
        if row["filled_qty"] is not None:
            oms.qty(row["filled_qty"])
        oms.ident(row["status"])
    elif channel == "executions":
        oms.fields(row, ("exec_id", "perm_id", "symbol", "side", "qty", "price"))
        oms.ident(row["exec_id"])
        perm_id(row["perm_id"])
        symbol(row["symbol"])
        side(row["side"])
        oms.qty(row["qty"], 1)
        oms.money(row["price"], True)
    elif channel == "fees":
        oms.fields(row, ("exec_id", "currency", "amount"))
        oms.ident(row["exec_id"])
        oms.ident(row["currency"])
        oms.money(row["amount"])
    elif channel == "order_status":
        oms.fields(row, ("perm_id", "status", "filled_qty"))
        perm_id(row["perm_id"])
        oms.ident(row["status"])
        oms.qty(row["filled_qty"])
    elif channel == "positions":
        oms.fields(row, ("symbol", "qty"))
        symbol(row["symbol"])
        oms.qty(row["qty"])
    else:
        oms.fields(row, ("tag", "currency", "value"))
        oms.need(row["tag"] in ("SettledCash", "TotalCashValue") and row["currency"] == "USD",
                 "unsupported cash observation")
        oms.money(row["value"])


def normalize(tape):
    oms.fields(tape, ("schema", "account_alias", "environment", "started_at", "ended_at", "events",
                      "order_links"))
    oms.need(type(tape["schema"]) is int and tape["schema"] == 1, "unsupported callback schema")
    alias = oms.ident(tape["account_alias"])
    environment = tape["environment"]
    oms.need(environment in ("synthetic", "paper"), "only synthetic and paper tapes are supported")
    start, end = oms.moment(tape["started_at"]), oms.moment(tape["ended_at"])
    try:
        ny = ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError as exc:
        raise ValueError("timezone data unavailable for America/New_York") from exc
    session = start.astimezone(ny).date()
    oms.need(start <= end and session == end.astimezone(ny).date(), "capture must stay within one NY date")
    links = tape["order_links"]
    oms.need(isinstance(links, dict), "order links must be an object")
    values = [perm_id(v) for v in links.values()]
    oms.need(len(set(values)) == len(values), "order links must be one-to-one")
    for key in links:
        oms.ident(key)

    requests, markers, rows = {}, {}, defaultdict(list)
    audit, findings = [], {"NO_ATOMIC_CUTOFF_OR_HISTORY_PROOF"}
    gap = False
    now = start
    oms.need(isinstance(tape["events"], list), "events must be an array")
    for sequence, ev in enumerate(tape["events"], 1):
        oms.fields(ev, ("kind", "at"), ("channel", "request_id", "payload", "code"))
        at = oms.moment(ev["at"])
        oms.need(now <= at <= end, f"out-of-order receipt time at event {sequence}")
        now = at
        kind = oms.ident(ev["kind"])
        base = {"at": ev["at"], "sequence": sequence}
        if kind == "link":
            code = oms.ident(ev.get("code"))
            oms.need(code in LINK, "unknown link event")
            gap = True
            findings.add(code)
            audit.append(dict(base, kind=kind, code=code))
            continue
        if kind == "issue":
            code = oms.ident(ev.get("code"))
            findings.add(code)
            audit.append(dict(base, kind=kind, code=code))
            continue
        channel = oms.ident(ev.get("channel"))
        oms.need(channel in WIRE, f"unknown callback channel {channel}")
        rid = oms.ident(ev.get("request_id"))
        record = dict(base, channel=channel, kind=kind, request_id=rid)
        if kind == "request":
            oms.need(channel not in requests and not gap, "one request per channel per capture")
            requests[channel] = record
        elif kind in ("row", "end"):
            if gap:
                findings.add("POST_GAP_CALLBACK_IGNORED")
                audit.append(dict(record, ignored=True))
                continue
            req = requests.get(channel)
            if req is None or req["request_id"] != rid:
                findings.add("UNSCOPED_CALLBACK_IGNORED")
                audit.append(dict(record, ignored=True))
                continue
            if kind == "end":
                if channel in markers or channel in ("fees", "order_status"):
                    findings.add("UNEXPECTED_END_MARKER")
                else:
                    markers[channel] = record
            else:
                payload = ev.get("payload")
                validate_row(channel, payload)
                record["payload"] = payload
                rows[channel].append(record)
        else:
            raise ValueError(f"unsupported callback event {kind}")
        audit.append(record)

    def payloads(channel):
        return [r["payload"] for r in rows[channel]]

    executions = payloads("executions")
    active, revisions, revision_findings = paper_revisions.project([
        dict(r, price=oms.money(r["price"], True)) for r in executions
    ])
    findings.update(code for code, _ in revision_findings)
    xids = {r["exec_id"] for r in executions}
    scoped_fees = [r for r in payloads("fees") if r.get("exec_id") in xids]
    if len(scoped_fees) != len(rows["fees"]):
        findings.add("FEE_WITHOUT_SCOPED_EXECUTION")
    # Do not expose the identifier of an unscoped commission callback.
    pids = {r["perm_id"] for channel in ("open_orders", "completed_orders", "executions")
            for r in payloads(channel)}

    def scrub(row):
        payload = row.get("payload")
        if payload is not None and (
            (row.get("channel") == "fees" and payload["exec_id"] not in xids)
            or (row.get("channel") == "order_status" and payload["perm_id"] not in pids)
        ):
            return dict(row, payload=None, ignored=True)
        return row

    audit = [scrub(r) for r in audit]
    if active.keys() - {r["exec_id"] for r in scoped_fees}:
        findings.add("FEES_MISSING_FOR_OBSERVED_EXECUTION")

    # Use status only when exact permId and state agree, and all available quantities agree.
    statuses = defaultdict(set)
    for r in payloads("order_status"):
        statuses[(r["perm_id"], r["status"])].add(r["filled_qty"])

    def comparable_orders(channel):
        out = []
        for observation in payloads(channel):
            r = dict(observation)
            counts = statuses[(r["perm_id"], r["status"])].copy()
            if r["filled_qty"] is not None:
                counts.add(r["filled_qty"])
            if len(counts) == 1 and next(iter(counts)) <= r["qty"]:
                r["filled_qty"] = next(iter(counts))
                out.append(r)
            else:
                findings.add("ORDER_CUMULATIVE_FILL_UNPROVEN")
        return out

    if gap:
        findings.add("COVERAGE_INVALIDATED_BY_LINK_GAP")
    if rows["executions"]:
        last_exec = rows["executions"][-1]["sequence"]
        for channel in ("summary", "positions"):
            if not rows[channel] or rows[channel][-1]["sequence"] < last_exec:
                findings.add("ACCOUNT_OBSERVATION_MISSING_OR_OLDER_THAN_EXECUTION")
    findings.add("CASH_AND_SELLABLE_BASIS_UNPROVEN")

    coverage = {}
    for channel in CHANNELS:
        observed = ("summary", "positions") if channel == "account" else (channel,)
        begins = [requests[c]["at"] for c in observed if c in requests]
        times = [entry["at"] for c in observed for entry in rows[c]]
        times += [markers[c]["at"] for c in observed if c in markers]
        # 'through' is just latest observed receipt/marker, never the chosen cutoff.
        coverage[channel] = ({"state": "partial", "since": min(begins), "through": max(times + begins)}
                             if begins else {"state": "unavailable", "since": None, "through": None})
    capture = {
        "schema": 1, "source": SOURCE, "environment": environment,
        "account_alias": alias, "market": "US", "session": session.isoformat(),
        "as_of": tape["ended_at"], "coverage": coverage, "order_links": links,
        "open_orders": comparable_orders("open_orders"),
        "completed_orders": comparable_orders("completed_orders"),
        "executions": executions, "fees": scoped_fees, "account_snapshot": None,
    }
    return {"format": FORMAT, "capture": capture,
            "observation": {"findings": sorted(findings), "gap_seen": gap,
                            "account_snapshot_usable": False,
                            "execution_revisions": revisions, "channel_end_markers": markers, "audit": audit}}


def unpack(bundle):
    """Never elevate an observed bundle to a verified common checkpoint."""
    oms.fields(bundle, ("format", "capture", "observation"), ("input_sha256",))
    oms.need(bundle["format"] == FORMAT, "unsupported observation bundle")
    data = bundle["capture"]
    oms.need(isinstance(data, dict) and isinstance(data.get("coverage"), dict),
             "observation capture requires coverage")
    oms.need(all(isinstance(v, dict) and v.get("state") in ("partial", "unavailable")
                 for v in data["coverage"].values()), "collector cannot assert complete coverage")
    oms.need(data.get("account_snapshot") is None, "collector cannot assert a common account snapshot")
    return data


def add_parser(commands):
    root = commands.add_parser("paper-collect", help="采集或转换券商模拟盘观察记录，不操作订单")
    sub = root.add_subparsers(dest="collect_cmd", required=True)
    tiger_observation.add_parser(sub)
    p = sub.add_parser("replay", help="离线重放模拟/已保存的规范化回调")
    p.add_argument("tape", type=Path)
    emgm = sub.add_parser("emgm-file", help="从本地东财掘金仿真 SDK 查询记录生成观察文件")
    emgm.add_argument("export", type=Path)
    live = sub.add_parser("ibkr", help="显式启用本机 IBKR Paper 只读观察")
    live.add_argument("--port", type=int, choices=(7497, 4002), required=True)
    live.add_argument("--client-id", type=int, required=True)
    live.add_argument("--account-alias", required=True)
    live.add_argument("--order-links", type=Path)
    live.add_argument("--timeout", type=int, default=15)
    live.add_argument("--confirm-paper-read-only", action="store_true")


def main(args):
    if args.collect_cmd == "tiger":
        return tiger_observation.main(args)
    if args.collect_cmd == "replay":
        data, digest = read_input(args.tape)
        report = normalize(data)
        report["input_sha256"] = digest
    elif args.collect_cmd == "emgm-file":
        from paper_emgm import normalize_sdk_export
        data, digest = read_input(args.export, parse_float=Decimal)
        report = normalize_sdk_export(data, digest)
    else:
        from paper_tws import collect_local
        links = read_input(args.order_links)[0] if args.order_links else {}
        report = normalize(collect_local(port=args.port, client_id=args.client_id,
                                         alias=args.account_alias, links=links, timeout=args.timeout,
                                         confirmed=args.confirm_paper_read_only))
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    return 0
