"""Validate a Tiger Paper observation without loading the SDK or any credentials."""
import json
import os
import re
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import backtest
import market_data
from analysis_data import number, ticker
from research_data import fields, fingerprint
from tiger_reader import ACCOUNT_ENV, PROPS_ENV, SDK_VERSION

SCOPE = dict(schema_version=2, broker='TIGER', account_type='PAPER', segment='S',
             currency='USD', asset_quote_type='RTH', atomic=False, executable=False)
TIMES = ('started_ms', 'first_received_ms', 'position_received_ms', 'ended_ms')
BALANCES = ('net_liquidation', 'cash_balance', 'cash_available_for_trade')
POSITION = ('shares', 'market_price', 'market_value', 'average_cost', 'unrealized_pnl')
TIMEOUT = 30
ERRORS = {
    'CONFIG_ACCOUNT_MISMATCH': '专用配置与指定 Paper 账户不匹配',
    'SDK_MISSING': '请在当前虚拟环境安装 requirements-tiger.txt',
    'SDK_VERSION': '请核对 requirements-tiger.txt 中的 SDK 版本',
    'NOT_SELECTED_PAPER': '未确认指定 PAPER 账户，已停止查询',
    'ACCOUNT_NOT_UNIQUE': '未返回唯一指定账户',
    'PRIVATE_CONFIG_REQUIRED': '请将模拟账户专用配置目录放在仓库之外',
    'CONFIG_REQUIRED': '请检查模拟账户专用配置目录的绝对路径',
    'MISSING_CONFIG_FIELDS': '老虎模拟账户专用配置不完整',
    'ACCOUNT_INACTIVE': '指定 Paper 账户尚未开放或不可用',
    'ASSET_ACCOUNT_MISMATCH': '资产返回的账户不匹配',
    'POSITION_ACCOUNT_MISMATCH': '持仓返回的账户不匹配',
    'ASSET_SCOPE': '缺少 USD 证券分段',
    'CONSOLIDATED': '不接受合并子账户或跨分段资产',
    'MULTIPLE_POSITIONS': '返回多条持仓，拒绝合并',
    'QUANTITY_UNAVAILABLE': '无法确定持仓股数',
    'NOT_A_LONG_POSITION': '当前仅支持美股长仓',
    'QUANTITY_CONFLICT': '持仓股数与缩放字段冲突',
    'POSITION_SCOPE': '持仓标的、市场、证券类型或币种不一致',
    'UNEXPECTED_QUERY': 'SDK 请求不符合只读范围',
    'UNSUPPORTED_CONFIG': '仅支持官方服务地址与个人账户配置',
}


def _values(row, names):
    values = {}
    for key in names:
        value = row[key]
        if value is None:
            values[key] = None
            continue
        if not isinstance(value, str) or not re.fullmatch(r'-?[0-9]{1,13}(?:\.[0-9]{1,24})?', value):
            raise ValueError('模拟账户金额格式错误')
        values[key] = number(value)
    return values


def _inspect(raw):
    fields(raw, (*TIMES, 'before', 'position', 'after'))
    times = [raw[k] for k in TIMES]
    if (any(type(t) is not int or not 10**12 <= t < 10**13 for t in times)
            or times != sorted(times) or times[-1] - times[0] > TIMEOUT * 1000):
        raise ValueError('模拟采集时间无效、倒退或超时')
    issues = []
    balances = []
    for key, received in [('before', times[1]), ('after', times[-1])]:
        row = raw[key]
        fields(row, ('updated_ms', *BALANCES))
        stamp = row['updated_ms']
        if type(stamp) is not int or stamp < 10**12 or stamp > received:
            raise ValueError('模拟资产时间缺失或晚于接收时间')
        balances.append(_values(row, BALANCES))
    if raw['after']['updated_ms'] < raw['before']['updated_ms']:
        raise ValueError('模拟资产时间倒退')
    if balances[0] != balances[1]:
        issues.append('ASSETS_CHANGED')
    if None in balances[0].values() or None in balances[1].values():
        issues.append('BALANCE_MISSING')
    nav = balances[1]['net_liquidation']
    if nav is not None and nav <= 0:
        issues.append('INVALID_NAV')
    row = raw['position']
    if row is None:
        return issues + ['POSITION_NOT_OBSERVED']
    fields(row, (*POSITION, 'delayed'))
    p = _values(row, POSITION)
    if row['delayed'] is not None and type(row['delayed']) is not bool:
        raise ValueError('模拟行情状态无效')
    if row['delayed'] is None:
        issues.append('UNKNOWN_QUOTE_STATUS')
    elif row['delayed']:
        issues.append('DELAYED_QUOTE')
    if None in p.values():
        return issues + ['POSITION_FIELDS_MISSING']
    if p['shares'] <= 0 or p['average_cost'] < 0 or p['market_price'] <= 0 or p['market_value'] <= 0:
        issues.append('INVALID_LONG_POSITION')
    if abs(p['shares'] * p['market_price'] - p['market_value']) > Decimal('0.01'):
        issues.append('VALUE_MISMATCH')
    if nav is not None and p['market_value'] > nav:
        issues.append('EXCEEDS_NAV')
    return issues


def report(raw, symbol, synthetic=False):
    if (type(synthetic) is not bool or symbol != ticker(symbol) or not symbol.startswith('US:')
            or (symbol == 'US:DEMO') != synthetic):
        raise ValueError('老虎记录须为单只美股，演示模式仅限 US:DEMO')
    issues = _inspect(raw)
    payload = dict(**SCOPE, symbol=symbol, synthetic=synthetic, observation=raw, issues=issues,
                   status='INCOMPLETE' if issues else 'OBSERVED',
                   sdk_version=None if synthetic else SDK_VERSION)
    return dict(**payload, sha256=fingerprint(payload))


def verify(snapshot):
    expected = report(snapshot.get('observation'), snapshot.get('symbol'), snapshot.get('synthetic'))
    # The digest also distinguishes JSON booleans from integers (False == 0 in Python).
    if snapshot != expected or fingerprint(snapshot) != fingerprint(expected):
        raise ValueError('老虎采集文件的字段、状态或校验值不一致')
    return expected


def _session(symbol, day, synthetic):
    if synthetic:
        if symbol != 'US:DEMO' or day != '2025-05-23':
            raise ValueError('合成仓位只能用于配套演示')
        return 1748030400000, 1748352600000  # demo close and next open, UTC milliseconds
    calendar, _ = market_data.session_calendar(symbol)
    if calendar is None:
        raise ValueError('缺少老虎模拟收盘校验所需的交易日历')
    try:
        close = calendar.session_close(day)
        next_open = calendar.session_open(calendar.next_session(day))
        return int(close.timestamp() * 1000), int(next_open.timestamp() * 1000)
    except (ValueError, KeyError, OverflowError):
        raise ValueError('无法确认目标交易日的收盘区间') from None


def check_close(snapshot, symbol, day, price, now, *, synthetic=False):
    if (not symbol.startswith('US:') or snapshot.get('symbol') != symbol
            or snapshot.get('synthetic') is not synthetic):
        raise ValueError('老虎采集文件与标的或演示模式不一致')
    if verify(snapshot)['issues']:
        raise ValueError('老虎采集不完整，不推断空仓或目标仓位')
    raw = snapshot['observation']
    close, next_open = _session(symbol, day, synthetic)
    cutoff = close + int(market_data.CLOSE_BUFFER.total_seconds() * 1000)
    if not (cutoff <= raw['started_ms'] <= raw['ended_ms'] < next_open
            and raw['before']['updated_ms'] >= close):
        raise ValueError('老虎采集不在该交易日收盘缓冲后至下次开盘前，或资产尚未更新')
    if not synthetic and not raw['ended_ms'] <= int(now.timestamp() * 1000) < next_open:
        raise ValueError('不能使用未来采集或下一交易日已开盘的仓位')
    if number(raw['position']['market_price']) != price:
        raise ValueError('老虎持仓估值价与本地未复权收盘价不一致')
    return raw['position']['market_value'], raw['after']['net_liquidation']


def _worker(symbol):
    # Do not forward ambient TIGEROPEN_* overrides, other broker settings or proxy credentials.
    keep = ('PATH', 'LANG', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'TZ', ACCOUNT_ENV, PROPS_ENV)
    env = {k: os.environ[k] for k in keep if k in os.environ}
    if not re.fullmatch(r'[0-9]{17}', env.get(ACCOUNT_ENV, '')) or not env.get(PROPS_ENV):
        raise ValueError(f'请在本机设置 {ACCOUNT_ENV} 与 {PROPS_ENV}')
    script = Path(__file__).with_name('tiger_reader.py').resolve()
    try:
        proc = subprocess.run([sys.executable, '-I', '-B', str(script), '--paper-read-only'],
                              env=env, input=symbol[3:], capture_output=True, text=True,
                              timeout=TIMEOUT, check=True)
        result = json.loads(proc.stdout)
        if not isinstance(result, dict) or not isinstance(result.get('error', ''), str):
            raise ValueError
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ValueError('老虎模拟只读进程失败或超时，未写入结果') from None
    if 'error' in result:
        raise ValueError(ERRORS.get(result['error'], '老虎模拟查询失败，请检查账户、配置或网络'))
    return result


def _demo():
    assets = dict(updated_ms=1748037600000, net_liquidation='10000', cash_balance='9072.50',
                  cash_available_for_trade='9000')
    holding = dict(shares='10', average_cost='90', market_price='92.75', market_value='927.50',
                   unrealized_pnl='27.50', delayed=False)
    return dict(started_ms=1748037600000, first_received_ms=1748037600100,
                position_received_ms=1748037600200, ended_ms=1748037600300,
                before=assets, position=holding, after=assets.copy())


def add_parser(sub):
    parser = sub.add_parser('tiger', allow_abbrev=False, help='单次老虎模拟账户只读观察，保存本地脱敏文件')
    parser.add_argument('symbol', nargs='?', help='美股代码，如 MU')
    parser.add_argument('--output', type=Path, required=True, help='新建本地私有 JSON 文件')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--demo', action='store_true', help='合成演示，不加载 SDK 或凭证')
    mode.add_argument('--confirm-paper-read-only', action='store_true', help='显式请求模拟账户只读采集')


def main(args):
    symbol = ticker(args.symbol or ('US:DEMO' if args.demo else ''))
    if not symbol.startswith('US:') or (symbol == 'US:DEMO') != args.demo:
        raise ValueError('仅支持美股，合成模式仅限 US:DEMO')
    if os.path.lexists(args.output.expanduser()):
        raise ValueError('输出文件已存在，拒绝覆盖')
    if not args.demo and not args.confirm_paper_read_only:
        raise ValueError('未启用老虎模拟只读采集')
    result = report(_demo() if args.demo else _worker(symbol), symbol, args.demo)
    backtest.atomic_export(args.output, result)
    print(('合成示例' if args.demo else '老虎模拟观察') + ' · ' + result['status'])
    print('已保存到指定私有文件。分次查询不保证同一时点，不生成订单。')
    for issue in result['issues']:
        print(issue)
    return 2 if result['issues'] else 0
