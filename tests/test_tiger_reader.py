"""One-shot Paper collection. All transports, identities and positions are synthetic."""
import base64
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Row
from unittest.mock import Mock, call, patch

import tiger_reader as reader
from tiger_observation import report

ACCOUNT = '9' * 17
STAMP = 1748037600000


@unittest.skipUnless(importlib.util.find_spec('tigeropen'), 'optional tigeropen SDK')
class WireTests(unittest.TestCase):
    def test_sdk_round_trip_with_local_transport(self):
        # Exercise the installed SDK's own request signing, serialization and response parsers.
        from cryptography.hazmat.primitives import serialization as ser
        from cryptography.hazmat.primitives.asymmetric import rsa
        from tigeropen.common.util import web_utils

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        der = key.private_bytes(ser.Encoding.DER, ser.PrivateFormat.PKCS8, ser.NoEncryption())
        responses = {
            'accounts': dict(items=[dict(account=ACCOUNT, accountType='PAPER', status='Funded')]),
            'prime_assets': dict(accountId=ACCOUNT, updateTimestamp=STAMP, segments=[
                dict(category='S', currency='USD', cashBalance=9072.5, cashAvailableForTrade=9000,
                     netLiquidation=10000)]),
            'positions': dict(items=[
                dict(account=ACCOUNT, market='US', currency='USD', symbol='MU', secType='STK',
                     position=125, positionScale=2, positionQty=1.25, latestPrice=100,
                     marketValue=125, averageCost=96, unrealizedPnl=5, isLevel0Price=False)]),
        }
        seen = []

        def respond(method, url, **kwargs):
            self.assertEqual(method, 'POST')
            self.assertTrue(url.startswith('https://'))
            self.assertIs(kwargs['redirect'], False)
            self.assertIs(kwargs['retries'], False)
            body = json.loads(kwargs['body'])
            self.assertTrue(body.get('sign'))
            seen.append(body['method'])
            data = responses[body['method']]
            return Row(status=200, data=json.dumps(dict(code=0, data=data)).encode())

        pool = Row(request=respond)
        with (tempfile.TemporaryDirectory() as folder,
              patch.dict(os.environ, {reader.PROPS_ENV: folder, reader.ACCOUNT_ENV: ACCOUNT}, clear=True),
              patch('socket.socket.connect', side_effect=AssertionError('network forbidden')),
              patch('tigeropen.tiger_open_config.get_mac_address', return_value='00:00:00:00:00:00'),
              patch.object(web_utils, 'http_pool', pool)):
            config = Path(folder, 'tiger_openapi_config.properties')
            config.write_text(f'account={ACCOUNT}\ntiger_id=12345\nprivate_key={base64.b64encode(der).decode()}\n')
            raw = reader.query('MU')
            self.assertIs(web_utils.http_pool, pool)
            self.assertEqual(seen, ['accounts', 'prime_assets', 'positions', 'prime_assets'])
            self.assertEqual(raw['position'], dict(shares='1.25', market_value='125', average_cost='96',
                                                  market_price='100', unrealized_pnl='5', delayed=False))
            self.assertEqual(report(raw, 'US:MU')['status'], 'OBSERVED')
            self.assertNotIn(ACCOUNT, json.dumps(raw))
            self.assertEqual(list(Path(folder).iterdir()), [config])
            seen.clear()
            with patch.dict(os.environ, {reader.ACCOUNT_ENV: '8' * 17}):
                with self.assertRaisesRegex(reader.Rejected, 'CONFIG_ACCOUNT_MISMATCH'):
                    reader.query('MU')
            with config.open('a') as stream:
                stream.write('server_url=https://example.invalid/gateway\n')
            with self.assertRaisesRegex(reader.Rejected, 'UNSUPPORTED_CONFIG'):
                reader.query('MU')
            self.assertEqual(seen, [])


class ScopeTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock(spec=['get_managed_accounts', 'get_prime_assets', 'get_positions'])
        self.profile = Row(account=ACCOUNT, account_type='PAPER', status='Open')
        self.segment = Row(category='S', currency='USD', net_liquidation=10000,
                           cash_balance=9072.50, cash_available_for_trade=9000)
        self.assets = Row(account=ACCOUNT, segments={'S': self.segment}, update_timestamp=STAMP)
        self.contract = Row(symbol='MU', currency='USD', sec_type='STK', market='US')
        self.holding = Row(account=ACCOUNT, contract=self.contract, quantity=125, position_scale=2,
                           position_qty=1.25, market_price=100, average_cost=96, market_value=125,
                           unrealized_pnl=5, is_level0_price=False)
        self.client.get_managed_accounts.return_value = [self.profile]
        self.client.get_prime_assets.return_value = self.assets
        self.client.get_positions.return_value = [self.holding]

    def capture(self):
        return reader.capture(self.client, ACCOUNT, 'MU', clock=lambda: STAMP)

    def test_only_four_scoped_reads_and_no_identity(self):
        self.assets.account = int(ACCOUNT)
        raw = self.capture()
        assets = call.get_prime_assets(account=ACCOUNT, base_currency='USD', consolidated=False,
                                       asset_quote_type='RTH')
        self.assertEqual(self.client.mock_calls, [
            call.get_managed_accounts(account=ACCOUNT), assets,
            call.get_positions(account=ACCOUNT, sec_type='STK', currency='USD', market='US',
                               symbol='MU', asset_quote_type='RTH'), assets])
        self.assertEqual(raw['position']['shares'], '1.25')
        self.assertNotIn(ACCOUNT, json.dumps(raw))

    def test_profile_conflict_stops_before_reading_assets(self):
        for rows in (None, [], [self.profile] * 2,
                     [Row(account=ACCOUNT, account_type='GLOBAL', status='Open')],
                     [Row(account='8' * 17, account_type='PAPER', status='Open')],
                     [Row(account=ACCOUNT, account_type='PAPER', status='Closed')]):
            self.client.get_managed_accounts.return_value = rows
            with self.assertRaises(reader.Rejected):
                self.capture()
        self.client.get_prime_assets.assert_not_called()
        self.client.get_positions.assert_not_called()

    def test_reject_other_accounts_merged_assets_and_wrong_contract(self):
        for obj, field, value in [
                (self.assets, 'account', float(ACCOUNT)), (self.holding, 'account', '8' * 17),
                (self.segment, 'currency', 'HKD'), (self.segment, 'category', 'C'),
                (self.segment, 'consolidated_seg_types', ['SEC', 'FUND']),
                (self.contract, 'market', 'HK'), (self.contract, 'symbol', 'QQQ'),
                (self.contract, 'currency', 'CNY'), (self.contract, 'sec_type', 'OPT'),
                (self.client.get_positions, 'return_value', [self.holding] * 2)]:
            with self.subTest(field=field), patch.object(obj, field, value, create=True):
                with self.assertRaises(reader.Rejected):
                    self.capture()

    def test_ambiguous_quantity_is_not_a_long_position(self):
        for qty, scale, actual in [(125, 2, 125), (1, -1, 10), (125, 2, None),
                                   (-10, 0, -10), (0, 0, 0), (1, True, 0.1)]:
            with self.subTest(qty=qty, scale=scale, actual=actual):
                with self.assertRaises(reader.Rejected):
                    reader.shares(Row(quantity=qty, position_qty=actual, position_scale=scale))

    def test_missing_fields_are_never_zero_filled(self):
        for value in (None, True, float('inf'), 'NaN', 'sNaN', '1e-1000', {}):
            self.assertIsNone(reader.amount(value))
        self.segment.cash_available_for_trade = float('inf')
        self.client.get_positions.return_value = []
        raw = self.capture()
        self.assertIsNone(raw['position'])
        self.assertIsNone(raw['after']['cash_available_for_trade'])
        self.assertEqual(report(raw, 'US:MU')['issues'], ['BALANCE_MISSING', 'POSITION_NOT_OBSERVED'])

    def test_deny_unexpected_serialized_requests_before_transport(self):
        target = 'https://example.invalid'
        pool = Mock()
        guard = reader.QueryPool(pool, target, ACCOUNT, 'MU')
        allowed = dict(account=ACCOUNT)
        for url, action, params in [(target + '/other', 'accounts', allowed),
                                    (target, 'accounts', {}), (target, 'unknown', allowed),
                                    (target, 'accounts', dict(account='8' * 17)),
                                    (target, 'positions', dict(account=ACCOUNT, symbol='QQQ')),
                                    (target, 'accounts', dict(account=ACCOUNT, extra=True))]:
            body = json.dumps(dict(method=action, biz_content=json.dumps(params)))
            with self.assertRaises(reader.Rejected):
                guard.request('POST', url, body=body)
        pool.request.assert_not_called()
