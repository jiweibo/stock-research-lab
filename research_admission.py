"""Offline MU data admission. A validator PASS and policy compatibility are distinct."""
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import analysis_data
import research_data as pit
from scripts import collect_mu_history as mu

SOURCE = 'mu-tiingo-eod'
SCHEMA = """CREATE TABLE IF NOT EXISTS research_admissions (
    admission_sha256 TEXT PRIMARY KEY NOT NULL,
    receipt TEXT NOT NULL, csv_path TEXT NOT NULL,
    manifest_path TEXT NOT NULL, reference_path TEXT NOT NULL
)"""


class Blocked(ValueError):
    """Evidence is incomplete or incompatible with this research policy."""


def _validate(paths, source):
    if source == 'synthetic':
        raise ValueError('synthetic 是保留的测试来源')
    if len(set(paths)) != 3 or not all(path.is_file() for path in paths):
        raise ValueError('准入要求三个不同且可读取的证据文件')
    csv, manifest, reference = paths
    report, rows, meta = mu.validate_dataset(SimpleNamespace(
        csv=csv, manifest=manifest, actions_reference=reference,
        min_sessions=mu.DEFAULT_MIN_SESSIONS))
    if report['status'] != 'PASS' or report['warnings']:
        raise Blocked('数据未通过独立核验：' + ' '.join(report['warnings']))
    # The diagnostic validator also accepts partial historical manifests.
    # Formal admission requires the collector's full V1 provenance.
    retrieved = pit.time(meta.get('retrieved_at_utc'))
    expected = mu.make_manifest(csv, rows, meta['actions'], report['calendar'],
                                meta['retrieved_at_utc'], report['csv_sha256'])
    if (len(rows) > 3500 or pit.canonical(meta) != pit.canonical(expected)
            or any(set(event) != set(mu.ACTION_FIELDS) for event in meta['actions'])):
        raise ValueError('清单与采集器 V1 口径不符')
    cutoff = datetime.fromisoformat(report['end_date'] + 'T20:00:00').replace(
        tzinfo=ZoneInfo('America/New_York'))
    if not cutoff <= datetime.fromisoformat(retrieved.replace('Z', '+00:00')) <= datetime.now(timezone.utc):
        raise ValueError('采集时间早于末日定稿或晚于当前时间')
    # The collector permits redundant decimal zeroes. Match stocklab's stored price.
    bars = [(r['symbol'], r['date'], pit.number(format(Decimal(r['close']).normalize(), 'f')),
             r['currency']) for r in rows]
    receipt = dict(schema_version=1, mode='formal', source=source, basis='raw',
                   retrieved_at_utc=retrieved, validation=report, bars_sha256=pit.fingerprint(bars),
                   action_dates=sorted(event['date'] for event in meta['actions']),
                   executable=False)
    return receipt, bars


def _check_cache(conn, receipt):
    v = receipt['validation']
    rows = conn.execute(
        'SELECT symbol,day,close,currency FROM bars WHERE source=? AND basis=? '
        'AND symbol=? AND day BETWEEN ? AND ? ORDER BY day',
        (receipt['source'], receipt['basis'], v['symbol'], v['start_date'], v['end_date'])).fetchall()
    if len(rows) != v['rows'] or pit.fingerprint(rows) != receipt['bars_sha256']:
        raise ValueError('SQLite 行情与准入指纹不符，请核对后重新准入')


def admit(args, *, connect, write_bars):
    csv = args.csv.expanduser().resolve()
    manifest = args.manifest or csv.with_suffix(csv.suffix + '.manifest.json')
    paths = (csv, manifest.expanduser().resolve(), args.actions_reference.expanduser().resolve())
    receipt, bars = _validate(paths, args.source)
    key = pit.fingerprint(receipt)
    with closing(connect(args.db)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute(SCHEMA)
        write_bars(conn, bars, args.source, 'raw', commit=False)
        conn.execute('INSERT INTO research_admissions VALUES (?,?,?,?,?) '
                     'ON CONFLICT(admission_sha256) DO UPDATE SET receipt=excluded.receipt, csv_path=excluded.csv_path, '
                     'manifest_path=excluded.manifest_path, reference_path=excluded.reference_path',
                     (key, pit.canonical(receipt), *map(str, paths)))
        _check_cache(conn, receipt)
    print(json.dumps(dict(receipt, admission_sha256=key,
                          full_window_raw_price_policy='BLOCKED' if receipt['action_dates'] else 'PASS'),
                     ensure_ascii=False, indent=2))


def load(db, key, source, count):
    """Pin the full batch, then use only the requested trailing sessions of that batch."""
    if not key or not re.fullmatch('[0-9a-f]{64}', key):
        raise Blocked('正式校准需要 admit-mu 生成的 --admission SHA256；普通导入不能准入')
    if count < mu.DEFAULT_MIN_SESSIONS:
        raise Blocked('正式校准至少需要 756 个交易日')
    if not db.is_file():
        raise Blocked('找不到准入数据库')
    with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('BEGIN')
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='research_admissions'").fetchone():
            raise Blocked('未找到正式研究准入记录')
        row = conn.execute('SELECT receipt,csv_path,manifest_path,reference_path '
                           'FROM research_admissions WHERE admission_sha256=?', (key,)).fetchone()
        if not row:
            raise Blocked('未找到指定准入指纹')
        if (not isinstance(row[0], str) or pit.fingerprint(json.loads(row[0])) != key
                or not all(isinstance(name, str) and Path(name).is_absolute() for name in row[1:])):
            raise ValueError('准入记录指纹或文件路径无效')
        receipt, bars = _validate(tuple(Path(name) for name in row[1:]), source)
        if pit.fingerprint(receipt) != key or pit.canonical(receipt) != row[0]:
            raise ValueError('来源、证据文件或准入记录指纹不符')
        _check_cache(conn, receipt)
    if len(bars) < count:
        raise Blocked(f'准入批次仅有 {len(bars)} 日，无法覆盖 {count} 日')
    selected = bars[-count:]
    days = [r[1] for r in selected]
    events = [d for d in receipt['action_dates'] if days[0] <= d <= days[-1]]
    if events:
        raise Blocked(f'数据校验 PASS，但原始价格策略不支持窗口内公司行动（{len(events)} 次，'
                      f'首日 {events[0]}）；未生成校准结果')
    window = analysis_data.Window(days, [Decimal(r[2]) for r in selected])
    analysis_data.check_prices(window, days)
    evidence = dict(receipt, admission_sha256=key, policy='raw_price_no_actions_v1',
                    window_sha256=pit.fingerprint(selected), window_events=0)
    return window, evidence


def add_parser(commands):
    parser = commands.add_parser('admit-mu', help='核验 MU 原始收盘价及独立公司行动证据并原子导入')
    parser.add_argument('--csv', type=Path, required=True)
    parser.add_argument('--manifest', type=Path)
    parser.add_argument('--actions-reference', type=Path, required=True)
    parser.add_argument('--source', default=SOURCE)
