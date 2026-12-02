"""Read-only company disclosures from CNINFO via AKShare and SEC EDGAR."""
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit
from urllib.request import Request, urlopen

CN_TZ = timezone(timedelta(hours=8))
CN_DETAIL = 'https://www.cninfo.com.cn/new/disclosure/detail'
SEC_TICKERS = 'https://www.sec.gov/files/company_tickers.json'
SEC_ARCHIVE = 'https://www.sec.gov/Archives/edgar/data'
SEC_FORMS = ('10-K', '10-Q', '8-K', '20-F', '40-F', '6-K')
SCHEMA = """
CREATE TABLE IF NOT EXISTS disclosures (
 symbol TEXT NOT NULL, source TEXT NOT NULL, doc_id TEXT NOT NULL,
 filing_day TEXT NOT NULL, published_at TEXT, kind TEXT NOT NULL,
 title TEXT NOT NULL, url TEXT NOT NULL, seen_at TEXT NOT NULL,
 PRIMARY KEY(symbol,source,doc_id)
);
CREATE INDEX IF NOT EXISTS disclosure_days ON disclosures(symbol,filing_day DESC);
CREATE TABLE IF NOT EXISTS disclosure_runs (
 symbol TEXT PRIMARY KEY, source TEXT NOT NULL, attempted_at TEXT NOT NULL,
 query_start TEXT NOT NULL, query_end TEXT NOT NULL, outcome TEXT NOT NULL,
 row_count INTEGER, note TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Record:
    doc_id: str
    filing_day: str
    published_at: str | None
    kind: str
    title: str
    url: str


def clean(value):
    return ' '.join(str(value).split())


def iso_day(value):
    value = str(value)
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError('日期须为 YYYY-MM-DD')
    return value


def cn_time(value):
    if re.fullmatch(r'[0-9]{13}', str(value)):
        dt = datetime.fromtimestamp(int(value) / 1000, CN_TZ)
    elif re.fullmatch(r'\d{4}-\d{2}-\d{2}', str(value)):
        return iso_day(value), None
    else:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        dt = dt.replace(tzinfo=CN_TZ) if dt.tzinfo is None else dt.astimezone(CN_TZ)
    return dt.date().isoformat(), dt.isoformat(timespec='seconds')


def cn_kind(title):
    if re.search(r'(?:年度|半年度|第一季度|第三季度|一季度|三季度|中期)报告(?:摘要)?(?:[（(](?:修订|更正)版[）)])?$',
                 title) and not any(x in title for x in ('关于', '问询', '披露', '意见')):
        return '定期报告（标题初筛）'
    return '公告'


def _cn_url(value):
    try:
        url = urlsplit(str(value))
        if (url.scheme in ('http', 'https') and url.netloc in
                ('www.cninfo.com.cn', 'cninfo.com.cn', 'static.cninfo.com.cn')
                and not any(x in str(value) for x in ('\\', '\r', '\n', '\t'))):
            query = urlencode(parse_qsl(url.query, keep_blank_values=True))
            return 'https://' + url.netloc + quote(url.path, safe='/%') + ('?' + query if query else '')
    except ValueError:
        pass
    return ''


def cn_records(code, start, end, loader=None):
    if loader is None:
        try:
            child = subprocess.run([sys.executable, __file__, code, start, end],
                                   capture_output=True, text=True, timeout=35, check=False)
        except subprocess.TimeoutExpired:
            raise ValueError('巨潮资讯查询超过 35 秒；没有覆盖既有缓存') from None
        if child.returncode:
            detail = child.stdout.strip()
            if child.returncode == 2:
                raise ValueError('请先安装或更新 AKShare：python3 -m pip install -U akshare')
            if re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,80}', detail):
                raise ValueError(f'巨潮资讯查询失败（{detail}）；没有覆盖既有缓存')
            raise ValueError('巨潮资讯查询进程失败；没有覆盖既有缓存')
        try:
            result = json.loads(child.stdout)
            if 'error' in result:
                raise ValueError(result['error'])
            return [Record(**row) for row in result['rows']], result['note']
        except (KeyError, TypeError, json.JSONDecodeError):
            raise ValueError('巨潮资讯查询返回格式异常；没有覆盖既有缓存') from None
    try:
        frame = loader(symbol=code, market='沪深京', start_date=start.replace('-', ''),
                       end_date=end.replace('-', ''))
        records = {}
        for row in frame.to_dict(orient='records'):
            row_code = row.get('代码', row.get('secCode', ''))
            if re.fullmatch(r'\d{1,6}', str(row_code)) and str(row_code).zfill(6) != code:
                continue
            if not re.fullmatch(r'\d{1,6}', str(row_code)):
                raise ValueError('无有效证券代码')
            day, stamp = cn_time(row.get('公告时间', row.get('announcementTime')))
            if not start <= day <= end:
                continue
            title = clean(row.get('公告标题', row.get('announcementTitle', '')))
            if not title or title in ('None', 'nan'):
                raise ValueError('无标题')
            link = _cn_url(row.get('公告链接', ''))
            aid = str(row.get('announcementId', ''))
            org = str(row.get('orgId', ''))
            if not aid and link:
                aid = parse_qs(urlsplit(link).query).get('announcementId', [''])[0]
            if not link and re.fullmatch(r'\d+', aid) and re.fullmatch(r'[A-Za-z0-9_-]+', org):
                link = CN_DETAIL + '?' + urlencode(dict(stockCode=code, announcementId=aid,
                                                         orgId=org, announcementTime=day))
            if not link:
                raise ValueError('缺少可信的公告原文链接')
            doc_id = aid if re.fullmatch(r'\d+', aid) else link
            records[doc_id] = Record(doc_id, day, stamp, cn_kind(title), title, link)
        note = '巨潮资讯按请求日期返回；不保证交易所全量覆盖'
        if not records:
            note += '；源返回或过滤后无记录，不代表没有公告'
        return list(records.values()), note
    except Exception as exc:
        raise ValueError(f'巨潮资讯 / AKShare 读取或字段校验失败（{type(exc).__name__}）；没有覆盖既有缓存') from exc


def sec_getter(contact):
    if not re.fullmatch(r'[A-Za-z0-9.!#$%&*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', contact or '') or not contact.isascii():
        raise ValueError('SEC 查询需要设置 STOCKLAB_SEC_CONTACT 为你的联系邮箱；它不是 API 密钥')
    last = None

    def get(url):
        nonlocal last
        if last is not None:
            time.sleep(max(0, 0.25 - (time.monotonic() - last)))
        last = time.monotonic()
        req = Request(url, headers={'User-Agent': f'StockResearchLab {contact}', 'Accept': 'application/json'})
        try:
            with urlopen(req, timeout=15) as response:
                data = response.read(10_000_001)
            if len(data) > 10_000_000:
                raise ValueError('SEC 响应超过 10 MB')
            return json.loads(data)
        except HTTPError as exc:
            if exc.code == 429:
                raise ValueError('SEC 限流（HTTP 429）；稍后手动重试，已有缓存保留') from None
            if exc.code == 403:
                raise ValueError('SEC 拒绝请求（HTTP 403）；核对联系邮箱和网络，已有缓存保留') from None
            raise ValueError(f'SEC HTTP {exc.code}；不会自动重试，已有缓存保留') from None
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f'SEC 网络或响应失败（{type(exc).__name__}）') from exc

    return get


def sec_records(code, start, end, cik=None, get=None, all_forms=False):
    if get is None:
        get = sec_getter(os.getenv('STOCKLAB_SEC_CONTACT'))
    try:
        if cik is None:
            tickers = get(SEC_TICKERS)
            comparable = lambda x: str(x).upper().replace('.', '-')
            matches = {str(v['cik_str']) for v in tickers.values()
                       if comparable(v['ticker']) == comparable(code)}
            if len(matches) != 1:
                raise ValueError('代码未能唯一映射到 SEC CIK；核对后可使用 --cik')
            cik = matches.pop()
        if not re.fullmatch(r'[0-9]{1,10}', str(cik)) or int(cik) == 0:
            raise ValueError('CIK 须为 1–10 位数字，不能为 0')
        cik = int(cik)
        submit = get(f'https://data.sec.gov/submissions/CIK{cik:010d}.json')
        if int(submit['cik']) != cik:
            raise ValueError('SEC 响应的 CIK 与请求不一致')
        ticker_set = {str(x).upper().replace('.', '-') for x in submit.get('tickers', [])}
        if ticker_set and code.upper().replace('.', '-') not in ticker_set:
            raise ValueError('指定代码与 SEC 发行人当前股票代码不匹配')
        recent = submit['filings']['recent']
        fields = ('accessionNumber', 'filingDate', 'form', 'primaryDocument')
        amounts = [len(recent[k]) for k in fields]
        if len(set(amounts)) != 1:
            raise ValueError('SEC 最近文件列长度不一致')
        accepted = recent.get('acceptanceDateTime', [])
        records = {}
        available = [iso_day(x) for x in recent['filingDate']]
        for idx, (acc, filed, form, doc) in enumerate(zip(*(recent[k] for k in fields))):
            if not start <= filed <= end or (not all_forms and form.split('/')[0] not in SEC_FORMS):
                continue
            if not re.fullmatch(r'\d{10}-\d{2}-\d{6}', acc):
                raise ValueError('SEC accession 格式异常')
            stamp = None
            if idx < len(accepted) and accepted[idx]:
                dt = datetime.fromisoformat(accepted[idx].replace('Z', '+00:00'))
                if dt.tzinfo is not None:
                    stamp = dt.astimezone(timezone.utc).isoformat(timespec='seconds')
            base = f'{SEC_ARCHIVE}/{cik}/{acc.replace("-", "")}/'
            link = (base + quote(doc, safe='') if re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', doc or '')
                    else base + acc + '-index.htm')
            issuer = clean(submit.get('name') or code)
            records[acc] = Record(acc, filed, stamp, clean(form), f'{issuer} | {clean(form)}', link)
        note = '仅查 EDGAR recent 批次，未下载归档分片；' + (
                f'批次最早申报日 {min(available)}' if available else '批次为空')
        if available and start < min(available) and submit['filings'].get('files'):
            note += '；请求范围可能不完整'
        note += '；' + ('本次读取全部表格' if all_forms else '本次只读取常用表格及修订')
        return list(records.values()), note
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError('SEC 响应字段异常，未覆盖既有缓存') from exc


def current_range(start, end):
    today = date.today()
    end = iso_day(end) if end else today.isoformat()
    start = iso_day(start) if start else (date.fromisoformat(end) - timedelta(days=30)).isoformat()
    if not 0 <= (date.fromisoformat(end) - date.fromisoformat(start)).days <= 90:
        raise ValueError('单次日期跨度为 0–90 天，开始不得晚于结束')
    if end > today.isoformat():
        raise ValueError('结束日期不能晚于本机日期')
    return start, end


def _upsert_run(conn, ticker, source, now, start, end, outcome, rows, note):
    conn.execute('INSERT INTO disclosure_runs VALUES (?,?,?,?,?,?,?,?) '
                 'ON CONFLICT(symbol) DO UPDATE SET source=excluded.source,attempted_at=excluded.attempted_at,'
                 'query_start=excluded.query_start,query_end=excluded.query_end,outcome=excluded.outcome,'
                 'row_count=excluded.row_count,note=excluded.note',
                 (ticker, source, now, start, end, outcome, rows, note))


def sync(conn, ticker, start, end, adapter, source):
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    conn.executescript(SCHEMA)
    try:
        rows, note = adapter()
    except ValueError:
        with conn:
            _upsert_run(conn, ticker, source, now, start, end, '失败', None, '旧缓存保留，不代表没有公告')
        raise
    with conn:
        conn.executemany('INSERT INTO disclosures VALUES (?,?,?,?,?,?,?,?,?) '
                         'ON CONFLICT(symbol,source,doc_id) DO UPDATE SET filing_day=excluded.filing_day,'
                         'published_at=excluded.published_at,kind=excluded.kind,title=excluded.title,'
                         'url=excluded.url,seen_at=excluded.seen_at',
                         [(ticker, source, r.doc_id, r.filing_day, r.published_at, r.kind, r.title, r.url, now)
                          for r in rows])
        _upsert_run(conn, ticker, source, now, start, end, '成功', len(rows), note)
    return len(rows), note


def show(conn, ticker=None, limit=20, since=None):
    conn.executescript(SCHEMA)
    targets = ([ticker] if ticker else [r[0] for r in conn.execute(
        "SELECT symbol FROM watchlist WHERE symbol LIKE 'CN:%' OR symbol LIKE 'US:%' ORDER BY symbol")])
    if not targets:
        print('自选中没有 A 股或美股。')
    for key in targets:
        status = conn.execute('SELECT source,attempted_at,query_start,query_end,outcome,row_count,note '
                              'FROM disclosure_runs WHERE symbol=?', (key,)).fetchone()
        print(key + ' | ' + (' | '.join('—' if x is None else str(x) for x in status) if status else '从未同步'))
        rows = conn.execute('SELECT filing_day,published_at,kind,title,url FROM disclosures '
                            'WHERE symbol=? AND filing_day>=? '
                            'ORDER BY filing_day DESC,published_at DESC,doc_id DESC LIMIT ?',
                            (key, since or '0001-01-01', limit)).fetchall()
        for day, when, kind, title, url in rows:
            print(f'  {day} | {when or "仅日期"} | {kind} | {title}\n  {url}')
        if not rows:
            print('  本地暂无匹配记录。')

if __name__ == '__main__':
    if len(sys.argv) != 4:
        raise SystemExit(2)
    try:
        from akshare import stock_zh_a_disclosure_report_cninfo
    except ImportError:
        raise SystemExit(2)
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        rows, note = cn_records(*sys.argv[1:], loader=stock_zh_a_disclosure_report_cninfo)
        print(json.dumps({'rows': [asdict(r) for r in rows], 'note': note}, ensure_ascii=True))
    except ValueError as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=True))
