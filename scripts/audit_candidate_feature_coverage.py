"""Audit coverage from retained fixtures and native market runs, writing JSON to stdout."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
for source_root in (ROOT, ROOT / 'runtime'):
    if str(source_root) not in sys.path:
        sys.path.insert(0, str(source_root))
if __name__ == '__main__':
    sys.dont_write_bytecode = True

from runtime.quote_contract import COMPETITION_TO_ODDS_SPORT_KEY, _retained_quote_response, verify_raw_event_binding
from runtime.research.candidate_archive_inputs import (
    ODDS_HOST,
    MAX_SOURCE_BYTES,
    MarketAttempt,
    _market_keys,
    _objects,
    _odds_url,
    _safe_path,
    _time,
    fixture_attempts,
    fixture_cutoff,
    load_native_market_index,
    supplement_fixture,
)
from runtime.research.candidate_elo import load_espn_result_history, prematch_elo
from runtime.research.candidate_market_features import _identity_board, market_features
from runtime.research.freeze_archive_review import iter_freeze_records, verify_freeze_file
from runtime.research.score_market_features import SCORE_MARKET_KEYS, score_market_features


ISSUED = Path('forecasts/issued-analyses')
MARKET_KEYS = ('team_totals', 'alternate_team_totals', 'spreads', 'alternate_spreads')
FEATURES = {
    'team_totals': ('team_totals', 'alternate_team_totals'),
    'spreads': ('spreads', 'alternate_spreads'),
    'redundant_spreads': ('spreads', 'alternate_spreads'),
    'elo': (),
}
COHORTS = {
    'first_frozen': 'Every verified FIRST_PREMATCH record for the selected track, one per match ID.',
    'fixture_files': 'All supplied fixture rows, one per match ID using the earliest explicit cutoff.',
    'native_event_targets': 'All distinct IDs registered in native event targets, including unrequested targets. '
                            'Cutoff is one microsecond before kickoff.',
    'native_league_targets': 'All distinct in-scope ESPN scheduled fixtures from readable league channel boards. '
                             'Cutoff is one microsecond before kickoff.',
    'native_api_football_targets': 'All distinct in-scope ESPN scheduled fixtures from readable API-Football '
                                   'channel boards. Cutoff is one microsecond before kickoff.',
    'native_oddspapi_targets': 'All distinct targeted ESPN scheduled fixtures from readable OddsPapi Market 10336 '
                               'correct-score runs. Cutoff is one microsecond before kickoff.',
}
DOCS = {
    'provider': 'The Odds API',
    'featured': {
        'keys': ['h2h', 'spreads', 'totals', 'outrights'],
        'endpoint': '/v4/sports/{sport}/odds/',
        'source': 'https://the-odds-api.com/liveapi/guides/v4/#get-odds',
    },
    'additional': {
        'candidate_keys': ['team_totals', 'alternate_team_totals', 'alternate_spreads'],
        'score_market_keys': ['btts', 'alternate_totals'],
        'endpoint': '/v4/sports/{sport}/events/{eventId}/odds',
        'availability': 'Selected bookmakers and sports. Soccer league, region and bookmaker availability varies.',
        'sources': ['https://the-odds-api.com/sports-odds-data/betting-markets.html#additional-markets',
                    'https://the-odds-api.com/liveapi/guides/v4/#get-event-odds'],
    },
    'secondary_api_football': {
        'provider': 'API-Football v3',
        'endpoint': '/odds?fixture={fixture_id}',
        'parsed_markets': ['correct_score', 'btts', 'exact_goals', 'team_totals'],
        'freshness_contract': 'Strict 60-minute limit on genuine upstream response[].update clock.',
    },
    'recent_market_discovery': {
        'endpoint': '/v4/sports/{sport}/events/{eventId}/markets',
        'coverage': 'Recently seen market keys per bookmaker. Key discovery supplies no prices.',
        'source': 'https://the-odds-api.com/liveapi/guides/v4/#get-event-markets',
    },
    'historical_event_odds': {
        'access': 'Paid usage plans.',
        'source': 'https://the-odds-api.com/liveapi/guides/v4/#get-historical-event-odds',
    },
    'authorization': 'Capability describes official endpoints. Availability counts below come from retained evidence.',
}


def _competition(fixture):
    league = fixture.get('competition') or fixture.get('cohort')
    return league.split(':', 1)[0] if isinstance(league, str) and league else 'unknown'


def _fixture_rows(data):
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []
    for key in ('fixtures', 'matches'):
        if isinstance(data.get(key), list):
            return data[key]
    return [data.get('fixture', data)]


def _unique_fixtures(rows):
    unique = {}
    duplicates = 0
    for index, fixture in enumerate(rows):
        match_id = fixture.get('match_id')
        key = match_id if isinstance(match_id, str) and match_id else ('unknown-fixture', index)
        prior = unique.get(key)
        cutoff = fixture_cutoff(fixture)
        if prior is None:
            unique[key] = fixture
        else:
            duplicates += 1
            previous_cutoff = fixture_cutoff(prior)
            if cutoff and (previous_cutoff is None or cutoff < previous_cutoff):
                unique[key] = fixture
    return list(unique.values()), duplicates


def _read_fixture_files(paths, problems):
    files = set()
    for path in paths:
        if path.is_dir():
            files.update(file.resolve() for file in path.glob('*.json') if file.is_file())
        else:
            files.add(path.resolve())
    fixtures = []
    for path in sorted(files):
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(data, dict) and data.get('schema') == 'WCPP-ISSUED-FREEZE-1':
                record, _ = verify_freeze_file(path)
                if record.get('evaluation_slot') != 'FIRST_PREMATCH' or record.get('stage') != 'prematch':
                    continue
                data = record['fixture']
            for row in _fixture_rows(data):
                fixture = row.get('fixture', row) if isinstance(row, dict) else None
                if not isinstance(fixture, dict):
                    fixture = {}
                if not fixture.get('match_id') or not fixture.get('kickoff_at'):
                    problems.append({'path': str(path), 'reason': 'INCOMPLETE_FIXTURE_ROW'})
                fixtures.append(fixture)
            if not isinstance(data, (list, dict)):
                problems.append({'path': str(path), 'reason': 'INVALID_FIXTURE_DOCUMENT'})
        except (OSError, ValueError, TypeError, KeyError):
            problems.append({'path': str(path), 'reason': 'INVALID_OR_MISSING_FIXTURE_FILE'})
    return fixtures, len(files)


def _portable_fixture(fixture, evidence_root):
    """Resolve attached relative evidence references within the supplied root."""
    if evidence_root is None:
        return fixture

    def proof(value):
        if not isinstance(value, dict) or 'file' not in value or 'payload' in value:
            return value
        value = dict(value)
        try:
            reference = Path(value['file'])
            if reference.is_absolute():
                reference = reference.resolve().relative_to(evidence_root.resolve())
            value['file'] = str(_safe_path(evidence_root, str(reference)))
        except (OSError, ValueError, TypeError):
            value.pop('file')
        return value

    copy = dict(fixture)
    for key in ('identity_evidence', 'provider_event_evidence'):
        if key in copy:
            copy[key] = proof(copy[key])
    for key in ('candidate_market_captures', 'score_market_captures', 'elo_history'):
        if isinstance(copy.get(key), list):
            items = []
            for value in copy[key]:
                resolved = proof(value)
                if isinstance(resolved, dict):
                    for nested in ('identity_evidence', 'provider_event_evidence'):
                        if nested in resolved:
                            resolved = dict(resolved, **{nested: proof(resolved[nested])})
                items.append(resolved)
            copy[key] = items
    if isinstance(copy.get('quote_source_evidence'), dict):
        copy['quote_source_evidence'] = {key: proof(value) for key, value in copy['quote_source_evidence'].items()}
    for key in ('market_snapshots', 'total_quote'):
        if key not in copy:
            continue
        box = isinstance(copy[key], list)
        rows = copy[key] if box else [copy[key]]
        values = [dict(row, **{name: proof(row[name]) for name in ('source_evidence', 'evidence') if name in row})
                  if isinstance(row, dict) else row for row in rows]
        copy[key] = values if box else values[0]
    return copy


def _attached_attempts(fixture):
    """Verify The Odds API prices in attached receipts for the raw-key inventory."""
    retains = fixture.get('quote_source_evidence')
    retains = retains if isinstance(retains, dict) else {}
    attached = list(_objects(fixture.get('candidate_market_captures')))
    normalized = _objects(fixture.get('market_snapshots')) + _objects([fixture.get('total_quote')])
    cutoff = fixture_cutoff(fixture)
    seen = set()
    for item in attached + normalized:
        proof = item.get('source_evidence') or item.get('evidence') or retains.get(str(item.get('source_sha256')))
        proof = item if 'payload' in item or 'file' in item else proof
        proof = proof if isinstance(proof, dict) else {}
        url = proof.get('url') or item.get('source_url') or item.get('url')
        endpoint, markets = _odds_url(url)
        if not endpoint:
            continue
        event_id = item.get('provider_match_id')
        checksum = item.get('source_sha256') or proof.get('sha256')
        clock = proof.get('captured_at') or proof.get('query_time')
        start = proof.get('requested_at') or proof.get('request_started_at') or clock
        key = tuple(str(k) for k in (url, event_id, checksum, start, clock))
        if key in seen:
            continue
        seen.add(key)
        status, observed = 'INVALID_ATTACHED_RESPONSE', ()
        try:
            event_payload = _retained_quote_response(proof, checksum)
            # The candidate layer independently verifies eligibility, including quote price and age.
            market_item = dict(item, provider_match_id=event_id or endpoint['event'])
            board = _identity_board(fixture, market_item, retains, cutoff) if cutoff else None
            binding = verify_raw_event_binding(fixture, market_item, event_payload, ODDS_HOST, identity_board=board)
            if not binding.get('reasons') and isinstance(binding.get('raw_event'), dict):
                observed = _market_keys(binding['raw_event'])
                status = 'VERIFIED'
            else:
                status = 'UNBOUND_ATTACHED_RESPONSE'
        except (ValueError, OSError, TypeError, KeyError, AttributeError):
            pass
        yield MarketAttempt('attached_event_odds' if endpoint['event'] else 'attached_league_odds',
                            url, start, clock, markets, status, observed)


def _request_evidence(attempts, cutoff):
    # Request and response clocks are independent. A pending request cannot make its response visible.
    if not cutoff:
        return {key: {'status': 'unknown_cutoff', 'requested': False, 'observed': False} for key in MARKET_KEYS}
    statuses = {}
    on_time = [attempt for attempt in attempts if (_time(attempt.requested_at) or cutoff) <= cutoff]
    known = [attempt for attempt in on_time if attempt.available_at and attempt.available_at <= cutoff]
    for key in MARKET_KEYS:
        requested = [attempt for attempt in on_time if key in attempt.markets and _time(attempt.requested_at)]
        observed = any(attempt.status == 'VERIFIED' and key in attempt.observed for attempt in known)
        if observed:
            status = 'observed_price_payload'
        elif any(attempt.status == 'VERIFIED' and key in attempt.markets for attempt in known):
            status = 'requested_response_without_market'
        elif any(attempt.status == 'NO_UNIQUE_PROVIDER_EVENT' and key in attempt.markets for attempt in known):
            status = 'requested_provider_event_missing'
        elif any(attempt in known for attempt in requested):
            status = 'request_or_evidence_error'
        elif requested:
            status = 'response_unknown_at_cutoff'
        elif any(key in attempt.markets and _time(attempt.requested_at) for attempt in attempts):
            status = 'request_after_cutoff'
        elif any(_time(attempt.requested_at) for attempt in on_time):
            status = 'other_markets_requested'
        else:
            status = 'no_linked_request_evidence'
        statuses[key] = {'status': status, 'requested': bool(requested), 'observed': observed}
    return statuses


def _category(keys, row, archive, fixture, request_status):
    if row['status'] == 'AVAILABLE':
        return 'usable'
    if archive['status'] == 'AVAILABLE':
        return 'stale_at_cutoff'
    if not keys:
        reason = row.get('reason')
        if reason == 'MISSING_ELO_HISTORY':
            return 'unknown'
        if reason == 'INVALID_ELO_FIXTURE':
            return 'error'
        return 'incomplete'
    if _competition(fixture) not in COMPETITION_TO_ODDS_SPORT_KEY:
        return 'unknown_provider_mapping'
    evidence = {request_status[key]['status'] for key in keys}
    invalid = row.get('reason') in ('INVALID_FIXTURE_OR_CUTOFF', 'CONFLICTING_PROVIDER_EVENT_IDS',
                                    'CONFLICTING_SAME_TIME_QUOTES')
    if invalid or 'request_or_evidence_error' in evidence:
        return 'error'
    if 'observed_price_payload' in evidence:
        return 'incomplete'
    if 'requested_response_without_market' in evidence:
        return 'requested_market_absent'
    if 'requested_provider_event_missing' in evidence:
        return 'provider_event_missing'
    return 'unknown'


def _market_outcomes(fixture):
    markets = market_features(fixture)
    historical = markets
    if any(row['evidence']['rejections'].get('STALE_AT_CUTOFF') for row in markets.values()):
        historical = market_features(fixture, max_age=None)
    return markets, historical


_SCORE_ATTEMPT_MISSING_RECEIPT_STATUSES = frozenset({
    'NATIVE_SOURCE_HASH_MISMATCH',
    'MISSING_NATIVE_RESPONSE_FILE',
    'INVALID_NATIVE_RECEIPT_BINDING',
    'INELIGIBLE_NATIVE_SOURCE_STATUS',
    'NATIVE_SOURCE_SIZE_LIMIT',
    'INVALID_EVENT_REQUEST_CLOCK',
    'INVALID_EVENT_RESPONSE',
    'INVALID_LEAGUE_REQUEST_CLOCK',
    'INVALID_LEAGUE_RESPONSE',
    'INVALID_API_FOOTBALL_REQUEST_CLOCK',
    'INVALID_API_FOOTBALL_RESPONSE',
    'INVALID_ODDSPAPI_REQUEST_CLOCK',
    'INVALID_ODDSPAPI_RESPONSE',
    'ODDSPAPI_REQUEST_TIMEOUT',
    'ODDSPAPI_HTTP_ERROR',
    'ODDSPAPI_REQUEST_FAILED',
    'INVALID_ATTACHED_RESPONSE',
    'EXTRA_MARKET_REQUEST_TIMEOUT',
    'EXTRA_MARKET_HTTP_ERROR',
    'EXTRA_MARKET_REQUEST_FAILED',
})
_SCORE_ATTEMPT_IDENTITY_CONFLICT_STATUSES = frozenset({
    'INVALID_EVENT_REQUEST_BINDING',
    'UNBOUND_ATTACHED_RESPONSE',
})
_SCORE_ATTEMPT_UNMATCHED_STATUSES = frozenset({
    'NO_UPSTREAM_MATCH',
    'NO_UNIQUE_PROVIDER_EVENT',
    'UNMATCHED',
})
_SCORE_ATTEMPT_CLOCK_ERROR_STATUSES = frozenset({
    'INVALID_EVENT_REQUEST_CLOCK',
    'INVALID_LEAGUE_REQUEST_CLOCK',
    'INVALID_API_FOOTBALL_REQUEST_CLOCK',
    'INVALID_ODDSPAPI_REQUEST_CLOCK',
})


def _attempt_score_market_fallback(key, attempts, cutoff):
    """Map unmounted failed or unmatched archive/attached MarketAttempts within cutoff to score-market reason codes."""
    if not cutoff or not attempts:
        return None, None
    missing_provider = None
    conflict_provider = None
    unmatched_provider = None
    for attempt in attempts:
        if key not in attempt.markets:
            continue
        req_time = _time(attempt.requested_at)
        avail_time = attempt.available_at
        if req_time is not None:
            if req_time > cutoff:
                continue
            if (attempt.status not in _SCORE_ATTEMPT_CLOCK_ERROR_STATUSES
                    and avail_time is not None and avail_time > cutoff):
                continue
        else:
            if avail_time is None or avail_time > cutoff:
                continue
        provider = (
            'oddspapi' if attempt.source == 'oddspapi_correct_score'
            else 'api-football' if attempt.source == 'api_football_odds'
            else 'the-odds-api'
        )
        if attempt.status in _SCORE_ATTEMPT_MISSING_RECEIPT_STATUSES:
            if missing_provider is None:
                missing_provider = provider
        elif attempt.status in _SCORE_ATTEMPT_IDENTITY_CONFLICT_STATUSES:
            if conflict_provider is None:
                conflict_provider = provider
        elif attempt.status in _SCORE_ATTEMPT_UNMATCHED_STATUSES:
            if unmatched_provider is None:
                unmatched_provider = provider
    if missing_provider is not None:
        return 'MISSING_RECEIPT', missing_provider
    if conflict_provider is not None:
        return 'IDENTITY_CONFLICT', conflict_provider
    if unmatched_provider is not None:
        return 'NO_UPSTREAM_MATCH', unmatched_provider
    return None, None


def _score_market_outcomes(parsed, *, attempts=(), cutoff=None):
    rows = {}
    for key in SCORE_MARKET_KEYS:
        section = parsed[key]
        status = section['status']
        reason = section.get('reason')
        source_provider = section.get('source_provider')
        if status == 'UNAVAILABLE' and reason == 'NOT_REQUESTED':
            fb_reason, fb_provider = _attempt_score_market_fallback(key, attempts, cutoff)
            if fb_reason is not None:
                reason = fb_reason
                source_provider = fb_provider
        rows[key] = {
            'status': status,
            'reason': reason,
            'requested': status == 'AVAILABLE' or reason != 'NOT_REQUESTED',
            'source_provider': source_provider,
            'has_dual_sharp_books': bool(section.get('has_dual_sharp_books')),
            'sharp_book_count': int(section.get('sharp_book_count', 0)),
            'one_sided_only_count': int(section.get('one_sided_only_count', 0)),
            'monotonicity_ok': section.get('monotonicity_ok') if key == 'alternate_totals' else None,
            'has_dual_book_shared_cell': section.get('has_dual_book_shared_cell') if key == 'correct_score' else None,
        }
    return rows


def _outcomes(fixture, attempts, history, market_results, score_parsed):
    markets, historical = market_results
    elo_fixture = dict(fixture, elo_history=history) if history is not None and 'elo_history' not in fixture else fixture
    rows = {}
    cutoff = fixture_cutoff(fixture)
    request_status = _request_evidence(attempts, cutoff)
    score_results = _score_market_outcomes(score_parsed, attempts=attempts, cutoff=cutoff)
    for name, keys in FEATURES.items():
        row = markets[name] if keys else prematch_elo(elo_fixture)
        archive = historical[name] if keys else row
        rows[name] = {
            'status': row['status'], 'reason': row.get('reason'),
            'historical_status': archive['status'], 'historical_reason': archive.get('reason'),
            'category': _category(keys, row, archive, fixture, request_status),
            'retained_keys': sorted({quote['market_key'] for quote in row.get('quotes', [])}),
            'historical_retained_keys': sorted({quote['market_key'] for quote in archive.get('quotes', [])}),
            'rejections': (row.get('evidence') or {}).get('rejections', {}),
        }
    return rows, request_status, score_results


def _mode_summary(rows):
    total = len(rows)
    features = {}
    for feature in FEATURES:
        outcomes = [row[0][feature] for row in rows]
        usable = sum(row['status'] == 'AVAILABLE' for row in outcomes)
        historical = sum(row['historical_status'] == 'AVAILABLE' for row in outcomes)
        features[feature] = {
            'usable': usable, 'usable_rate': usable / total if total else None,
            'complete_at_cutoff_without_max_age': historical, 'historical_asof_rate': historical / total if total else None,
            'reasons': dict(sorted(Counter(row['reason'] or row['status'] for row in outcomes).items())),
            'historical_reasons': dict(sorted(Counter(row['historical_reason'] or row['historical_status']
                                                     for row in outcomes).items())),
            'categories': dict(sorted(Counter(row['category'] for row in outcomes).items())),
        }
    keys = {}
    for key in MARKET_KEYS:
        observed = sum(row[1][key]['observed'] for row in rows)
        requested = sum(row[1][key]['requested'] for row in rows)
        usable = sum(any(key in feature['retained_keys'] for feature in row[0].values()) for row in rows)
        historical = sum(any(key in feature['historical_retained_keys'] for feature in row[0].values()) for row in rows)
        keys[key] = {
            'requested': requested, 'requested_rate': requested / total if total else None,
            'observed_price_payload': observed, 'observed_price_payload_rate': observed / total if total else None,
            'usable_retained_pair': usable, 'usable_rate': usable / total if total else None,
            'historical_retained_pair': historical, 'historical_asof_rate': historical / total if total else None,
        }
    score_markets = {}
    for sm_key in SCORE_MARKET_KEYS:
        sm_rows = [row[2][sm_key] for row in rows]
        requested = sum(r['requested'] for r in sm_rows)
        available = sum(r['status'] == 'AVAILABLE' for r in sm_rows)
        stale_over_60m = sum(r['reason'] == 'STALE_OVER_60M' for r in sm_rows)
        one_sided_only = sum(r['reason'] == 'ONE_SIDED_ONLY' for r in sm_rows)
        identity_conflict = sum(r['reason'] == 'IDENTITY_CONFLICT' for r in sm_rows)
        missing_receipt = sum(r['reason'] == 'MISSING_RECEIPT' for r in sm_rows)
        no_upstream_match = sum(r['reason'] == 'NO_UPSTREAM_MATCH' for r in sm_rows)
        market_not_open = sum(r['reason'] == 'MARKET_NOT_OPEN' for r in sm_rows)
        not_requested = sum(r['reason'] == 'NOT_REQUESTED' for r in sm_rows)
        dual_sharp = sum(r['status'] == 'AVAILABLE' and r['has_dual_sharp_books'] for r in sm_rows)
        score_markets[sm_key] = {
            'total_fixtures': total,
            'requested': requested,
            'requested_rate': requested / total if total else None,
            'available': available,
            'available_rate': available / total if total else None,
            'stale_over_60m': stale_over_60m,
            'one_sided_only': one_sided_only,
            'identity_conflict': identity_conflict,
            'missing_receipt': missing_receipt,
            'no_upstream_match': no_upstream_match,
            'market_not_open': market_not_open,
            'not_requested': not_requested,
            'dual_sharp_book_count': dual_sharp,
            'dual_sharp_book_rate': dual_sharp / total if total else None,
            'reasons': dict(sorted(Counter(r['reason'] or r['status'] for r in sm_rows).items())),
            'source_providers': dict(sorted(Counter(r['source_provider'] for r in sm_rows if r['source_provider']).items())),
        }
    return {
        'denominator': total, 'features': features, 'native_key_rates': keys,
        'native_key_evidence': {key: dict(sorted(Counter(row[1][key]['status'] for row in rows).items()))
                                for key in MARKET_KEYS},
        'score_markets': score_markets,
    }


def _cohort_summary(fixtures, native, history, *, include_details, evidence_root, native_source=None):
    modes = {'retained_at_cutoff': []}
    second_mode = 'source_at_cutoff' if native_source else 'attached'
    modes[second_mode] = []
    details = []
    post_cutoff = Counter()
    identity_conflicts = Counter()
    for original in fixtures:
        fixture = _portable_fixture(original, evidence_root)
        attached = list(_attached_attempts(fixture))
        retained = [attempt for attempt, _ in fixture_attempts(fixture, native)]
        cutoff = fixture_cutoff(fixture)
        for source in {a.source for a in retained if cutoff and a.available_at and a.available_at > cutoff}:
            post_cutoff[source] += 1
        conflicts = sorted(source for source, match_id in native.target_conflicts if match_id == fixture.get('match_id'))
        identity_conflicts.update(conflicts)
        available = supplement_fixture(fixture, native)
        available_markets = _market_outcomes(available)
        available_score_parsed = score_market_features(available)
        cases = {'retained_at_cutoff': (available, attached + retained, history, available_markets, available_score_parsed)}
        if native_source:
            source_attempts = [attempt for attempt in retained if attempt.source == native_source]
            source_fixture = supplement_fixture(fixture, native, sources={native_source})
            same = source_fixture == available
            cases['source_at_cutoff'] = (
                source_fixture, source_attempts, history,
                available_markets if same else _market_outcomes(source_fixture),
                available_score_parsed if same else score_market_features(source_fixture),
            )
        else:
            same = fixture == available
            cases['attached'] = (
                fixture, attached, None,
                available_markets if same else _market_outcomes(fixture),
                available_score_parsed if same else score_market_features(fixture),
            )
        row = {'match_id': fixture.get('match_id'), 'competition': _competition(fixture),
               'cutoff_at': fixture.get('cutoff_at'), 'native_identity_conflicts': conflicts, 'modes': {}}
        for mode, (candidate, attempts, elo_history, market_results, score_parsed) in cases.items():
            outcome = _outcomes(candidate, attempts, elo_history, market_results, score_parsed)
            modes[mode].append((row['competition'], outcome))
            if include_details:
                row['modes'][mode] = {
                    'features': outcome[0],
                    'native_key_evidence': outcome[1],
                    'score_markets': outcome[2],
                }
        if include_details:
            details.append(row)
    report = {'denominator': len(fixtures), 'fixtures_with_post_cutoff_matched_receipts': dict(post_cutoff),
              'fixtures_with_native_identity_conflict': dict(identity_conflicts), 'modes': {}}
    for mode, group in sorted(modes.items()):
        leagues = defaultdict(list)
        for league, row in group:
            leagues[league].append(row)
        report['modes'][mode] = {'all': _mode_summary([row for _, row in group]),
                                 'by_league': {league: _mode_summary(rows) for league, rows in sorted(leagues.items())}}
    if include_details:
        report['fixtures'] = details
    return report


def _native_inventory(native):
    return [{
        'source': source, 'sport_key': sport, 'market_key': key, 'provider_event_ids': len(values),
    } for (source, sport, key), values in sorted(native.inventory.items())]


def _native_requests_summary(native):
    counts = Counter()
    for attempts in native.attempts.values():
        for row in attempts.values():
            counts[row.source, row.status, row.markets] += 1
    return [{'source': source, 'status': status, 'requested_markets': markets, 'fixture_request_receipts': count}
            for (source, status, markets), count in sorted(counts.items())]


def audit(*, data_root=None, freeze_root=None, fixture_paths=(), market_paths=(), evidence_root=None,
          track='sharp-consensus-kernel', include_details=False):
    problems = []
    root = Path(data_root) if data_root is not None else None
    evidence_root = Path(evidence_root) if evidence_root is not None else root
    if root is not None and not root.is_dir():
        problems.append({'path': str(root), 'reason': 'DATA_ROOT_MISSING'})
    native = load_native_market_index(root, market_paths=market_paths)
    problems.extend(native.problems)
    if freeze_root is None and root is not None and (root / ISSUED).is_dir():
        freeze_root = root / ISSUED
    cohorts = {}
    if freeze_root is not None:
        try:
            records = iter_freeze_records(freeze_root)
            rows = [entry['record']['fixture'] for entry in records if entry['record'].get('track') == track
                    and entry['record'].get('stage') == 'prematch'
                    and entry['record'].get('evaluation_slot') == 'FIRST_PREMATCH']
            cohorts['first_frozen'] = (rows, {'verified_records': len(records),
                                              'records_outside_cohort': len(records) - len(rows), 'track': track})
        except (OSError, ValueError, TypeError, KeyError):
            problems.append({'path': str(freeze_root), 'reason': 'MISSING_OR_UNVERIFIABLE_FREEZE_ARCHIVE'})
    if fixture_paths:
        rows, files = _read_fixture_files([Path(path) for path in fixture_paths], problems)
        cohorts['fixture_files'] = (rows, {'files_scanned': files})
    for collection, source in (
        ('native_event_targets', 'event_odds'),
        ('native_league_targets', 'league_odds'),
        ('native_api_football_targets', 'api_football_odds'),
        ('native_oddspapi_targets', 'oddspapi_correct_score'),
    ):
        if native.targets.get(source):
            cohorts[collection] = (list(native.targets[source].values()),
                                   {'source': source, 'registered_input_rows': native.registered_rows[source]})
    history, history_status = None, 'NO_RETAINED_ESPN_REQUEST_JOURNAL'
    if root is not None and (root / 'requests.jsonl').is_file():
        try:
            history = load_espn_result_history(root)
            history_status = 'READ_VERIFIED_RECEIPTS'
        except (OSError, ValueError, TypeError, KeyError):
            history_status = 'UNREADABLE_ESPN_REQUEST_JOURNAL'
            problems.append({'path': str(root / 'requests.jsonl'), 'reason': history_status})
    results = {}
    for name, (rows, population) in cohorts.items():
        fixtures, duplicates = _unique_fixtures(rows)
        population.update(input_fixture_rows=len(rows), duplicate_fixture_rows=duplicates)
        results[name] = {'selection': COHORTS[name], 'population': population,
                         **_cohort_summary(fixtures, native, history, include_details=include_details,
                                           evidence_root=evidence_root, native_source=population.get('source'))}
    found = any(result['denominator'] > 0 for result in results.values())
    return {
        'status': 'PARTIAL' if found and problems else 'OK' if found else 'NO_FIXTURES',
        'provider_capability': DOCS,
        'assessment': {
            'attached': 'Evidence already present in the supplied fixture at its recorded cutoff.',
            'retained_at_cutoff': 'Attached evidence plus validated archived evidence available by the fixture cutoff.',
            'source_at_cutoff': 'Native-cohort market evidence from its registering archive only. '
                                'Elo uses the same retained ESPN result journal.',
            'usable': 'Candidate feature validation with the standard quote freshness limit and strict prematch Elo.',
            'complete_at_cutoff_without_max_age': 'Same cutoff and identity/shape validation with the quote age limit removed.',
            'observed_price_payload': 'Native key with outcomes in a matched verified raw response. Feature usability '
                                      'additionally requires book, direction, line, price and time validation.',
            'retained_pair': 'At least one normalized pair retains the exact native market key after deduplication.',
            'redundant_spreads': 'Complete handicap pairs with an absolute home line up to 0.5, '
                                 'which largely duplicate the baseline 1X2 signal.',
        },
        'cohorts': results,
        'native_archive': {
            'run_status_counts': dict(sorted(native.runs.items())),
            'channel_failures': [{'provider': provider, 'category': category, 'http_status': http or None, 'count': count}
                                 for (provider, category, http), count in sorted(native.failures.items())],
            'request_receipts': _native_requests_summary(native),
            'raw_provider_events': _native_inventory(native),
            'conflicting_registered_identity_count': len(native.target_conflicts),
            'max_native_file_bytes': MAX_SOURCE_BYTES,
            'league_scope': 'League-channel targets use verified schedules. Runs lacking a retained schedule '
                            'are represented by their run status only.',
        },
        'elo_archive': history_status,
        'input_problems': problems,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-root', type=Path, help='Frozen data checkout with native archives and ESPN journal')
    parser.add_argument('--freeze-root', type=Path, help='Verified issued-analyses directory')
    parser.add_argument('--fixtures', '--fixture-json', action='append', type=Path, default=[],
                        help='Fixture JSON file or directory of JSON documents. Repeat to add inputs.')
    parser.add_argument('--snapshot-root', '--market-root', action='append', type=Path, default=[],
                        help='Native market run root, run directory, requests.json or market-channel.json')
    parser.add_argument('--evidence-root', type=Path, help='Root for attached evidence filenames')
    parser.add_argument('--track', default='sharp-consensus-kernel', help='Track for the issued fixture cohort')
    parser.add_argument('--details', action='store_true', help='Include fixture-level status and reason codes')
    args = parser.parse_args(argv)
    if not (args.data_root or args.freeze_root or args.fixtures or args.snapshot_root):
        parser.error('supply a data root, freeze root, fixture file, or snapshot root')
    evidence_root = args.evidence_root or args.data_root or args.freeze_root
    result = audit(data_root=args.data_root, freeze_root=args.freeze_root, fixture_paths=args.fixtures,
                   market_paths=args.snapshot_root, evidence_root=evidence_root, track=args.track,
                   include_details=args.details)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False))
    return 0 if result['status'] == 'OK' else 1


if __name__ == '__main__':
    raise SystemExit(main())
