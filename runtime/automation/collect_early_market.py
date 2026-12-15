"""Zero-waste scheduled early-market snapshot collector (16-22h pre-kickoff window).

Checks free ESPN scoreboards first for each target competition and UTC day, and
only invokes ``market_snapshot.collect()`` (consuming Odds API credits) when:
1. At least one verified in-scope pre-match fixture kicks off inside
   ``[now + min_hours, now + max_hours]``, and
2. No existing ``VALIDATED`` early-market snapshot channel already exists for
   that ``(utc_day, competition)`` in ``--market-runs-dir``.
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
from urllib.request import Request, build_opener

try:
    from runtime.automation.collection_status import classify_failure
    from runtime.automation.market_snapshot import (
        COLLECT_MAX_AGE_SECONDS,
        DEFAULT_REGIONS,
        ESPN,
        SCOPES,
        collect as collect_market_snapshot,
        scheduled_targets,
    )
    from runtime.data_sources.clients import NoRedirect
    from runtime.quote_contract import aware
except ModuleNotFoundError:
    from automation.collection_status import classify_failure
    from automation.market_snapshot import (
        COLLECT_MAX_AGE_SECONDS,
        DEFAULT_REGIONS,
        ESPN,
        SCOPES,
        collect as collect_market_snapshot,
        scheduled_targets,
    )
    from data_sources.clients import NoRedirect
    from quote_contract import aware


VERSION = 'WCPP-EARLY-MARKET-COLLECTOR-1'
DEFAULT_MIN_HOURS = 16.0
DEFAULT_MAX_HOURS = 22.0
SERVICE_STOP_HTTP_STATUSES = frozenset({401, 403, 429})
DEFAULT_COMPETITIONS = (
    'eng.1',
    'esp.1',
    'ger.1',
    'ita.1',
    'fra.1',
    'uefa.champions',
    'uefa.europa',
    'uefa.europa.conf',
    'ned.1',
    'por.1',
    'nor.1',
    'swe.1',
    'jpn.1',
    'bra.1',
    'aus.1',
    'uefa.nations',
)


def _has_odds_api_key(environ=None):
    env = os.environ if environ is None else environ
    return bool(
        (env.get('WCPP_ODDS_API_KEY') or '').strip()
        or (env.get('THE_ODDS') or '').strip()
        or (env.get('WCPP_THE_ODDS_API_KEY') or '').strip()
    )


def _parse_competitions(raw_values):
    if not raw_values:
        return list(DEFAULT_COMPETITIONS)
    parsed = []
    seen = set()
    for item in raw_values:
        for token in str(item).split(','):
            code = token.strip()
            if not code:
                continue
            if code not in SCOPES:
                raise ValueError(f'unsupported competition: {code}')
            if code not in seen:
                seen.add(code)
                parsed.append(code)
    return parsed or list(DEFAULT_COMPETITIONS)


def _target_utc_days(now, min_hours, max_hours):
    """Return ordered YYYYMMDD UTC dates spanning today and the target lookahead window."""
    start_day = now.astimezone(timezone.utc).date()
    end_day = (now + timedelta(hours=max_hours)).astimezone(timezone.utc).date()
    days = []
    cursor = start_day
    while cursor <= end_day:
        days.append(cursor.strftime('%Y%m%d'))
        cursor += timedelta(days=1)
    if len(days) < 2:
        days.append((start_day + timedelta(days=1)).strftime('%Y%m%d'))
    return days


def fetch_espn_board(competition, utc_day, *, timeout=15):
    """Fetch public ESPN scoreboard JSON (no credentials, redirects blocked)."""
    if competition not in SCOPES:
        raise ValueError(f'unsupported competition: {competition}')
    datetime.strptime(utc_day, '%Y%m%d')
    url = ESPN.replace('/uefa.nations/', '/' + competition + '/') + '?dates=' + utc_day + '&limit=1000'
    with build_opener(NoRedirect()).open(Request(url, headers={'Accept': 'application/json'}), timeout=timeout) as resp:
        body = resp.read(20_000_001)
    if len(body) > 20_000_000:
        raise ValueError('espn scoreboard response too large')
    data = json.loads(body.decode('utf-8'))
    if not isinstance(data, dict):
        raise ValueError('unexpected espn scoreboard response shape')
    return data


def _has_valid_1x2_observation(observations):
    """Require at least one valid 1X2 (h2h/1x2) market_quote with complete >1.0 home/draw/away odds."""
    if not isinstance(observations, list):
        return False
    for obs in observations:
        if not isinstance(obs, dict) or obs.get('field') != 'market_quote':
            continue
        value = obs.get('value') if isinstance(obs.get('value'), dict) else obs
        raw_market = value.get('market')
        if not isinstance(raw_market, str) or raw_market.strip().casefold() not in ('h2h', '1x2'):
            continue
        if value.get('line') is not None:
            continue
        odds = value.get('odds') if isinstance(value.get('odds'), dict) else value.get('decimal_odds')
        if (
            isinstance(odds, dict)
            and set(odds) == {'home', 'draw', 'away'}
            and all(type(v) in (int, float) and math.isfinite(v) and v > 1.0 for v in odds.values())
        ):
            return True
    return False


def _validated_early_coverage(market_runs_dir, utc_day, competition, target_events, max_hours):
    """Return covering VALIDATED early dir names only when EVERY target match_id has valid 1X2 coverage within max_hours."""
    root = Path(market_runs_dir)
    if not root.exists() or not target_events:
        return None
    targets = {}
    for event in target_events:
        eid = str(event.get('id', '')).strip()
        if not eid:
            return None
        targets['espn:' + eid] = aware(event['date'])
    max_delta = timedelta(hours=max_hours)
    pattern = re.compile(
        rf'^{re.escape(utc_day)}-{re.escape(competition)}-early(?:-[0-9]{{4}}Z(?:-[0-9]+)?)?$'
    )
    covered = {}
    for child in sorted(root.iterdir()):
        if not child.is_dir() or not pattern.fullmatch(child.name):
            continue
        channel_path = child / 'market-channel.json'
        if not channel_path.is_file():
            continue
        try:
            channel = json.loads(channel_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(channel, dict) or channel.get('status') != 'VALIDATED':
            continue
        channel_created = channel.get('created_at')
        for snap in channel.get('snapshots') or ():
            if not isinstance(snap, dict) or not _has_valid_1x2_observation(snap.get('observations')):
                continue
            target = snap.get('target')
            if not isinstance(target, dict):
                continue
            match_id = target.get('match_id')
            if match_id not in targets or match_id in covered:
                continue
            origin_raw = target.get('cutoff_at') or snap.get('created_at') or channel_created
            if not origin_raw:
                continue
            try:
                origin_dt = aware(origin_raw)
            except (TypeError, ValueError):
                continue
            lead = targets[match_id] - origin_dt
            if timedelta(0) < lead <= max_delta:
                covered[match_id] = child.name
    if len(covered) == len(targets):
        return sorted(set(covered.values()))
    return None


def _next_early_output_dir(market_runs_dir, utc_day, competition, now):
    """Allocate a non-colliding directory path ``<YYYYMMDD>-<competition>-early-<HHMMZ>``."""
    root = Path(market_runs_dir)
    stamp = now.astimezone(timezone.utc).strftime('%H%M') + 'Z'
    base_name = f'{utc_day}-{competition}-early-{stamp}'
    candidate = root / base_name
    if not candidate.exists():
        return candidate
    suffix = 2
    while (root / f'{base_name}-{suffix}').exists():
        suffix += 1
    return root / f'{base_name}-{suffix}'


def run_batch(
    market_runs_dir,
    *,
    competitions=None,
    min_hours=DEFAULT_MIN_HOURS,
    max_hours=DEFAULT_MAX_HOURS,
    now=None,
    regions=DEFAULT_REGIONS,
    market_max_age_seconds=COLLECT_MAX_AGE_SECONDS,
    board_fetcher=None,
    collector=None,
    environ=None,
):
    """Scan ESPN scoreboards first and invoke market_snapshot.collect only for needed windows."""
    if min_hours < 0 or max_hours <= min_hours:
        raise ValueError('require 0 <= min_hours < max_hours')
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    comps = _parse_competitions(competitions)
    utc_days = _target_utc_days(now_utc, min_hours, max_hours)
    window_start = now_utc + timedelta(hours=min_hours)
    window_end = now_utc + timedelta(hours=max_hours)

    fetcher = board_fetcher or fetch_espn_board
    run_collect = collector or collect_market_snapshot
    runs_root = Path(market_runs_dir)

    summary = {
        'version': VERSION,
        'status': 'COMPLETED',
        'ran_at_utc': now_utc.isoformat(),
        'market_runs_dir': str(runs_root),
        'competitions_checked': comps,
        'utc_days_checked': utc_days,
        'window_hours': {'min': min_hours, 'max': max_hours},
        'window_utc': {'start': window_start.isoformat(), 'end': window_end.isoformat()},
        'espn_requests': 0,
        'odds_api_calls': 0,
        'stopped_reason': None,
        'collected': [],
        'skipped_no_window_matches': [],
        'skipped_already_validated': [],
        'skipped_after_service_stop': [],
        'errors': [],
    }

    pending_targets = []
    for competition in comps:
        for utc_day in utc_days:
            try:
                summary['espn_requests'] += 1
                board = fetcher(competition, utc_day)
                eligible, _ = scheduled_targets(board, competition, now_utc)
            except Exception as exc:
                failure = classify_failure(exc)
                summary['errors'].append({
                    'stage': 'espn_prescan',
                    'competition': competition,
                    'utc_day': utc_day,
                    'failure': failure,
                })
                http_status = failure.get('http_status') if isinstance(failure, dict) else None
                if http_status in SERVICE_STOP_HTTP_STATUSES:
                    summary['status'] = 'STOPPED_UPSTREAM_LIMIT'
                    summary['stopped_reason'] = f'ESPN_HTTP_{http_status}'
                    return summary
                continue

            in_window = [
                event for event, _ in eligible
                if window_start <= aware(event['date']) <= window_end
            ]
            if not in_window:
                summary['skipped_no_window_matches'].append({
                    'competition': competition,
                    'utc_day': utc_day,
                })
                continue

            covering_dirs = _validated_early_coverage(runs_root, utc_day, competition, in_window, max_hours)
            if covering_dirs is not None:
                summary['skipped_already_validated'].append({
                    'competition': competition,
                    'utc_day': utc_day,
                    'existing_dir': covering_dirs[0],
                    'covering_dirs': covering_dirs,
                    'covered_match_ids': sorted('espn:' + str(e['id']) for e in in_window),
                    'window_match_count': len(in_window),
                })
                continue

            pending_targets.append((competition, utc_day, in_window))

    if not pending_targets:
        return summary

    if not _has_odds_api_key(environ):
        summary['status'] = 'MISSING_CREDENTIAL'
        summary['required_secret'] = 'WCPP_ODDS_API_KEY'
        summary['pending_targets'] = [
            {'competition': comp, 'utc_day': day, 'window_match_count': len(events)}
            for comp, day, events in pending_targets
        ]
        return summary

    runs_root.mkdir(parents=True, exist_ok=True)
    for idx, (competition, utc_day, in_window) in enumerate(pending_targets):
        out_dir = _next_early_output_dir(runs_root, utc_day, competition, now_utc)
        summary['odds_api_calls'] += 1
        try:
            result = run_collect(
                out_dir,
                competition=competition,
                date=utc_day,
                market_max_age_seconds=market_max_age_seconds,
                regions=regions,
            )
        except Exception as exc:
            failure = classify_failure(exc)
            summary['errors'].append({
                'stage': 'market_snapshot_collect',
                'competition': competition,
                'utc_day': utc_day,
                'out_dir': str(out_dir),
                'failure': failure,
            })
            http_status = failure.get('http_status') if isinstance(failure, dict) else None
            if http_status in SERVICE_STOP_HTTP_STATUSES:
                summary['status'] = 'STOPPED_UPSTREAM_LIMIT'
                summary['stopped_reason'] = f'ODDS_API_HTTP_{http_status}'
                summary['skipped_after_service_stop'] = [
                    {'competition': c, 'utc_day': d, 'window_match_count': len(ev)}
                    for c, d, ev in pending_targets[idx + 1:]
                ]
                break
            continue

        result_status = result.get('status') if isinstance(result, dict) else 'UNKNOWN'
        result_failure = result.get('failure') if isinstance(result, dict) else None
        entry = {
            'competition': competition,
            'utc_day': utc_day,
            'out_dir': out_dir.name,
            'window_match_count': len(in_window),
            'status': result_status,
            'verified_quote_count': result.get('verified_quote_count', 0) if isinstance(result, dict) else 0,
            'covered_fixture_count': result.get('covered_fixture_count', 0) if isinstance(result, dict) else 0,
        }
        if isinstance(result_failure, dict):
            entry['failure'] = result_failure
        summary['collected'].append(entry)

        http_status = result_failure.get('http_status') if isinstance(result_failure, dict) else None
        if result_status == 'COLLECTION_FAILED' and http_status in SERVICE_STOP_HTTP_STATUSES:
            summary['status'] = 'STOPPED_UPSTREAM_LIMIT'
            summary['stopped_reason'] = f'ODDS_API_HTTP_{http_status}'
            summary['skipped_after_service_stop'] = [
                {'competition': c, 'utc_day': d, 'window_match_count': len(ev)}
                for c, d, ev in pending_targets[idx + 1:]
            ]
            break

    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--market-runs-dir', required=True, help='Destination directory (e.g. <DATA_REPO>/market/runs)')
    parser.add_argument(
        '--competitions',
        nargs='*',
        default=None,
        help='Optional competition codes (space- or comma-separated); defaults to active SCOPES',
    )
    parser.add_argument('--min-hours', type=float, default=DEFAULT_MIN_HOURS)
    parser.add_argument('--max-hours', type=float, default=DEFAULT_MAX_HOURS)
    parser.add_argument('--regions', default=DEFAULT_REGIONS)
    parser.add_argument('--market-max-age-seconds', type=int, default=COLLECT_MAX_AGE_SECONDS)
    args = parser.parse_args(argv)

    report = run_batch(
        args.market_runs_dir,
        competitions=args.competitions,
        min_hours=args.min_hours,
        max_hours=args.max_hours,
        regions=args.regions,
        market_max_age_seconds=args.market_max_age_seconds,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
