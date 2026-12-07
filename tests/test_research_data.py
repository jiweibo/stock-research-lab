import copy
import json
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

import backtest as bt
import research_data as r

ROOT=Path(__file__).resolve().parent.parent
INPUT=ROOT/'examples/research-pit-synthetic.json'
C=bt.Settings(2,D(100000),1,D(0),D(0),D(0),D(0))


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.data=r.read(INPUT)

    def snap(self, source=None):
        try:
            import exchange_calendars
        except ImportError:
            self.skipTest('optional exchange-calendars is not installed')
        return r.freeze(self.data,'us-demo-01','synthetic','synthetic','2025-07-01','2025-07-11',
                        action_source=source)

    def test_visible_version_no_future_fact_or_delisting(self):
        data=r.validate(self.data)
        rows=[x for x in data['facts'] if x['instrument_id']=='us-demo-01']
        self.assertEqual(r.visible(rows,'facts',r.time('2025-07-03T21:59:59Z')),[])
        self.assertEqual(r.visible(rows,'facts',r.time('2025-07-08T08:00:00-04:00'))[0]['value'],'123')
        self.assertEqual(r.visible(rows,'facts',r.time('2025-07-09T22:00:00Z'))[0]['value'],'125')
        listings=[x for x in data['listings'] if x['instrument_id']=='us-demo-01']
        self.assertEqual([x['symbol'] for x in r.listing_at(listings,'2025-07-09',r.time('2025-07-06T12:00:00Z'),
                         'synthetic')],['US:OLD'])
        self.assertEqual([x['symbol'] for x in r.listing_at(listings,'2025-07-09',r.time('2025-07-07T12:00:00Z'),
                         'synthetic')],['US:DEMO'])

    def test_split_dividend_receivable_pay_date_and_delayed_price_revision(self):
        snap=self.snap()
        result=r.replay(snap,'2025-07-10',C)
        days={x['day']:x for x in result['selected_inputs']}
        self.assertEqual(days['2025-07-03']['close'],'105')  # later same-day revision of 109 ignored
        self.assertNotIn('2025-07-04',days)
        self.assertEqual(days['2025-07-03']['decision_at'],'2025-07-03T18:30:00.000000Z')
        self.assertEqual(days['2025-07-07']['symbol'],'US:OLD')
        self.assertEqual(days['2025-07-08']['symbol'],'US:DEMO')
        bench=result['segments']['in_sample']['buy_and_hold']
        eq={a['date']:a for a in bench['equity']}
        self.assertEqual(eq['2025-07-03']['shares'],952)
        self.assertEqual(eq['2025-07-07']['shares'],1904)
        self.assertEqual(D(eq['2025-07-08']['dividend_receivable']),1904)
        self.assertEqual(D(eq['2025-07-08']['cash']),40)
        self.assertEqual(D(eq['2025-07-08']['equity']),D(eq['2025-07-07']['equity']))
        self.assertEqual(D(eq['2025-07-09']['cash']),1944)
        self.assertEqual(D(eq['2025-07-09']['dividend_receivable']),0)
        self.assertEqual(r.replay(snap,'2025-07-10',C),result)

    def test_reject_late_action_instead_of_backfilling(self):
        self.data['actions'][0]['available_at']='2025-07-07T20:01:00Z'
        with self.assertRaisesRegex(ValueError,'事后补入'):
            r.replay(self.snap(),'2025-07-10',C)

    def test_reject_missing_price_and_unrecognized_action_source(self):
        with self.assertRaisesRegex(ValueError,'大幅跳变'):
            r.replay(self.snap('other'),'2025-07-10',C)
        quotes=[row for row in self.data['prices'] if row['instrument_id']=='us-demo-01' and row['day']=='2025-07-01']
        quotes[0]['available_at']='2025-07-01T19:59:00Z'
        with self.assertRaisesRegex(ValueError,'没有在收盘至决策截止'):
            r.replay(self.snap(),'2025-07-10',C)

    def test_explicit_snapshot_and_run_fingerprint_and_no_overwrite(self):
        self.snap()  # verifies optional calendar exists
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            snap=root/'freeze.json'
            run1=root/'run-one.json'
            run2=root/'run-two.json'
            def cli(*argv):
                return subprocess.run([sys.executable,str(ROOT/'stocklab.py'),'research',*argv],capture_output=True,text=True)
            out=cli('freeze','--input',str(INPUT),'--instrument','us-demo-01','--source','synthetic',
                    '--listing-source','synthetic','--start','2025-07-01','--end','2025-07-11','--output',str(snap))
            self.assertEqual(out.returncode,0,out.stderr)
            args=('replay','--snapshot',str(snap),'--split','2025-07-10','--lookback','2')
            for target in (run1,run2):
                out=cli(*args,'--output',str(target))
                self.assertEqual(out.returncode,0,out.stderr)
            self.assertEqual(run1.read_bytes(),run2.read_bytes())
            check=('verify-run','--snapshot',str(snap),'--run',str(run1))
            self.assertIn('PASS',cli(*check).stdout)
            report=json.loads(run1.read_text())
            report['selected_inputs'][0]['close']='999'
            run1.write_text(json.dumps(report))
            self.assertIn('不一致',cli(*check).stderr)
            self.assertEqual(cli(*args,'--output',str(run2)).returncode,1)
            data=json.loads(snap.read_text())
            data['sessions'][0]['close_at']='2025-07-01T00:00:00Z'
            snap.write_text(json.dumps(data))
            self.assertIn('SHA-256 不匹配',cli(*check).stderr)

    def test_schema_rejects_ambiguous_input(self):
        other=copy.deepcopy(self.data)
        other['prices'][0]['available_at']='2025-07-01T20:15:00'
        with self.assertRaisesRegex(ValueError,'时区'):
            r.validate(other)
        self.data['prices'].append(self.data['prices'][0])
        with self.assertRaisesRegex(ValueError,'重复版本'):
            r.validate(self.data)

    def test_freeze_and_open_reject_close_on_wrong_day(self):
        sessions = [dict(day='2025-07-01', close_at=r.time('2025-07-01T20:00:00Z'),
                         decision_at=r.time('2025-07-01T21:30:00Z'))]
        args = (self.data, 'us-demo-01', 'synthetic', 'synthetic', '2025-07-01', '2025-07-02')

        def schedule(*_):
            return copy.deepcopy(sessions), 'test-calendar'

        snap = r.freeze(*args, schedule=schedule)
        sessions[0].update(close_at=r.time('2025-07-02T20:00:00Z'),
                           decision_at=r.time('2025-07-02T21:30:00Z'))
        with self.assertRaisesRegex(ValueError, '收盘日期'):
            r.freeze(*args, schedule=schedule)
        snap['sessions'] = sessions
        snap.pop('snapshot_sha256')
        snap['snapshot_sha256'] = r.fingerprint(snap)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'snapshot.json'
            path.write_text(json.dumps(snap))
            with self.assertRaisesRegex(ValueError, '收盘日期'):
                r.open_snapshot(path)

    def test_apply_split_refuses_unmodeled_fractional_shares(self):
        days=['2025-07-01','2025-07-02','2025-07-03']
        action={'kind':'split','numerator':1,'denominator':2,'id':'reverse'}
        cfg=bt.Settings(2,D(3),1,D(0),D(0),D(0),D(0))
        with self.assertRaisesRegex(ValueError,'碎股'):
            bt.simulate(days,[D(1),D(1),D(2)],range(3),cfg,{},lambda i,s:True,{},
                        {days[-1]:[action]})
