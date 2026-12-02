"""Use a fixed clock and synthetic rows to demo the actual valuation command."""
import json
import sys
import tempfile
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import paper_value
import stocklab


def demo():
    with tempfile.TemporaryDirectory(prefix='stocklab-value-') as work:
        ledger, prices = (str(Path(work)/f) for f in ('paper.sqlite3','research.sqlite3'))
        def cli(*args):
            if stocklab.main(list(args)) != 0:
                raise SystemExit(1)
        def paper(*args):
            cli('paper','--paper-db',ledger,*args)
        paper('init')
        for ccy in ('CNY','USD'):
            paper('fund',ccy,'2000','--request-id','fund-'+ccy)
        for key,code,qty,fee in (('cn','CN:600519','100','5'),('us','US:IBM','5','0'),
                                 ('noquote','US:DEMO','1','0')):
            common=('--day','2026-11-25')
            paper('order',key,code,'buy',qty,'--limit','10','--fee-cap',fee,*common,'--request-id',key+'-order')
            paper('fill',key,qty,'--price','10','--fee',fee,*common,'--request-id',key+'-fill')
        cli('--db',prices,'import-csv',str(ROOT/'examples/paper-value-synthetic.csv'),'--source','synthetic','--basis','raw')
        sources=('--prices-db',prices,'--cn-source','synthetic','--us-source','synthetic')
        before = [Path(path).read_bytes() for path in (ledger,prices)]
        with patch.object(paper_value,'datetime',wraps=datetime) as clock:
            clock.now.return_value=datetime(2026,11,27,19,31,tzinfo=timezone.utc)
            paper('value',*sources)
            output=StringIO()
            with redirect_stdout(output):
                paper('value',*sources,'--json')
            risk_output=StringIO()
            with redirect_stdout(risk_output):
                paper('risk',*sources,'--json')
        data=json.loads(output.getvalue())
        risk=json.loads(risk_output.getvalue())['groups']
        group=data['groups']
        by_code={r['symbol']:r for r in data['positions']}
        assert by_code['CN:600519']['unrealized_pnl']=='95.0000'
        assert group['CNY']['estimated_account_value']=='2095.0000'
        assert group['USD']['unrealized_pnl_subtotal']=='-5.0000'
        assert group['USD']['coverage']=='PARTIAL' and group['USD']['estimated_account_value'] is None
        assert by_code['US:DEMO']['status']=='MISSING_QUOTE'
        assert risk['CNY']['cash_pct_of_account']=='47.49'
        assert risk['CNY']['top_positions'][0]['share_of_stock_value_pct']=='100.00'
        assert risk['USD']['cash_pct_of_account'] is None and risk['USD']['top_positions']==[]
        assert risk['USD']['unpriced_count_pct']=='50.00'
        assert risk['USD']['unpriced_book_cost_pct']=='16.67'
        print('PASS 两市风险覆盖、现金比例及市值分母')
        assert before==[Path(path).read_bytes() for path in (ledger,prices)]
        print('PASS 两市估值、缺报价不汇总账户总值、两个库只读')


if __name__ == '__main__':
    demo()
