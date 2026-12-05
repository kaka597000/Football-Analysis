"""Export manual identity-review candidates from verified, issued abstentions."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / 'runtime'):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from runtime import quote_contract as contract
from runtime.research.freeze_archive_review import iter_freeze_records

REVIEW_REASONS = {'RAW_EVENT_TEAM_MISMATCH', 'UNMAPPED_RAW_COMPETITION'}
PROVIDERS = {'api.the-odds-api.com': 'the-odds-api', 'api.infersports.dev': 'infersports'}
EVENT_ID_ERRORS = {'RAW_EVENT_ID_NOT_FOUND', 'DUPLICATE_CONFLICTING_RAW_EVENT_ID', 'RAW_EVENT_ID_MISMATCH'}


def _read_response(proof, sha, evidence_root):
    if not isinstance(proof, dict) or not isinstance(sha, str) or not re.fullmatch(r'[0-9a-f]{64}', sha):
        raise ValueError('missing retained evidence or checksum')
    if 'payload' not in proof:
        relative = Path(proof['file'])
        path = (evidence_root / relative).resolve()
        if relative.is_absolute() or not path.is_relative_to(evidence_root):
            raise ValueError('evidence file outside retained root')
        proof = dict(proof, file=str(path))
    return contract._retained_quote_response(proof, sha)


def _quote_source(item, retained):
    proof = item.get('source_evidence', item.get('evidence'))
    sha = item.get('source_sha256')
    if sha is None and isinstance(proof, dict):
        sha = proof.get('sha256')
    if proof is None and isinstance(sha, str):
        proof = retained.get(sha)
    proof_url = proof.get('url') if isinstance(proof, dict) else None
    host = contract.normalize_host(item.get('source_url') or proof_url or '')
    if proof_url and contract.normalize_host(proof_url) != host:
        proof = None
    return host, sha, proof


def _infer_id_conflict(response, event_id, extra):
    identities = [event for event in contract._find_infer_events(response, event_id, extra_responses=extra)
                  if any(field in event for field in ('home_team', 'away_team', 'scheduled_at', 'league'))]
    # An explicitly different child ID can make the production lookup skip the
    # nested object. It still contradicts its enclosing target event.
    if (isinstance(response, dict) and response.get('event_id') == event_id
            and isinstance(response.get('event'), dict)):
        identities.append(response['event'])
    return any(event[field] != event_id for event in identities for field in ('id', 'event_id') if field in event)


def _quote_candidate(fixture, item, retained, evidence_root, host, sha, proof):
    provider = PROVIDERS.get(host)
    event_id = item.get('provider_match_id')
    board, extra = contract._collect_auxiliary_evidence(fixture, item, retained, evidence_root=evidence_root)
    teams = contract.resolve_fixture_team_identities(fixture, identity_board=board, provider=provider)
    board_sides = contract._resolve_espn_board_sides(board, fixture)
    board_identity = tuple((board_sides[s]['id'], board_sides[s]['name'].casefold())
                           for s in ('home', 'away')) if board_sides else None
    espn_names = {}
    if str(fixture.get('match_id', '')).startswith('espn:'):
        for side, target in teams.items():
            if side in board_sides:
                espn_names[side] = board_sides[side]['name']
            elif not target['identity_conflict']:
                espn_names[side] = target['name']
    row = {
        'fixture_home': teams['home']['name'], 'fixture_away': teams['away']['name'],
        'espn_home': espn_names.get('home'), 'espn_away': espn_names.get('away'),
        'provider': provider, 'provider_event_id': event_id, 'source_sha256': sha,
        'provider_home': None, 'provider_away': None, 'sport_key': None,
        'provider_league_id': None, 'provider_league_name': None,
        'raw_reasons': [], 'evidence_status': 'unavailable',
    }
    if not provider or not event_id:
        return row, None, board_identity
    try:
        response = _read_response(proof, sha, evidence_root)
    except (ValueError, OSError, KeyError, TypeError):
        return row, None, board_identity
    binding = contract.verify_raw_event_binding(
        fixture, item, response, host, identity_board=board, extra_events=extra,
    )
    row['raw_reasons'] = binding['reasons']
    if provider == 'infersports' and _infer_id_conflict(response, event_id, extra):
        row['raw_reasons'].append('RAW_EVENT_ID_MISMATCH')
    if EVENT_ID_ERRORS.intersection(row['raw_reasons']):
        return row, None, board_identity
    # A team mismatch withholds raw_event from the production contract. Inspect only
    # the same, checksum-verified event ID for the two original directional names.
    if provider == 'the-odds-api':
        event = contract._find_odds_api_event(response, event_id)
        identity_key = contract._odds_api_event_identity_key
    else:
        event = contract._find_infer_event(response, event_id, extra_responses=extra)
        identity_key = contract._infer_event_identity_key
    if event:
        league = event.get('league') or {}
        row.update(provider_home=contract._extract_team_name(event.get('home_team')),
                   provider_away=contract._extract_team_name(event.get('away_team')),
                   sport_key=event.get('sport_key') if provider == 'the-odds-api' else None,
                   provider_league_id=league.get('id') if isinstance(league, dict) else None,
                   provider_league_name=league.get('name') if isinstance(league, dict) else None)
        if row['provider_home'] and row['provider_away']:
            row['evidence_status'] = 'verified'
    return row, identity_key(event) if event else None, board_identity


def _merge_quote_candidates(candidates):
    rows, provider_identities, board_identities = zip(*candidates)
    # Equivalent originals can spell the same name with different casing. Pick
    # a reproducible display record after examining every row's evidence.
    merged = min(rows, key=lambda r: (r['evidence_status'] != 'verified', json.dumps(r, sort_keys=True))).copy()
    reasons = {reason for row in rows for reason in row['raw_reasons']}
    # Compare positive claims in the contract's normalized identity fields.
    # A missing league or kickoff in one capture is not a contradictory value.
    identities = [identity for identity in provider_identities if identity is not None]
    if any(len(set(column) - {None, ''}) > 1 for column in zip(*identities)):
        reasons.add('DUPLICATE_CONFLICTING_RAW_EVENT_ID')
    if len(set(board_identities) - {None}) > 1:
        reasons.add('FIXTURE_IDENTITY_BOARD_CONFLICT')
        merged.update(espn_home=None, espn_away=None)
        for field in ('fixture_home', 'fixture_away'):
            if len({row[field] for row in rows}) > 1:
                merged[field] = None
    if EVENT_ID_ERRORS.intersection(reasons) or 'FIXTURE_IDENTITY_BOARD_CONFLICT' in reasons:
        merged.update(evidence_status='unavailable', provider_home=None, provider_away=None,
                      sport_key=None, provider_league_id=None, provider_league_name=None)
    merged['raw_reasons'] = sorted(reasons)
    return merged


def export_candidates(freeze_root, evidence_root=None):
    root = Path(evidence_root or freeze_root).resolve()
    records = iter_freeze_records(freeze_root)
    candidates = []
    flagged = 0
    for entry in records:
        record = entry['record']
        payload = record['payload']
        reasons = REVIEW_REASONS.intersection(payload.get('reasons') or [])
        reasons.update(REVIEW_REASONS.intersection(payload.get('formal_kpi_ineligible_reasons') or []))
        if payload.get('status') != 'ABSTAIN' or not reasons:
            continue
        flagged += 1
        fixture = record['fixture']
        retained = fixture.get('quote_source_evidence') or {}
        items = [fixture.get('total_quote'), *(fixture.get('market_snapshots') or [])]
        groups = defaultdict(list)
        for item in [q for q in items if isinstance(q, dict)] or [{}]:
            # A book commonly repeats the exact same event and original bytes across markets.
            host, sha, proof = _quote_source(item, retained)
            key = (host, item.get('provider_match_id'), sha)
            groups[key].append(_quote_candidate(fixture, item, retained, root, host, sha, proof))
        rows = [_merge_quote_candidates(group) for group in groups.values()]
        affected = [row for row in rows if row['evidence_status'] == 'unavailable'
                    or REVIEW_REASONS.intersection(row['raw_reasons'])]
        for row in affected or rows:
            candidates.append(dict(freeze_id=record['freeze_id'], match_id=record['match_id'],
                                   revision=record['revision'], competition=fixture.get('competition') or fixture.get('cohort'),
                                   frozen_reasons=sorted(reasons), **row))
    return {'freezes_scanned': len(records), 'flagged_freezes': flagged, 'candidates': candidates}


def main():
    parser = argparse.ArgumentParser(description='从冻结原件导出待人工审核的队名及赛事，输出 UTF-8 JSON。')
    parser.add_argument('--freeze-root', type=Path, required=True, help='已签发冻结目录')
    parser.add_argument('--evidence-root', type=Path, help='相对证据文件的根目录，默认使用冻结目录')
    args = parser.parse_args()
    result = export_candidates(args.freeze_root, args.evidence_root)
    sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))


if __name__ == '__main__':
    main()
