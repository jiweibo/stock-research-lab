"""Offline two-market watchlist report. Never calls data providers."""
import errno
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import market_data as market

SCHEMA = """
CREATE TABLE IF NOT EXISTS report_watch (
 symbol TEXT PRIMARY KEY, reported_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS report_seen (
 symbol TEXT NOT NULL, source TEXT NOT NULL, doc_id TEXT NOT NULL,
 PRIMARY KEY(symbol,source,doc_id)
);
"""
# A large raw jump can be real. Flag for review; do not diagnose a split from prices.
RAW_GUARD = Decimal('35')
HOSTS = {
    'CNINFO': {'www.cninfo.com.cn', 'cninfo.com.cn', 'static.cninfo.com.cn'},
    'SEC EDGAR': {'www.sec.gov'},
}
SECTIONS = {'CN': 'A 股', 'US': '美股'}


def md(value):
    value = ' '.join(str(value).split())
    return re.sub(r'[\\`*_{}\[\]()|<>&]', lambda m: '\\' + m[0], value)


def original(source, url):
    try:
        parts = urlsplit(url)
        if parts.scheme == 'https' and parts.netloc in HOSTS.get(source, set()):
            if url.isascii() and not any(c.isspace() or c in '<>\\' or ord(c) < 32 for c in url):
                return '[原文](<' + quote(url, safe=":/?&=%+;,#@!$'*-._~") + '>)'
    except (TypeError, ValueError):
        pass
    return '原文链接不可用'


def stamp(value):
    if value:
        try:
            dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if dt.tzinfo is not None:
                return dt.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    return None


def utc_text(value):
    return value.isoformat(timespec='seconds').replace('+00:00', 'Z')


def price_view(conn, ticker, source, basis, now, schedule, tables):
    sessions, calendar = schedule(ticker, None, 2, now=now)
    # An intraday/non-session record isn't used even if it is the most recent cache row.
    local_day = now.astimezone(ZoneInfo(market.MARKET_TZ[ticker[:2]])).date().isoformat()
    params = ticker, source, basis
    cache = conn.execute(
        'SELECT MAX(day) FROM bars WHERE symbol=? AND source=? AND basis=? AND day<=?',
        (*params, local_day)).fetchone()[0]
    sync = conn.execute(
        'SELECT attempted_at,outcome FROM price_runs WHERE symbol=? AND source=? AND basis=?',
        params).fetchone() if 'price_runs' in tables else None
    if not sessions:
        return cache, None, calendar, sync, '日历不可用，未计算涨跌', None
    recent = sessions[-1]
    if len(sessions) < 2:
        return cache, recent, calendar, sync, '前一交易日无法确认，未计算涨跌', None
    before = sessions[-2]
    rows = {day: (close, currency) for day, close, currency in conn.execute(
        'SELECT day,close,currency FROM bars WHERE symbol=? AND source=? AND basis=? AND day IN (?,?)',
        (*params, before, recent))}
    state = ('最近交易日日线未到' if recent not in rows else '缺少前一交易日日线')
    if before not in rows or recent not in rows:
        return cache, recent, calendar, sync, state + '，未计算涨跌', None
    a, cur0 = rows[before]
    b, cur1 = rows[recent]
    if cur0 != cur1:
        return cache, recent, calendar, sync, '两个交易日币种不一致，未计算涨跌', None
    try:
        a, b = Decimal(a), Decimal(b)
        if not (a.is_finite() and b.is_finite() and a > 0 and b > 0):
            raise InvalidOperation
        pct = (b / a - 1) * 100
    except (ArithmeticError, ValueError):
        return cache, recent, calendar, sync, '收盘价无效，未计算涨跌', None
    if basis == 'raw' and abs(pct) >= RAW_GUARD:
        state = f'未复权变动 {pct:+.2f}%，需核对拆股、分红或数据异常；不计入异动榜'
        return cache, recent, calendar, sync, state, None
    state = f'{before} → {recent}：{pct:+.2f}%（{b} {cur1}）'
    return cache, recent, calendar, sync, state, pct


def disclosure_view(conn, ticker, now, local_today, initial_days, table_names):
    previous = None
    if 'report_watch' in table_names:
        previous = conn.execute('SELECT reported_at FROM report_watch WHERE symbol=?', (ticker,)).fetchone()
        previous = stamp(previous[0]) if previous else None
    cutoff = (local_today - timedelta(days=initial_days - 1)).isoformat()
    source = 'CNINFO' if ticker.startswith('CN:') else 'SEC EDGAR'
    state = '从未同步；无法判断有无新披露'
    if 'disclosure_runs' in table_names:
        run = conn.execute(
            'SELECT attempted_at,query_start,query_end,outcome,note FROM disclosure_runs WHERE symbol=? AND source=?',
            (ticker, source)).fetchone()
        if run:
            when, start, end, outcome, note = run
            attempt = stamp(when)
            end_label = local_today.isoformat()
            expected_start = (previous.astimezone(ZoneInfo(market.MARKET_TZ[ticker[:2]])).date().isoformat()
                              if previous else cutoff)
            state = f'{outcome} · {when} · 查询 {start} 至 {end}'
            if outcome != '成功':
                state += '；旧缓存保留，覆盖未确认'
            else:
                if previous and (not attempt or attempt <= previous):
                    state += '；上次日报后未重新同步'
                if end < end_label or start > expected_start or '范围可能不完整' in note:
                    state += '；查询窗口未确认覆盖本期'
                state += f'；{note}'
    if 'disclosures' not in table_names:
        return previous, state, [], []
    seen = ('AND NOT EXISTS (SELECT 1 FROM report_seen s WHERE s.symbol=d.symbol '
            'AND s.source=d.source AND s.doc_id=d.doc_id)' if 'report_seen' in table_names else '')
    docs, consumed = [], []
    # Keep the official filing date and actual publication/acceptance distinct.
    # Only timed events can be shown before their official filing day.
    for doc, day, when, kind, title, url in conn.execute(
        'SELECT doc_id,filing_day,published_at,kind,title,url FROM disclosures d '
        f'WHERE symbol=? AND source=? {seen} ORDER BY filing_day DESC,published_at DESC,doc_id',
        (ticker, source)):
        published = stamp(when)
        if (published and published > now) or (not published and day > local_today.isoformat()):
            continue
        consumed.append((ticker, source, doc))
        if previous is None and day < cutoff:
            continue  # First run establishes a baseline for older records already in cache.
        delayed = previous is not None and (
            published <= previous if published else day < previous.astimezone(
                ZoneInfo(market.MARKET_TZ[ticker[:2]])).date().isoformat())
        docs.append((source, day, published, kind, title, url, delayed))
    return previous, state, docs, consumed


def build(conn, sources, basis, threshold, initial_days, now=None, schedule=market.expected_sessions):
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'bars', 'watchlist'} <= tables:
        raise ValueError('不是 Stock Research Lab 数据库')
    lines = ['# A 股 / 美股自选日报', '', f'生成时间（UTC）：{utc_text(now)}。',
             '只读取本地缓存，不自动拉取；价格仅比较同源、同复权口径的相邻已完成交易日。', '']
    if any(s == 'synthetic' for s in sources.values()):
        lines += ['> 包含合成示例行情，不是真实交易数据。', '']
    watched, seen_keys = [], []
    for prefix, market_title in SECTIONS.items():
        lines += [f'## {market_title}', '']
        source = sources[prefix]
        local_today = now.astimezone(ZoneInfo(market.MARKET_TZ[prefix])).date()
        lines += [f'市场本地日期：{local_today}；行情来源：`{source}`；口径：`{basis}`。', '']
        targets = conn.execute('SELECT symbol,name FROM watchlist WHERE symbol LIKE ? ORDER BY symbol',
                               (prefix + ':%',)).fetchall()
        if not targets:
            lines += ['未添加该市场的自选标的。', '']
            continue
        movers, price_lines, disclosure_lines = [], [], []
        comparable = 0
        for ticker, name in targets:
            watched.append(ticker)
            caption = f'{ticker} {md(name)}'
            cache, expected, calendar, sync, state, pct = price_view(conn, ticker, source, basis, now, schedule, tables)
            price_lines.append(f'- **{caption}**：{state}。应到 {expected or "未知"}；'
                               f'缓存最新日期 {cache or "无"}；日历 {md(calendar)}。')
            if sync:
                price_lines.append(f'  - 行情同步：{md(sync[1])} · {md(sync[0])}。')
            else:
                price_lines.append('  - 无行情同步记录（手动 CSV 导入不算同步）。')
            if pct is not None:
                comparable += 1
                if abs(pct) >= threshold:
                    movers.append((abs(pct), ticker, caption, expected, pct))
            previous, d_state, docs, consumed = disclosure_view(conn, ticker, now, local_today, initial_days, tables)
            seen_keys.extend(consumed)
            scope = f'首次列近 {initial_days} 个自然日' if not previous else f'上次日报 {utc_text(previous)}'
            disclosure_lines.append(f'- **{caption}**：{scope}；{md(d_state)}。')
            if not docs:
                disclosure_lines.append('  - 本地缓存无新增披露；不代表市场没有披露。')
            for d_source, day, published, kind, title, url, late in docs:
                time_label = (('SEC 接收' if d_source == 'SEC EDGAR' else '发布时间') + f' {utc_text(published)}'
                              if published else '仅有日期')
                late_label = '；本次首次见到的旧披露' if late else ''
                disclosure_lines.append(f'  - {md(title)} · {md(kind)} · {d_source} · 官方日期 {day}'
                                        f'；{time_label}{late_label} · {original(d_source, url)}')
        lines += [f'### 行情异动（绝对涨跌 ≥ {threshold}%）', '']
        if movers:
            lines.extend(f'- **{caption}**：{pct:+.2f}%（{expected}）'
                         for _, _, caption, expected, pct in sorted(movers, key=lambda row: (-row[0], row[1])))
        elif comparable:
            lines.append('可比较的行情里，没有达到阈值的标的。')
        else:
            lines.append('没有可纳入异动榜的行情；请查看数据状态。')
        lines += ['', '### 行情与数据缺口', '', *price_lines, '', '### 本地新增披露', '', *disclosure_lines, '']
    return '\n'.join(lines), watched, seen_keys


def save(conn, output, sources, basis, threshold, initial_days):
    """Publish a complete new file, then commit dedup state. Never overwrite."""
    output = output.expanduser()
    output.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(output):
        raise FileExistsError(f'日报已存在，不覆盖：{output}')
    conn.executescript(SCHEMA)
    tmp = None
    published = False
    try:
        conn.execute('BEGIN IMMEDIATE')
        now = datetime.now(timezone.utc)
        body, watched, keys = build(conn, sources, basis, threshold, initial_days, now)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n', dir=output.parent,
                                         prefix='.stocklab-', delete=False) as f:
            tmp = f.name
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        conn.executemany('INSERT OR IGNORE INTO report_seen VALUES (?,?,?)', keys)
        conn.executemany('INSERT INTO report_watch VALUES (?,?) ON CONFLICT(symbol) '
                         'DO UPDATE SET reported_at=excluded.reported_at',
                         [(ticker, utc_text(now)) for ticker in watched])
        os.link(tmp, output)  # Atomic and exclusive on the same filesystem.
        published = True
        directory = os.open(output.parent, os.O_RDONLY)
        try:
            try:
                os.fsync(directory)
            except OSError as exc:
                if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                    raise
        finally:
            os.close(directory)
        conn.commit()
    except Exception as exc:
        conn.rollback()
        if published:
            raise OSError(f'日报文件已写入 {output}，但未确认去重进度；下一次可能重复') from exc
        raise
    finally:
        if tmp:
            os.unlink(tmp)
