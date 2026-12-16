"""Isolated one-shot Tiger Paper reader. No project imports or order API calls."""
import json
import logging
import os
import re
import sys
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

SDK_VERSION = '3.9.5'
PROPS_ENV = 'STOCKLAB_TIGER_CONFIG_DIR'
ACCOUNT_ENV = 'STOCKLAB_TIGER_PAPER_ACCOUNT'


class Rejected(Exception):
    """Only constant, non-sensitive reason codes may leave this worker."""


def require(ok, reason):
    if not ok:
        raise Rejected(reason)


def amount(value):
    # Segment uses infinity for fields that were not supplied.
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        n = Decimal(str(value))
        if n.is_finite() and n.copy_abs() <= 10**12 and abs(n.as_tuple().exponent) <= 24:
            return format(n, 'f')
    except InvalidOperation:
        pass
    return None


def shares(position):
    raw = amount(position.quantity)
    actual = amount(position.position_qty)
    scale = position.position_scale
    if scale is None:
        scale = 0
    require(type(scale) is int and 0 <= scale <= 12 and raw is not None and actual is not None,
            'QUANTITY_UNAVAILABLE')
    # The SDK defaults position_qty to the raw quantity if the field is missing.
    # A disagreement can represent either missing precision or a conflicting response.
    require(Decimal(raw).scaleb(-scale) == Decimal(actual), 'QUANTITY_CONFLICT')
    require(Decimal(actual) > 0, 'NOT_A_LONG_POSITION')
    return actual


def same_account(value, account):
    # Some response fields may encode the identifier as an integer. Never round a float.
    return type(value) in (str, int) and str(value) == account


def assets(client, account):
    portfolio = client.get_prime_assets(account=account, base_currency='USD', consolidated=False,
                                        asset_quote_type='RTH')
    require(portfolio is not None and same_account(portfolio.account, account), 'ASSET_ACCOUNT_MISMATCH')
    seg = portfolio.segments.get('S')
    require(seg is not None and seg.category == 'S' and seg.currency == 'USD', 'ASSET_SCOPE')
    require(not (set(getattr(seg, 'consolidated_seg_types', []) or []) - {'SEC'}), 'CONSOLIDATED')
    stamp = portfolio.update_timestamp
    require(type(stamp) is int and 0 < stamp < 10**14, 'ASSET_TIMESTAMP')
    return dict(updated_ms=stamp, net_liquidation=amount(seg.net_liquidation),
                cash_balance=amount(seg.cash_balance), cash_available_for_trade=amount(seg.cash_available_for_trade))


def position(client, account, code):
    rows = client.get_positions(account=account, sec_type='STK', currency='USD',
                                market='US', symbol=code, asset_quote_type='RTH')
    require(isinstance(rows, list), 'NO_POSITION_RESPONSE')
    if not rows:
        return None  # An empty query is not evidence of zero exposure.
    require(len(rows) == 1, 'MULTIPLE_POSITIONS')
    row = rows[0]
    require(same_account(row.account, account), 'POSITION_ACCOUNT_MISMATCH')
    contract = row.contract
    require(contract.symbol == code and contract.sec_type == 'STK'
            and contract.currency == 'USD' and contract.market == 'US', 'POSITION_SCOPE')
    delay = getattr(row, 'is_level0_price', None)
    require(delay is None or type(delay) is bool, 'INVALID_QUOTE_STATUS')
    return dict(shares=shares(row), average_cost=amount(row.average_cost),
                market_price=amount(row.market_price), market_value=amount(row.market_value),
                unrealized_pnl=amount(row.unrealized_pnl), delayed=delay)


def capture(client, account, code, clock=lambda: time.time_ns() // 1_000_000):
    start = clock()
    profiles = client.get_managed_accounts(account=account)
    require(isinstance(profiles, list) and len(profiles) == 1, 'ACCOUNT_NOT_UNIQUE')
    profile = profiles[0]
    require(same_account(profile.account, account) and profile.account_type == 'PAPER', 'NOT_SELECTED_PAPER')
    require(profile.status in ('Open', 'Funded'), 'ACCOUNT_INACTIVE')
    before = assets(client, account)
    first = clock()
    holding = position(client, account, code)
    second = clock()
    after = assets(client, account)
    end = clock()
    return dict(started_ms=start, first_received_ms=first, position_received_ms=second,
                ended_ms=end, before=before, position=holding, after=after)


class QueryPool:
    """Enforce the read scope on the serialized SDK request inside this process."""
    def __init__(self, pool, url, account, code):
        self.pool, self.url = pool, url
        self.expected = {
            'accounts': dict(account=account),
            'prime_assets': dict(account=account, base_currency='USD', consolidated=False,
                                 asset_quote_type='RTH'),
            'positions': dict(account=account, symbol=code, sec_type='STK', market='US',
                              currency='USD', asset_quote_type='RTH'),
        }

    def request(self, method, url, **kwargs):
        require(method == 'POST' and url == self.url and not kwargs.get('fields'), 'UNEXPECTED_ENDPOINT')
        body = json.loads(kwargs['body'])
        expected = self.expected.get(body['method'])
        params = json.loads(body['biz_content'])
        params.pop('lang', None)
        require(expected is not None and params == expected
                and params.get('consolidated', False) is False, 'UNEXPECTED_QUERY')
        return self.pool.request(method, url=url, retries=False, redirect=False, **kwargs)


def query(code):
    from importlib.metadata import PackageNotFoundError, version
    account = os.environ.get(ACCOUNT_ENV, '')
    folder = Path(os.environ.get(PROPS_ENV, ''))
    require(re.fullmatch(r'[0-9]{17}', account), 'PAPER_ACCOUNT_REQUIRED')
    require(re.fullmatch(r'[A-Z][A-Z0-9]{0,7}(?:[.-][A-Z])?', code), 'INVALID_SYMBOL')
    require(folder.is_absolute() and folder.is_dir(), 'CONFIG_REQUIRED')
    props = folder / 'tiger_openapi_config.properties'
    require(props.is_file() and not props.is_symlink()
            and Path(__file__).resolve().parent not in props.resolve().parents, 'PRIVATE_CONFIG_REQUIRED')
    require(not any(k.startswith('TIGEROPEN_') for k in os.environ), 'ENV_CONFLICT')
    try:
        require(version('tigeropen') == SDK_VERSION, 'SDK_VERSION')
    except PackageNotFoundError:
        raise Rejected('SDK_MISSING') from None
    from tigeropen.common.util import web_utils
    from tigeropen.tiger_open_config import SERVER_URL, US_SERVER_URL, TigerOpenClientConfig
    from tigeropen.trade.trade_client import TradeClient

    config = TigerOpenClientConfig(props_path=str(folder), enable_dynamic_domain=False)
    require(config.account == account and config.is_paper, 'CONFIG_ACCOUNT_MISMATCH')
    require(config.server_url in (SERVER_URL, US_SERVER_URL) and not config.secret_key,
            'UNSUPPORTED_CONFIG')
    require(config.tiger_id and config.private_key, 'MISSING_CONFIG_FIELDS')
    config.timeout = 5
    config.retry_max_tries = 0
    config.token_refresh_duration = 0
    config.log_path = None
    # The SDK has a process-global pool. Never alter the parent CLI or Web server.
    original = web_utils.http_pool
    web_utils.http_pool = QueryPool(original, config.server_url, account, code)
    try:
        return capture(TradeClient(config), account, code)
    finally:
        web_utils.http_pool = original


if __name__ == '__main__':
    logging.disable(logging.CRITICAL)
    try:
        require(sys.flags.isolated and sys.argv[1:] == ['--paper-read-only'], 'USE_STOCKLAB_CLI')
        payload = query(sys.stdin.readline(32).strip())
    except Rejected as exc:
        payload = {'error': str(exc)}
    except Exception:
        # The SDK may include the full signed request, headers and account in errors.
        payload = {'error': 'SDK_QUERY_FAILED'}
    print(json.dumps(payload, allow_nan=False))
