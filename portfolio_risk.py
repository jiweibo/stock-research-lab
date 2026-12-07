"""Fill-time limits shared by the portfolio simulator's strategies."""
import backtest as bt


def fill_quantity(order, holdings, cash, price, settings, *, split, blocked):
    if split:
        return 0, 'split_invalidated_intent'
    if blocked:
        return 0, 'configured_execution_block'

    requested = order['qty']
    if order['side'] == 'sell':
        qty = min(requested, holdings)
        gross = qty * price
        if gross < bt.charge(gross, True, settings):
            return 0, 'fee_exceeds_sale_proceeds'
        return qty, None

    qty = min(requested, bt.affordable(cash, price, settings))
    return qty, 'settled_cash_limit' if qty < requested else None
