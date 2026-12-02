"""Exact FIFO cost accounting for verified local paper fills."""
from collections import deque
from dataclasses import dataclass

SCALE = 10000


def money(units):
    sign = '-' if units < 0 else ''
    units = abs(units)
    return f'{sign}{units // SCALE}.{units % SCALE:04d}'


@dataclass
class Lot:
    buy_seq: int
    buy_order_id: str
    day: str
    quantity: int
    cost: int
    consumed: int = 0

    @property
    def remaining(self):
        return self.quantity - self.consumed

    def allocated(self, shares):
        # Cumulative allocation from the original cost conserves the last unit,
        # even when one lot is sold across many partial fills.
        return self.cost * shares // self.quantity

    @property
    def remaining_cost(self):
        return self.cost - self.allocated(self.consumed)

    def take(self, quantity):
        before = self.allocated(self.consumed)
        self.consumed += quantity
        return self.allocated(self.consumed) - before


class CostBook:
    def __init__(self):
        self.lots = {}
        self.realized = {}
        self.fills = []
        self.matches = []

    def fill(self, seq, request, order, args):
        code = order['symbol']
        qty, price, fee = (args[k] for k in ('quantity','price','fee'))
        gross = qty * price
        inventory = self.lots.setdefault(code, deque())
        basis = gross + fee
        realized = None
        if order['side'] == 'buy':
            inventory.append(Lot(seq, order['order_id'], args['day'], qty, basis))
            cash_change = -basis
        else:
            remaining, basis = qty, 0
            while remaining:
                if not inventory:
                    raise ValueError('FIFO 可分配库存不足')
                lot = inventory[0]
                used = min(remaining, lot.remaining)
                cost = lot.take(used)
                basis += cost
                remaining -= used
                self.matches.append(dict(sell_seq=seq, buy_seq=lot.buy_seq, symbol=code,
                                         currency=order['currency'], quantity=used, allocated_cost=money(cost)))
                if not lot.remaining:
                    inventory.popleft()
            cash_change = gross - fee
            realized = cash_change - basis
            self.realized[code] = self.realized.get(code,0) + realized
        self.fills.append(dict(seq=seq, request_id=request, order_id=order['order_id'], day=args['day'],
                               symbol=code, currency=order['currency'], side=order['side'], quantity=qty,
                               price=money(price), gross=money(gross), fee=money(fee), cash_change=money(cash_change),
                               cost_basis=money(basis), realized_pnl=money(realized) if realized is not None else ''))

    def quantities(self):
        return {k:sum(lot.remaining for lot in v) for k,v in self.lots.items()}

    def costs(self):
        return {k:sum(lot.remaining_cost for lot in v) for k,v in self.lots.items()}

    def lots_view(self, currencies):
        return [dict(symbol=code, currency=currencies[code[:2]], buy_seq=lot.buy_seq, buy_order_id=lot.buy_order_id,
                     buy_day=lot.day, original_quantity=lot.quantity, remaining_quantity=lot.remaining,
                     original_cost=money(lot.cost), remaining_cost=money(lot.remaining_cost))
                for code, queue in sorted(self.lots.items()) for lot in queue]

    def totals(self, currencies, values):
        totals = dict.fromkeys(currencies.values(), 0)
        for code, value in values.items():
            totals[currencies[code[:2]]] += value
        return totals

    def view(self, currencies):
        costs, shares = self.costs(), self.quantities()
        positions = {}
        for code, cost in sorted(costs.items()):
            units = shares[code]
            mean = (2*cost + units) // (2*units) if units else None  # half-up to 1/10000, display only
            positions[code] = dict(currency=currencies[code[:2]], quantity=units, cost_basis=money(cost),
                                   average_cost=money(mean) if mean is not None else None,
                                   realized_pnl=money(self.realized.get(code,0)))
        return dict(method='FIFO', positions=positions,
                    realized_by_currency={k:money(v) for k,v in self.totals(currencies,self.realized).items()})
