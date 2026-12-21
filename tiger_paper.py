"""Offline mapping from an explicitly normalized Tiger Paper close snapshot.

This is a research input, not a Tiger SDK response or proof of account identity.
No network, authentication, broker sessions, order types or execution capability.
"""
from decimal import Decimal

from analysis_data import number
from research_data import read


def weight_from_file(path, symbol, day):
    try:
        if path.stat().st_size > 8192:
            raise ValueError
        snapshot = read(path)
    except (ValueError, OSError, RecursionError):
        raise ValueError('无法读取老虎模拟仓位文件，请检查格式和大小') from None
    fields = {'schema_version', 'broker', 'account_type', 'segment', 'asset_quote_type',
              'currency', 'symbol', 'close_day', 'complete', 'market_value', 'net_liquidation'}
    if (not isinstance(snapshot, dict) or snapshot.keys() != fields
            or type(snapshot['schema_version']) is not int or snapshot['schema_version'] != 1
            or snapshot['broker'] != 'TIGER' or snapshot['account_type'] != 'PAPER'
            or snapshot['segment'] != 'S' or snapshot['asset_quote_type'] != 'RTH'
            or snapshot['currency'] != 'USD' or not symbol.startswith('US:')
            or snapshot['symbol'] != symbol or snapshot['close_day'] != day
            or snapshot['complete'] is not True):
        raise ValueError('仅接受同日、同标的、完整的 Tiger PAPER 美股 USD 常规收盘快照')
    value = number(snapshot['market_value'])
    nav = number(snapshot['net_liquidation'])
    if not 0 <= value <= nav or nav <= 0:
        raise ValueError('模拟仓位市值或证券分段净资产超出范围')
    result = (100 * value / nav).quantize(Decimal('0.0001'))
    if value > 0 and not result:
        raise ValueError('持仓小于可表示精度，不将其视为空仓')
    return result
