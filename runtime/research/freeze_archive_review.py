"""Append-only freeze archiver and post-match bucketed review for WCPP-SHARP-KERNEL-1.

Strictly read-only with respect to frozen predictions:
- Archive verifies every SHA-256 freeze record and append-only chain before copying
  immutable bytes into the companion data repository without ever overwriting.
- Review evaluates settled regulation-90 results on the full denominator (preserving
  coverage, abstains, and unsettled counts) and breaks down performance across
  in_primary_scope, calibration_domain, market_quality_tier, competition, and
  read-only match_alerts levels.
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.request
from zoneinfo import ZoneInfo

try:
    from runtime.research.analysis_freeze import aware, digest, reject_credentials, verify
except ModuleNotFoundError:
    from research.analysis_freeze import aware, digest, reject_credentials, verify


VERSION = 'WCPP-FREEZE-ARCHIVE-REVIEW-1'
DEFAULT_ISSUED_SUBDIR = 'forecasts/issued-analyses'
DEFAULT_SLATES_SUBDIR = 'forecasts/slates'
DEFAULT_REVIEWS_SUBDIR = 'forecasts/reviews'
DEFAULT_SINGLE_MODEL_TRACK = 'sharp-consensus-kernel'
LEGACY_ARCHIVE_TAG = 'archive/pre-single-model-cleanup'
SHANGHAI_TZ = ZoneInfo('Asia/Shanghai')
EPS = 1e-12
FINAL_REGULATION_STATUSES = {
    None,
    '',
    'final',
    'ft',
    'full_time',
    'status_full_time',
    'completed',
}


def _atomic_write_bytes(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.archive-')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _append_only_write_bytes(path, content):
    """Write bytes only if missing; allow idempotent exact match; forbid mutation."""
    path = Path(path)
    if path.exists():
        if path.read_bytes() != content:
            raise FileExistsError(f'refusing to overwrite differing immutable file: {path}')
        return False
    _atomic_write_bytes(path, content)
    return True


def verify_freeze_file(path):
    """Read, checksum-verify, and credential-check one frozen analysis JSON file."""
    path = Path(path)
    raw = path.read_bytes()
    record = json.loads(raw.decode('utf-8'))
    if not isinstance(record, dict) or record.get('schema') != 'WCPP-ISSUED-FREEZE-1':
        raise ValueError(f'unexpected freeze schema in {path}')
    verify(record)
    reject_credentials(record)
    return record, raw


def iter_freeze_records(root, *, stage=None, track=None):
    """Walk an issued-analyses root, verifying every record and per-scope hash chain."""
    root = Path(root)
    if not root.exists():
        raise FileNotFoundError(f'freeze root not found: {root}')
    records = []
    for scope_dir in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith('.')):
        json_files = sorted(
            p for p in scope_dir.iterdir()
            if p.is_file() and p.suffix == '.json' and not p.name.startswith('.')
        )
        if not json_files:
            continue
        prev_sha = None
        expected_rev = 1
        for path in json_files:
            record, raw = verify_freeze_file(path)
            expected_scope = digest({
                'match_id': record['match_id'],
                'stage': record['stage'],
                'track': record['track'],
            })
            if scope_dir.name != expected_scope:
                raise ValueError(f'scope directory mismatch for {path}: {scope_dir.name} != {expected_scope}')
            if record.get('revision') != expected_rev:
                raise ValueError(f'non-contiguous revision in {path}: expected {expected_rev}, got {record.get("revision")}')
            if record.get('previous_sha256') != prev_sha:
                raise ValueError(f'broken hash chain in {path}')
            prev_sha = record['record_sha256']
            expected_rev += 1
            if stage is not None and record.get('stage') != stage:
                continue
            if track is not None and record.get('track') != track:
                continue
            records.append({
                'scope_hash': scope_dir.name,
                'filename': path.name,
                'path': str(path.resolve()),
                'raw_bytes': raw,
                'record': record,
            })
    records.sort(key=lambda item: (
        item['record'].get('recorded_at', ''),
        item['record'].get('match_id', ''),
        item['record'].get('revision', 0),
    ))
    return records


def _git(repo, *args):
    return subprocess.run(
        ['git', '-C', str(repo), *args],
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=True,
    )


def archive_freezes(
    source_root,
    data_repo,
    *,
    dest_subdir=DEFAULT_ISSUED_SUBDIR,
    slate_summary_path=None,
    slate_id=None,
    commit=False,
    push=False,
    commit_message=None,
):
    """Append verified freeze records (and optional slate JSON) into a data repository."""
    data_repo = Path(data_repo).resolve()
    if not data_repo.is_dir():
        raise FileNotFoundError(f'data repository not found: {data_repo}')
    verified = iter_freeze_records(source_root)
    if not verified:
        raise ValueError(f'no verified freeze records found under {source_root}')

    dest_root = data_repo / dest_subdir
    copied = []
    skipped = []
    staged_relpaths = []

    for item in verified:
        rel = Path(dest_subdir) / item['scope_hash'] / item['filename']
        target = data_repo / rel
        wrote = _append_only_write_bytes(target, item['raw_bytes'])
        if wrote:
            copied.append(rel.as_posix())
            staged_relpaths.append(rel.as_posix())
        else:
            skipped.append(rel.as_posix())

    slate_rel = None
    if slate_summary_path is not None:
        slate_src = Path(slate_summary_path)
        slate_raw = slate_src.read_bytes()
        slate_obj = json.loads(slate_raw.decode('utf-8'))
        reject_credentials(slate_obj)
        resolved_id = slate_id or slate_src.stem
        if '/' in resolved_id or '\\' in resolved_id or '..' in resolved_id:
            raise ValueError(f'invalid slate_id: {resolved_id}')
        slate_rel = (Path(DEFAULT_SLATES_SUBDIR) / f'{resolved_id}.json').as_posix()
        slate_wrote = _append_only_write_bytes(data_repo / slate_rel, slate_raw)
        if slate_wrote:
            staged_relpaths.append(slate_rel)

    commit_sha = None
    pushed = False
    if commit or push:
        if staged_relpaths:
            _git(data_repo, 'add', '--', *staged_relpaths)
        diff = subprocess.run(
            ['git', '-C', str(data_repo), 'diff', '--cached', '--quiet'],
            capture_output=True,
        )
        if diff.returncode != 0:
            msg = commit_message or (
                f'Archive {len(copied)} verified WCPP freeze record(s)'
                + (f' and slate {slate_id or Path(slate_summary_path).stem}' if slate_rel else '')
            )
            _git(data_repo, 'commit', '-m', msg)
            commit_sha = _git(data_repo, 'rev-parse', 'HEAD').stdout.strip()
        if push:
            _git(data_repo, 'push', 'origin', 'HEAD')
            pushed = True

    return {
        'version': VERSION,
        'archived_at': datetime.now(SHANGHAI_TZ).isoformat(),
        'source_root': str(Path(source_root).resolve()),
        'data_repo': str(data_repo),
        'dest_root': str(dest_root),
        'verified_count': len(verified),
        'copied_count': len(copied),
        'skipped_existing_count': len(skipped),
        'copied_files': copied,
        'skipped_files': skipped,
        'slate_file': slate_rel,
        'commit_sha': commit_sha,
        'pushed': pushed,
    }


def settle_asian_total(total_goals, line, side):
    """Return 5-way Asian total settlement ('win', 'half_win', 'push', 'half_loss', 'loss')."""
    if type(total_goals) is not int or total_goals < 0:
        raise ValueError('nonnegative integer total_goals required')
    if line is None or line < 0 or abs(line * 4 - round(line * 4)) > 1e-8:
        raise ValueError(f'invalid quarter line: {line}')
    if side not in ('over', 'under'):
        raise ValueError(f'invalid total side: {side}')
    legs = [line] if line * 2 == int(line * 2) else [line - 0.25, line + 0.25]
    net = sum(1.0 if total_goals > leg else (-1.0 if total_goals < leg else 0.0) for leg in legs) / len(legs)
    if side == 'under':
        net = -net
    if net > 0.75:
        return 'win'
    if net > 0.25:
        return 'half_win'
    if net > -0.25:
        return 'push'
    if net > -0.75:
        return 'half_loss'
    return 'loss'


def normalize_result(entry):
    """Validate and normalize a single regulation-90 match result."""
    if not isinstance(entry, dict):
        return None
    match_id = entry.get('match_id')
    if not isinstance(match_id, str) or not match_id.strip():
        return None
    score_basis = entry.get('score_basis')
    if score_basis not in (None, 'regulation_90'):
        return None
    status = entry.get('status')
    if status is not None and str(status).strip().casefold() not in FINAL_REGULATION_STATUSES:
        return None
    hg = entry.get('home_goals')
    ag = entry.get('away_goals')
    if hg is None or ag is None:
        raw_score = entry.get('score') or entry.get('ft_score')
        if isinstance(raw_score, str) and '-' in raw_score:
            parts = raw_score.strip().split('-', 1)
            if parts[0].isdigit() and parts[1].isdigit():
                hg, ag = int(parts[0]), int(parts[1])
    if type(hg) is not int or type(ag) is not int or hg < 0 or ag < 0:
        return None
    wdl = 'home' if hg > ag else ('away' if hg < ag else 'draw')
    return {
        'match_id': match_id,
        'home_goals': hg,
        'away_goals': ag,
        'score': f'{hg}-{ag}',
        'total_goals': hg + ag,
        'margin': abs(hg - ag),
        'wdl': wdl,
        'score_basis': 'regulation_90',
        'source': entry.get('source', 'supplied'),
    }


def load_results(path):
    """Load settled regulation-90 results from a JSON or JSONL file."""
    path = Path(path)
    text = path.read_text(encoding='utf-8').strip()
    if not text:
        return {}
    entries = []
    if path.suffix.lower() == '.jsonl':
        for line in text.splitlines():
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    else:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            entries = parsed
        elif isinstance(parsed, dict):
            if isinstance(parsed.get('results'), list):
                entries = parsed['results']
            elif isinstance(parsed.get('matches'), list):
                entries = parsed['matches']
            else:
                for key, val in parsed.items():
                    if isinstance(val, dict):
                        item = dict(val)
                        item.setdefault('match_id', key)
                        entries.append(item)
    results = {}
    for entry in entries:
        norm = normalize_result(entry)
        if norm is not None:
            results[norm['match_id']] = norm
    return results


def fetch_espn_results(records, *, timeout=15):
    """Fetch official ESPN regulation-90 full-time scores for frozen espn:<id> matches."""
    queries = set()
    wanted_ids = set()
    for item in records:
        rec = item['record'] if 'record' in item else item
        mid = rec.get('match_id', '')
        if not isinstance(mid, str) or not mid.startswith('espn:'):
            continue
        fixture = rec.get('fixture') or {}
        comp = fixture.get('competition') or (rec.get('payload') or {}).get('competition')
        kickoff = fixture.get('kickoff_at')
        if not comp or not kickoff:
            continue
        wanted_ids.add(mid)
        dt_utc = aware(kickoff).astimezone(timezone.utc)
        for delta_days in (-1, 0, 1):
            day = (dt_utc + timedelta(days=delta_days)).strftime('%Y%m%d')
            queries.add((comp, day))

    results = {}
    for comp, day in sorted(queries):
        url = f'https://site.api.espn.com/apis/site/v2/sports/soccer/{comp}/scoreboard?dates={day}'
        req = urllib.request.Request(url, headers={'User-Agent': 'WCPP-Review/1.0'})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8'))
        for event in data.get('events') or []:
            mid = f"espn:{event.get('id')}"
            if mid not in wanted_ids:
                continue
            competitions = event.get('competitions') or []
            if not competitions:
                continue
            comp_obj = competitions[0]
            status_name = ((comp_obj.get('status') or {}).get('type') or {}).get('name')
            # Strictly accept 90-minute regular-time FT only (exclude AET / penalties).
            if status_name != 'STATUS_FULL_TIME':
                continue
            home_goals = away_goals = None
            for competitor in comp_obj.get('competitors') or []:
                score_str = competitor.get('score')
                if score_str is None or not str(score_str).isdigit():
                    continue
                if competitor.get('homeAway') == 'home':
                    home_goals = int(score_str)
                elif competitor.get('homeAway') == 'away':
                    away_goals = int(score_str)
            if home_goals is not None and away_goals is not None:
                norm = normalize_result({
                    'match_id': mid,
                    'home_goals': home_goals,
                    'away_goals': away_goals,
                    'score_basis': 'regulation_90',
                    'status': status_name,
                    'source': url,
                })
                if norm is not None:
                    results[mid] = norm
    return results


def _select_records(verified_items, *, revision_policy='first'):
    if revision_policy not in ('first', 'latest'):
        raise ValueError(f'unsupported revision_policy: {revision_policy}')
    grouped = {}
    for item in verified_items:
        rec = item['record']
        mid = rec['match_id']
        grouped.setdefault(mid, []).append(rec)
    selected = []
    for mid, recs in grouped.items():
        recs_sorted = sorted(recs, key=lambda r: (r.get('revision', 0), r.get('recorded_at', '')))
        if revision_policy == 'first':
            first_slot = [r for r in recs_sorted if r.get('evaluation_slot') == 'FIRST_PREMATCH']
            chosen = first_slot[0] if first_slot else recs_sorted[0]
        else:
            chosen = recs_sorted[-1]
        selected.append(chosen)
    selected.sort(key=lambda r: ((r.get('fixture') or {}).get('kickoff_at', ''), r.get('match_id', '')))
    return selected


def _safe_rate(num, den):
    return round(num / den, 6) if den else None


def _summarize_rows(rows):
    issued = len(rows)
    available = sum(1 for r in rows if r['status'] == 'AVAILABLE')
    abstained = issued - available
    settled = [r for r in rows if r['settled']]
    settled_avail = [r for r in settled if r['status'] == 'AVAILABLE']

    exact_hits = sum(1 for r in settled_avail if r['exact_primary_hit'])
    top3_hits = sum(1 for r in settled_avail if r['top3_hit'])
    cons_top3_hits = sum(1 for r in settled_avail if r['consensus_top3_hit'])
    wdl_hits = sum(1 for r in settled_avail if r['wdl_hit'])

    briers = [r['wdl_brier'] for r in settled_avail if r['wdl_brier'] is not None]
    logloss = [r['wdl_log_loss'] for r in settled_avail if r['wdl_log_loss'] is not None]

    total_counts = {'win': 0, 'half_win': 0, 'push': 0, 'half_loss': 0, 'loss': 0}
    total_eval = 0
    for r in settled_avail:
        outcome = r['asian_total_outcome']
        if outcome in total_counts:
            total_counts[outcome] += 1
            total_eval += 1
    non_push_total = total_eval - total_counts['push']

    obs_totals = [r['actual_total_goals'] for r in settled if r['actual_total_goals'] is not None]
    ge4 = sum(1 for r in settled if r['actual_total_ge_4'])
    ge5 = sum(1 for r in settled if r['actual_total_ge_5'])
    m3 = sum(1 for r in settled if r['actual_margin_ge_3'])
    fav_rows = [r for r in settled if r['favorite_side'] in ('home', 'away')]
    fav_upsets = sum(1 for r in fav_rows if r['actual_favorite_upset'])

    return {
        'issued_count': issued,
        'available_count': available,
        'abstained_count': abstained,
        'coverage': _safe_rate(available, issued),
        'settled_count': len(settled),
        'settled_available_count': len(settled_avail),
        'unsettled_count': issued - len(settled),
        'top1_hits': exact_hits,
        'top1_rate': _safe_rate(exact_hits, len(settled_avail)),
        'exact_primary_hits': exact_hits,
        'exact_primary_rate': _safe_rate(exact_hits, len(settled_avail)),
        'exact_primary_rate_full_denominator': _safe_rate(exact_hits, len(settled)),
        'top3_hits': top3_hits,
        'top3_rate': _safe_rate(top3_hits, len(settled_avail)),
        'consensus_top3_hits': cons_top3_hits,
        'consensus_top3_rate': _safe_rate(cons_top3_hits, len(settled_avail)),
        'wdl_hits': wdl_hits,
        'wdl_rate': _safe_rate(wdl_hits, len(settled_avail)),
        'wdl_brier_mean': round(sum(briers) / len(briers), 6) if briers else None,
        'wdl_log_loss_mean': round(sum(logloss) / len(logloss), 6) if logloss else None,
        'asian_total': {
            'evaluated_count': total_eval,
            'non_push_count': non_push_total,
            'win': total_counts['win'],
            'strict_full_win': total_counts['win'],
            'strict_full_win_rate': _safe_rate(total_counts['win'], non_push_total),
            'strict_full_win_rate_all': _safe_rate(total_counts['win'], total_eval),
            'half_win': total_counts['half_win'],
            'push': total_counts['push'],
            'half_loss': total_counts['half_loss'],
            'loss': total_counts['loss'],
            'non_loss_count': total_counts['win'] + total_counts['half_win'] + total_counts['push'],
            'non_loss_rate': _safe_rate(
                total_counts['win'] + total_counts['half_win'] + total_counts['push'],
                total_eval,
            ),
        },
        'observed_outcomes': {
            'mean_total_goals': round(sum(obs_totals) / len(obs_totals), 4) if obs_totals else None,
            'total_ge_4_count': ge4,
            'total_ge_4_rate': _safe_rate(ge4, len(settled)),
            'total_ge_5_count': ge5,
            'total_ge_5_rate': _safe_rate(ge5, len(settled)),
            'margin_ge_3_count': m3,
            'margin_ge_3_rate': _safe_rate(m3, len(settled)),
            'favorite_evaluated_count': len(fav_rows),
            'favorite_upset_count': fav_upsets,
            'favorite_upset_rate': _safe_rate(fav_upsets, len(fav_rows)),
        },
    }


def _bucket_breakdown(rows, key_fn):
    groups = {}
    for row in rows:
        bucket = key_fn(row)
        groups.setdefault(bucket, []).append(row)
    return {bucket: _summarize_rows(items) for bucket, items in sorted(groups.items())}


def _extract_favorite_side(payload):
    alerts = payload.get('match_alerts') or {}
    upset = alerts.get('upset_alert') or {}
    fav = upset.get('favorite_side')
    if fav in ('home', 'away'):
        return fav
    wdl_probs = payload.get('wdl_probabilities') or {}
    if isinstance(wdl_probs, dict) and {'home', 'draw', 'away'}.issubset(wdl_probs):
        best_side = max(('home', 'draw', 'away'), key=lambda s: wdl_probs[s])
        if best_side in ('home', 'away') and wdl_probs[best_side] >= 0.50:
            return best_side
    return None


def _guard_legacy_dual_model(rec, *, track=None):
    payload = rec.get('payload') or {}
    rec_track = rec.get('track') or track
    if (rec_track == 'current-test-pair'
            or (('current_model' in payload or 'test_model' in payload)
                and payload.get('model_version') != 'WCPP-SHARP-KERNEL-1')):
        raise ValueError(
            'Legacy dual-model freezes (current-test-pair / current_model / test_model) '
            f'are not supported on main; checkout git tag {LEGACY_ARCHIVE_TAG} to replay historical dual-model freezes.'
        )


def evaluate_records(
    selected_records,
    results_by_match_id,
    *,
    freeze_root=None,
    stage='prematch',
    track=DEFAULT_SINGLE_MODEL_TRACK,
    revision_policy='first',
):
    """Evaluate selected verified single-model records against 90-minute results."""
    rows = []
    for rec in selected_records:
        _guard_legacy_dual_model(rec, track=track)
        fixture = rec.get('fixture') or {}
        payload = rec.get('payload') or {}
        mid = rec['match_id']
        res = results_by_match_id.get(mid)
        status = payload.get('status', 'UNKNOWN')

        in_primary = payload.get('in_primary_scope')
        if in_primary is True:
            primary_scope_bucket = 'primary_scope'
        elif in_primary is False:
            primary_scope_bucket = 'open_scope_other'
        else:
            primary_scope_bucket = 'unknown'

        cal_domain = payload.get('calibration_domain') or 'unknown'
        tier = payload.get('market_quality_tier') or 'unknown'
        comp = payload.get('competition') or fixture.get('competition') or 'unknown'

        alerts = payload.get('match_alerts') or {}
        hs_alert = alerts.get('high_scoring_alert') or {}
        up_alert = alerts.get('upset_alert') or {}
        hs_level = hs_alert.get('level') if hs_alert.get('status') == 'AVAILABLE' else 'unavailable'
        up_level = up_alert.get('level') if up_alert.get('status') in ('AVAILABLE', 'NO_CLEAR_FAVORITE') else 'unavailable'

        top3 = list(payload.get('decoupled_top3') or payload.get('top3') or [])
        cons_top3 = list(payload.get('consensus_top3') or top3)
        primary = payload.get('primary')
        pred_wdl = payload.get('wdl')
        wdl_probs = payload.get('wdl_probabilities') or {}
        fwt = payload.get('full_win_total') or {}
        total_line = fwt.get('line')
        total_dir = fwt.get('strict_full_win_direction')
        fav_side = _extract_favorite_side(payload)

        row = {
            'match_id': mid,
            'freeze_id': rec.get('freeze_id'),
            'recorded_at': rec.get('recorded_at'),
            'kickoff_at': fixture.get('kickoff_at'),
            'competition': comp,
            'home': fixture.get('home'),
            'away': fixture.get('away'),
            'status': status,
            'in_primary_scope': in_primary,
            'primary_scope_bucket': primary_scope_bucket,
            'calibration_domain': cal_domain,
            'market_quality_tier': tier,
            'h2h_overround': payload.get('h2h_overround'),
            'sharp_book_count': payload.get('sharp_book_count'),
            'high_scoring_alert_level': hs_level,
            'high_scoring_signals': list(hs_alert.get('triggered_signals') or []),
            'upset_alert_level': up_level,
            'upset_signals': list(up_alert.get('triggered_signals') or []),
            'favorite_side': fav_side,
            'predicted_primary': primary,
            'predicted_top3': top3,
            'predicted_consensus_top3': cons_top3,
            'predicted_wdl': pred_wdl,
            'predicted_total_line': total_line,
            'predicted_total_direction': total_dir,
            'settled': False,
            'actual_score': None,
            'actual_wdl': None,
            'actual_total_goals': None,
            'actual_margin': None,
            'actual_total_ge_4': None,
            'actual_total_ge_5': None,
            'actual_margin_ge_3': None,
            'actual_favorite_upset': None,
            'exact_primary_hit': None,
            'top3_hit': None,
            'consensus_top3_hit': None,
            'wdl_hit': None,
            'wdl_brier': None,
            'wdl_log_loss': None,
            'asian_total_outcome': None,
        }

        if res is not None:
            row['settled'] = True
            row['actual_score'] = res['score']
            row['actual_wdl'] = res['wdl']
            row['actual_total_goals'] = res['total_goals']
            row['actual_margin'] = res['margin']
            row['actual_total_ge_4'] = res['total_goals'] >= 4
            row['actual_total_ge_5'] = res['total_goals'] >= 5
            row['actual_margin_ge_3'] = res['margin'] >= 3
            if fav_side in ('home', 'away'):
                row['actual_favorite_upset'] = res['wdl'] != fav_side
            if status == 'AVAILABLE':
                row['exact_primary_hit'] = primary == res['score']
                row['top3_hit'] = res['score'] in top3
                row['consensus_top3_hit'] = res['score'] in cons_top3
                row['wdl_hit'] = pred_wdl == res['wdl']
                if isinstance(wdl_probs, dict) and {'home', 'draw', 'away'}.issubset(wdl_probs):
                    p_true = max(float(wdl_probs[res['wdl']]), EPS)
                    row['wdl_log_loss'] = round(-math.log(p_true), 6)
                    brier = sum(
                        (float(wdl_probs[s]) - (1.0 if s == res['wdl'] else 0.0)) ** 2
                        for s in ('home', 'draw', 'away')
                    )
                    row['wdl_brier'] = round(brier, 6)
                if total_line is not None and total_dir in ('over', 'under'):
                    row['asian_total_outcome'] = settle_asian_total(res['total_goals'], total_line, total_dir)
        rows.append(row)

    return {
        'version': VERSION,
        'model_version': 'WCPP-SHARP-KERNEL-1',
        'generated_at': datetime.now(SHANGHAI_TZ).isoformat(),
        'freeze_root': str(Path(freeze_root).resolve()) if freeze_root else None,
        'stage': stage,
        'track': track,
        'revision_policy': revision_policy,
        'legacy_dual_model_archive_tag': LEGACY_ARCHIVE_TAG,
        'overall': _summarize_rows(rows),
        'buckets': {
            'in_primary_scope': _bucket_breakdown(rows, lambda r: r['primary_scope_bucket']),
            'calibration_domain': _bucket_breakdown(rows, lambda r: r['calibration_domain']),
            'market_quality_tier': _bucket_breakdown(rows, lambda r: r['market_quality_tier']),
            'competition': _bucket_breakdown(rows, lambda r: r['competition']),
            'high_scoring_alert': _bucket_breakdown(rows, lambda r: r['high_scoring_alert_level']),
            'upset_alert': _bucket_breakdown(rows, lambda r: r['upset_alert_level']),
        },
        'matches': rows,
    }


def evaluate_freezes(
    freeze_root,
    results_by_match_id,
    *,
    stage='prematch',
    track=None,
    revision_policy='first',
):
    """Evaluate verified frozen predictions against regulation-90 results with bucket breakdowns."""
    if track == 'current-test-pair':
        raise ValueError(
            'Legacy dual-model track "current-test-pair" is archived; '
            f'checkout git tag {LEGACY_ARCHIVE_TAG} to replay historical dual-model freezes.'
        )
    verified = iter_freeze_records(freeze_root, stage=stage, track=track)
    selected = _select_records(verified, revision_policy=revision_policy)
    return evaluate_records(
        selected,
        results_by_match_id,
        freeze_root=freeze_root,
        stage=stage,
        track=track,
        revision_policy=revision_policy,
    )


def _fmt_pct(value):
    return f'{value * 100:.1f}%' if value is not None else '-'


def render_markdown(report):
    """Render a concise Chinese Markdown post-match bucketed review summary."""
    overall = report['overall']
    lines = [
        '# WCPP-SHARP-KERNEL-1 赛后分桶复盘报告',
        '',
        f"- 生成时间（北京时间）：`{report['generated_at']}`",
        f"- 冻结目录：`{report['freeze_root']}`",
        f"- 评估口径：`{report['stage']}` / `revision_policy={report['revision_policy']}`（完整分母，不隐藏弃权或未完场）",
        '',
        '## 1. 总体汇总',
        '',
        '| 指标 | 数值 |',
        '| --- | --- |',
        f"| 冻结场次 / 有效输出 / 弃权 | `{overall['issued_count']}` / `{overall['available_count']}` / `{overall['abstained_count']}`（覆盖率 {_fmt_pct(overall['coverage'])}） |",
        f"| 已结算 / 未结算 | `{overall['settled_count']}` / `{overall['unsettled_count']}` |",
        f"| 精确比分首选命中 | `{overall['exact_primary_hits']}/{overall['settled_available_count']}`（{_fmt_pct(overall['exact_primary_rate'])}） |",
        f"| Top3 比分命中 | `{overall['top3_hits']}/{overall['settled_available_count']}`（{_fmt_pct(overall['top3_rate'])}） |",
        f"| 1X2 胜平负命中 | `{overall['wdl_hits']}/{overall['settled_available_count']}`（{_fmt_pct(overall['wdl_rate'])}） |",
        f"| 亚盘大小球严格全赢 `win/(total-push)` | `{overall['asian_total']['strict_full_win']}/{overall['asian_total']['non_push_count']}`（{_fmt_pct(overall['asian_total']['strict_full_win_rate'])}；五类明细：赢 `{overall['asian_total']['win']}` / 半赢 `{overall['asian_total']['half_win']}` / 走盘 `{overall['asian_total']['push']}` / 半输 `{overall['asian_total']['half_loss']}` / 输 `{overall['asian_total']['loss']}`） |",
        '',
        '## 2. 自动分桶统计',
    ]

    bucket_titles = [
        ('in_primary_scope', '优先赛事范围 (`in_primary_scope`)'),
        ('calibration_domain', '校准域 (`calibration_domain`)'),
        ('market_quality_tier', '盘口质量分层 (`market_quality_tier`)'),
        ('competition', '分联赛 (`competition`)'),
        ('high_scoring_alert', '大比分/打穿预警 (`high_scoring_alert`)'),
        ('upset_alert', '冷门预警 (`upset_alert`)'),
    ]
    for key, title in bucket_titles:
        lines.extend([
            '',
            f'### {title}',
            '',
            '| 分桶 | 冻结/结算 | 首选命中 | Top3 命中 | 1X2 命中 | 大小球全赢 | 实测4+球 / 净胜3+ / 冷门率 |',
            '| --- | --- | --- | --- | --- | --- | --- |',
        ])
        for name, stats in report['buckets'].get(key, {}).items():
            obs = stats['observed_outcomes']
            tot = stats['asian_total']
            lines.append(
                f"| `{name}` | `{stats['issued_count']}/{stats['settled_count']}` "
                f"| `{stats['exact_primary_hits']}/{stats['settled_available_count']}` ({_fmt_pct(stats['exact_primary_rate'])}) "
                f"| `{stats['top3_hits']}/{stats['settled_available_count']}` ({_fmt_pct(stats['top3_rate'])}) "
                f"| `{stats['wdl_hits']}/{stats['settled_available_count']}` ({_fmt_pct(stats['wdl_rate'])}) "
                f"| `{tot['strict_full_win']}/{tot['non_push_count']}` ({_fmt_pct(tot['strict_full_win_rate'])}) "
                f"| {_fmt_pct(obs['total_ge_4_rate'])} / {_fmt_pct(obs['margin_ge_3_rate'])} / {_fmt_pct(obs['favorite_upset_rate'])} |"
            )

    lines.extend([
        '',
        '## 3. 逐场明细',
        '',
        '| 赛事 | 对阵 | 分层 | 预警(HS/UP) | 预测(首选 / Top3 / 1X2 / 大小) | 实测赛果 | 命中(首选/Top3/1X2/大小) |',
        '| --- | --- | --- | --- | --- | --- | --- |',
    ])
    for m in report['matches']:
        pred_total = f"{m['predicted_total_direction']} {m['predicted_total_line']}" if m['predicted_total_line'] is not None else '-'
        actual = m['actual_score'] if m['settled'] else '未完场'
        hits = (
            f"{'Y' if m['exact_primary_hit'] else 'N'}/"
            f"{'Y' if m['top3_hit'] else 'N'}/"
            f"{'Y' if m['wdl_hit'] else 'N'}/"
            f"{m['asian_total_outcome'] or '-'}"
            if m['settled'] else '-'
        )
        lines.append(
            f"| `{m['competition']}` | {m['home']} vs {m['away']} | `{m['market_quality_tier']}` "
            f"| `{m['high_scoring_alert_level']}/{m['upset_alert_level']}` "
            f"| `{m['predicted_primary']}` / `{','.join(m['predicted_top3'])}` / `{m['predicted_wdl']}` / `{pred_total}` "
            f"| `{actual}` | `{hits}` |"
        )
    return '\n'.join(lines) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description='Archive verified freezes and run post-match bucketed reviews.')
    sub = parser.add_subparsers(dest='command', required=True)

    p_arch = sub.add_parser('archive', help='Append verified freezes into the Football-Analysis-Data repository.')
    p_arch.add_argument('--source-root', required=True, help='Local issued-analyses freeze root directory')
    p_arch.add_argument('--data-repo', required=True, help='Path to local clone of Football-Analysis-Data')
    p_arch.add_argument('--dest-subdir', default=DEFAULT_ISSUED_SUBDIR)
    p_arch.add_argument('--slate-summary', default=None, help='Optional slate summary JSON to archive alongside freezes')
    p_arch.add_argument('--slate-id', default=None, help='Filename stem for archived slate summary')
    p_arch.add_argument('--commit', action='store_true', help='Create a git commit in data-repo for newly archived files')
    p_arch.add_argument('--push', action='store_true', help='Push committed changes to origin HEAD in data-repo')
    p_arch.add_argument('--commit-message', default=None)

    p_rev = sub.add_parser('review', help='Run full-denominator post-match bucketed review on verified freezes.')
    p_rev.add_argument('--freeze-root', required=True, help='Issued-analyses freeze root directory')
    p_rev.add_argument('--results', default=None, help='JSON or JSONL file of settled regulation-90 match results')
    p_rev.add_argument('--fetch-espn', action='store_true', help='Fetch settled regulation-90 scores from ESPN scoreboards')
    p_rev.add_argument('--stage', default='prematch')
    p_rev.add_argument('--track', default=None)
    p_rev.add_argument('--revision-policy', choices=['first', 'latest'], default='first')
    p_rev.add_argument('--out', default=None, help='Optional output path for JSON review report')
    p_rev.add_argument('--markdown-out', default=None, help='Optional output path for Markdown review report')

    args = parser.parse_args(argv)
    if args.command == 'archive':
        receipt = archive_freezes(
            args.source_root,
            args.data_repo,
            dest_subdir=args.dest_subdir,
            slate_summary_path=args.slate_summary,
            slate_id=args.slate_id,
            commit=args.commit,
            push=args.push,
            commit_message=args.commit_message,
        )
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0

    results = {}
    if args.fetch_espn:
        verified = iter_freeze_records(args.freeze_root, stage=args.stage, track=args.track)
        results.update(fetch_espn_results(verified))
    if args.results:
        results.update(load_results(args.results))
    report = evaluate_freezes(
        args.freeze_root,
        results,
        stage=args.stage,
        track=args.track,
        revision_policy=args.revision_policy,
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if args.markdown_out:
        md_path = Path(args.markdown_out)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render_markdown(report), encoding='utf-8')
    print(json.dumps(report['overall'], ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
