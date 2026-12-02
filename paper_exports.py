"""Consistent local paper ledger CSV snapshots."""
import csv
import io
import json
import os
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile

from paper_costs import money

TABLES = {
    'cash': ('currency','funded','balance','reserved','available','holding_cost','realized_pnl'),
    'positions': ('symbol','currency','total','reserved','locked','available','cost_basis','average_cost','realized_pnl'),
    'orders': ('order_id','symbol','currency','side','day','last_day','quantity','limit','fee_cap',
               'filled','fees','status','unfilled','open_remaining'),
    'fills': ('seq','request_id','order_id','day','symbol','currency','side','quantity','price','gross',
              'fee','cash_change','cost_basis','realized_pnl'),
    'lots': ('symbol','currency','buy_seq','buy_order_id','buy_day','original_quantity','remaining_quantity',
             'original_cost','remaining_cost'),
    'matches': ('sell_seq','buy_seq','symbol','currency','quantity','allocated_cost'),
}


def rows(ledger, currencies):
    view = ledger.status()
    book = ledger.costs
    aggregate = book.totals(currencies, book.costs())
    funds = [dict(currency=k, funded=money(ledger.funded[k]), holding_cost=money(aggregate[k]),
                  realized_pnl=view['economics']['realized_by_currency'][k], **v)
             for k,v in view['cash'].items()]
    positions = []
    for code, econ in view['economics']['positions'].items():
        exposure = view['positions'].get(code, dict(total=0,reserved=0,locked=0,available=0))
        positions.append(dict(symbol=code, **exposure, **{k:v for k,v in econ.items() if k!='quantity'}))
    return dict(cash=funds, positions=positions, orders=view['orders'], fills=book.fills,
                lots=book.lots_view(currencies), matches=book.matches)


def write_csv(file, table, values):
    writer = csv.DictWriter(file, TABLES[table], extrasaction='raise', lineterminator='\n')
    writer.writeheader()
    writer.writerows(values)


def save(output, table, all_rows, seq, digest):
    output = output.expanduser()
    suffix = '.zip' if table == 'all' else '.csv'
    if output.suffix.lower() != suffix:
        raise ValueError(f"{'整包' if table == 'all' else '单表'}导出路径必须以 {suffix} 结尾")
    if os.path.lexists(output):
        raise FileExistsError(f'导出文件已存在，不覆盖：{output}')
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.stocklab-paper-export-', dir=output.parent)
    os.close(fd)
    try:
        if table == 'all':
            with ZipFile(temp,'w',ZIP_DEFLATED) as archive:
                manifest = dict(schema_version=1, ledger_seq=seq, ledger_digest=digest,
                                cost_method='FIFO', currency_precision=4,
                                tables={k:len(v) for k,v in all_rows.items()})
                archive.writestr('manifest.json',json.dumps(manifest,indent=2)+'\n')
                for name, values in all_rows.items():
                    with archive.open(name+'.csv','w') as raw, io.TextIOWrapper(raw,encoding='utf-8',newline='') as f:
                        write_csv(f,name,values)
        else:
            with open(temp,'w',encoding='utf-8',newline='') as f:
                write_csv(f,table,all_rows[table])
        with open(temp,'rb+') as f:
            os.fsync(f.fileno())
        try:
            os.link(temp,output)
        except FileExistsError as exc:
            raise FileExistsError(f'导出文件已存在，不覆盖：{output}') from exc
    finally:
        os.unlink(temp)
