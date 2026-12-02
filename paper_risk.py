"""Snapshot concentration and coverage of an offline paper portfolio."""
from collections import Counter

from paper_costs import SCALE, money


def units(amount):
    """Parse v0.8's canonical, nonnegative four-place money strings exactly."""
    integer, fraction = amount.split('.')
    return int(integer) * SCALE + int(fraction)


def percent(numerator, denominator):
    if not denominator:
        return None
    scaled = (numerator * 20000 + denominator) // (2 * denominator)
    return f'{scaled//100}.{scaled%100:02d}'


def build(valuation, ledger, top=3):
    if not 1 <= top <= 20:
        raise ValueError('--top 须在 1–20 之间')
    cash_reserved, _ = ledger.reservations()
    output = {
        k: valuation[k] for k in ('evaluated_at_utc','ledger_seq','ledger_digest','quote_basis','quote_sources',
                                  'synthetic_source_selected','price_db_available','simulated_market_days')
    }
    output.update(schema_version=1, top_requested=top, groups={})
    for currency, val in sorted(valuation['groups'].items()):
        rows = [r for r in valuation['positions'] if r['currency']==currency]
        rejected = [
            {k:r[k] for k in ('symbol','status','reason','book_cost','source','quote_day','expected_day')}
            for r in rows if r['status'] != 'FRESH'
        ]
        complete = val['coverage'] == 'COMPLETE'
        nav = units(val['estimated_account_value']) if complete else None
        market = units(val['market_value_subtotal']) if complete else None
        cash = ledger.cash[currency]
        free = cash - cash_reserved[currency]
        ranked = []
        if complete and market:
            ranked = sorted(rows,key=lambda r:(-units(r['market_value']),r['symbol']))[:top]
        top_positions = [
            dict(symbol=r['symbol'], market_value=r['market_value'], quote_day=r['quote_day'],
                 share_of_stock_value_pct=percent(units(r['market_value']),market),
                 share_of_account_value_pct=percent(units(r['market_value']),nav))
            for r in ranked
        ]
        top_total = sum(units(r['market_value']) for r in ranked)
        output['groups'][currency] = dict(
            coverage=val['coverage'], total_positions=val['total_positions'],
            priced_positions=val['priced_positions'], unpriced_positions=val['unpriced_positions'],
            quote_status_counts=dict(sorted(Counter(r['status'] for r in rows).items())),
            unpriced_count_pct=percent(val['unpriced_positions'],val['total_positions']),
            book_cost_total=val['book_cost_total'], unpriced_book_cost=val['book_cost_unpriced'],
            unpriced_book_cost_pct=percent(units(val['book_cost_unpriced']),units(val['book_cost_total'])),
            cash_balance=val['cash_balance'], reserved_cash=money(cash_reserved[currency]), available_cash=money(free),
            estimated_account_value=val['estimated_account_value'],
            cash_pct_of_account=percent(cash,nav),
            available_cash_pct_of_account=percent(free,nav),
            stock_market_value=val['market_value_subtotal'] if complete else None,
            market_value_subtotal=val['market_value_subtotal'],
            top_positions=top_positions,
            top_positions_pct_of_stock_value=percent(top_total,market),
            unpriced_details=rejected,
        )
    return output


def shown(value):
    return f'{value}%' if value is not None else '—'


def print_report(report):
    print(f"本地模拟账户风险概览 | {report['evaluated_at_utc']} | 流水 #{report['ledger_seq']}")
    if report['synthetic_source_selected']:
        print('所选来源含合成数据，不代表真实行情。')
    if not report['price_db_available']:
        print('默认行情库尚未创建。')
    for curr,g in report['groups'].items():
        print(f"{curr} | 已估价 {g['priced_positions']}/{g['total_positions']} | "
              f"未估价仓位占比 {shown(g['unpriced_count_pct'])}、账面成本占比 {shown(g['unpriced_book_cost_pct'])}"
              f"（成本 {g['unpriced_book_cost']}）")
        print(f"  现金 {g['cash_balance']} | 已预留 {g['reserved_cash']} | 可用 {g['available_cash']}")
        if g['coverage'] != 'COMPLETE':
            print('  报价不全，不计算账户总值、现金比例或全体持仓集中度。')
            if g['market_value_subtotal'] is not None:
                print(f"  仅已估价持仓市值小计：{g['market_value_subtotal']}")
        else:
            print(f"  估算账户总值 {g['estimated_account_value']} | 现金占总值 {shown(g['cash_pct_of_account'])}"
                  f" | 可用现金占总值 {shown(g['available_cash_pct_of_account'])}")
            if g['top_positions']:
                print(f"  前 {len(g['top_positions'])} 只占股票市值 {shown(g['top_positions_pct_of_stock_value'])}：")
                for r in g['top_positions']:
                    print(f"  {r['symbol']} {r['market_value']} | 占股票市值 {shown(r['share_of_stock_value_pct'])}"
                          f" | 占账户总值 {shown(r['share_of_account_value_pct'])} | {r['quote_day']}")
            elif g['total_positions']:
                print('  股票市值分母为零，不计算集中度。')
            else:
                print('  无股票持仓。')
        for r in g['unpriced_details']:
            print(f"  未估价 {r['symbol']}：{r['reason']}（{r['source']}；报价 {r['quote_day'] or '—'}；"
                  f"应到 {r['expected_day'] or '—'}）")
    print('CNY、USD 分列；未估价账面成本占比不是市值占比。仅做模拟账户诊断，不触发订单或通知。')
