"""Local stock research and paper ledger. Explicit paper observations only."""
import argparse
import csv
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

import paper_ledger
import stock_analysis
import single_stock_calibration
import research_admission
import research_data
import portfolio
import portfolio_evaluation
import oms
import paper_observe
import paper_collect

ROOT = Path(__file__).resolve().parent
FIELDS = {'symbol', 'date', 'close', 'currency'}
BASES = ('raw', 'forward-adjusted', 'backward-adjusted')
DEFAULT_DB = ROOT / 'data' / 'research.sqlite3'
COLUMNS = ('symbol', 'day', 'close', 'currency')
SCHEMA = """
CREATE TABLE IF NOT EXISTS watchlist (
  symbol TEXT PRIMARY KEY, name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bars (
  source TEXT NOT NULL, basis TEXT NOT NULL, symbol TEXT NOT NULL,
  day TEXT NOT NULL, close TEXT NOT NULL, currency TEXT NOT NULL,
  imported_at TEXT NOT NULL, PRIMARY KEY (source, basis, symbol, day)
);
"""
UPSERT = """
INSERT INTO bars (source,basis,symbol,day,close,currency,imported_at)
VALUES (?,?,?,?,?,?,?)
ON CONFLICT(source,basis,symbol,day)
DO UPDATE SET close=excluded.close,currency=excluded.currency,imported_at=excluded.imported_at
WHERE bars.close != excluded.close OR bars.currency != excluded.currency
"""


def symbol(value):
    value = str(value).strip().upper()
    if not re.fullmatch(r'(?:CN|HK|US|AU):[A-Z0-9][A-Z0-9.\-]{0,19}', value):
        raise ValueError('标的格式错误，例如 CN:000001、HK:00700、US:AAPL、AU:BHP')
    if value.startswith('CN:') and not re.fullmatch(r'CN:[0-9]{6}', value):
        raise ValueError('A 股代码必须为 6 位数字')
    return value


def iso_day(value):
    result = date.fromisoformat(str(value))
    if result.isoformat() != value:
        raise ValueError('日期须为 YYYY-MM-DD')
    return value


def label(value):
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,39}', value):
        raise ValueError('来源标签仅允许 1–40 位小写字母、数字、下划线或连字符')
    return value


def price(value):
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError('收盘价不是有效数字') from exc
    if not result.is_finite() or not Decimal('0.000000000001') <= result <= Decimal('1000000000000'):
        raise ValueError('收盘价须为合理范围内的正数')
    if len(result.as_tuple().digits) > 40:
        raise ValueError('收盘价精度过长')
    decimal_text = format(result, 'f')
    return decimal_text.rstrip('0').rstrip('.') if '.' in decimal_text else decimal_text


def bar(code, day, close, currency):
    currency = str(currency).strip().upper()
    if not re.fullmatch(r'[A-Z]{3}', currency):
        raise ValueError('币种须为三位字母（如 CNY）')
    return symbol(code), iso_day(day), price(close), currency


def read_bars(path):
    with path.open(encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None or len(reader.fieldnames) != 4 or set(reader.fieldnames) != FIELDS:
            raise ValueError('CSV 表头须包含 symbol,date,close,currency，各一次')
        result = []
        for row in reader:
            try:
                if None in row:
                    raise ValueError('列数超出表头')
                result.append(bar(row['symbol'], row['date'], row['close'], row['currency']))
            except ValueError as exc:
                raise ValueError(f'CSV 第 {reader.line_num} 行：{exc}') from exc
        return result


def write_bars(conn, rows, source, basis, *, commit=True):
    if not rows:
        raise ValueError('没有可写入的行情')
    if len({(r[0], r[1]) for r in rows}) != len(rows):
        raise ValueError('同批数据存在重复的标的与日期，整批未写入')
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    before = conn.total_changes
    values = [(source, basis, *row, now) for row in rows]
    if commit:
        with conn:
            conn.executemany(UPSERT, values)
    else:
        conn.executemany(UPSERT, values)
    return conn.total_changes - before


def snapshot(conn, source, basis, as_of):
    rows = []
    for code, name in conn.execute('SELECT symbol,name FROM watchlist ORDER BY symbol'):
        values = conn.execute(
            'SELECT day,close,currency FROM bars WHERE symbol=? AND source=? AND basis=? AND day<=?'
            ' ORDER BY day DESC LIMIT 2', (code, source, basis, as_of)
        ).fetchall()
        if not values:
            rows.append((code, name, '无数据', '—', '—', '—'))
            continue
        day, close, curr = values[0]
        change = '—'
        if len(values) == 2 and values[1][2] == curr:
            delta = (Decimal(close) / Decimal(values[1][1]) - 1) * 100
            change = f'{delta:+.2f}%'
        rows.append((code, name, day, f'{close} {curr}', values[1][0] if len(values) == 2 else '—', change))
    return rows


def render(rows, source, basis, as_of):
    print(f'行情快照 | 截至 {as_of} | 来源 {source} | 价格口径 {basis}')
    print('标的\t名称\t最新记录日期\t收盘价\t上一条记录日期\t相对上一条')
    for row in rows:
        print('\t'.join(row))
    if not rows:
        print('自选列表为空。')
    print('无实时保证；相对上一条不一定等于单日涨跌；未复权价格可能受除权除息影响。')


def fetch_ashare(code, start, end, loader=None, provider='eastmoney'):
    code = symbol(code)
    if not code.startswith('CN:'):
        raise ValueError('fetch-a 只支持 CN: 开头的 A 股')
    iso_day(start)
    iso_day(end)
    if start > end:
        raise ValueError('开始日期不能晚于结束日期')
    if (date.fromisoformat(end) - date.fromisoformat(start)).days > 366:
        raise ValueError('单次查询最多 366 天')
    now_cn = datetime.now(ZoneInfo('Asia/Shanghai'))
    if date.fromisoformat(end) > now_cn.date():
        raise ValueError('结束日期不能晚于中国本地日期')
    if date.fromisoformat(end) == now_cn.date():
        from market_data import expected_sessions
        usable, _ = expected_sessions(code, end, 1, now=now_cn)
        if not usable or usable[-1] != end:
            end = usable[-1] if usable else (now_cn.date() - timedelta(days=1)).isoformat()
        if end < start:
            raise ValueError('指定区间内暂无可安全写入的已收盘日期')
    ticker = code.split(':', 1)[1]
    if provider == 'tencent':
        if ticker.startswith(('60','68')):
            ticker = 'sh' + ticker
        elif ticker.startswith(('00','30')):
            ticker = 'sz' + ticker
        else:
            raise ValueError('腾讯在线日线暂只接入沪深股票，其他代码可使用 CSV')
    if loader is None:
        try:
            if provider == 'tencent':
                from akshare import stock_zh_a_hist_tx as loader
            else:
                from akshare import stock_zh_a_hist as loader
        except ImportError as exc:
            raise ValueError('未找到相应 AKShare 接口；请安装或更新 AKShare，建议用腾讯源或 CSV') from exc
    try:
        params = dict(symbol=ticker, start_date=start.replace('-', ''), end_date=end.replace('-', ''), adjust='')
        if provider == 'tencent':
            frame = loader(**params)
            day_col, close_col = 'date', 'close'
        else:
            frame = loader(**params, period='daily', timeout=12)
            day_col, close_col = '日期', '收盘'
        rows = [bar(code, str(item[day_col]), item[close_col], 'CNY')
                for item in frame.to_dict(orient='records')]
    except Exception as exc:
        raise ValueError(f'AKShare 取数或字段校验失败（{type(exc).__name__}），未写入行情') from exc
    if any(not start <= r[1] <= end for r in rows):
        raise ValueError('上游返回超出请求日期范围的行情，未写入')
    return rows


def connect(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        if conn.execute('PRAGMA application_id').fetchone()[0] == paper_ledger.APP_ID:
            raise ValueError('这是模拟账本，请用 paper --paper-db，不作行情数据库写入')
        conn.executescript(SCHEMA)
        return conn
    except Exception:
        conn.close()
        raise


def parse(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=DEFAULT_DB, help='本地 SQLite 路径；demo 不使用它')
    cmd = parser.add_subparsers(dest='cmd', required=True)
    cmd.add_parser('demo', help='临时数据库＋合成行情，不联网')
    add = cmd.add_parser('add', help='添加或改名自选标的')
    add.add_argument('symbol')
    add.add_argument('name', nargs='?')
    cmd.add_parser('list', help='列出自选标的')
    rm = cmd.add_parser('remove', help='移除自选标的，保留历史行情')
    rm.add_argument('symbol')
    for name in ('import-csv', 'snapshot'):
        child = cmd.add_parser(name)
        child.add_argument('--source', required=True)
        child.add_argument('--basis', choices=BASES, required=True)
        if name == 'import-csv':
            child.add_argument('path', type=Path)
        else:
            child.add_argument('--as-of', default=date.today().isoformat())
    fetch = cmd.add_parser('fetch-a', help='显式联网取 A 股未复权日线')
    fetch.add_argument('symbol')
    fetch.add_argument('--start', required=True)
    fetch.add_argument('--end', required=True)
    fetch.add_argument('--provider', choices=('tencent','eastmoney'), default='tencent')
    us = cmd.add_parser('fetch-us', help='显式联网取美股未复权日线')
    us.add_argument('symbol')
    us.add_argument('--start')
    us.add_argument('--end')
    quality = cmd.add_parser('price-status', help='离线检查 A 股和美股日线新鲜度与缺口')
    quality.add_argument('symbol', nargs='?')
    quality.add_argument('--source')
    quality.add_argument('--basis', default='raw', choices=BASES)
    quality.add_argument('--as-of')
    quality.add_argument('--sessions', type=int, default=10)
    sync = cmd.add_parser('sync-disclosures', help='显式联网同步指定 A 股或美股的披露')
    sync.add_argument('symbol')
    sync.add_argument('--start')
    sync.add_argument('--end')
    sync.add_argument('--cik', help='手动指定美股发行人 SEC CIK')
    sync.add_argument('--all-forms', action='store_true', help='美股：同步所有表格，不仅是常见公司披露')
    show = cmd.add_parser('disclosures', help='离线查看缓存与最近同步状态')
    show.add_argument('symbol', nargs='?', help='不指定时列出自选中的 A 股与美股')
    show.add_argument('--since')
    show.add_argument('--limit', type=int, default=10, help='每只标的最多显示多少条')
    report = cmd.add_parser('daily-report', help='离线生成 A 股与美股自选 Markdown 日报')
    report.add_argument('--output', type=Path, help='新建文件并记录去重进度；省略则只预览')
    report.add_argument('--cn-source', default='akshare-tx')
    report.add_argument('--us-source', default='alpha-vantage')
    report.add_argument('--basis', choices=BASES, default='raw')
    report.add_argument('--threshold', default='2', help='行情异动绝对涨跌阈值（百分比，默认 2）')
    report.add_argument('--first-days', type=int, default=7, help='每只标的首次的披露自然日窗口（默认 7）')
    backtest = cmd.add_parser('backtest', help='离线模拟单只 A 股或美股的日线趋势策略')
    backtest.add_argument('symbol')
    for flag in ('start', 'end', 'split'):
        backtest.add_argument('--' + flag, required=True)
    backtest.add_argument('--source', help='默认使用该市场的在线缓存来源；也可选已导入的未复权 CSV 来源')
    backtest.add_argument('--lookback', type=int, default=20)
    backtest.add_argument('--capital', default='100000')
    backtest.add_argument('--lot', type=int, help='模拟整手股数')
    backtest.add_argument('--fee-bps', default='5', help='买卖共用费率，基点')
    backtest.add_argument('--sell-fee-bps', default='0', help='额外卖出费率，基点')
    backtest.add_argument('--min-fee', default='0', help='每笔最低总费用，本币')
    backtest.add_argument('--slippage-bps', default='5', help='单边滑点，基点')
    backtest.add_argument('--blocks', type=Path, help='可选限制表 date,buy,sell，1 允许/0 禁止')
    backtest.add_argument('--output', type=Path, help='新建 JSON 回测结果（含逐日净值与成交明细）')
    paper_ledger.add_parser(cmd, ROOT / "data" / "paper.sqlite3")
    stock_analysis.add_parser(cmd)
    single_stock_calibration.add_parser(cmd)
    research_admission.add_parser(cmd)
    research_data.add_parser(cmd)
    portfolio_evaluation.add_parser(portfolio.add_parser(cmd))
    oms.add_parser(cmd)
    paper_observe.add_parser(cmd)
    paper_collect.add_parser(cmd)
    return parser.parse_args(argv)


def run(args):
    if args.cmd == 'analyze':
        return stock_analysis.main(args)
    if args.cmd == 'admit-mu':
        args.source = label(args.source)
        return research_admission.admit(args, connect=connect, write_bars=write_bars)
    if args.cmd == 'calibrate':
        return single_stock_calibration.main(args)
    if args.cmd == 'paper-collect':
        return paper_collect.main(args)
    if args.cmd == 'paper-observe':
        return paper_observe.main(args)
    if args.cmd == 'oms':
        return oms.main(args)
    if args.cmd == 'portfolio':
        return args.portfolio_handler(args)
    if args.cmd == 'research':
        research_data.main(args)
        return
    if args.cmd == 'paper':
        paper_ledger.run(args, DEFAULT_DB)
        return
    if args.cmd == 'demo':
        print('离线演示：所有价格为合成样例，不是市场行情。')
        with tempfile.TemporaryDirectory(prefix='stocklab-') as work:
            with closing(connect(Path(work) / 'demo.sqlite3')) as conn:
                with conn:
                    conn.executemany('INSERT INTO watchlist VALUES (?,?)',
                                     [('CN:000001', 'A 股样例'), ('US:DEMO', '美股样例'), ('AU:DEMO', '无行情样例')])
                write_bars(conn, read_bars(ROOT / 'examples' / 'synthetic.csv'), 'synthetic', 'raw')
                render(snapshot(conn, 'synthetic', 'raw', '2025-01-07'), 'synthetic', 'raw', '2025-01-07')
        return
    if args.cmd == 'backtest':
        from dataclasses import asdict
        import backtest as bt
        code = symbol(args.symbol)
        prefix = code.split(':', 1)[0]
        if prefix not in bt.m.DEFAULT_SOURCE:
            raise ValueError('回测只支持 A 股和美股')
        source = label(args.source) if args.source else bt.m.DEFAULT_SOURCE[prefix]
        start, split, end = [iso_day(d) for d in (args.start, args.split, args.end)]
        if not start < split < end:
            raise ValueError('日期应满足 --start < --split < --end')
        c = bt.config(args, prefix)
        if not args.db.is_file():
            raise ValueError('找不到数据库，先导入或同步未复权日线')
        with closing(sqlite3.connect(args.db.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
            days, closes, currency, calendar, excluded = bt.load_series(conn, code, source, start, end)
        blocks = bt.read_blocks(args.blocks, days)
        segments = bt.run_model(days, closes, c, split, blocks)
        report = dict(schema_version=1, symbol=code, source=source, basis='raw', currency=currency,
                      calendar=calendar, synthetic=(source == 'synthetic'),
                      as_requested=dict(start=start, split=split, end=end),
                      execution='next_session_close_with_slippage', settings=asdict(c),
                      excluded_price_dates=excluded, blocked_dates=blocks, segments=segments)
        if args.output:
            bt.atomic_export(args.output, report)
        if report['synthetic']:
            print('合成示例行情，不代表实际市场表现。')
        bt.print_report(report)
        if args.output:
            print(f'回测明细：{args.output}')
        return
    if args.cmd == 'daily-report':
        import daily_report as report
        sources = {'CN': label(args.cn_source), 'US': label(args.us_source)}
        try:
            threshold = Decimal(args.threshold)
        except InvalidOperation as exc:
            raise ValueError('--threshold 须为 0 到 100 的百分比数值') from exc
        if not threshold.is_finite() or not 0 <= threshold <= 100:
            raise ValueError('--threshold 须为 0 到 100 的百分比数值')
        if not 1 <= args.first_days <= 90:
            raise ValueError('--first-days 取值为 1–90')
        if not args.db.is_file():
            raise ValueError('找不到数据库，先用 add 添加自选标的，或用 --db 指向已有数据库')
        mode = 'rw' if args.output else 'ro'
        with closing(sqlite3.connect(args.db.resolve().as_uri() + '?mode=' + mode, uri=True)) as conn:
            if args.output:
                report.save(conn, args.output, sources, args.basis, threshold, args.first_days)
                print(f'已生成日报：{args.output}')
            else:
                conn.execute('BEGIN')
                text, _, _ = report.build(conn, sources, args.basis, threshold, args.first_days)
                print(text, end='')
        return
    if args.cmd == 'import-csv':
        source = label(args.source)
        if source in ('akshare-em', 'akshare-tx', 'alpha-vantage'):
            raise ValueError('在线数据源标签已保留，请给 CSV 使用独立的来源标签')
        rows = read_bars(args.path)
    with closing(connect(args.db)) as conn:
        if args.cmd in ('fetch-a', 'fetch-us', 'price-status'):
            import market_data as m
            if args.cmd == 'price-status':
                if not 1 <= args.sessions <= 60:
                    raise ValueError('--sessions 取值为 1–60')
                source = label(args.source) if args.source else None
                cutoff = iso_day(args.as_of) if args.as_of else None
                targets = ([symbol(args.symbol)] if args.symbol else [r[0] for r in conn.execute(
                    "SELECT symbol FROM watchlist WHERE symbol LIKE 'CN:%' OR symbol LIKE 'US:%' ORDER BY symbol")])
                if not targets:
                    print('自选中没有 A 股或美股。')
                for ticker in targets:
                    m.print_status(m.price_status(conn, ticker, source, args.basis, cutoff, args.sessions))
            else:
                ticker = symbol(args.symbol)
                market = 'CN' if args.cmd == 'fetch-a' else 'US'
                if not ticker.startswith(market + ':'):
                    raise ValueError(f'{args.cmd} 只支持 {market}: 开头的标的')
                start = iso_day(args.start) if args.start else None
                end = iso_day(args.end) if args.end else None
                if market == 'CN':
                    def adapter():
                        return fetch_ashare(ticker, start, end, provider=args.provider), 'AKShare A 股未复权日线'
                else:
                    def adapter():
                        return m.us_bars(ticker.split(':', 1)[1], bar, start, end)
                source = ('akshare-em' if market == 'CN' and args.provider == 'eastmoney'
                          else m.DEFAULT_SOURCE[market])
                count, total, note = m.sync_prices(conn, ticker, source, adapter, write_bars)
                print(f'{ticker} {source}/raw：新增或更新 {count}/{total} 条；{note}。')
        elif args.cmd in ('sync-disclosures', 'disclosures'):
            import disclosures as d
            ticker = symbol(args.symbol) if args.symbol else None
            if ticker and not ticker.startswith(('CN:', 'US:')):
                raise ValueError('披露功能目前仅支持 CN 与 US')
            if args.cmd == 'disclosures':
                if not 1 <= args.limit <= 100:
                    raise ValueError('--limit 取值为 1–100')
                d.show(conn, ticker, args.limit, iso_day(args.since) if args.since else None)
            else:
                start, end = d.current_range(args.start, args.end)
                market, code = ticker.split(':', 1)
                if market == 'CN' and (args.cik or args.all_forms):
                    raise ValueError('--cik 和 --all-forms 只适用于美股')
                adapter = (lambda: d.cn_records(code, start, end)) if market == 'CN' else (
                    lambda: d.sec_records(code, start, end, args.cik, all_forms=args.all_forms))
                count, note = d.sync(conn, ticker, start, end, adapter,
                                     'CNINFO' if market == 'CN' else 'SEC EDGAR')
                print(f'{ticker}：同步 {count} 条；{note}。在本地查看：disclosures {ticker}')
        elif args.cmd == 'add':
            code = symbol(args.symbol)
            name = args.name if args.name is not None else code
            if not name or len(name) > 100 or not name.isprintable():
                raise ValueError('名称须为 1–100 个可打印字符')
            with conn:
                conn.execute('INSERT INTO watchlist VALUES (?,?) ON CONFLICT(symbol) DO UPDATE SET name=excluded.name', (code, name))
            print(f'已保存 {code}')
        elif args.cmd == 'remove':
            with conn:
                count = conn.execute('DELETE FROM watchlist WHERE symbol=?', (symbol(args.symbol),)).rowcount
            print(f'移除 {count} 个自选标的，历史行情保留。')
        elif args.cmd == 'list':
            for code, name in conn.execute('SELECT symbol,name FROM watchlist ORDER BY symbol'):
                print(f'{code}\t{name}')
        elif args.cmd == 'snapshot':
            source, as_of = label(args.source), iso_day(args.as_of)
            render(snapshot(conn, source, args.basis, as_of), source, args.basis, as_of)
        elif args.cmd == 'import-csv':
            count = write_bars(conn, rows, source, args.basis)
            print(f'{source}/{args.basis}：新增或更新 {count}/{len(rows)} 条。')


def main(argv=None):
    args = parse(argv)
    try:
        return run(args) or 0
    except research_admission.Blocked as exc:
        print(f'BLOCKED：{exc}', file=sys.stderr)
        return 2
    except (ValueError, OSError, sqlite3.Error, csv.Error) as exc:
        print(f'错误：{exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
