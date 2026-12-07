"""Offline, versioned research snapshots with explicit decision cutoffs."""
import hashlib
import json
import re
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

import backtest as bt
import market_data as market

SCHEMA = 1
STRATEGY = 'pit-sma-total-return-v1'
MONEY = {'CN':'CNY','US':'USD'}
KEYS = {
    'listings': ('instrument_id','listing_id','source'),
    'prices': ('instrument_id','day','source'),
    'facts': ('instrument_id','metric','period_end','source'),
    'actions': ('instrument_id','source','id'),
}
FIELDSETS = {
    'listings': ('listing_id','symbol','from_day','until_day'),
    'prices': ('day','close'),
    'facts': ('metric','period_end','value'),
}
ROOT = Path(__file__).resolve().parent


def canonical(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False,default=str)


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode('utf-8')).hexdigest()


def read(path):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError('JSON 含重复字段')
        return obj
    with path.open(encoding='utf-8-sig') as file:
        return json.load(file, object_pairs_hook=unique, parse_constant=lambda x: (_ for _ in ()).throw(
            ValueError(f'JSON 不接受 {x}')))


def token(v):
    if not isinstance(v,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}',v):
        raise ValueError('标识或来源须为 1–64 位字母、数字、点、下划线或连字符')
    return v


def day(v):
    if not isinstance(v,str) or date.fromisoformat(v).isoformat() != v:
        raise ValueError('日期须为 YYYY-MM-DD')
    return v


def time(v):
    if not isinstance(v,str) or not re.fullmatch(
            r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)',v):
        raise ValueError('可用时间须包含秒和时区，例如 2025-07-01T20:30:00Z')
    return datetime.fromisoformat(v.replace('Z','+00:00')).astimezone(timezone.utc).isoformat(
        timespec='microseconds').replace('+00:00','Z')


def number(v, signed=False):
    if not isinstance(v,str) or not re.fullmatch(('-?' if signed else '')+r'[0-9]{1,12}(?:\.[0-9]{1,12})?',v):
        raise ValueError('数值须为十进制字符串，最多 12 位整数和 12 位小数')
    val = Decimal(v)
    if not signed and val <= 0:
        raise ValueError('价格、分红金额须大于零')
    return format(val.normalize(),'f') if val else '0'


def fields(obj, required):
    if not isinstance(obj,dict) or set(obj) != set(required):
        raise ValueError(f'字段须为：{", ".join(required)}')


def validate(data):
    fields(data,('schema_version','instruments',*KEYS))
    if type(data['schema_version']) is not int or data['schema_version'] != SCHEMA:
        raise ValueError('不支持研究数据版本')
    for section in ('instruments',*KEYS):
        if not isinstance(data[section],list):
            raise ValueError(f'{section} 须为列表')
    inst = {}
    for raw in data['instruments']:
        fields(raw,('id','market','currency','calendar_symbol'))
        ident = token(raw['id'])
        if ident in inst or raw['market'] not in MONEY or raw['currency'] != MONEY[raw['market']]:
            raise ValueError('证券 ID 重复或市场/币种不匹配')
        sym = raw['calendar_symbol']
        if not isinstance(sym,str) or not sym.startswith(raw['market']+':') or not market.calendar_name(sym)[0]:
            raise ValueError('calendar_symbol 必须指定已支持的交易所参考代码')
        inst[ident] = dict(raw)
    output = dict(schema_version=SCHEMA,instruments=[inst[k] for k in sorted(inst)])
    for section, key in KEYS.items():
        valid, seen = [], set()
        for raw in data[section]:
            common = ('instrument_id','source','available_at')
            if section == 'actions':
                extras = ('id','kind','effective_day')
                if not isinstance(raw,dict):
                    raise ValueError('公司行动须为对象')
                if raw.get('kind') == 'split':
                    extras += ('numerator','denominator')
                elif raw.get('kind') == 'cash_dividend':
                    extras += ('cash_per_share','pay_day')
                else:
                    raise ValueError('公司行动只接受 split 或 cash_dividend')
            else:
                extras = FIELDSETS[section]
            fields(raw,common+extras)
            ident = token(raw['instrument_id'])
            if ident not in inst:
                raise ValueError(f'未知证券 ID：{ident}')
            row = dict(raw,source=token(raw['source']),available_at=time(raw['available_at']))
            if section == 'listings':
                token(raw['listing_id'])
                symbol, start, end = raw['symbol'], day(raw['from_day']), raw['until_day']
                pattern = r'CN:[0-9]{6}' if inst[ident]['market']=='CN' else r'US:[A-Z0-9][A-Z0-9.-]{0,19}'
                if not isinstance(symbol,str) or not re.fullmatch(pattern,symbol) or (end is not None and day(end)<=start):
                    raise ValueError('历史代码或上市区间无效')
            elif section == 'prices':
                day(raw['day'])
                row['close']=number(raw['close'])
            elif section == 'facts':
                token(raw['metric'])
                from zoneinfo import ZoneInfo
                period=day(raw['period_end'])
                local_available=datetime.fromisoformat(row['available_at'].replace('Z','+00:00')).astimezone(
                    ZoneInfo(market.MARKET_TZ[inst[ident]['market']])).date().isoformat()
                if period>local_available:
                    raise ValueError('已公布财务事实不能早于报告期结束日')
                row['value']=number(raw['value'],signed=True)
            else:
                token(raw['id'])
                effective=day(raw['effective_day'])
                if raw['kind']=='split':
                    for k in ('numerator','denominator'):
                        if type(raw[k]) is not int or not 1 <= raw[k] <= 10_000:
                            raise ValueError('拆股比例无效')
                    if raw['numerator']==raw['denominator']:
                        raise ValueError('拆股比例不能为 1')
                else:
                    row['cash_per_share']=number(raw['cash_per_share'])
                    if day(raw['pay_day']) < effective:
                        raise ValueError('模拟派息日不能早于除息日')
            identity=tuple(row[k] for k in key)
            if section!='actions':
                identity+=(row['available_at'],)
            if identity in seen:
                raise ValueError(f'{section} 有重复版本：{identity}')
            seen.add(identity)
            valid.append(row)
        output[section]=sorted(valid,key=lambda row:tuple(row[k] for k in (*key,'available_at')))
    return output


def visible(rows, sec, at):
    latest={}
    for row in rows:
        if row['available_at']<=at:
            key=tuple(row[k] for k in KEYS[sec])
            found=latest.get(key)
            if found is None or row['available_at']>found['available_at']:
                latest[key]=row
    return [latest[k] for k in sorted(latest)]


def sessions(inst, start, end):
    cal,label=market.session_calendar(inst['calendar_symbol'])
    if cal is None:
        raise ValueError(label)
    if date.fromisoformat(start)<cal.first_session.date() or date.fromisoformat(end)>cal.last_session.date():
        raise ValueError(f'{label} 未覆盖完整研究区间')
    rows=[]
    for session in cal.sessions_in_range(start,end):
        stamp=cal.session_close(session)
        rows.append(dict(day=session.date().isoformat(),
                         close_at=time(stamp.isoformat(timespec='seconds')),
                         decision_at=time((stamp+market.CLOSE_BUFFER).isoformat(timespec='seconds'))))
    if not rows:
        raise ValueError('区间没有交易日')
    return rows,label


def validate_sessions(stamps, start, end):
    start, end = day(start), day(end)
    if start >= end:
        raise ValueError('冻结起始日期须早于结束日期')
    if not isinstance(stamps, list) or not stamps:
        raise ValueError('冻结交易日为空')
    days = []
    for stamp in stamps:
        fields(stamp, ('day', 'close_at', 'decision_at'))
        session_day = day(stamp['day'])
        close_at, decision_at = stamp['close_at'], stamp['decision_at']
        if time(close_at) != close_at or time(decision_at) != decision_at:
            raise ValueError('冻结时钟须使用规范 UTC 格式')
        close = datetime.fromisoformat(close_at.replace('Z', '+00:00'))
        decision = datetime.fromisoformat(decision_at.replace('Z', '+00:00'))
        if close.date().isoformat() != session_day or decision - close != market.CLOSE_BUFFER:
            raise ValueError('冻结收盘日期或决策时点无效')
        days.append(session_day)
    if days != sorted(set(days)) or not start <= days[0] <= days[-1] <= end:
        raise ValueError('冻结交易日顺序或范围错误')
    return days


def freeze(data, ident, source, listing_source, start, end, schedule=sessions, action_source=None):
    data=validate(data)
    selected=next((v for v in data['instruments'] if v['id']==ident),None)
    if selected is None:
        raise ValueError('快照主标的不存在')
    if day(start)>=day(end):
        raise ValueError('--start 须早于 --end')
    token(source)
    token(listing_source)
    action_source=token(source if action_source is None else action_source)
    window, label=schedule(selected,start,end)
    validate_sessions(window, start, end)
    body=dict(schema_version=SCHEMA,dataset=data,instrument_id=ident,price_source=source,listing_source=listing_source,
              action_source=action_source,window=dict(start=start,end=end),sessions=window,calendar=label)
    return dict(body,snapshot_sha256=fingerprint(body))


def open_snapshot(path):
    snap=read(path)
    keys=('schema_version','dataset','instrument_id','price_source','listing_source','action_source','window','sessions','calendar','snapshot_sha256')
    fields(snap,keys)
    if snap['schema_version']!=SCHEMA or fingerprint({k:v for k,v in snap.items() if k!='snapshot_sha256'})!=snap['snapshot_sha256']:
        raise ValueError('研究快照版本或 SHA-256 不匹配')
    checked=validate(snap['dataset'])
    if (type(snap['schema_version']) is not int or
            not any(x['id']==snap['instrument_id'] for x in checked['instruments'])):
        raise ValueError('冻结主标的无效')
    token(snap['price_source'])
    token(snap['listing_source'])
    token(snap['action_source'])
    if checked != snap['dataset']:
        raise ValueError('研究快照数据不是规范形式')
    fields(snap['window'],('start','end'))
    validate_sessions(snap['sessions'], snap['window']['start'], snap['window']['end'])
    return snap


def listing_at(rows, day_, at, source):
    known=visible((r for r in rows if r['source']==source),'listings',at)
    return [r for r in known if r['from_day']<=day_ and (r['until_day'] is None or day_<r['until_day'])]


def run_inputs(snap):
    ident = snap['instrument_id']
    return run_inputs_many(
        snap['dataset'], (ident,), snap['sessions'], price_source=snap['price_source'],
        listing_source=snap['listing_source'], action_source=snap['action_source'],
    )[ident]


def run_inputs_many(dataset, instrument_ids, stamps, *, price_source, listing_source, action_source):
    """Select PIT inputs for instruments sharing a session clock."""
    sources = dict(listings=listing_source, prices=price_source, actions=action_source)
    sections = {ident: {key: [] for key in sources} for ident in instrument_ids}
    instruments = {row['id']: row for row in dataset['instruments'] if row['id'] in sections}
    if instruments.keys() != sections.keys():
        raise ValueError('冻结主标的不存在')
    for section, source in sources.items():
        for row in dataset[section]:
            ident = row['instrument_id']
            if ident in sections and row['source'] == source:
                sections[ident][section].append(row)
    clock = {tick['day']: tick for tick in stamps}
    return {ident: _select_inputs(instruments[ident], parts, clock, listing_source)
            for ident, parts in sections.items()}


def _select_inputs(inst, sect, clock, listing_source):
    rows=defaultdict(list)
    for row in sect['prices']:
        rows[row['day']].append(row)
    first,last=min(clock),max(clock)
    actions=defaultdict(list)
    action_terms=set()
    for e in sect['actions']:
        d=e['effective_day']
        if not first<=d<=last:
            continue
        if d not in clock:
            raise ValueError(f'{d} 公司行动不在冻结交易日')
        if e['available_at']>clock[d]['close_at']:
            raise ValueError(f'{d} 公司行动晚于当日收盘才可用，本模型拒绝事后补入')
        if any(x['kind']=='split' for x in actions[d]) or (actions[d] and e['kind']=='split'):
            raise ValueError('同日拆股与其它公司行动的排序、股数口径未建模')
        if e['kind']=='cash_dividend' and e['pay_day']<=last and e['pay_day'] not in clock:
            raise ValueError('窗口内派息日必须属于冻结交易日，本模型不猜测入账时点')
        terms=(d,e['kind'],e.get('cash_per_share'),e.get('pay_day'),e.get('numerator'),e.get('denominator'))
        if terms in action_terms:
            raise ValueError('行动来源含重复经济条款，请核对后去重')
        action_terms.add(terms)
        actions[d].append(e)
    selected, marks, signal_marks = [], [], []
    for d, tick in clock.items():
        matches=listing_at(sect['listings'],d,tick['decision_at'],listing_source)
        if len(matches)!=1:
            raise ValueError(f'{d} 缺唯一、当时可见的上市代码；不跨越上市/退市缺口')
        current=[r for r in rows[d] if tick['close_at']<=r['available_at']<=tick['decision_at']]
        if not current:
            raise ValueError(f'{d} 没有在收盘至决策截止间可用的有效行情')
        quote=max(current,key=lambda x:x['available_at'])
        close=Decimal(quote['close'])
        factor=Decimal(1)
        cash=Decimal(0)
        for event in actions[d]:
            if event['kind']=='split':
                factor=Decimal(event['numerator'])/Decimal(event['denominator'])
            else:
                cash+=Decimal(event['cash_per_share'])
        if marks:
            realized_ratio=(close*factor+cash)/marks[-1]
            if abs(realized_ratio-1)>=Decimal('0.35'):
                raise ValueError(f'{d} 考虑已知公司行动后仍大幅跳变，请核对行情与公司行动覆盖')
            signal_marks.append(signal_marks[-1]*realized_ratio)
        else:
            signal_marks.append(Decimal(100))
        marks.append(close)
        selected.append(dict(**tick,symbol=matches[0]['symbol'],listing_available_at=matches[0]['available_at'],
                             close=quote['close'],price_available_at=quote['available_at'],
                             action_ids=[a['id'] for a in actions[d]]))
    return inst, selected, marks, signal_marks, actions


def inspect(snap, at, effective_day):
    at=time(at)
    data=snap['dataset']
    day(effective_day)
    return dict(snapshot_sha256=snap['snapshot_sha256'], available_at_or_before=at,
                listing_day=effective_day,
                active_listings=listing_at(data['listings'],effective_day,at,snap['listing_source']),
                facts=visible(data['facts'],'facts',at),
                announced_actions=visible(data['actions'],'actions',at))


def engine():
    return dict(strategy=STRATEGY, project_version=(ROOT/'VERSION').read_text().strip(),
                source_sha256={name:hashlib.sha256((ROOT/name).read_bytes()).hexdigest()
                               for name in ('research_data.py','backtest.py')})


def replay(snap, split, settings):
    from decimal import Context
    day(split)
    window=snap['window']
    if not window['start']<split<window['end']:
        raise ValueError('--split 须在冻结开始、结束之间')
    with localcontext(Context(prec=38)):
        inst, selected, raw, total_return, actions=run_inputs(snap)
        days=[r['day'] for r in selected]
        for row, value in zip(selected,total_return):
            row['signal_index']=str(value)
        segments=bt.run_model(days,raw,settings,split,{},actions,total_return)
    body=dict(schema_version=SCHEMA, snapshot_sha256=snap['snapshot_sha256'], engine=engine(),
              instrument=inst, price_source=snap['price_source'], listing_source=snap['listing_source'],
              action_source=snap['action_source'], window=window, split=split, settings=asdict(settings), selected_inputs=selected, segments=segments)
    body=json.loads(canonical(body))
    return dict(body,run_sha256=fingerprint(body))


def add_parser(commands):
    main=commands.add_parser('research',help='冻结和复跑时点研究数据（离线）')
    sub=main.add_subparsers(dest='research_action',required=True)
    f=sub.add_parser('freeze',help='验证输入并冻结行情版本、日历和决策截止')
    for flag in ('input','output'):
        f.add_argument('--'+flag,type=Path,required=True)
    for flag in ('instrument','source','listing-source','start','end'):
        f.add_argument('--'+flag,required=True)
    f.add_argument('--action-source',help='公司行动来源；默认与价格来源相同')
    q=sub.add_parser('inspect',help='查看指定 UTC 截止的历史代码、事实与公告行动')
    q.add_argument('--snapshot',type=Path,required=True)
    q.add_argument('--at',required=True)
    q.add_argument('--day',required=True,help='上市代码的有效日期')
    b=sub.add_parser('replay',help='从冻结输入回测单标的均线及基准')
    b.add_argument('--snapshot',type=Path,required=True)
    b.add_argument('--split',required=True)
    b.add_argument('--output',type=Path,required=True)
    b.add_argument('--lookback',type=int,default=20)
    b.add_argument('--lot',type=int)
    for flag,default in (('capital','100000'),('fee-bps','5'),('sell-fee-bps','0'),
                         ('min-fee','0'),('slippage-bps','5')):
        b.add_argument('--'+flag,default=default)
    v=sub.add_parser('verify-run',help='用同版引擎离线重放并比对结果')
    v.add_argument('--snapshot',type=Path,required=True)
    v.add_argument('--run',type=Path,required=True)


def main(args):
    kind=args.research_action
    if kind=='freeze':
        report=freeze(read(args.input),args.instrument,args.source,args.listing_source,args.start,args.end,action_source=args.action_source)
        bt.atomic_export(args.output,report)
        print(f"已冻结 {len(report['sessions'])} 个交易日；SHA-256 {report['snapshot_sha256']}")
        return
    snap=open_snapshot(args.snapshot)
    if kind=='inspect':
        print(json.dumps(inspect(snap,args.at,args.day),ensure_ascii=False,indent=2))
    elif kind=='replay':
        inst=next(x for x in snap['dataset']['instruments'] if x['id']==snap['instrument_id'])
        report=replay(snap,args.split,bt.config(args,inst['market']))
        bt.atomic_export(args.output,report)
        print(f"已完成离线复跑；SHA-256 {report['run_sha256']}")
    else:
        prior=read(args.run)
        if not isinstance(prior,dict) or prior.get('snapshot_sha256')!=snap['snapshot_sha256']:
            raise ValueError('运行记录与快照不匹配')
        if prior.get('engine')!=engine():
            raise ValueError('引擎版本或代码不同，不能声称复现了旧运行')
        raw=prior.get('settings')
        fields(raw,('lookback','capital','lot','fee','sell_fee','min_fee','slip'))
        from argparse import Namespace
        args=Namespace(lookback=raw['lookback'],capital=raw['capital'],lot=raw['lot'],
                       fee_bps=raw['fee'],sell_fee_bps=raw['sell_fee'],min_fee=raw['min_fee'],
                       slippage_bps=raw['slip'])
        if type(raw['lookback']) is not int or type(raw['lot']) is not int or any(
                not isinstance(raw[k],str) for k in ('capital','fee','sell_fee','min_fee','slip')):
            raise ValueError('运行参数格式错误')
        inst=next(x for x in snap['dataset']['instruments'] if x['id']==snap['instrument_id'])
        found=replay(snap,prior.get('split'),bt.config(args,inst['market']))
        if found!=prior:
            raise ValueError('无法复现：运行记录内容或结果摘要不一致')
        print(f"PASS 快照、配置、引擎和完整结果一致；SHA-256 {found['run_sha256']}")
