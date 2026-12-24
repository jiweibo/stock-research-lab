#!/usr/bin/env python3
"""Collect and validate MU raw daily closes from Tiingo EOD; no trading actions."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, time as dt_time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from io import StringIO
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

API_ROOT = "https://api.tiingo.com/tiingo/daily/MU/prices"
SYMBOL = "US:MU"
CURRENCY = "USD"
CSV_FIELDS = ("symbol", "date", "close", "currency")
ACTION_FIELDS = ("date", "dividend", "split_factor")
PRICE_FIELDS = ("date", "close", "adjClose", "divCash", "splitFactor")
DEFAULT_MIN_SESSIONS = 756


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def decimal_value(value, field: str, *, positive=False, nonnegative=False) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"{field} is not a valid decimal") from None
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    if abs(result.as_tuple().exponent) > 32 or result.copy_abs() > 10**12:
        raise ValueError(f"{field} exceeds the supported numeric range")
    if positive and result <= 0:
        raise ValueError(f"{field} must be positive")
    if nonnegative and result < 0:
        raise ValueError(f"{field} must be non-negative")
    return result


def raw_close(value, field):
    price = decimal_value(value, field, positive=True)
    text = format(price, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if not re.fullmatch(r"[0-9]{1,12}(?:[.][0-9]{1,12})?", text):
        raise ValueError(f"{field} exceeds the frozen snapshot precision")
    return price


def iso_date(value, field="date") -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError(f"{field} must be YYYY-MM-DD")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"{field} is not a valid date") from None
    if parsed.isoformat() != value:
        raise ValueError(f"{field} must be canonical YYYY-MM-DD")
    return value


def _calendar_sessions(start: str, end: str, *, now=None):
    """Resolve completed XNYS sessions; Tiingo EOD corrections can arrive until 20:00 ET."""
    try:
        import exchange_calendars as xcals
    except ImportError as exc:
        raise ValueError("Install exchange_calendars with: python3 -m pip install -r requirements-calendar.txt") from exc
    now = now or datetime.now(timezone.utc)
    cal = xcals.get_calendar("XNYS")
    if start < cal.first_session.date().isoformat() or end > cal.last_session.date().isoformat():
        raise ValueError("XNYS calendar does not cover the requested date range")
    try:
        sessions = cal.sessions_in_range(start, end)
        completed = []
        for session in sessions:
            session_day = session.date()
            finalized_at = datetime.combine(
                session_day, dt_time(20, 0), tzinfo=ZoneInfo("America/New_York")
            ).astimezone(timezone.utc)
            if finalized_at <= now:
                completed.append(session_day.isoformat())
    except Exception as exc:
        raise ValueError(f"Unable to resolve XNYS sessions ({type(exc).__name__})") from None
    return completed, "XNYS reference calendar; sessions finalized after 20:00 America/New_York"


def expected_sessions(count: int):
    if count < 1:
        raise ValueError("session count must be positive")
    now = datetime.now(timezone.utc)
    end = now.astimezone(ZoneInfo("America/New_York")).date()
    start = end - timedelta(days=count * 2 + 30)
    sessions, description = _calendar_sessions(start.isoformat(), end.isoformat(), now=now)
    if len(sessions) < count:
        raise ValueError(f"XNYS calendar returned only {len(sessions)} finalized sessions; need {count}")
    return sessions[-count:], description


def expected_sessions_between(start: str, end: str):
    sessions, description = _calendar_sessions(start, end)
    return sessions, description


def tiingo_request(start: str, end: str, token: str, *, opener=None):
    # Expand by one calendar day at both ends, then filter against the exact exchange-session set.
    # This avoids relying on undocumented inclusive/exclusive endDate boundary behavior.
    query_start = (datetime.strptime(start, "%Y-%m-%d").date() - timedelta(days=1)).isoformat()
    query_end = (datetime.strptime(end, "%Y-%m-%d").date() + timedelta(days=1)).isoformat()
    query = urlencode({"startDate": query_start, "endDate": query_end})
    request = Request(
        f"{API_ROOT}?{query}",
        headers={"Authorization": f"Token {token}", "Accept": "application/json"},
        method="GET",
    )
    client = opener or build_opener(NoRedirect())
    try:
        with client.open(request, timeout=30) as response:
            payload = response.read(8_000_001)
    except HTTPError as exc:
        raise ValueError(f"Tiingo HTTP {exc.code}; no output was written") from None
    except (OSError, URLError) as exc:
        raise ValueError(f"Tiingo request failed ({type(exc).__name__}); no output was written") from None
    if len(payload) > 8_000_000:
        raise ValueError("Tiingo response exceeded 8 MB; no output was written")
    try:
        records = json.loads(payload.decode("utf-8"), parse_float=Decimal, object_pairs_hook=_unique)
    except (UnicodeError, json.JSONDecodeError):
        raise ValueError("Tiingo returned invalid JSON; no output was written") from None
    if not isinstance(records, list):
        raise ValueError("Tiingo response is not a JSON array; no output was written")
    return records


def normalize_records(records, sessions):
    expected = set(sessions)
    by_day = {}
    actions = []
    for index, record in enumerate(records, start=1):
        if not isinstance(record, dict) or not set(PRICE_FIELDS).issubset(record):
            raise ValueError(f"Tiingo row {index} is missing one of {', '.join(PRICE_FIELDS)}")
        raw_date = record["date"]
        if not isinstance(raw_date, str) or not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}(?:T00:00:00(?:\.0+)?(?:Z|\+00:00))?", raw_date):
            raise ValueError(f"Tiingo row {index} has an invalid date")
        day = iso_date(raw_date[:10])
        if day < sessions[0] or day > sessions[-1]:
            continue
        if day not in expected:
            raise ValueError(f"Tiingo returned an unexpected/non-session date: {day}")
        if day in by_day:
            raise ValueError(f"Tiingo returned duplicate session: {day}")
        close = raw_close(record["close"], f"{day}.close")
        # Parse adjusted close only as a quality check; it is never written to the CSV.
        decimal_value(record["adjClose"], f"{day}.adjClose", positive=True)
        dividend = decimal_value(record["divCash"], f"{day}.divCash", nonnegative=True)
        split_factor = decimal_value(record["splitFactor"], f"{day}.splitFactor", positive=True)
        by_day[day] = format(close, "f")
        if dividend != 0 or split_factor != 1:
            actions.append({
                "date": day,
                "dividend": format(dividend, "f"),
                "split_factor": format(split_factor, "f"),
            })
    actual_days = sorted(by_day)
    if actual_days != list(sessions):
        missing = sorted(expected - set(actual_days))
        extra = sorted(set(actual_days) - expected)
        raise ValueError(
            f"Tiingo session coverage mismatch: got {len(actual_days)}/{len(sessions)}; "
            f"missing={missing[:8]}, extra={extra[:8]}"
        )
    rows = [
        {"symbol": SYMBOL, "date": day, "close": by_day[day], "currency": CURRENCY}
        for day in actual_days
    ]
    return rows, actions


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_new(path: Path, content: str):
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError(f"Refusing to overwrite existing file: {path}")
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
            temp_name = stream.name
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        # Hard-link publication is atomic and fails if the destination already exists.
        os.link(temp_name, path)
    except FileExistsError:
        raise FileExistsError(f"Refusing to overwrite existing file: {path}") from None
    finally:
        if temp_name and os.path.exists(temp_name):
            os.unlink(temp_name)


def render_csv(rows) -> str:
    buffer = StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def make_manifest(csv_path, rows, actions, calendar, retrieved_at, csv_digest):
    return {
        "schema_version": 1,
        "symbol": SYMBOL,
        "provider": "Tiingo EOD API",
        "endpoint": API_ROOT,
        "retrieved_at_utc": retrieved_at,
        "currency": CURRENCY,
        "price_basis": "raw_as_traded",
        "price_field": "close",
        "adjusted_price_field_not_used": "adjClose",
        "corporate_action_fields": ["divCash", "splitFactor"],
        "corporate_action_coverage": "fields required and parsed for every returned daily row",
        "calendar_reference": calendar,
        "finalization_cutoff": "20:00 America/New_York (Tiingo may publish corrections until 20:00 ET)",
        "requested_sessions": len(rows),
        "actual_sessions": len(rows),
        "start_date": rows[0]["date"],
        "end_date": rows[-1]["date"],
        "csv_file": csv_path.name,
        "csv_sha256": csv_digest,
        "actions": actions,
        "split_event_count": sum(1 for item in actions if Decimal(item["split_factor"]) != 1),
        "dividend_event_count": sum(1 for item in actions if Decimal(item["dividend"]) > 0),
        "independent_corporate_action_crosscheck": "not_performed",
    }


def collect(args):
    if not 756 <= args.sessions <= 3500:
        raise ValueError("--sessions must be between 756 and 3500")
    token = os.environ.get(args.token_env, "").strip()
    if not token:
        raise ValueError(f"Set {args.token_env} in your local shell; never put the token in a command or CSV")
    sessions, calendar = expected_sessions(args.sessions)
    records = tiingo_request(sessions[0], sessions[-1], token)
    rows, actions = normalize_records(records, sessions)
    csv_path = args.csv.expanduser()
    manifest_path = args.manifest.expanduser() if args.manifest else csv_path.with_suffix(csv_path.suffix + ".manifest.json")
    if csv_path.resolve() == manifest_path.resolve():
        raise ValueError("CSV and manifest paths must be different")
    if csv_path.exists() or manifest_path.exists():
        raise FileExistsError("Output exists; choose new paths to preserve previous research inputs")
    csv_text = render_csv(rows)
    # Manifest is written second. If it fails, the CSV remains identifiable by its hash and can be removed manually.
    write_new(csv_path, csv_text)
    manifest = make_manifest(csv_path, rows, actions, calendar,
                             datetime.now(timezone.utc).isoformat(timespec="seconds"),
                             hashlib.sha256(csv_text.encode("utf-8")).hexdigest())
    write_new(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    print(f"Wrote {len(rows)} raw MU sessions: {rows[0]['date']} .. {rows[-1]['date']}")
    print(f"CSV: {csv_path}\nManifest: {manifest_path}")
    print(f"Dividends: {manifest['dividend_event_count']}; splits: {manifest['split_event_count']}")
    print("Raw close only; adjusted close was not imported. No trading was performed.")


def read_csv(path: Path):
    return _read_csv(path.read_bytes())


def _read_csv(data):
    with StringIO(data.decode("utf-8-sig"), newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(CSV_FIELDS):
            raise ValueError(f"CSV header must be exactly: {','.join(CSV_FIELDS)}")
        rows = []
        for line, row in enumerate(reader, start=2):
            if None in row or any(row.get(field) in (None, "") for field in CSV_FIELDS):
                raise ValueError(f"CSV line {line} has missing/extra columns")
            if row["symbol"] != SYMBOL or row["currency"] != CURRENCY:
                raise ValueError(f"CSV line {line} must use {SYMBOL} and {CURRENCY}")
            day = iso_date(row["date"], f"CSV line {line} date")
            close = raw_close(row["close"], f"CSV line {line} close")
            rows.append({"symbol": SYMBOL, "date": day, "close": format(close, "f"), "currency": CURRENCY})
    days = [row["date"] for row in rows]
    if days != sorted(days) or len(days) != len(set(days)):
        raise ValueError("CSV dates must be strictly ascending and unique")
    return rows


def read_action_reference(path: Path):
    """Optional independent corporate-action CSV: date,dividend,split_factor."""
    return _read_actions(path.read_bytes())[0]


def _read_actions(data, *, timed=False):
    fields = ACTION_FIELDS + (("available_at", "pay_day") if timed else ())
    terms = {}
    with StringIO(data.decode("utf-8-sig"), newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(fields):
            raise ValueError(f"Action reference header must be exactly: {','.join(fields)}")
        result = {}
        for line, row in enumerate(reader, start=2):
            if None in row or None in row.values() or any(not row[k] for k in ACTION_FIELDS):
                raise ValueError(f"Action reference line {line} has missing/extra columns")
            day = iso_date(row["date"], f"action reference line {line} date")
            if day in result:
                raise ValueError(f"Duplicate action reference date: {day}")
            result[day] = (
                decimal_value(row["dividend"], f"{day}.dividend", nonnegative=True),
                decimal_value(row["split_factor"], f"{day}.split_factor", positive=True),
            )
            if timed:
                if result[day] == (0, 1):
                    raise ValueError(f"Unexpected non-event in timed reference: {day}")
                terms[day] = {k: row[k] for k in ("available_at", "pay_day")}
    return {day: values for day, values in result.items() if values != (0, 1)}, terms


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return obj


def validate_dataset(args, *, timed_actions=False):
    """Hash, validate and return the very same bytes consumed by the importer."""
    csv_bytes = args.csv.read_bytes()
    csv_digest = hashlib.sha256(csv_bytes).hexdigest()
    rows = _read_csv(csv_bytes)
    manifest_path = args.manifest or args.csv.with_suffix(args.csv.suffix + ".manifest.json")
    try:
        manifest_bytes = manifest_path.read_bytes()
        manifest = json.loads(manifest_bytes.decode("utf-8"), object_pairs_hook=_unique, parse_float=Decimal)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read manifest: {type(exc).__name__}") from None
    if not isinstance(manifest, dict):
        raise ValueError("Manifest root must be a JSON object")
    if manifest.get("provider") != "Tiingo EOD API":
        raise ValueError("Manifest provider must be Tiingo EOD API")
    if manifest.get("symbol") != SYMBOL or manifest.get("currency") != CURRENCY:
        raise ValueError("Manifest symbol/currency mismatch")
    if manifest.get("price_basis") != "raw_as_traded" or manifest.get("price_field") != "close":
        raise ValueError("Manifest does not attest to Tiingo raw close semantics")
    if manifest.get("adjusted_price_field_not_used") != "adjClose":
        raise ValueError("Manifest does not record adjusted-close exclusion")
    if manifest.get("csv_sha256") != csv_digest:
        raise ValueError("CSV SHA-256 does not match manifest")
    if not 1 <= args.min_sessions <= 3500:
        raise ValueError("--min-sessions must be between 1 and 3500")
    if len(rows) < args.min_sessions:
        raise ValueError(f"Only {len(rows)} rows; at least {args.min_sessions} are required")
    if rows[0]["date"] != manifest.get("start_date") or rows[-1]["date"] != manifest.get("end_date"):
        raise ValueError("CSV date range does not match manifest")
    sessions, calendar = expected_sessions_between(rows[0]["date"], rows[-1]["date"])
    days = [row["date"] for row in rows]
    if days != sessions:
        missing = sorted(set(sessions) - set(days))
        off_calendar = sorted(set(days) - set(sessions))
        raise ValueError(f"Trading-session mismatch; missing={missing[:8]}, off_calendar={off_calendar[:8]}")
    for field in ("actual_sessions", "dividend_event_count", "split_event_count"):
        if type(manifest.get(field)) is not int:
            raise ValueError(f"Manifest {field} must be an integer")
    if manifest.get("actual_sessions") != len(rows):
        raise ValueError("Manifest actual_sessions does not match CSV")
    action_rows = manifest.get("actions")
    if not isinstance(action_rows, list):
        raise ValueError("Manifest has no corporate-action event list")
    actions = {}
    session_days = set(days)
    for item in action_rows:
        if not isinstance(item, dict):
            raise ValueError("Manifest action entries must be JSON objects")
        day = iso_date(item.get("date"), "manifest action date")
        if day not in session_days or day in actions:
            raise ValueError(f"Action date outside data range or duplicated: {day}")
        dividend = decimal_value(item.get("dividend"), f"{day}.dividend", nonnegative=True)
        split_factor = decimal_value(item.get("split_factor"), f"{day}.split_factor", positive=True)
        if dividend == 0 and split_factor == 1:
            raise ValueError(f"Manifest contains a non-event action row: {day}")
        actions[day] = (dividend, split_factor)
    unexplained_jumps = []
    for previous, current in zip(rows, rows[1:]):
        old = Decimal(previous["close"])
        new = Decimal(current["close"])
        cash, factor = actions.get(current["date"], (0, 1))
        # Only a documented split may explain a large raw gap. Check the
        # economic return as well, before admitting even a single bar.
        raw_gap = factor == 1 and abs(new / old - 1) >= Decimal("0.35")
        adjusted_gap = timed_actions and abs((new * factor + cash) / old - 1) >= Decimal("0.35")
        if raw_gap or adjusted_gap:
            unexplained_jumps.append(current["date"])
    if unexplained_jumps:
        raise ValueError(f"Unexplained >=35% raw-price jumps; check missing splits/actions: {unexplained_jumps[:8]}")
    dividend_count = sum(1 for dividend, _ in actions.values() if dividend > 0)
    split_count = sum(1 for _, split in actions.values() if split != 1)
    if manifest.get("dividend_event_count") != dividend_count or manifest.get("split_event_count") != split_count:
        raise ValueError("Manifest corporate-action counts do not match action rows")
    if split_count and not timed_actions:
        raise ValueError(
            "A split event exists inside this raw-price window. PR #19's V1 simulator does not "
            "apply split-driven share-quantity changes; do not import/calibrate until that support exists."
        )
    crosscheck = "not_performed"
    reference_digest = None
    terms = {}
    if args.actions_reference:
        reference_bytes = args.actions_reference.read_bytes()
        reference_digest = hashlib.sha256(reference_bytes).hexdigest()
        reference, terms = _read_actions(reference_bytes, timed=timed_actions)
        if reference != actions:
            missing = sorted(set(reference) - set(actions))
            extra = sorted(set(actions) - set(reference))
            changed = sorted(day for day in set(reference) & set(actions) if reference[day] != actions[day])
            raise ValueError(f"Corporate-action cross-check mismatch; missing={missing[:8]}, extra={extra[:8]}, changed={changed[:8]}")
        crosscheck = "passed"
    warnings = []
    if len(rows) < DEFAULT_MIN_SESSIONS:
        warnings.append("Short diagnostic window; calibration admission requires at least 756 sessions.")
    if crosscheck != "passed":
        warnings.append("Tiingo action fields are present, but an independent corporate-action reference was not supplied.")
    if len(rows) >= 500 and dividend_count < 6:
        warnings.append(
            f"Only {dividend_count} dividend events were found in a {len(rows)}-session sample; "
            "cross-check the action feed against an independent source."
        )
    status = "PASS" if crosscheck == "passed" and not warnings else "BLOCKED"
    report = {
        "status": status,
        "symbol": SYMBOL,
        "rows": len(rows),
        "start_date": rows[0]["date"],
        "end_date": rows[-1]["date"],
        "calendar": calendar,
        "currency": CURRENCY,
        "price_basis": "raw_as_traded close",
        "csv_sha256": csv_digest,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "actions_reference_sha256": reference_digest,
        "provider": manifest["provider"],
        "executable": False,
        "dividend_events": dividend_count,
        "split_events": split_count,
        "corporate_action_independent_crosscheck": crosscheck,
        "warnings": warnings,
    }
    if timed_actions:
        report["action_terms"] = terms
    return report, rows, manifest


def validate(args):
    report, _, _ = validate_dataset(args)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return report["status"]


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collect_parser = commands.add_parser("collect", help="download at least 756 completed raw MU sessions")
    collect_parser.add_argument("--sessions", type=int, default=DEFAULT_MIN_SESSIONS)
    collect_parser.add_argument("--token-env", default="TIINGO_API_TOKEN")
    collect_parser.add_argument("--csv", type=Path, default=Path("data/import/mu-raw-daily.csv"))
    collect_parser.add_argument("--manifest", type=Path)
    collect_parser.set_defaults(func=collect)
    validate_parser = commands.add_parser("validate", help="validate CSV, manifest, sessions and actions")
    validate_parser.add_argument("--csv", type=Path, required=True)
    validate_parser.add_argument("--manifest", type=Path)
    validate_parser.add_argument("--min-sessions", type=int, default=DEFAULT_MIN_SESSIONS)
    validate_parser.add_argument("--actions-reference", type=Path,
                                 help="independent CSV with date,dividend,split_factor")
    validate_parser.set_defaults(func=validate)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        result = args.func(args)
        return 0 if result in (None, "PASS") else 2
    except (ValueError, OSError, csv.Error, FileExistsError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
