"""Self-contained HTML view of strategy evaluation results."""
from decimal import Decimal
from html import escape

from portfolio_evaluation import BENCHMARK
import research_data as pit

PALETTE = ('#414c60', '#087f79', '#9c4a0e', '#5650a1', '#a1325c', '#326da7')
STYLE = """
* { box-sizing: border-box }
body { margin: 0; color: #17243b; background: #f1f5f8;
       font: 16px/1.55 system-ui, -apple-system, sans-serif }
main { max-width: 1152px; margin: auto; padding: 48px clamp(16px, 4vw, 48px) 36px }
header { border-bottom: 2px solid #087f79; padding-bottom: 20px; margin-bottom: 32px }
section { background: white; border: 1px solid #d6e0e9; border-radius: 12px;
          margin: 0 0 24px; padding: clamp(14px, 3vw, 28px) }
h1, h2, h3 { line-height: 1.25; margin: 0 0 12px }
h1 { font-size: clamp(1.7rem, 3.8vw, 2.6rem) }
h3 { margin-top: 24px }
p { margin: 0 0 12px }
.note { color: #46566b }
.table-wrap { overflow-x: auto; margin: 12px 0 18px }
table { border-collapse: collapse; width: 100%; font-size: .9rem; font-variant-numeric: tabular-nums }
th, td { padding: .6rem .7rem; border-bottom: 1px solid #dce5ed; text-align: right }
th { white-space: nowrap; background: #eef4f7 }
tbody th { background: #f7fafb }
th:first-child, td:first-child { text-align: left }
tbody td:nth-child(2) { white-space: nowrap }
figure { margin: 8px 0 20px }
svg { width: 100%; height: auto; display: block }
.legend { list-style: none; display: flex; flex-wrap: wrap; gap: 6px 20px; margin: 0; padding: 0 }
.swatch { display: inline-block; width: 1.2em; border-top: 3px solid currentColor; margin-right: .4em;
          vertical-align: middle }
.swatch.dashed { border-top-style: dashed }
details { border-top: 1px solid #dce5ed; padding: 10px 0 }
summary { cursor: pointer; font-weight: 600 }
footer { color: #46566b; font-size: .85rem }
code { overflow-wrap: anywhere }
"""


def _pct(value):
    return f'{Decimal(value) * 100:.2f}%'


def _table(headers, rows):
    headings = ''.join(f'<th scope="col">{escape(heading)}</th>' for heading in headers)
    body = []
    for label, *values in rows:
        cells = ''.join(f'<td>{escape(value)}</td>' for value in values)
        body.append(f'<tr><th scope="row">{escape(label)}</th>{cells}</tr>')
    return (f'<div class="table-wrap" tabindex="0"><table><thead><tr>{headings}</tr></thead>'
            f'<tbody>{"".join(body)}</tbody></table></div>')


def _dates(period):
    return f"{period['start']} 至 {period['end']} · {period['sessions']} 个交易日"


def _metrics(results, labels):
    rows = []
    for ident, label in labels.items():
        result = results[ident]
        spec, metrics = result['strategy'], result['metrics']
        sharpe = metrics['sharpe']
        rows.append((label, f"{spec['name']} {pit.canonical(spec['params'])}",
                     _pct(metrics['total_return']), _pct(result['excess_return']) if 'excess_return' in result else '—',
                     _pct(metrics['max_drawdown']), '—' if sharpe is None else f'{Decimal(sharpe):.2f}',
                     _pct(metrics['turnover']), f"{Decimal(metrics['fees']):,.2f}",
                     f"{Decimal(metrics['slippage_cost']):,.2f}", f"{Decimal(metrics['trading_cost']):,.2f}"))
    return _table(('策略', '选定参数', '净收益', '超额收益', '最大回撤', 'Sharpe',
                   '累计换手', '手续费', '滑点成本', '交易成本'), rows)


def _validation_summary(book, labels):
    rows = []
    for ident, label in labels.items():
        record = book['walk_forward_summary'][ident]
        rows.append((label, _pct(record['compounded_return']),
                     _pct(record['excess_return']) if ident != BENCHMARK else '—',
                     str(record['folds_above_benchmark']) if ident != BENCHMARK else '—'))
    return _table(('策略', '各轮验证收益连乘', '相对基准', '跑赢基准轮数'), rows)


def _training(results, labels, objective):
    rows = []
    for ident, result in results.items():
        if ident == BENCHMARK:
            continue
        selected = result['strategy']['params']
        for trial in result['training_trials']:
            score = trial['score']
            if score is None:
                formatted = '—'
            else:
                formatted = _pct(score) if objective == 'total_return' else f'{Decimal(score):.2f}'
            rows.append((labels[ident], pit.canonical(trial['params']), formatted,
                         '选用' if trial['params'] == selected else ''))
    return _table(('候选策略', '参数', '训练得分', '选参结果'), rows)


def _nav_chart(results, labels):
    dates = [point['day'] for point in results[BENCHMARK]['nav']]
    series = {}
    for ident in labels:
        values = [Decimal(point['nav']) for point in results[ident]['nav']]
        series[ident] = [value / values[0] - 1 for value in values]
    lo = min(min(values) for values in series.values())
    hi = max(max(values) for values in series.values())
    if lo == hi:
        lo, hi = Decimal('-0.01'), Decimal('0.01')
    left, right, top, bottom = 82, 842, 21, 210

    def x(i):
        return left + (right - left) * i / (len(dates) - 1)

    def y(value):
        return bottom - (bottom - top) * (value - lo) / (hi - lo)

    axes = []
    for i in range(5):
        value = lo + (hi - lo) * i / 4
        height = y(value)
        axes.append(f'<line x1="{left}" x2="{right}" y1="{height:.2f}" y2="{height:.2f}" stroke="#d6e0e9"/>'
                    f'<text x="{left - 8}" y="{height + 5:.2f}" text-anchor="end">{_pct(value)}</text>')
    for i in sorted({0, (len(dates) - 1) // 2, len(dates) - 1}):
        anchor = 'start' if i == 0 else 'end' if i == len(dates) - 1 else 'middle'
        axes.append(f'<text x="{x(i):.2f}" y="{bottom + 24}" text-anchor="{anchor}">{escape(dates[i])}</text>')
    lines, legend = [], []
    for i, (ident, values) in enumerate(series.items()):
        color = PALETTE[i % len(PALETTE)]
        label = escape(labels[ident])
        dashed = ident == BENCHMARK or i >= len(PALETTE)
        dash = ' stroke-dasharray="6 4"' if dashed else ''
        points = ' '.join(f'{x(j):.2f},{y(value):.2f}' for j, value in enumerate(values))
        lines.append(f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="2.5"{dash}>'
                     f'<title>{label}</title></polyline>')
        swatch = 'swatch dashed' if dashed else 'swatch'
        legend.append(f'<li><span class="{swatch}" style="color:{color}"></span>{label}</li>')
    # Keep the fixed-weight reference visible when a candidate exactly tracks it.
    lines.append(lines.pop(0))
    return ('<figure><figcaption>最终样本外累计净收益</figcaption>'
            '<svg viewBox="0 0 870 248" role="img" aria-label="各策略最终样本外累计净收益曲线">'
            f'<g fill="#46566b" font-size="13">{"".join(axes)}</g>{"".join(lines)}</svg>'
            f'<ul class="legend">{"".join(legend)}</ul></figure>')


def _market(market, book, labels, objective):
    holdout = book['holdout']
    title = f"{market} · {book['currency']}"
    warmup = escape(str(book['warmup_sessions']))
    parts = [
        f'<section><h2>{escape(title)}</h2>',
        f'<p class="note">{escape(book["calendar"])} · 预热 {warmup} 个交易日</p>',
        '<h3>最终样本外评估</h3>',
        f'<p>评估 {escape(_dates(holdout["evaluation"]))}<br>训练 {escape(_dates(holdout["training"]))}</p>',
        _nav_chart(holdout['results'], labels),
        _metrics(holdout['results'], labels),
        '<details><summary>最终保留集的训练选参</summary>',
        _training(holdout['results'], labels, objective),
        '</details>',
        f'<h3>Walk-forward 滚动验证 · {len(book["walk_forward"])} 轮</h3>',
        _validation_summary(book, labels),
    ]
    for i, fold in enumerate(book['walk_forward'], 1):
        parts.extend((
            f'<details><summary>第 {i} 轮 · {escape(_dates(fold["evaluation"]))}</summary>',
            f'<p>训练 {escape(_dates(fold["training"]))}</p>',
            _metrics(fold['results'], labels),
            _training(fold['results'], labels, objective),
            '</details>',
        ))
    return ''.join(parts) + '</section>'


def render(result):
    try:
        labels = {BENCHMARK: '固定权重基准'}
        labels.update({candidate['id']: candidate['id'] for candidate in result['config']['candidates']})
        objective = result['config']['validation']['objective']
        objective_label = {'total_return': '训练净收益', 'sharpe': '训练 Sharpe'}[objective]
        sources = result['sources']
        source_label = '合成行情' if sources['price_source'] == 'synthetic' else escape(sources['price_source'])
        sections = ''.join(_market(market, book, labels, objective) for market, book in result['books'].items())
        snapshot = escape(result['snapshot_sha256'])
        evaluation = escape(result['evaluation_sha256'])
    except (AttributeError, ArithmeticError, IndexError, KeyError, TypeError) as exc:
        raise ValueError('策略评估结果字段无效') from exc
    return f"""<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>策略样本外评估 · Stock Research Lab</title><style>{STYLE}</style></head>
<body><main>
<header><h1>策略样本外评估</h1>
<p>行情 {source_label} · 选参指标 {objective_label}</p>
<p class="note">各窗口以相同本金重新模拟。费用按账本本币列示，Sharpe 使用日收益与 252 日年化。
滚动验证汇总连乘独立窗口的收益。所有指标均来自离线成交模拟。</p></header>
{sections}
<footer>快照 SHA-256 <code>{snapshot}</code><br>评估 SHA-256 <code>{evaluation}</code></footer>
</main></body></html>
"""
