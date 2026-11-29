"""Fit the registered common team model and seal prequential SUM/POS predictions."""

import argparse
from collections import Counter, defaultdict
from datetime import date
from itertools import groupby
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'runtime'), str(ROOT)]
from research_program.future_validation import sha
from research_program.kpi_possession_identity import bind_events, club_key, season_start
from research_program.kpi_possession_team import fit_means, select_k, team_forecast
from scripts.kpi_local_market_experiment import encode, read_rows, write, write_rows
from v2_test.data_contract import digest

VERSION = 'WCPP-POSSESSION-NPXG-1'
PROTOCOL_SHA = '23342617d58c17037b8b575a97f83455debff4859ee0214091012ddc191d1db8'
COHORTS = {'eng.1', 'esp.1', 'ger.1', 'ita.1', 'fra.1'}
SIZES = {'early-fit': 7304, 'early-selection': 1826, 'supplementary': 1826, 'fit': 8955,
         'selection': 1752, '2025-26': 1752, '2026-27': 500, 'certified_archive': 86}
PANELS = ('selection', 'supplementary', '2025-26', '2026-27', 'certified_archive')


def implementation_hashes():
    paths = ['scripts/kpi_possession_experiment.py', 'scripts/kpi_possession_statsbomb.py',
             'runtime/research_program/kpi_possession_identity.py', 'runtime/research_program/kpi_possession_team.py',
             'runtime/research_program/score_form.py', 'runtime/research_program/three_arm_model.py',
             'runtime/research_program/kpi_sharp_replay.py', 'runtime/research_program/sharp_consensus_kernel.py',
             'runtime/research_program/market_baseline.py']
    return {path: sha(ROOT / path) for path in paths}


def registered(path):
    if sha(path) != PROTOCOL_SHA:
        raise ValueError('protocol differs from the public preregistration')
    return json.loads(path.read_bytes())


def load_artifact(path, protocol_path):
    registered(protocol_path)
    model = json.loads(path.read_bytes())
    signatures = model.copy()
    checksum = signatures.pop('artifact_sha256')
    if not (digest(signatures) == checksum and model['protocol_sha256'] == PROTOCOL_SHA
            and model['implementation'] == implementation_hashes() and model['version'] == VERSION):
        raise ValueError('model or implementation changed since selection')
    return model


def keyed(rows):
    mapping = {r['match_id']: r for r in rows}
    if len(mapping) != len(rows):
        raise ValueError('duplicate fixture identity')
    return mapping


def read_panel(panels, name, role):
    path = panels / f'{name}-{role}.jsonl.gz'
    rows = read_rows(path)
    if len(rows) != SIZES[name]:
        raise ValueError(f'incorrect registered {name} denominator')
    keyed(rows)
    return rows, sha(path)


def normal(row):
    cohort = row['cohort']
    day = date.fromisoformat(row['game_date'])
    year = season_start(row.get('season_code') or row['season'], day)
    season = f'{year % 100:02d}{(year + 1) % 100:02d}'
    names = {s: club_key(cohort, row.get(s + '_name') or row[s]) for s in ('home', 'away')}
    if names['home'] == names['away'] or date.fromisoformat(row['game_date']).isoformat() != row['game_date']:
        raise ValueError('invalid fixture or date')
    return {**row, **names, 'season': season}


def complete(row):
    return (row.get('stage', 'regular') == 'regular' and row.get('score_basis', 'regulation_90') == 'regulation_90'
            and row.get('regulation_status', 'REGULATION_90') == 'REGULATION_90'
            and row.get('status', 'completed') in ('completed', 'final', 'finished', 'STATUS_FULL_TIME')
            and row.get('provider_status', 'STATUS_FULL_TIME') == 'STATUS_FULL_TIME'
            and all(type(row.get(side + '_goals')) is int and row[side + '_goals'] >= 0 for side in ('home', 'away')))


class History:
    """Append finished days; use an entire team's canonical schedule before checking shot data."""

    def __init__(self):
        self.teams = defaultdict(list)
        self.seen = set()

    def append(self, row, events):
        if not complete(row):
            return
        row = normal(row)
        mid = row['match_id']
        if mid in self.seen:
            raise ValueError(f'duplicate finished fixture {mid}')
        self.seen.add(mid)
        prior = {k: row[k] for k in ('match_id', 'cohort', 'season', 'game_date', 'home', 'away',
                                     'home_goals', 'away_goals')}
        if mid in events:
            prior['shots'] = events[mid]
        for side in ('home', 'away'):
            self.teams[row['cohort'], row['season'], row[side]].append(prior)

    @classmethod
    def from_completed(cls, rows, events):
        history = cls()
        for row in sorted(rows, key=lambda r: (r['game_date'], r['match_id'])):
            history.append(row, events)
        return history

    def before(self, row, side):
        rows = self.teams.get((row['cohort'], row['season'], row[side]), ())
        return [r for r in rows if r['game_date'] < row['game_date']][-6:]


def sorted_days(rows):
    return groupby(sorted(rows, key=lambda r: (r['game_date'], r['match_id'])), key=lambda r: r['game_date'])


def fit_era(panels, training_name, selection_name, seasons, select_season):
    inputs, ih = read_panel(panels, training_name, 'inputs')
    labels, lh = read_panel(panels, training_name, 'labels')
    selection, si = read_panel(panels, selection_name, 'inputs')
    select_labels, sl = read_panel(panels, selection_name, 'labels')
    a, b = keyed(labels), keyed(select_labels)
    if (a.keys() != keyed(inputs).keys() or b.keys() != keyed(selection).keys() or a.keys() & b.keys()
            or {r['cohort'] for r in inputs} != COHORTS or {r['cohort'] for r in selection} != COHORTS
            or {r['season'] for r in inputs} != set(seasons) or {r['season'] for r in selection} != {select_season}
            or max(r['game_date'] for r in inputs) >= min(r['game_date'] for r in selection)):
        raise ValueError('fit / selection identity or date isolation mismatch')
    fit_rows = [{**r, **a[r['match_id']]} for r in inputs]
    usable = [r for r in fit_rows if complete(r)]
    means = fit_means(usable)
    history = History()
    cases = []
    for _, group in sorted_days(selection):
        day = [normal(r) for r in group]
        for r in day:
            label = b[r['match_id']]
            cases.append({**r, **label, 'home_history': history.before(r, 'home'),
                          'away_history': history.before(r, 'away')})
        for r in day:
            history.append({**r, **b[r['match_id']]}, {})
    if not all(complete(r) for r in cases):
        raise ValueError('missing selection target')
    shrink = select_k(means, cases)
    shrink['scores'] = {str(k): counts for k, counts in shrink['scores'].items()}
    return {'means': means, **shrink, 'fit_n': len(fit_rows), 'fit_regulation_n': len(usable),
            'fit_excluded': [r['match_id'] for r in fit_rows if not complete(r)],
            'fit_dates': [min(r['game_date'] for r in inputs), max(r['game_date'] for r in inputs)],
            'selection_dates': [min(r['game_date'] for r in selection), max(r['game_date'] for r in selection)],
            'inputs_sha256': {training_name: ih, training_name + '-labels': lh,
                              selection_name: si, selection_name + '-labels': sl}}


def fit(panels, protocol_path, output):
    spec = registered(protocol_path)
    eras = {}
    for era, train, sel in [('early', 'early-fit', 'early-selection'), ('modern', 'fit', 'selection')]:
        setup = spec[era]
        eras[era] = fit_era(panels, train, sel, setup['fit_seasons'], setup['select_season'])
    artifact = {'version': VERSION, 'protocol_sha256': PROTOCOL_SHA,
                'implementation': implementation_hashes(), 'eras': eras}
    artifact['artifact_sha256'] = digest(artifact)
    write(output, encode(artifact) + b'\n')


def forecast_one(row, histories, model, controls):
    """Issue from a dated history and unlabelled current inputs. Events have been bound to history IDs."""
    if any(k in row for k in ('home_goals', 'away_goals')):
        raise ValueError('labels must be absent from the fixture')
    out = {k: row[k] for k in ('match_id', 'cohort', 'game_date')}
    out.update({name: controls.get(name) for name in ('B0', 'sharp')})
    market_name = next((n for n in ('sharp', 'B0') if (out[n] or {}).get('primary')), None)
    out.update(active_sides=0, history={}, aggregate_line=row.get('aggregate_line'),
               aggregate_total_direction={'sum': None, 'pos': None}, lambda_delta={'home': 0., 'away': 0.})
    native = None
    if row['cohort'] in COHORTS:
        r = normal(row)
        args = {k: r[k] for k in ('cohort', 'game_date', 'home', 'away', 'season')}
        current_line = r.get('line') if r.get('line') is not None else out['aggregate_line']
        native = team_forecast(model['means'], model['selected_k'], histories.before(r, 'home'),
                               histories.before(r, 'away'), **args, line=current_line)
        out['active_sides'] = native['active_sides']
        out['history'] = {s: {k: native['history'][s][k] for k in ('source', 'window_n', 'goal_n', 'uses_shots',
                                                                      'fallback_reason', 'match_ids')}
                          for s in ('home', 'away')}
    if not out['active_sides'] and market_name:
        out.update(route=market_name, sum=dict(out[market_name]), pos=dict(out[market_name]))
    elif native is None:
        out.update(route='unavailable', sum=None, pos=None)
    else:
        out['route'] = 'native' if out['active_sides'] else 'goals'
        for arm in ('sum', 'pos'):
            picks = native[arm]
            out[arm] = {k: picks[k] for k in ('primary', 'top3', 'wdl', 'total_direction', 'line', 'mu_home', 'mu_away')}
            if row.get('line') is None:
                if out['aggregate_line'] is not None:
                    out['aggregate_total_direction'][arm] = picks['total_direction']
                out[arm].update(line=None, total_direction=None)
        out['lambda_delta'] = {s: out['pos']['mu_' + s] - out['sum']['mu_' + s] for s in ('home', 'away')}
    return out


def predict(panels, protocol_path, model_path, events_path, history_path, out):
    artifact = load_artifact(model_path, protocol_path)
    events = read_rows(events_path)
    canonical = read_rows(history_path)
    manifest = {'version': VERSION, 'artifact_file_sha256': sha(model_path), 'protocol_sha256': PROTOCOL_SHA,
                'native_input_sha256': sha(events_path), 'certified_history_sha256': sha(history_path),
                'target_labels_used_for_scoring': False, 'labels_opened_for_scoring': False,
                'label_policy': 'Issue all predictions on one day before releasing its regulation results to subsequent days; score only after the five forecast files are sealed.',
                'files': {}, 'panels': {}}
    for name in PANELS:
        rows, ih = read_panel(panels, name, 'inputs')
        baselines, bh = read_panel(panels, name, 'controls')
        controls = keyed(baselines)
        if controls.keys() != keyed(rows).keys():
            raise ValueError('baseline ID population changed')
        era = artifact['eras']['early' if name == 'supplementary' else 'modern']
        dates = [min(r['game_date'] for r in rows), max(r['game_date'] for r in rows)]
        if name != 'selection' and era['selection_dates'][1] >= dates[0]:
            raise ValueError('evaluation overlaps selection')
        if name == 'certified_archive':
            events_in_season = [r for r in events if r['season'] == '2627']
            native, joins = bind_events(canonical, events_in_season)
            history = History.from_completed(canonical, native)
            labels, label_hash = {}, None
        else:
            seasons = {r['season'] for r in rows}
            native, joins = bind_events(rows, [r for r in events if r['season'] in seasons])
            history = History()
            # Decode historical result records separately. Only release a day's labels
            # to History after every unlabelled fixture of that day has been issued.
            history_labels, label_hash = read_panel(panels, name, 'labels')
            labels = keyed(history_labels)
            if labels.keys() != controls.keys():
                raise ValueError('previously played fixture population incomplete')
        if any(joins[k] for k in ('duplicate_fixture_ids', 'duplicate_event_ids', 'invalid_fixtures',
                                   'invalid_events', 'unmatched_events')):
            raise ValueError(f'ambiguous or incomplete native binding for {name}')
        forecasts = []
        for _, day_rows in sorted_days(rows):
            day = list(day_rows)
            for r in day:
                if name == 'supplementary' and controls[r['match_id']].get('sharp') is not None:
                    raise ValueError('post-2015 Sharp used on 2015/16 league')
                forecasts.append(forecast_one(r, history, era, controls[r['match_id']]))
            if name != 'certified_archive':
                for r in day:
                    history.append({**r, **labels[r['match_id']]}, native)
        file = out / f'{name}.jsonl.gz'
        write_rows(file, forecasts)
        manifest['files'][file.name] = sha(file)
        manifest['panels'][name] = {'n': len(forecasts), 'dates': dates, 'inputs_sha256': ih,
                                    'controls_sha256': bh, 'historical_results_sha256': label_hash,
                                    'binding': joins, 'active_sides': dict(sorted(Counter(r['active_sides'] for r in forecasts).items())),
                                    'routes': dict(Counter(r['route'] for r in forecasts))}
    write(out / 'manifest.json', encode(manifest) + b'\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('fit', 'predict'))
    for key in ('panels', 'protocol', 'out'):
        parser.add_argument('--' + key, type=Path, required=True)
    for key in ('artifact', 'events', 'certified-history'):
        parser.add_argument('--' + key, type=Path)
    args = parser.parse_args()
    if args.operation == 'fit':
        fit(args.panels, args.protocol, args.out)
    elif any(x is None for x in (args.artifact, args.events, args.certified_history)):
        parser.error('predict requires artifact, events and certified history')
    else:
        predict(args.panels, args.protocol, args.artifact, args.events, args.certified_history, args.out)


if __name__ == '__main__':
    main()
