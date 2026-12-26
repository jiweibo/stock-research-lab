"""Fictional prices and action evidence for temporary Web Console test databases."""
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import single_stock_calibration as engine
import stocklab
from scripts import collect_mu_history as mu


def seed(db, *, clean_raw_suffix=False):
    days, calendar = mu.expected_sessions_between("2019-01-01", "2023-12-31")
    days = days[-800:]
    prices = engine._demo_window(len(days))[0].closes
    keys = {}
    for mode in ("raw", "total-return"):
        timed = mode == "total-return"
        source = "fixture-" + mode
        csv = db.parent / (source + ".csv")
        reference = db.parent / (source + "-events.csv")
        rows = [dict(symbol=mu.SYMBOL, date=day, currency="USD",
                     close=f"{price / (2 if timed and i >= 500 else 1):.3f}")
                for i, (day, price) in enumerate(zip(days, prices))]
        csv.write_text(mu.render_csv(rows))
        events = []
        terms = ["date,dividend,split_factor" + (",available_at,pay_day" if timed else "")]
        indices = (60, 170, 280, 390, 500, 610, 720)
        if not timed and clean_raw_suffix:
            indices = (2, 8, 14, 20, 26, 32)
        for i in indices:
            split = timed and i == 500
            cash, factor = ("0", "2") if split else ("0.1", "1")
            events.append(dict(date=days[i], dividend=cash, split_factor=factor))
            line = f"{days[i]},{cash},{factor}"
            if timed:
                line += f",{days[i]}T12:00:00Z," + ("" if split else days[i + 2])
            terms.append(line)
        reference.write_text("\n".join(terms) + "\n")
        meta = mu.make_manifest(csv, rows, events, calendar, "2024-01-02T01:00:00+00:00",
                                mu.sha256_file(csv))
        csv.with_suffix(".csv.manifest.json").write_text(json.dumps(meta))
        with redirect_stdout(io.StringIO()) as output:
            status = stocklab.main(["--db", str(db), "admit-mu", "--csv", str(csv),
                                    "--actions-reference", str(reference), "--source", source,
                                    "--corporate-actions", mode])
        if status:
            raise RuntimeError("fixture admission failed")
        keys[mode] = json.loads(output.getvalue())["admission_sha256"]
    return keys


if __name__ == "__main__":
    import uvicorn

    with tempfile.TemporaryDirectory() as directory:
        db = Path(directory) / "fixture.sqlite3"
        seed(db)
        os.environ.update(STOCKLAB_CALIBRATION_DB=str(db), STOCKLAB_WEB_QUOTES="0")
        uvicorn.run("webapp.api:app", host="127.0.0.1", port=18763)
