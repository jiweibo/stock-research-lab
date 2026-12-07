"""User-run query-only hook for a dedicated, already bound EMGM paper strategy."""
from collections.abc import Mapping
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from threading import Lock
from zoneinfo import ZoneInfo

import oms
from paper_observe import read_input


FIELDS = {
    "orders": ("account_id", "order_id", "symbol", "side", "order_type", "status",
               "volume", "filled_volume", "price"),
    "executions": ("account_id", "order_id", "exec_id", "symbol", "side", "exec_type", "volume", "price"),
    "positions": ("account_id", "symbol", "side", "volume"),
    "cash": ("account_id", "available"),
}
CONFIRMATION = "single-emgm-paper-account-read-only"
MAX_EXPORT = 16 * 1024 * 1024


def field(obj, key):
    return obj.get(key) if isinstance(obj, Mapping) else getattr(obj, key, None)


def config(settings):
    oms.fields(settings, ("confirmation", "account_id", "account_alias", "output", "order_links"))
    oms.need(settings["confirmation"] == CONFIRMATION, "single paper-account confirmation required")
    account, alias = oms.ident(settings["account_id"]), oms.ident(settings["account_alias"])
    oms.need(account != alias, "account alias cannot be the SDK account ID")
    oms.need(isinstance(settings["output"], str), "expected a private absolute output path")
    output = Path(settings["output"])
    oms.need(output.is_absolute() and output.suffix == ".json", "expected a private absolute JSON output path")
    links = settings["order_links"]
    oms.need(isinstance(links, dict), "order_links must be an object")
    for key, value in links.items():
        oms.ident(key)
        oms.ident(value)
    oms.need(len(set(links.values())) == len(links), "order_links must be one-to-one")
    return account, alias, output


def logged_in(context, expected, *, allow_wait=False):
    # A real-time mode is shared with live trading; this guards against backtest,
    # not against a user binding the wrong account in the terminal.
    mode = field(context, "mode")
    oms.need(type(mode) is int and mode == 1, "terminal strategy is not in real-time mode")
    account = context.account()
    if account is None and allow_wait:
        return False
    account_id = field(account, "id")
    if account_id in (None, "") and allow_wait:
        return False
    oms.need(account_id == expected, "terminal default account did not match the configured paper account")
    state = field(field(account, "status"), "state")
    ready = type(state) is int and state == 3
    oms.need(ready or allow_wait, "configured account stopped reporting a logged-in state")
    return ready


def collect(context, api, settings, *, now=lambda: datetime.now(timezone.utc)):
    """No login, subscriptions, submissions or cancellations; query one approved account."""
    account, alias, output = config(settings)
    oms.need(not output.exists(), "output already exists; use a fresh path")
    zone = ZoneInfo("Asia/Shanghai")
    queries = {}
    previous = now()
    oms.need(previous.tzinfo is not None and previous.utcoffset() is not None, "clock must be timezone-aware")
    session = previous.astimezone(zone).date()
    started_at = previous.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def project(row, channel):
        oms.need(isinstance(row, Mapping) and row.get("account_id") == account,
                 "SDK query returned a row without the exact account ID")
        fields = FIELDS[channel]
        oms.need(all(k in row for k in fields), "SDK query is missing a required field: " + channel)
        # Bound output to the fields used by the observer. Never serialize tokens,
        # account names, arbitrary SDK objects or unrelated extra fields.
        out = {k: row[k] for k in fields}
        oms.need(all(type(v) in (str, int, float) for v in out.values()),
                 "SDK query returned an unsupported value type: " + channel)
        for key in ("created_at", "updated_at"):
            stamp = row.get(key)
            if isinstance(stamp, datetime) and stamp.utcoffset() is not None:
                out[key] = stamp.isoformat()
        return out

    actions = (
        ("orders", lambda: api.get_orders()),
        ("executions", lambda: api.get_execution_reports()),
        ("positions", lambda: api.get_position(account_id=account)),
        ("cash", lambda: api.get_cash(account_id=account)),
    )
    for name, query in actions:
        logged_in(context, account)
        try:
            rows = query()
        except Exception:
            # Vendor exceptions may include account details; don't relay them.
            raise ValueError("SDK query failed: " + name) from None
        at = now()
        oms.need(at.tzinfo is not None and at.utcoffset() is not None and at >= previous
                 and at.astimezone(zone).date() == session, "SDK queries crossed a date or clock boundary")
        previous = at
        logged_in(context, account)
        if name == "cash":
            data = project(rows, name)
        else:
            oms.need(isinstance(rows, list), "SDK query did not return an array: " + name)
            data = [project(row, name) for row in rows]
        queries[name] = {"received_at": at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                         "data": data}

    raw = {"schema": 1, "environment": "paper", "account_id": account, "account_alias": alias,
           "currency": "CNY", "order_links": dict(settings["order_links"]), "link_gap": False,
           "queries": queries, "capture_started_at": started_at}
    body = (json.dumps(raw, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
    oms.need(len(body) <= MAX_EXPORT, "SDK export exceeds 16 MiB")
    # Final path never overwrites an earlier capture. User-supplied directory
    # must already exist and be private (Windows applies the directory's ACL).
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(body)
    return output


class OneShot:
    """Try once after the target account is ready; reconnect events do not restart a capture."""

    def __init__(self, api, config_path):
        self.api = api
        self.settings, _ = read_input(Path(config_path))
        self.account, _, _ = config(self.settings)
        self.started = False
        self.lock = Lock()

    def try_capture(self, context):
        with self.lock:
            if self.started or not logged_in(context, self.account, allow_wait=True):
                return None
            self.started = True
        return collect(context, self.api, self.settings)

    def on_status(self, context, event):
        if self.started or field(event, "account_id") != self.account:
            return None
        status = field(field(event, "status"), "state")
        if type(status) is int and status == 3:
            return self.try_capture(context)
        return None
