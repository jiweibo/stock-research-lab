"""Offline mapping from an explicitly normalized Tiger Paper close snapshot.

This is a research input, not a Tiger SDK response or proof of account identity.
No network, authentication, broker sessions, order types or execution capability.
"""
from datetime import datetime, timezone
from decimal import Decimal

from analysis_data import number
from research_data import read


def _read(path):
    try:
        path = path.expanduser()
        if not path.is_file() or path.stat().st_size > 8192:
            raise ValueError
        snapshot = read(path)
    except (ValueError, OSError, RecursionError):
        raise ValueError('无法读取老虎模拟仓位文件，请检查格式和大小') from None
    if not isinstance(snapshot, dict):
        raise ValueError('老虎模拟仓位文件须为 JSON 对象')
    return snapshot


def _legacy_weight(snapshot, symbol, day):
    fields = {'schema_version', 'broker', 'account_type', 'segment', 'asset_quote_type',
              'currency', 'symbol', 'close_day', 'complete', 'market_value', 'net_liquidation'}
    if (snapshot.keys() != fields
            or type(snapshot['schema_version']) is not int or snapshot['schema_version'] != 1
            or snapshot['broker'] != 'TIGER' or snapshot['account_type'] != 'PAPER'
            or snapshot['segment'] != 'S' or snapshot['asset_quote_type'] != 'RTH'
            or snapshot['currency'] != 'USD' or not symbol.startswith('US:')
            or snapshot['symbol'] != symbol or snapshot['close_day'] != day
            or snapshot['complete'] is not True):
        raise ValueError('仅接受同日、同标的、完整的 Tiger PAPER 美股 USD 常规收盘快照')
    return _weight(snapshot['market_value'], snapshot['net_liquidation'])


def _weight(market_value, net_liquidation):
    value, nav = number(market_value), number(net_liquidation)
    if not 0 <= value <= nav or nav <= 0:
        raise ValueError('模拟仓位市值或证券分段净资产超出范围')
    result = (100 * value / nav).quantize(Decimal('0.0001'))
    if value > 0 and not result:
        raise ValueError('持仓小于可表示精度，不将其视为空仓')
    return result


def weight_from_file(path, symbol, day):
    return _legacy_weight(_read(path), symbol, day)


def research_weight(path, symbol, day, price, now, *, synthetic=False):
    snapshot = _read(path)
    if snapshot.get('schema_version') == 2:
        from tiger_observation import check_close
        values = check_close(snapshot, symbol, day, price, now, synthetic=synthetic)
        return _weight(*values), 'tiger_paper_observation'
    return _legacy_weight(snapshot, symbol, day), 'tiger_paper_file'


def review(path, show_amounts):
    from tiger_observation import verify
    snapshot = verify(_read(path))
    raw = snapshot['observation']
    captured = datetime.fromtimestamp(raw['ended_ms'] / 1000, timezone.utc)
    label = '合成示例' if snapshot['synthetic'] else '老虎模拟'
    print(f"{label} · {snapshot['symbol']} · {snapshot['status']} · {captured.isoformat()}")
    print('仅检查采集文件，尚未核对交易日和本地未复权收盘价。')
    for issue in snapshot['issues']:
        print(issue)
    if show_amounts:
        assets, holding = raw['after'], raw['position']
        for row, labels in (
            (assets, [('证券净资产', 'net_liquidation'), ('现金余额', 'cash_balance'),
                      ('交易可用现金', 'cash_available_for_trade')]),
            (holding, [('持仓股数', 'shares'), ('平均成本', 'average_cost'), ('估值价', 'market_price'),
                       ('持仓市值', 'market_value'), ('未实现盈亏', 'unrealized_pnl')]),
        ):
            if row is not None:
                for name, key in labels:
                    unit = '股' if key == 'shares' else 'USD'
                    print(f"{name}  {row[key]} {unit}" if row[key] is not None else f'{name}  未提供')
    return 2 if snapshot['issues'] else 0
