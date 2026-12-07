#!/usr/bin/env python3
"""Development acceptance cases for Football-Analysis PR #152.

Run against the clean reviewed checkout with its runtime dependencies installed.
The script generates synthetic records and never fetches provider data.
"""

import argparse
from contextlib import chdir
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import traceback
from unittest.mock import patch


HEAD = 'fae4ed37c2a6d1eb07059c8f983100b840827a8c'
CUTOFF = datetime(2026, 5, 14, 18, tzinfo=timezone.utc)
KICKOFF = CUTOFF + timedelta(hours=1)
HOME, AWAY = 'Synthetic Town', 'Synthetic Albion'
FEATURE_ARMS = ('C_TT', 'C_AH', 'C_Elo')
ARM_NAMES = ('A_baseline', 'B_c2b_primary', *FEATURE_ARMS, 'D_top3_concentrated')
PICK_FIELDS = ('primary', 'top3', 'wdl', 'line', 'total_direction', 'direction_matrix_sha256')


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + '\n', encoding='utf-8')


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def digest(value):
    canonical = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    return sha256(canonical.encode('utf-8'))


class Case:
    def __init__(self, root, name, scenario):
        self.root, self.path = root, root / name
        self.path.mkdir()
        self.row = {'id': name, 'input': scenario, 'checks': [], 'evidence_paths': []}

    def check(self, name, observed, expected):
        passed = observed == expected
        self.row['checks'].append({'check': name, 'expected': expected, 'observed': observed, 'passed': passed})
        return passed

    def evidence(self, path):
        self.row['evidence_paths'].append(path.relative_to(self.root).as_posix())
        return path

    def save(self, name, data):
        path = self.evidence(self.path / name)
        write_json(path, data)
        return path

    def finish(self, work):
        try:
            work(self)
        except Exception as exc:
            self.check('case completes', f'{type(exc).__name__}: {exc}', 'completed')
            self.evidence(self.path / 'error.txt').write_text(traceback.format_exc(), encoding='utf-8')
        checks = self.row['checks']
        self.row['status'] = 'PASS' if checks and all(check['passed'] for check in checks) else 'FAIL'
        write_json(self.path / 'case.json', self.row)
        return self.row


class FixtureClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return (CUTOFF + timedelta(minutes=2)).astimezone(tz)


class FreezeClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return (CUTOFF + timedelta(minutes=3)).astimezone(tz)


def fixture(number, *, line=2.75, total_prices=(1.92, 1.96)):
    from runtime import test_single_model_review

    # The frozen checkout's helper supplies the active market quote schema.
    over, under = total_prices
    books = [('Pinnacle', {'home': 1.76, 'draw': 3.85, 'away': 4.72}, {'over': over, 'under': under})]
    with patch.object(test_single_model_review, 'datetime', FixtureClock):
        data = test_single_model_review._make_live_fixture(
            str(number), 'eng.1', HOME, AWAY, line=line, books=books,
            kickoff_at=KICKOFF.isoformat(), over_odds=over, under_odds=under,
        )
    # The model's ESPN match ID and the odds provider's event ID are distinct.
    data['match_id'] = f'espn:{number}'
    for row in [data['total_quote'], *data['market_snapshots']]:
        row['match_id'] = data['match_id']
    return dict(data, home_id='espn:15211', away_id='espn:15212')


def features(base, *, away_total=True, handicap=-1.25, quote_age=13, away_result_offset=None):
    from runtime.research.test_candidate_elo import event, scoreboard

    quote = base['total_quote']
    participants = [(HOME, 1.75, 1.47, 2.81)]
    if away_total:
        participants.append((AWAY, .75, 3.05, 1.44))
    totals = [{'name': direction, 'description': name, 'point': line, 'price': price}
              for name, line, over, under in participants
              for direction, price in (('Over', over), ('Under', under))]
    spreads = [{'name': HOME, 'point': handicap, 'price': 2.36},
               {'name': AWAY, 'point': -handicap, 'price': 1.64}]
    event_id = quote['provider_match_id']
    quote_clock = (CUTOFF - timedelta(minutes=quote_age)).isoformat()
    native = {'id': event_id, 'sport_key': 'soccer_epl', 'commence_time': base['kickoff_at'],
              'home_team': HOME, 'away_team': AWAY, 'bookmakers': [{'key': 'pinnacle', 'markets': [
                  {'key': 'team_totals', 'last_update': quote_clock, 'outcomes': totals},
                  {'key': 'spreads', 'last_update': quote_clock, 'outcomes': spreads},
              ]}]}
    raw = json.dumps(native, separators=(',', ':'))
    native_receipt = {'url': f'https://api.the-odds-api.com/v4/sports/soccer_epl/events/{event_id}/odds'
                      '?markets=team_totals,spreads', 'provider_match_id': event_id,
                      'captured_at': (CUTOFF - timedelta(minutes=5)).isoformat(),
                      'sha256': sha256(raw.encode('utf-8')), 'payload': raw}
    home_result_clock = CUTOFF - timedelta(days=2)
    away_kickoff = CUTOFF - timedelta(days=1, hours=3)
    away_result_clock = (CUTOFF - timedelta(days=1) if away_result_offset is None
                         else CUTOFF + timedelta(seconds=away_result_offset))
    history = [
        scoreboard([event('15291', (home_result_clock - timedelta(hours=3)).isoformat(),
                          15211, 15213, (2, 0))], home_result_clock.isoformat()),
        scoreboard([event('15292', away_kickoff.isoformat(), 15212, 15214, (0, 1))], away_result_clock.isoformat()),
    ]
    return dict(base, candidate_market_captures=[native_receipt], elo_history=history)


def arms(prediction):
    return prediction['candidate_arms']['arms']


def predict(data):
    from runtime.prediction_service import run

    return run(data)


def official_fields(prediction):
    attached = {'candidate_arms', 'execution_audit', 'generated_at'}
    official = {key: value for key, value in prediction.items() if key not in attached}
    official['model'] = {key: value for key, value in official['model'].items() if key != 'generated_at'}
    return official


def changed_fields(first, second):
    return sorted(key for key in first.keys() | second.keys()
                  if key not in first or key not in second or first[key] != second[key])


def normal_case(case):
    base = fixture(152001)
    extended = features(base)
    pristine = deepcopy(extended)
    first, enriched = predict(base), predict(extended)
    for name, value in (('core-input.json', base), ('feature-input.json', extended),
                        ('core-output.json', first), ('feature-output.json', enriched)):
        case.save(name, value)
    case.check('fixture kept byte-equivalent', digest(extended), digest(pristine))
    case.check('active prediction and official eligibility',
               [enriched['status'], enriched['formal_kpi_eligible']], ['AVAILABLE', True])
    case.check('changed main output fields, excluding the generation clock and experiment provenance',
               changed_fields(official_fields(first), official_fields(enriched)), [])
    case.check('both active-model inputs retain the core fixture',
               [digest(enriched['input']), digest(enriched['model']['input'])], [digest(base)] * 2)
    section = enriched['candidate_arms']
    case.check('same match, cutoff, kickoff, source and full input hash',
               [section[key] for key in ('match_id', 'cutoff_at', 'kickoff_at', 'source_commit', 'input_sha256')],
               [base['match_id'], base['cutoff_at'], base['kickoff_at'], HEAD, digest(extended)])
    saved = arms(enriched)
    case.check('six expected arms', sorted(saved), sorted(ARM_NAMES))
    case.check('all six arms available at the original Asian total line',
               [[saved[name]['status'], saved[name]['line']] for name in ARM_NAMES], [['AVAILABLE', 2.75]] * 6)
    active_picks = [enriched['primary'], enriched['decoupled_top3'], enriched['wdl'],
                    2.75, enriched['full_win_total']['strict_full_win_direction'], enriched['consensus_matrix_sha256']]
    case.check('baseline equals active primary, displayed Top3, WDL, total and C1 matrix',
               [saved['A_baseline'][key] for key in PICK_FIELDS], active_picks)
    for name in ('B_c2b_primary', 'D_top3_concentrated'):
        case.check(f'{name} direction picks use A at the same line',
                   [saved[name][key] for key in PICK_FIELDS[2:]], active_picks[2:])
    case.check('B uses original C2b score cells',
               [saved['B_c2b_primary'][key] for key in ('primary', 'top3', 'matrix_sha256')],
               [enriched['kernel_top3'][0], enriched['kernel_top3'], enriched['kernel_matrix_sha256']])
    case.check('D retains A primary and has three distinct scores',
               [saved['D_top3_concentrated']['primary'], len(set(saved['D_top3_concentrated']['top3']))],
               [enriched['primary'], 3])
    for name in FEATURE_ARMS:
        arm = saved[name]
        matrix = arm['matrix']
        mass = math.fsum(math.fsum(row) for row in matrix)
        checksum = digest(matrix)
        case.check(f'{name} has a normalized 21×21 matrix bound to its own directions',
                   [len(matrix), sorted({len(row) for row in matrix}), round(mass, 12),
                    arm['matrix_sha256'], arm['direction_matrix_sha256']], [21, [21], 1.0, checksum, checksum])
        case.check(f'{name} has a measurable tilt from C1', checksum != enriched['consensus_matrix_sha256'], True)
    elo = saved['C_Elo']['evidence']
    case.check('two verified prior results produce the expected Elo ratings and clock',
               [elo['home_rating'], elo['away_rating'], elo['as_of']],
               [1510, 1490, (CUTOFF - timedelta(days=1)).isoformat()])


VARIANTS = (
    ('missing-away-tt', 'One native TT market has only the home team pair.', {'away_total': False},
     {'C_TT': 'NO_BILATERAL_TEAM_TOTALS'}),
    ('redundant-ah', 'The only Asian handicap is −0.5/+0.5.', {'handicap': -.5},
     {'C_AH': 'NO_COMPLEMENTARY_SPREADS'}),
    ('late-elo', 'The away team’s only prior result is captured one second after the cutoff.', {'away_result_offset': 1},
     {'C_Elo': 'INSUFFICIENT_ELO_HISTORY'}),
    ('same-instant-elo', 'The away team’s only prior result is captured exactly at the cutoff.', {'away_result_offset': 0},
     {'C_Elo': 'INSUFFICIENT_ELO_HISTORY'}),
    ('stale-feature-quotes', 'TT/AH quote time is 61 minutes before cutoff. The published total quote stays current.',
     {'quote_age': 61}, {'C_TT': 'STALE_AT_CUTOFF', 'C_AH': 'STALE_AT_CUTOFF'}),
)


def fallback_case(case, options, expected_reasons):
    base = fixture(152001)
    extended = features(base, **options)
    prediction = predict(extended)
    case.save('feature-input.json', extended)
    case.save('feature-output.json', prediction)
    case.check('changed main output fields versus the core input',
               changed_fields(official_fields(predict(base)), official_fields(prediction)), [])
    saved = arms(prediction)
    for name in FEATURE_ARMS:
        reason = expected_reasons.get(name)
        case.check(f'{name} decision and reason', [saved[name]['status'], saved[name]['reason']],
                   ['FALLBACK', reason] if reason else ['AVAILABLE', None])
        if reason:
            case.check(f'{name} fallback source and picks',
                       [saved[name]['fallback_arm'], *[saved[name][key] for key in PICK_FIELDS]],
                       ['A_baseline', *[saved['A_baseline'][key] for key in PICK_FIELDS]])


def publication_case(case, *, legacy=False):
    from runtime import publication
    from runtime.research import analysis_freeze

    data = features(fixture(152001))
    prediction = predict(data)
    case.save('feature-input.json', data)
    with chdir(case.path), patch.object(analysis_freeze, 'datetime', FreezeClock):
        out, freeze_root = Path('prediction.json'), Path('freezes')
        journal = out.with_suffix('.json.publication.json')
        if legacy:
            save = publication.save

            def legacy_save(*args, **kwargs):
                receipt = save(*args, **kwargs)
                return dict(receipt, path=Path(receipt['path']).relative_to(case.path).as_posix())

            with patch.object(publication, 'save', side_effect=legacy_save):
                publication.publish(prediction, data, out=out, freeze_root=freeze_root)
            case.check('legacy receipt uses a relative path',
                       Path(read_json(journal)['receipt']['path']).is_absolute(), False)
            original_delivery = out.read_bytes()
        else:
            interrupted = None
            with patch.object(publication, 'deliver', side_effect=OSError('synthetic interruption after freeze')):
                try:
                    publication.publish(prediction, data, out=out, freeze_root=freeze_root)
                except OSError as exc:
                    interrupted = str(exc)
            case.check('delivery interruption was observed', interrupted, 'synthetic interruption after freeze')
            case.check('interrupted journal and output state', [read_json(journal)['status'], out.exists()], ['FROZEN', False])
            original_delivery = None
        before = read_json(journal)
        record_path = Path(before['receipt']['path']).resolve()
        before_bytes = record_path.read_bytes()
        case.check('published freeze count before retry', len(analysis_freeze.load_verified(freeze_root)), 1)
        if legacy:
            publication.publish(None, None, out=out, freeze_root=freeze_root, resume=True)
        else:
            # Retry from a different working directory, using the same output journal.
            retry_cwd, target = Path('retry-cwd'), out.resolve()
            retry_cwd.mkdir()
            with chdir(retry_cwd):
                publication.publish(None, None, out=target, freeze_root=freeze_root, resume=True)
        record, = analysis_freeze.load_verified(freeze_root)
        after = read_json(journal)
        published = read_json(out)
        case.check('journal reaches DELIVERED with the original receipt', [after['status'], after['receipt']],
                   ['DELIVERED', before['receipt']])
        case.check('one first freeze and unchanged file bytes',
                   [record['revision'], record['evaluation_slot'], sha256(record_path.read_bytes())],
                   [1, 'FIRST_PREMATCH', sha256(before_bytes)])
        case.check('delivered envelope and verified freeze receipt agree with the first publication',
                   [digest(published['candidate_arms']), published['freeze_receipt']['sha256'], record['model_promotion']],
                   [digest(record['payload']['candidate_arms']), record['record_sha256'], False])
        if legacy:
            case.check('previously delivered output bytes were preserved', sha256(out.read_bytes()), sha256(original_delivery))
        for path in (out.resolve(), journal.resolve(), record_path):
            case.evidence(path)


def cli(case, head, command):
    env = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL', 'SYSTEMROOT') if key in os.environ}
    completed = subprocess.run([sys.executable, '-B', *map(str, command)], cwd=head, env=env,
                               encoding='utf-8', capture_output=True, timeout=60)
    case.evidence(case.path / 'stdout.txt').write_text(completed.stdout, encoding='utf-8')
    case.evidence(case.path / 'stderr.txt').write_text(completed.stderr, encoding='utf-8')
    case.save('command.json', {'argv': ['python', '-B', *map(str, command)], 'exit_code': completed.returncode})
    case.check('CLI exit code', completed.returncode, 0)
    return completed


def prepare_review(root):
    from runtime.research import analysis_freeze

    archive = root / 'review-input'
    archive.mkdir()
    freeze_root = archive / 'freezes'
    settled = {'native': (2, 1), 'push': (2, 1), 'fallback': (1, 1), 'historical': (1, 0), 'abstain': (0, 0)}
    full = features(fixture(152021))
    push = features(fixture(152022, line=3.0))
    fallback = features(fixture(152023), away_total=False, handicap=-.5, away_result_offset=1)
    historical = fixture(152024)
    pending = features(fixture(152025, line=4.5, total_prices=(1.84, 2.04)))
    abstain = {key: value for key, value in fixture(152026).items()
               if key not in ('market_snapshots', 'total_quote', 'quote_source_evidence')}
    fixtures = dict(native=full, push=push, fallback=fallback, historical=historical, pending=pending, abstain=abstain)
    firsts, later = {}, None
    with patch.object(analysis_freeze, 'datetime', FreezeClock):
        for label, data in fixtures.items():
            prediction = predict(data)
            if label == 'historical':
                prediction.pop('candidate_arms')
            receipt = analysis_freeze.save(prediction, data, stage='prematch', track='sharp-consensus-kernel',
                                           root=freeze_root)
            firsts[label] = read_json(Path(receipt['path']))
        revised = features(historical)
        later = analysis_freeze.save(predict(revised), revised, stage='prematch', track='sharp-consensus-kernel',
                                     root=freeze_root)
    results = [dict(match_id=data['match_id'], home_goals=settled[label][0], away_goals=settled[label][1],
                    status='STATUS_FULL_TIME', score_basis='regulation_90',
                    source='https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard')
               for label, data in fixtures.items() if label in settled]
    results_path = archive / 'results.json'
    write_json(results_path, results)
    return freeze_root, results_path, settled, firsts, later


def pair_expected(firsts, settled, name, labels, metric):
    pairs = []
    for label in labels:
        frozen = arms(firsts[label]['payload'])
        a, candidate = frozen['A_baseline'], frozen[name]
        home, away = settled[label]
        score = f'{home}-{away}'
        wdl = 'home' if home > away else 'away' if home < away else 'draw'
        if metric == 'top1':
            pairs.append([a['primary'] == score, candidate['primary'] == score])
        elif metric == 'top3':
            pairs.append([score in a['top3'], score in candidate['top3']])
        elif metric == 'wdl':
            pairs.append([a['wdl'] == wdl, candidate['wdl'] == wdl])
        else:
            # Each paired sample's observed total is 3. The 3.0 line pushes and
            # 2.75 settles a half stake. Neither side produces a full win.
            if a['line'] != 3.0:
                pairs.append([False, False])
    return [len(pairs), sum(a for a, _ in pairs), sum(b for _, b in pairs),
            sum(b and not a for a, b in pairs), sum(a and not b for a, b in pairs)]


def review_case(case, head, command, review):
    freeze_root, results, settled, firsts, later = review
    report_path = case.path / 'review.json'
    markdown = case.path / 'review.md'
    for path in (freeze_root, results):
        case.evidence(path)
    completed = cli(case, head, [*command, '--mode', 'batch', '--track', 'sharp-consensus-kernel',
                                 '--freeze-root', freeze_root, '--results', results, '--revision-policy', 'latest',
                                 '--out', report_path, '--markdown-out', markdown])
    if completed.returncode:
        return
    report = read_json(case.evidence(report_path))
    section = report['market_diagnostics']['candidate_arms']
    group = section['cohorts']['full_batch']
    by_id = {row['match_id']: row for row in section['matches']}
    case.check('full batch keeps six distinct match IDs', sorted(by_id), sorted(row['match_id'] for row in firsts.values()))
    case.check('full batch, certified results, pending, abstained, qualified, bound and forward-pairable counts',
               [group[field] for field in ('match_count', 'settled_count', 'pending_count', 'abstain_count',
                                           'qualified_model_count', 'bound_candidate_count', 'forward_pairable_count')],
               [6, 5, 1, 1, 5, 4, 4])
    historical = firsts['historical']
    old_id = historical['match_id']
    latest = next(row for row in report['matches'] if row['match_id'] == old_id)
    old = by_id[old_id]
    case.check('latest display view cannot substitute a later forecast into the first-model ledger',
               [latest['freeze_id'], old['record_sha256'], old['revision'], old['status'], old['reason']],
               [later['freeze_id'], historical['record_sha256'], 1, 'MISSING', 'NO_FROZEN_CANDIDATE_ARMS'])
    case.check('pending result kept without any scored pairs',
               [by_id[firsts['pending']['match_id']]['result']['state'],
                by_id[firsts['pending']['match_id']]['arms']['C_TT']['metrics']], ['PENDING', {}])
    case.check('unscored sections do not filter the HS denominators',
               [section['cohorts'][key]['match_count'] for key in ('low_mid', 'high', 'unknown')], [4, 1, 1])
    case.check('high-scoring pending case remains in the high stratum',
               by_id[firsts['pending']['match_id']]['high_scoring_alert_level'], 'high')
    for name in FEATURE_ARMS:
        arm = group['arms'][name]
        case.check(f'{name} available, fallback, missing, unavailable, settled and pending counts',
                   [arm[field] for field in ('available_count', 'fallback_count', 'missing_count', 'unavailable_count',
                                             'settled_count', 'pending_count', 'fallback_settled_count')], [3, 1, 1, 1, 2, 1, 1])
        for metric in ('top1', 'top3', 'wdl', 'asian_total'):
            stats = arm['metrics'][metric]
            expected = pair_expected(firsts, settled, name, ('native', 'push'), metric)
            case.check(f'{name} {metric} observed same-match counts and net gain',
                       [stats[field] for field in ('paired_count', 'baseline_hits', 'candidate_hits',
                                                  'gained_count', 'lost_count', 'net_gain')],
                       [*expected, expected[3] - expected[4]])
        total = arm['metrics']['asian_total']
        case.check(f'{name} settled Asian totals retain pushes and half outcomes',
                   [total['quote_settled_count'], total['push_count'], total['paired_count'],
                    total['baseline_outcomes']['half_win'] + total['baseline_outcomes']['half_loss'],
                    total['candidate_outcomes']['half_win'] + total['candidate_outcomes']['half_loss']], [2, 1, 1, 1, 1])
    base, comparator = (group['arms'][name]['metrics']['top1'] for name in ARM_NAMES[:2])
    case.check('C1 and C2b can pair on the case where all optional feature arms fell back',
               [base['paired_count'], comparator['paired_count']], [3, 3])
    content = case.evidence(markdown).read_text(encoding='utf-8')
    case.check('rendered review includes candidate scope, Wilson interval and settlement label',
               [label in content for label in ('首次模型冻结候选臂同场复盘', 'Wilson 95%', '实盘大小球全赢')], [True] * 3)
    return section


def clean_head(head):
    def git(*args):
        return subprocess.run(['git', *args], cwd=head, encoding='utf-8', capture_output=True, check=True,
                              timeout=10).stdout.strip()

    commit = git('rev-parse', 'HEAD')
    root = Path(git('rev-parse', '--show-toplevel')).resolve()
    if head != root or commit != HEAD or git('status', '--porcelain', '--untracked-files=all'):
        raise ValueError(f'--head requires the clean reviewed checkout at {HEAD}; found {commit}')
    return commit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--head', type=Path, required=True, help='Clean checkout of the reviewed PR head')
    parser.add_argument('--out', type=Path, required=True, help='New directory outside the reviewed checkout')
    args = parser.parse_args()
    head, out = args.head.resolve(), args.out.resolve()
    try:
        clean_head(head)
        if out.is_relative_to(head):
            raise ValueError('--out must be outside the reviewed checkout')
        out.mkdir(parents=True, exist_ok=False)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))

    sys.dont_write_bytecode = True
    sys.path[:0] = [str(head), str(head / 'runtime')]
    started = datetime.now(timezone.utc).isoformat()
    rows = []

    def run_case(name, description, work):
        case = Case(out, name, description)
        rows.append(case.finish(work))

    run_case('native-tt-ah-elo', 'Fresh bilateral team totals, a −1.25/+1.25 handicap, and two verified prior Elo results.',
             normal_case)
    for name, description, options, reasons in VARIANTS:
        run_case(name, description, lambda case: fallback_case(case, options, reasons))
    run_case('first-freeze-retry', 'Interrupt delivery after the first frozen receipt and retry once from another directory.',
             publication_case)
    run_case('legacy-relative-receipt', 'Simulate the legacy relative receipt spelling and retry the same local delivery once.',
             lambda case: publication_case(case, legacy=True))
    review = None

    def review_inputs(case):
        nonlocal review
        review = prepare_review(out)
        freeze_root, results, _, firsts, later = review
        case.evidence(freeze_root)
        case.evidence(results)
        ids = {label: {'match_id': rec['match_id'], 'freeze_id': rec['freeze_id'], 'sha256': rec['record_sha256']}
               for label, rec in firsts.items()}
        case.save('first-freeze-ids.json', {'firsts': ids, 'later_historical_revision': later['freeze_id']})
        case.check('synthetic first freezes plus one historical revision', len(list(freeze_root.glob('*/*.json'))), 7)

    run_case('review-inputs', 'Six synthetic matches covering native, push, fallback, historical, pending and abstained cases.',
             review_inputs)
    reviews = {}
    for name, command in (('archive-review-cli', ['scripts/archive_and_review.py', 'review']),
                          ('single-model-review-cli', ['runtime/single_model_review.py'])):
        def review_entry(case):
            if review is None:
                case.check('review inputs were generated', False, True)
                return
            reviews[name] = review_case(case, head, command, review)
            if name == 'single-model-review-cli':
                case.check('both CLI candidate sections match exactly', reviews.get('archive-review-cli') == reviews[name], True)

        run_case(name, 'Public batch review with latest revision view over one shared synthetic archive.', review_entry)

    after = None
    integrity_error = None
    try:
        after = clean_head(head)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        integrity_error = str(exc)

    passed = sum(row['status'] == 'PASS' for row in rows)
    status = 'PASS' if passed == len(rows) and after == HEAD else 'FAIL'
    summary = {'status': status, 'reviewed_sha': HEAD, 'evidence_type': 'development_acceptance_synthetic',
               'total': len(rows), 'passed': passed, 'failed': len(rows) - passed,
               'check_count': sum(len(row['checks']) for row in rows),
               'cases': 'cases.json', 'run_receipt': 'run_receipt.json'}
    receipt = {'status': status, 'reviewed_sha_before': HEAD, 'reviewed_sha_after': after,
               'clean_reviewed_worktree_before': True, 'clean_reviewed_worktree_after': after == HEAD,
               'worktree_check_error': integrity_error, 'script_sha256': sha256(Path(__file__).read_bytes()),
               'python': sys.version.split()[0], 'started_at': started, 'finished_at': datetime.now(timezone.utc).isoformat(),
               'synthetic_fixture_cutoff_at': CUTOFF.isoformat(), 'inputs': 'generated synthetic fixtures and receipts',
               'entrypoints': ['runtime.prediction_service.run', 'runtime.publication.publish',
                               'runtime.research.analysis_freeze.save', 'scripts/archive_and_review.py review',
                               'runtime/single_model_review.py']}
    write_json(out / 'cases.json', rows)
    write_json(out / 'run_receipt.json', receipt)
    write_json(out / 'summary.json', summary)
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if status == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
