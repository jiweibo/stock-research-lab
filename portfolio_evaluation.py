"""Chronological strategy comparison on a frozen portfolio snapshot."""
import hashlib
import json
from bisect import bisect_left
from decimal import Context, Decimal, localcontext
from functools import partial
from itertools import product
from pathlib import Path
from statistics import stdev

import backtest as bt
import portfolio
import research_data as pit
import strategies

SCHEMA = 1
BENCHMARK = 'benchmark'
FIXED_WEIGHT = dict(name='fixed_weight', params={})
SESSIONS_PER_YEAR = 252
ZERO = Decimal(0)
ONE = Decimal(1)


def _candidates(raw, registry):
    if not isinstance(raw, list) or not raw:
        raise ValueError('candidates 须为非空列表')
    candidates = {}
    warmup = 0
    for candidate in raw:
        if not isinstance(candidate, dict):
            raise ValueError('候选策略须为对象')
        pit.fields(candidate, ('id', 'name', 'params', 'grid') if 'grid' in candidate
                   else ('id', 'name', 'params'))
        ident, name = pit.token(candidate['id']), pit.token(candidate['name'])
        if ident == BENCHMARK or ident in candidates:
            raise ValueError(f'候选策略 ID 重复或为保留标识：{ident}')
        params, grid = candidate['params'], candidate.get('grid', {})
        if not isinstance(params, dict) or not isinstance(grid, dict):
            raise ValueError(f'{ident} 的 params 和 grid 须为对象')
        if params.keys() & grid.keys():
            raise ValueError(f'{ident} 的同一参数只能在 params 或 grid 中定义一次')
        if any(not isinstance(values, list) or not values for values in grid.values()):
            raise ValueError(f'{ident} 的网格参数须填写非空取值列表')
        keys = sorted(grid)
        variants = {}
        for values in product(*(grid[key] for key in keys)):
            spec = dict(name=name, params={**params, **dict(zip(keys, values))})
            key = pit.canonical(spec['params'])
            if key in variants:
                raise ValueError(f'{ident} 的网格生成了重复参数组合')
            try:
                strategy = registry.create(spec)
            except ValueError as exc:
                raise ValueError(f'{ident} 的参数 {key} 无效：{exc}') from exc
            warmup = max(warmup, strategy.history_length - 1)
            variants[key] = spec
        # Stable tie-break independent of the order of values in the grid.
        candidates[ident] = [variants[key] for key in sorted(variants)]
    return candidates, warmup


def _configuration(raw, snap, registry):
    if not isinstance(raw, dict):
        raise ValueError('策略评估配置须为对象')
    required = ('schema_version', 'candidates', 'validation')
    pit.fields(raw, (*required, 'markets') if 'markets' in raw else required)
    if type(raw['schema_version']) is not int or raw['schema_version'] != SCHEMA:
        raise ValueError('不支持的策略评估配置版本')
    books = snap['spec']['books']
    markets = raw.get('markets', sorted(books))
    if (not isinstance(markets, list) or not markets
            or any(not isinstance(m, str) or m not in books for m in markets)
            or len(set(markets)) != len(markets)):
        raise ValueError('markets 须为快照内互不重复的市场列表')
    settings = raw['validation']
    pit.fields(settings, ('train_sessions', 'test_sessions', 'holdout_start', 'objective'))
    pit.day(settings['holdout_start'])
    for field in ('train_sessions', 'test_sessions'):
        if type(settings[field]) is not int or settings[field] < 2:
            raise ValueError(f'{field} 须为至少 2 的整数')
    if settings['objective'] not in ('total_return', 'sharpe'):
        raise ValueError('objective 须为 total_return 或 sharpe')
    if settings['objective'] == 'sharpe' and settings['train_sessions'] < 3:
        raise ValueError('按 Sharpe 选参至少需要 3 个训练交易日')
    variants, warmup = _candidates(raw['candidates'], registry)
    return dict(raw, markets=sorted(markets)), variants, warmup


def _measure(simulation):
    summary = simulation['summary']
    curve = [dict(day=mark['day'], nav=mark['nav']) for mark in simulation['marks']]
    navs = [mark['nav'] for mark in curve]
    returns = [end / start - ONE for start, end in zip(navs, navs[1:]) if start > ZERO]
    deviation = stdev(returns) if len(returns) == len(navs) - 1 and len(returns) > 1 else ZERO
    sharpe = None
    if deviation:
        sharpe = (sum(returns, ZERO) / len(returns)) / deviation * Decimal(SESSIONS_PER_YEAR).sqrt()
    initial = summary['initial_nav']
    trading_cost = summary['fees'] + summary['slippage_cost']
    return dict(summary, sharpe=sharpe, return_observations=len(returns),
                turnover=summary['gross_traded'] / initial, trading_cost=trading_cost,
                trading_cost_rate=trading_cost / initial), curve


def _select(run, variants, train, objective, market, days):
    choices = {}
    for ident, specs in variants.items():
        trials = []
        for spec in specs:
            metrics, _ = run(spec, train)
            trials.append(dict(params=spec['params'], score=metrics[objective]))
        valid = (i for i, trial in enumerate(trials) if trial['score'] is not None)
        best = 0 if len(trials) == 1 else max(valid, key=lambda i: trials[i]['score'], default=None)
        if best is None:
            raise ValueError(f"{market} {ident} 在训练窗口 {days[train.start]} 至 "
                             f"{days[train.stop - 1]} 的 {objective} 全部未定义")
        choices[ident] = dict(strategy=specs[best], training_trials=trials)
    return choices


def _period(days, window):
    return dict(start=days[window.start], end=days[window.stop - 1], sessions=len(window))


def _compare(run, choices, train, test, days):
    metrics, curve = run(FIXED_WEIGHT, test)
    baseline = metrics['total_return']
    results = {BENCHMARK: dict(strategy=FIXED_WEIGHT, metrics=metrics, nav=curve)}
    for ident, choice in choices.items():
        metrics, curve = run(choice['strategy'], test)
        results[ident] = dict(choice, metrics=metrics, nav=curve,
                              excess_return=metrics['total_return'] - baseline)
    return dict(training=_period(days, train), evaluation=_period(days, test), results=results)


def _compound_folds(folds):
    compounded = dict.fromkeys(folds[0]['results'], ONE)
    wins = dict.fromkeys(compounded, 0)
    for fold in folds:
        for ident, result in fold['results'].items():
            compounded[ident] *= ONE + result['metrics']['total_return']
            wins[ident] += result.get('excess_return', ZERO) > ZERO
    return {ident: dict(compounded_return=wealth - ONE,
                        excess_return=wealth - compounded[BENCHMARK],
                        folds_above_benchmark=wins[ident])
            for ident, wealth in compounded.items()}


def _evaluate_book(snap, market, settings, variants, warmup, registry):
    cfg = snap['spec']['books'][market]
    clock = snap['clocks'][market]
    calendar = clock['sessions']
    days = [tick['day'] for tick in calendar]
    cutoff = bisect_left(days, settings['holdout_start'])
    train_size, test_size = settings['train_sessions'], settings['test_sessions']
    starts = range(warmup, cutoff - train_size - test_size + 1, test_size)
    if not starts or len(days) - cutoff < 2:
        raise ValueError(f'{market} 快照不足：需要 {warmup} 个预热交易日、{train_size} 个训练交易日、'
                         f'{test_size} 个验证交易日，以及至少 2 个最终保留交易日')

    book = {key: value for key, value in cfg.items() if key != 'sma_lookback'}

    def run(inputs, spec, window):
        simulation = portfolio.simulate(snap, market, dict(book, strategy=spec), registry=registry,
                                        inputs=inputs, start=window.start, stop=window.stop)
        return _measure(simulation)

    development = portfolio.load_book(snap, market, cfg, calendar=calendar[:cutoff])
    run_development = partial(run, development)
    select = partial(_select, run_development, variants, objective=settings['objective'],
                     market=market, days=days)
    folds = []
    for start in starts:
        end = start + train_size
        train, test = range(start, end), range(end, end + test_size)
        folds.append(_compare(run_development, select(train), train, test, days))
    final_train = range(cutoff - train_size, cutoff)
    locked = select(final_train)

    # Select all final parameters before selecting quotes from the holdout.
    full_inputs = portfolio.load_book(snap, market, cfg)
    holdout = _compare(partial(run, full_inputs), locked, final_train, range(cutoff, len(days)), days)
    return dict(currency=pit.MONEY[market], calendar=clock['calendar'], warmup_sessions=warmup,
                trailing_development_sessions=cutoff - (starts[-1] + train_size + test_size),
                walk_forward=folds, walk_forward_summary=_compound_folds(folds), holdout=holdout)


def evaluate(snap, raw_config, *, registry=strategies.BUILTINS):
    """Evaluate an opened or newly frozen portfolio snapshot without network or database access."""
    config, variants, warmup = _configuration(raw_config, snap, registry)
    specs = [FIXED_WEIGHT] + [spec for group in variants.values() for spec in group]
    engine = portfolio.engine_metadata(specs, registry=registry)
    engine['source_sha256'][Path(__file__).name] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    with localcontext(Context(prec=38)):
        books = {market: _evaluate_book(snap, market, config['validation'], variants, warmup, registry)
                 for market in config['markets']}
    sources = {key: snap['spec'][key] for key in ('price_source', 'listing_source', 'action_source')}
    body = json.loads(pit.canonical(dict(schema_version=SCHEMA, snapshot_sha256=snap['snapshot_sha256'],
                                        engine=engine, config=config, sources=sources, books=books)))
    return dict(body, evaluation_sha256=pit.fingerprint(body))


def _run_cli(args):
    registry = portfolio.load_registry(args.strategy_module)
    snapshot = portfolio.open_snapshot(args.snapshot, registry=registry)
    result = evaluate(snapshot, pit.read(args.config), registry=registry)
    bt.atomic_export(args.output, result)
    for market, book in result['books'].items():
        period = book['holdout']['evaluation']
        print(f"{market} {book['currency']}：{len(book['walk_forward'])} 个滚动验证窗口，"
              f"最终样本外 {period['start']} 至 {period['end']}")
    print(f"策略评估 SHA-256 {result['evaluation_sha256']}")


def _report_cli(args):
    from portfolio_evaluation_report import render

    result = pit.read(args.evaluation)
    pit.fields(result, ('schema_version', 'snapshot_sha256', 'engine', 'config', 'sources',
                        'books', 'evaluation_sha256'))
    body = {key: value for key, value in result.items() if key != 'evaluation_sha256'}
    if type(body['schema_version']) is not int or body['schema_version'] != SCHEMA or (
            pit.fingerprint(body) != result['evaluation_sha256']):
        raise ValueError('策略评估结果版本或 SHA-256 不匹配')
    html = render(result)
    bt.atomic_write(args.output, lambda file: file.write(html))


def add_parser(actions):
    run = actions.add_parser('evaluate', help='离线比较策略、搜索参数并做滚动和最终样本外评估')
    for name in ('snapshot', 'config', 'output'):
        run.add_argument('--' + name, type=Path, required=True)
    run.add_argument('--strategy-module', action='append', default=[],
                     help='显式加载受信任的本地 Python 策略模块，可重复指定')
    run.set_defaults(portfolio_handler=_run_cli)
    report = actions.add_parser('evaluation-report', help='将评估 JSON 转为本地 HTML 研究报告')
    for name in ('evaluation', 'output'):
        report.add_argument('--' + name, type=Path, required=True)
    report.set_defaults(portfolio_handler=_report_cli)
