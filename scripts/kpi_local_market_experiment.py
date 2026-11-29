"""Partition, train, and independently replay the fixed five-league experiment."""

import argparse
import gzip
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'runtime'), str(ROOT)]
from publication import deliver
from v2_test.data_contract import digest
from research_program import kpi_local_market_shape as model
from research_program import kpi_sharp_replay as replay
from research_program.future_validation import sha
from research_program.kpi_stage1_scorecard import build_scorecard
from research_program.kpi_validation import settle_ou


def read_rows(path):
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rt', encoding='utf-8') as handle:
        return [json.loads(line) for line in handle if line.strip()]


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True,
                      allow_nan=False).encode()


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    deliver(path, gzip.compress(content, mtime=0) if path.suffix == '.gz' else content)


def write_rows(path, rows):
    write(path, b''.join(encode(row) + b'\n' for row in rows))


def protocol_at(path):
    protocol = json.loads(path.read_bytes())
    spec = protocol['model']
    if (protocol['version'] != model.VERSION or set(protocol['scope']) != set(model.LEAGUES)
            or spec['neighbours'] != model.NEIGHBOURS or spec['feature_scales'] != model.SCALES.tolist()
            or tuple(spec['score_weights']) != model.SCORE_WEIGHTS
            or tuple(spec['direction_weights']) != model.DIRECTION_WEIGHTS):
        raise ValueError('implementation differs from the registered candidate family')
    previous = None
    for block in [protocol['fit'], protocol['selection'], *protocol['evaluations'].values()]:
        if block['from'] > block['through'] or previous and previous >= block['from']:
            raise ValueError('registered date blocks overlap or are out of order')
        previous = block['through']
    return protocol


def split(history, protocol, out):
    rows = read_rows(history)
    spec = {'fit': protocol['fit'], 'selection': protocol['selection'],
            **{k: v for k, v in protocol['evaluations'].items() if k != 'certified_archive'}}
    assigned = set()
    for name, block in spec.items():
        selected = [r for r in rows if block['from'] <= r['game_date'] <= block['through']]
        assigned.update(model.check_block(selected, block, known_ids=assigned, league_scope=model.LEAGUES))
        write_rows(out / (name + '.jsonl.gz'), selected)
    if len(rows) != len(assigned):
        raise ValueError('unassigned source rows')


def code_id():
    return {p: sha(ROOT / 'runtime' / 'research_program' / p)
            for p in ('kpi_local_market_shape.py', 'kpi_sharp_replay.py',
                      'sharp_consensus_kernel.py', 'market_baseline.py', 'three_arm_model.py')}


def base_data(rows, cache, workers):
    markets = [model.pregame(r) for r in rows]
    if cache and cache.is_file():
        return replay.load_prepared_baselines(cache, markets)
    return replay.prepare_baselines(markets, workers=workers)


def candidate_options(row, memory, base, i):
    sharp = base['forecasts'][i]['sharp']
    if not sharp.get('primary'):
        return None
    return model.options(row, memory.distribution(row), base['consensus_matrix'][i],
                         base['kernel_matrix'][i], sharp)


def fit(args, protocol):
    training, selection = read_rows(args.fit), read_rows(args.selection)
    ids = model.check_block(training, protocol['fit'], league_scope=model.LEAGUES)
    model.check_block(selection, protocol['selection'], known_ids=ids, league_scope=model.LEAGUES)
    memory = model.fit_memory(training)
    local = model.LocalScores(memory)
    base = base_data(selection, args.cache, args.workers)
    pairs = [(row, candidate_options(model.pregame(row), local, base, i))
             for i, row in enumerate(selection)]
    comparable = [(row, heads) for row, heads in pairs if heads is not None]
    weights, audit = model.choose(comparable)
    artifact = {'version': model.VERSION, 'protocol_sha256': sha(args.protocol), 'code_sha256': code_id(),
                'fit_input_sha256': sha(args.fit), 'selection_input_sha256': sha(args.selection),
                'fit_n': len(training), 'selection_n': len(selection), 'selection_with_heads': len(comparable),
                'selection_through': protocol['selection']['through'], 'selection_counts': audit,
                'weights': weights, 'memory': memory}
    artifact['artifact_sha256'] = digest(artifact)
    write(args.out, encode(artifact))
    return {k: v for k, v in artifact.items() if k != 'memory'}


def load_locked(path, protocol_path):
    artifact = json.loads(gzip.decompress(path.read_bytes()) if path.suffix == '.gz' else path.read_bytes())
    checksum = artifact['artifact_sha256']
    if (digest({k: v for k, v in artifact.items() if k != 'artifact_sha256'}) != checksum
            or artifact['protocol_sha256'] != sha(protocol_path) or artifact['code_sha256'] != code_id()
            or artifact['version'] != model.VERSION):
        raise ValueError('artifact, implementation or protocol checksum mismatch')
    return artifact


def forecast_batch(markets, locked, *, workers=1):
    if any(r['game_date'] <= locked['selection_through'] for r in markets):
        raise ValueError('target must follow model selection')
    local = model.LocalScores(locked['memory'])
    base = base_data(markets, None, workers)
    predictions = {}
    for i, row in enumerate(markets):
        native = base['forecasts'][i]
        sharp = native['sharp']
        heads = candidate_options(row, local, base, i)
        candidate = model.pick(row, heads, locked['weights'], sharp) if sharp.get('primary') else dict(sharp)
        predictions[row['match_id']] = {**native, 'candidate': candidate}
    return predictions


def score(rows, forecasts):
    by_model = {name: {r['match_id']: forecasts[r['match_id']][name] for r in rows}
                for name in ('candidate', 'sharp', 'B0')}
    card = build_scorecard(rows, by_model)
    del card['rows']  # The adjacent row-level file contains the original picks and outcomes.
    return card


def issuance_wdl(rows, forecasts):
    """Distinguish historical B0's tie ordering from the issued unique lowest price."""
    issued = hits = differences = 0
    for r in rows:
        baseline = forecasts[r['match_id']]['B0']
        pick = baseline.get('issued_wdl')
        differences += pick != baseline.get('wdl')
        if pick is not None:
            h, a = r['home_goals'], r['away_goals']
            issued += 1
            hits += pick == ('home' if h > a else 'away' if h < a else 'draw')
    return {'planned': len(rows), 'issued': issued, 'hits': hits, 'changed_or_abstained': differences}


def quarter_audit(rows, forecasts):
    details = []
    for r in rows:
        line = r['line']
        if line is None or (2 * line).is_integer():
            continue
        f = forecasts[r['match_id']]['sharp']
        if not f.get('total_direction') or not f.get('legacy_total_direction'):
            continue
        n = r['home_goals'] + r['away_goals']
        strict = settle_ou(n, line, f['total_direction'])
        legacy = settle_ou(n, line, f['legacy_total_direction'])
        details.append((strict == 'FULL_WIN', legacy == 'FULL_WIN',
                        f['total_direction'] != f['legacy_total_direction']))
    return {'planned': sum(r['line'] is not None and (2 * r['line']) % 1 != 0 for r in rows),
            'common_n': len(details), 'strict_full_win': sum(x[0] for x in details),
            'legacy_full_win': sum(x[1] for x in details), 'direction_changes': sum(x[2] for x in details),
            'corrected': sum(a and not b for a,b,_ in details), 'lost': sum(b and not a for a,b,_ in details)}


def evaluate(args, protocol):
    locked = load_locked(args.artifact, args.protocol)
    spec = protocol['evaluations'][args.cohort]
    rows = read_rows(args.input)
    leagues = None if args.cohort == 'certified_archive' else model.LEAGUES
    model.check_block(rows, spec, league_scope=leagues)
    forecasts = forecast_batch([model.pregame(r) for r in rows], locked, workers=args.workers)
    record = {'cohort': args.cohort, 'artifact_sha256': locked['artifact_sha256'],
              'input_sha256': sha(args.input), 'all': score(rows, forecasts),
              'B0_issued_wdl': issuance_wdl(rows, forecasts),
              'quarter_direction': quarter_audit(rows, forecasts), 'by_league': {}}
    for league in sorted({r['cohort'] for r in rows}):
        group = [r for r in rows if r['cohort'] == league]
        record['by_league'][league] = score(group, forecasts)
    big_five = [r for r in rows if r['cohort'] in model.LEAGUES]
    if args.cohort == 'certified_archive':
        record['big_five'] = score(big_five, forecasts)
        record['big_five_quarter_direction'] = quarter_audit(big_five, forecasts)
        # The original freezes stored only the primary book. Check the old
        # quarter-line claim with that information set as a separate control.
        original = [dict(model.pregame(r), books_wdl=r['frozen_books_wdl'],
                         books_total=r['frozen_books_total']) for r in rows]
        fixed = replay.prepare_baselines(original, workers=args.workers)
        base = {r['match_id']: p for r, p in zip(rows, fixed['forecasts'], strict=True)}
        record['original_primary_book_quarter_direction'] = quarter_audit(rows, base)
    record['sharp_fallbacks_outside_scope'] = sum(r['cohort'] not in model.LEAGUES and
            forecasts[r['match_id']]['candidate'].get('fallback') == 'sharp' for r in rows)
    row_file = args.out / (args.cohort + '-rows.jsonl.gz')
    write_rows(row_file, ({**{k: r.get(k) for k in ('match_id', 'home', 'away', 'game_date', 'cohort',
          'line', 'home_goals', 'away_goals', 'evidence_type')}, 'predictions': forecasts[r['match_id']]}
          for r in rows))
    record['row_file_sha256'] = sha(row_file)
    write(args.out / (args.cohort + '-scorecard.json'), json.dumps(record, ensure_ascii=False,
          indent=2, allow_nan=False).encode() + b'\n')
    return {'cohort': args.cohort, 'planned': len(rows), 'artifact_sha256': locked['artifact_sha256']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest='action', required=True)
    parts = subs.add_parser('split')
    parts.add_argument('--history', required=True, type=Path)
    train = subs.add_parser('fit')
    train.add_argument('--fit', required=True, type=Path)
    train.add_argument('--selection', required=True, type=Path)
    train.add_argument('--cache', type=Path)
    test = subs.add_parser('evaluate')
    test.add_argument('--artifact', required=True, type=Path)
    test.add_argument('--cohort', required=True, choices=('2025-26','2026-27','certified_archive'))
    test.add_argument('--input', required=True, type=Path)
    for command in (parts, train, test):
        command.add_argument('--protocol', required=True, type=Path)
        command.add_argument('--out', required=True, type=Path)
    for command in (train, test):
        command.add_argument('--workers', type=int, default=1)
    args = parser.parse_args()
    protocol = protocol_at(args.protocol)
    if args.action == 'split':
        split(args.history, protocol, args.out)
    else:
        print(json.dumps((fit if args.action == 'fit' else evaluate)(args, protocol), indent=2))


if __name__ == '__main__':
    main()
