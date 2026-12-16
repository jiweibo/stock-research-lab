"""U.S. close-price adapter and local exchange-session freshness checks."""
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

AV_ENDPOINT = 'https://www.alphavantage.co/query'
AV_SOURCE = 'alpha-vantage'
DEFAULT_SOURCE = {'CN': 'akshare-tx', 'US': AV_SOURCE}
MARKET_TZ = {'CN': 'Asia/Shanghai', 'US': 'America/New_York'}
CLOSE_BUFFER = timedelta(minutes=90)
SCHEMA = """
CREATE INDEX IF NOT EXISTS bars_by_symbol ON bars(symbol,source,basis,day);
CREATE TABLE IF NOT EXISTS price_runs (
 symbol TEXT NOT NULL, source TEXT NOT NULL, basis TEXT NOT NULL,
 attempted_at TEXT NOT NULL, outcome TEXT NOT NULL, changed INTEGER,
 PRIMARY KEY(symbol,source,basis)
);
"""


def calendar_name(ticker):
    market, code = ticker.split(':', 1)
    if market == 'US':
        return 'XNYS', 'XNYS（美国股票市场参考）'
    if market == 'CN' and code.startswith(('60', '68')):
        return 'XSHG', 'XSHG'
    if market == 'CN' and code.startswith(('00','30')):
        return 'XSHE', 'XSHE'
    return None, '不支持的交易所/代码段（本版不猜测北交所日历）'


def session_calendar(ticker, loader=None):
    name, description = calendar_name(ticker)
    if not name:
        return None, description
    if loader is None:
        try:
            import exchange_calendars as xcals
        except ImportError:
            return None, '缺少交易日历：python3 -m pip install exchange-calendars'
        loader = xcals.get_calendar
    try:
        cal = loader(name)
    except (KeyError, ValueError):
        if name != 'XSHE':
            return None, f'{name} 日历不可用'
        # Only a market-wide holiday reference, never a claim about an individual listing.
        try:
            cal = loader('XSHG')
        except (KeyError, ValueError):
            return None, 'XSHE / XSHG 日历不可用'
        description = 'XSHG（深圳参考；非该证券交易状态）'
    except Exception as exc:
        if name != 'XSHE' or type(exc).__name__ not in ('InvalidCalendarName','InvalidCalendarNameError'):
            return None, f'{name} 日历不可用（{type(exc).__name__}）'
        try:
            cal = loader('XSHG')
        except Exception:
            return None, 'XSHE / XSHG 日历不可用'
        description = 'XSHG（深圳参考；非该证券交易状态）'
    return cal, description


def completed_sessions(ticker, start, end, now=None, loader=None):
    """Market-local ISO dates for completed sessions, or a reason it is unknown."""
    now = now or datetime.now(timezone.utc)
    market = ticker.split(':', 1)[0]
    local = now.astimezone(ZoneInfo(MARKET_TZ.get(market, 'UTC'))).date()
    if date.fromisoformat(end) > local:
        return None, '日期晚于该市场本地日期，无法判断'
    cal, description = session_calendar(ticker, loader)
    if cal is None:
        return None, description
    try:
        if date.fromisoformat(start) < cal.first_session.date() or date.fromisoformat(end) > cal.last_session.date():
            # The calendar API may silently clip ranges at the edges.
            return None, f'{description} 日历不覆盖完整区间'
        usable = [session.date().isoformat() for session in cal.sessions_in_range(start, end)
                  if session.date() < local or cal.session_close(session) + CLOSE_BUFFER <= now]
    except Exception as exc:
        return None, f'{description} 日历不覆盖该区间或不可用（{type(exc).__name__}）'
    return usable, description


def expected_sessions(ticker, as_of, count, now=None, loader=None):
    """Return most recent completed sessions and calendar description, or unknown."""
    now = now or datetime.now(timezone.utc)
    market = ticker.split(':', 1)[0]
    end = date.fromisoformat(as_of) if as_of else now.astimezone(
        ZoneInfo(MARKET_TZ.get(market, 'UTC'))).date()
    start = end - timedelta(days=count * 3 + 20)
    usable, description = completed_sessions(ticker, start.isoformat(), end.isoformat(), now, loader)
    if usable is None:
        return None, description
    if not usable:
        return None, '找不到已收盘的交易日'
    return usable[-count:], description


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# This provider puts its credential in the URL. Only contact the configured host.
urlopen = build_opener(_NoRedirect()).open


def av_get(query, key):
    # Never let HTTP errors expose a URL containing the API key.
    url = AV_ENDPOINT + '?' + urlencode(dict(query, apikey=key))
    try:
        calendar = query.get('function') == 'EARNINGS_CALENDAR'
        accept = 'text/csv' if calendar else 'application/json'
        with urlopen(Request(url, headers={'Accept': accept}), timeout=12) as res:
            data = res.read(1_000_001)
        if len(data) > 1_000_000:
            raise ValueError('Alpha Vantage 响应超过 1 MB')
        return data.decode("utf-8-sig") if calendar else json.loads(data)
    except HTTPError as exc:
        if exc.code == 429:
            raise ValueError('Alpha Vantage 限流；请稍后再试，不自动重试') from None
        raise ValueError(f'Alpha Vantage HTTP {exc.code}；旧缓存保留') from None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f'Alpha Vantage 网络或格式错误（{type(exc).__name__}）') from None


def us_bars(code, validator, start=None, end=None, key=None, get=None, now=None, sessions=expected_sessions):
    ticker = 'US:' + code
    if not re.fullmatch(r'[A-Z][A-Z0-9]{0,7}(?:[.-][A-Z])?', code):
        raise ValueError('美股在线日线只支持普通股票代码及单字母类别后缀；其他标的请用 CSV')
    key = key if key is not None else os.getenv('STOCKLAB_AV_KEY', '')
    if not re.fullmatch(r'[A-Za-z0-9]{1,100}', key):
        raise ValueError('请设置 STOCKLAB_AV_KEY 环境变量；不要把密钥发到聊天里')
    if key == 'demo' and code != 'IBM':
        raise ValueError('官方 demo 密钥只用于 US:IBM 演示')
    now = now or datetime.now(timezone.utc)
    market_day = now.astimezone(ZoneInfo(MARKET_TZ['US'])).date()
    local_end = end or market_day.isoformat()
    if date.fromisoformat(local_end) > market_day:
        raise ValueError('结束日期晚于美东本地日期')
    if start and start > local_end:
        raise ValueError('开始日期晚于结束日期')
    if local_end == market_day.isoformat():
        usable, _ = sessions(ticker, local_end, 1, now=now)
        local_end = usable[-1] if usable else (market_day - timedelta(days=1)).isoformat()
    if start and start > local_end:
        raise ValueError('指定区间暂无达到收盘缓冲的日期')
    getter = get or av_get
    expected_code = code.replace('.', '-')
    raw = getter({'function': 'TIME_SERIES_DAILY', 'symbol': expected_code}, key)
    if not isinstance(raw, dict):
        raise ValueError('Alpha Vantage 响应结构异常')
    if 'Time Series (Daily)' not in raw:
        msg = ' '.join(str(raw.get(k, '')) for k in ('Note','Information','Error Message')).lower()
        if any(x in msg for x in ('rate limit','frequency','requests per day','api call frequency')):
            raise ValueError('Alpha Vantage 调用额度或频率受限；不自动重试')
        raise ValueError('Alpha Vantage 没有返回日线；请核对标的、密钥或订阅权限')
    try:
        returned = raw['Meta Data']['2. Symbol']
        if returned.upper().replace('.', '-') != expected_code:
            raise ValueError('Alpha Vantage 返回标的与请求不一致')
        series = raw['Time Series (Daily)']
        if not isinstance(series, dict) or len(series) > 100:
            raise ValueError('Alpha Vantage 日线数据结构或条数异常')
        all_rows = sorted(validator(ticker, day, data['4. close'], 'USD') for day, data in series.items())
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError('Alpha Vantage 日线字段不完整；旧缓存保留') from exc
    if not all_rows:
        raise ValueError('没有收到日线；旧缓存保留')
    earliest, latest = all_rows[0][1], all_rows[-1][1]
    rows = [r for r in all_rows if r[1] <= local_end and (not start or r[1] >= start)]
    if not rows:
        raise ValueError(f'日期范围内没有可用的已收盘记录；源实际覆盖 {earliest} 至 {latest}')
    note = f'源实际返回 {earliest} 至 {latest}（最多 100 条）'
    if start and start < earliest:
        note += '；起点早于源返回范围，旧历史建议用 CSV'
    return rows, note


def sync_prices(conn, ticker, source, adapter, writer):
    stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
    conn.executescript(SCHEMA)

    def status(state, changed):
        conn.execute('INSERT OR REPLACE INTO price_runs VALUES (?,?,?,?,?,?)',
                     (ticker, source, 'raw', stamp, state, changed))
    try:
        rows, note = adapter()
        changes = writer(conn, rows, source, 'raw', commit=False)
        status('成功', changes)
        conn.commit()
    except (ValueError, OSError):
        conn.rollback()
        with conn:
            status('失败（旧缓存保留）', None)
        raise
    return changes, len(rows), note


def price_status(conn, ticker, source, basis, as_of=None, window=10, now=None, schedule=expected_sessions):
    now = now or datetime.now(timezone.utc)
    source = source or DEFAULT_SOURCE.get(ticker.split(':', 1)[0])
    if not source:
        raise ValueError('非 A 股/美股需明确指定 --source')
    market = ticker.split(':', 1)[0]
    end = as_of or now.astimezone(ZoneInfo(MARKET_TZ.get(market, 'UTC'))).date().isoformat()
    conn.executescript(SCHEMA)
    recent = schedule(ticker, as_of, window, now=now)
    sessions, info = recent
    row = conn.execute('SELECT MIN(day), MAX(day), COUNT(DISTINCT currency), MAX(imported_at) FROM bars '
                       'WHERE symbol=? AND source=? AND basis=? AND day<=?', (ticker, source, basis, end)).fetchone()
    first, latest, currencies, changed_at = row
    sync = conn.execute('SELECT attempted_at,outcome FROM price_runs WHERE symbol=? AND source=? AND basis=?',
                        (ticker, source, basis)).fetchone()
    result = dict(symbol=ticker, source=source, basis=basis, calendar=info, latest=latest,
                  expected=sessions[-1] if sessions else None, missing=[], off_calendar=[],
                  currency_conflict=currencies > 1, cache_updated_at=changed_at, last_sync=sync,
                  gaps_checked_from=None)
    if not latest:
        result['state'] = '无数据'
    elif not sessions:
        result['state'] = '日历不可用，未知'
    else:
        seen = {r[0] for r in conn.execute('SELECT day FROM bars WHERE symbol=? AND source=? AND basis=? '
                                          'AND day BETWEEN ? AND ?', (ticker, source, basis, sessions[0], end))}
        result['gaps_checked_from'] = max(first, sessions[0])
        result['missing'] = [d for d in sessions if d >= first and d not in seen]
        result['off_calendar'] = sorted(seen - set(sessions))
        result['state'] = ('落后' if latest < sessions[-1] else '待核对'
                           if result['off_calendar'] or result['currency_conflict'] else '最新已到，但历史有缺口' if result['missing'] else '已覆盖最近应到日')
    return result


def print_status(result):
    r = result
    print(f"{r['symbol']} | {r['source']}/{r['basis']} | {r['state']} | "
          f"最近缓存 {r['latest'] or '—'} | 应到 {r['expected'] or '—'} | {r['calendar']}")
    if r['gaps_checked_from']:
        print('  检查自 ' + r['gaps_checked_from'] + '；缺口：' + (', '.join(r['missing']) or '无'))
    if r['off_calendar']:
        print('  非已完成交易日记录：' + ', '.join(r['off_calendar']))
    if r['currency_conflict']:
        print('  同一数据集含不同币种，需核对。')
    print(f"  缓存写入或修订 UTC：{r['cache_updated_at'] or '—'}")
    if r['last_sync']:
        print(f"  最近同步 UTC：{r['last_sync'][0]} | {r['last_sync'][1]}")
