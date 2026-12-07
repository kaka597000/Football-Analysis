"""Measure upset-alert coverage from archived pre-match diagnostics at a data Git revision."""

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import date
import json
import math
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / 'runtime'):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from runtime.research.analysis_freeze import DEFAULT_TRACK, aware
from runtime.research.freeze_archive_review import iter_freeze_records
from runtime.research.match_alerts import (
    BIG5_REGULAR_THRESHOLDS,
    LEGACY_THRESHOLDS,
    classify_upset_signals,
    upset_thresholds,
)


ARCHIVE = Path('forecasts/issued-analyses')
BEIJING = ZoneInfo('Asia/Shanghai')
QUANTILES = (0, .01, .05, .10, .25, .50, .75, .90, .95, .99, 1)


def archive_rows(repo, revision):
    git = ['git', '-C', str(repo)]
    commit = subprocess.check_output(
        [*git, 'rev-parse', '--verify', '--end-of-options', f'{revision}^{{commit}}'], text=True,
    ).strip()
    with TemporaryDirectory() as folder:
        with subprocess.Popen([*git, 'archive', commit, ARCHIVE.as_posix()], stdout=subprocess.PIPE) as process:
            with tarfile.open(fileobj=process.stdout, mode='r|') as archive:
                archive.extractall(folder, filter='data')
            process.stdout.read()
            if process.wait():
                raise ValueError(f'could not read {ARCHIVE} at {commit}')
        verified = iter_freeze_records(Path(folder) / ARCHIVE, stage='prematch', track=DEFAULT_TRACK)
        rows = [observation(item) for item in verified]
    rows.sort(key=lambda row: (row['kickoff_at'], row['match_id'], row['revision']))
    return commit, rows


def observation(item):
    record = item['record']
    fixture = record['fixture']
    cutoff, recorded, kickoff = map(aware, (fixture['cutoff_at'], record['recorded_at'], fixture['kickoff_at']))
    if fixture['match_id'] != record['match_id'] or not cutoff <= recorded < kickoff:
        raise ValueError(f'{record["freeze_id"]}: invalid pre-match identity or freeze time')

    payload = record['payload']
    alerts = payload.get('match_alerts') or {}
    upset = alerts.get('upset_alert') or {}
    details = upset.get('signals_detail') or {}
    source = (payload.get('execution_audit') or {}).get('source_identity') or {}
    status = upset.get('status', 'MISSING')
    favorite = upset.get('favorite_win_probability')
    divergence = details.get('sharp_soft_divergence')
    drift = details.get('favorite_drift_change')
    total_mean = details.get('total_mean')
    sharp = details.get('sharp_favorite_prob')
    soft = details.get('soft_favorite_prob')
    if divergence is not None and (sharp is None or soft is None
                                   or not math.isclose(divergence, sharp - soft, rel_tol=0, abs_tol=1e-12)):
        raise ValueError(f'{record["freeze_id"]}: invalid archived bookmaker divergence')

    thresholds = upset_thresholds(fixture)
    candidate_level, candidate_signals = None, []
    if status == 'AVAILABLE' and favorite is not None:
        candidate_level, candidate_signals = classify_upset_signals(
            thresholds, favorite_probability=favorite, divergence=divergence, drift=drift, total_mean=total_mean,
        )
    elif status in ('NO_CLEAR_FAVORITE', 'UNAVAILABLE'):
        candidate_level = 'none'

    return {
        'path': (ARCHIVE / item['scope_hash'] / item['filename']).as_posix(),
        'match_id': record['match_id'], 'freeze_id': record['freeze_id'],
        'record_sha256': record['record_sha256'], 'revision': record['revision'],
        'evaluation_slot': record['evaluation_slot'],
        'home': fixture['home'], 'away': fixture['away'], 'competition': fixture.get('competition'),
        'stage': fixture.get('stage'), 'phase': fixture.get('phase'),
        'cutoff_at': cutoff.astimezone(BEIJING).isoformat(),
        'recorded_at': recorded.astimezone(BEIJING).isoformat(),
        'kickoff_at': kickoff.astimezone(BEIJING).isoformat(),
        'frozen_source_commit': source.get('commit'),
        'frozen_alert_version': alerts.get('version'), 'frozen_upset_status': status,
        'frozen_upset_level': upset.get('level'), 'frozen_upset_signals': upset.get('triggered_signals'),
        'frozen_high_scoring_level': (alerts.get('high_scoring_alert') or {}).get('level'),
        'favorite_side': upset.get('favorite_side'), 'favorite_probability': favorite,
        'upset_probability': upset.get('upset_probability'), 'total_mean': total_mean,
        'sharp_favorite_probability': sharp, 'soft_favorite_probability': soft,
        'effective_sharp_books': details.get('effective_sharp_books'),
        'effective_soft_books': details.get('effective_soft_books'),
        'sharp_soft_divergence': divergence, 'favorite_drift_change': drift,
        'candidate_profile': thresholds.profile, 'candidate_level': candidate_level,
        'candidate_signals': candidate_signals,
    }


def metric_summary(rows, field):
    values = [row[field] for row in rows if row[field] is not None]
    return {
        'observed': len(values), 'missing': len(rows) - len(values),
        'quantiles': dict(zip(
            (f'p{q * 100:02.0f}' for q in QUANTILES), np.quantile(values, QUANTILES).tolist(), strict=True,
        )) if values else {},
    }


def summarize(rows):
    favorites = [row for row in rows if row['frozen_upset_status'] == 'AVAILABLE']
    low_total_favorites = [row for row in favorites if row['total_mean'] is not None
                           and row['total_mean'] <= BIG5_REGULAR_THRESHOLDS.total_mean_max]
    return {
        'fixtures': len(rows), 'clear_favorites': len(favorites),
        'frozen_upset_statuses': dict(Counter(row['frozen_upset_status'] for row in rows)),
        'frozen_upset_levels': dict(Counter(row['frozen_upset_level'] or 'missing' for row in rows)),
        'frozen_high_scoring_levels': dict(Counter(row['frozen_high_scoring_level'] or 'missing' for row in rows)),
        'candidate_levels': dict(Counter(row['candidate_level'] or 'missing' for row in rows)),
        'candidate_signals': dict(Counter(signal for row in rows for signal in row['candidate_signals'])),
        'sharp_soft_divergence': metric_summary(rows, 'sharp_soft_divergence'),
        'favorite_divergence_coverage': metric_summary(favorites, 'sharp_soft_divergence'),
        'frozen_v1_favorite_drift': metric_summary(favorites, 'favorite_drift_change'),
        'low_total_favorites': {
            'fixtures': len(low_total_favorites),
            'sharp_soft_divergence': metric_summary(low_total_favorites, 'sharp_soft_divergence'),
            'candidate_levels': dict(Counter(row['candidate_level'] or 'missing' for row in low_total_favorites)),
        },
    }


def grouped(rows, key):
    cohorts = defaultdict(list)
    for row in rows:
        cohorts[key(row)].append(row)
    return {name: summarize(cohort) for name, cohort in cohorts.items()}


def report(data_revision, rows, evaluation_start):
    if any((row['evaluation_slot'] == 'FIRST_PREMATCH') != (row['revision'] == 1) for row in rows):
        raise ValueError('archive requires exactly one marked first pre-match freeze per match')
    first = [row for row in rows if row['revision'] == 1]
    revisions = [row for row in rows if row['revision'] != 1]
    ids = {row['match_id'] for row in first}
    if len(ids) != len(first) or any(row['match_id'] not in ids for row in revisions):
        raise ValueError('archive requires exactly one marked first pre-match freeze per match')
    split = evaluation_start.isoformat()
    big5 = [row for row in first if row['candidate_profile'] == BIG5_REGULAR_THRESHOLDS.profile]
    early = [row for row in big5 if row['kickoff_at'][:10] < split]
    later = [row for row in big5 if row['kickoff_at'][:10] >= split]
    return {
        'data_revision': data_revision, 'track': DEFAULT_TRACK,
        'input_basis': 'frozen pre-match alerts and signals_detail',
        'candidate_basis': 'threshold-only projection on archived alert inputs',
        'drift_basis': 'archived v1 favorite_drift_change before v2 movement receipt checks',
        'split_basis': 'Asia/Shanghai kickoff date', 'later_period_starts': split,
        'quantile_method': 'NumPy linear',
        'thresholds': [asdict(BIG5_REGULAR_THRESHOLDS), asdict(LEGACY_THRESHOLDS)],
        'archive_counts': {'prematch_freezes': len(rows), 'first_fixtures': len(first), 'revisions': len(revisions)},
        'all_first_fixtures': summarize(first),
        'first_by_profile': grouped(first, lambda row: row['candidate_profile']),
        'first_by_competition': grouped(first, lambda row: row['competition'] or 'unknown'),
        'big5_regular_by_period': {
            name: {'combined': summarize(cohort),
                   'by_competition': grouped(cohort, lambda row: row['competition'])}
            for name, cohort in (('earlier', early), ('later', later))
        },
        'first_fixtures': first, 'revisions': revisions,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-repo', type=Path, required=True, help='data repository or bare Git directory')
    parser.add_argument('--revision', required=True, help='data commit or reference')
    parser.add_argument('--evaluation-start', type=date.fromisoformat, required=True, help='later Beijing kickoff date')
    parser.add_argument('--out', type=Path, required=True, help='JSON report with one row per archived freeze')
    args = parser.parse_args()
    commit, rows = archive_rows(args.data_repo, args.revision)
    summary = report(commit, rows, args.evaluation_start)
    args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + '\n',
                        encoding='utf-8', newline='\n')


if __name__ == '__main__':
    main()
