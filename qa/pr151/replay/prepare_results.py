#!/usr/bin/env python3
"""Extract immutable sample inputs and adapt verified ESPN finals to the review API."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
from pathlib import Path
import re
import subprocess


DATA_COMMIT = 'dc8b608b04aeb39006887517376de85feb4b1dae'
EVIDENCE = Path(__file__).resolve().parent
HISTORICAL_SELECTION = 'workspace-updates/20261117-tonight-analysis/publication'
SELECTION_ID = '985fc70e65d0f9a2-v000001'
MEMBERS = (
    'forecasts', 'normalized-results.jsonl', 'requests.jsonl', 'quarantine.jsonl',
    f'{HISTORICAL_SELECTION}/top3.json',
    f'{HISTORICAL_SELECTION}/freeze-receipts.json',
    f'{HISTORICAL_SELECTION}/freezes/{SELECTION_ID}.json',
)
IDENTITY = ('match_id', 'competition', 'cohort', 'stage', 'home', 'away', 'kickoff_at')


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args])


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical_hash(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(',', ':'), allow_nan=False).encode())


def read_json(path):
    return json.loads(path.read_bytes())


def read_jsonl(path):
    with path.open(encoding='utf-8') as lines:
        return [json.loads(line) for line in lines if line.strip()]


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def retain(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() != content:
        raise ValueError(f'snapshot file does not match pinned Git object: {path}')
    if not path.exists():
        path.write_bytes(content)


def instant(stamp):
    value = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('source timestamp has no time zone')
    return value


def sha_git_blob(raw):
    return hashlib.sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest()


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def commit_time(repo, commit):
    raw = git(repo, 'cat-file', 'commit', commit)
    require(hashlib.sha1(f'commit {len(raw)}\0'.encode() + raw).hexdigest() == commit, 'wrong data commit bytes')
    header = raw.split(b'\n\n', 1)[0].splitlines()
    committer, = (line for line in header if line.startswith(b'committer '))
    _, epoch, offset = committer.rsplit(b' ', 2)
    require(re.fullmatch(rb'[+-][0-9]{4}', offset), 'wrong Git committer timezone')
    minutes = int(offset[1:3]) * 60 + int(offset[3:5])
    if offset.startswith(b'-'):
        minutes = -minutes
    return datetime.fromtimestamp(int(epoch), timezone(timedelta(minutes=minutes)))


def score_value(value):
    if type(value) is int and 0 <= value <= 30:
        return value
    if type(value) is float and value.is_integer() and 0 <= value <= 30:
        return int(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal() and int(value) <= 30:
        return int(value)
    raise ValueError('non-integer provider score')


def raw_result(row, receipt, raw, cutoff):
    ref = row['raw_reference']
    mid = row['match_id']
    event_id = mid.removeprefix('espn:')
    league = row['competition']
    url = f'https://site.api.espn.com/apis/site/v2/sports/soccer/{league}/summary?event={event_id}'
    require(mid == f'espn:{event_id}' and event_id.isdecimal(), 'unsupported provider event identity')
    require(ref['source_url'] == row['source_url'] == receipt['source_url'] == url, 'source endpoint mismatch')
    require(receipt['status'] == 'OK' and receipt['raw'] == ref, 'missing matching successful archive request')
    require(re.fullmatch(r'[0-9a-f]{64}', ref['sha256']) and ref['path'] == f"raw/{ref['sha256']}.json.gz",
            'invalid raw reference path')
    require(sha256(raw) == ref['sha256'], 'raw ESPN response checksum mismatch')
    captured = instant(ref['captured_at'])
    kickoff = instant(row['kickoff_at'])
    require(row['score_basis'] == 'regulation_90', 'unapproved score basis')
    require(instant(row['known_at']) == instant(receipt['captured_at']) == captured,
            'archive and request observation timestamps differ')
    require(instant(receipt['started_at']) <= captured <= cutoff and captured >= kickoff + timedelta(minutes=90),
            'invalid observation time for 90-minute final')
    header = json.loads(raw)
    competition_header = header['header']
    require(str(competition_header['id']) == event_id and competition_header['league']['slug'] == league,
            'provider event or competition identity mismatch')
    event, = competition_header['competitions']
    require(str(event['id']) == event_id and instant(event['date']) == kickoff, 'provider event or kickoff mismatch')
    status = event['status']
    require(status['type']['completed'] is True and status['type']['name'] == 'STATUS_FULL_TIME'
            and status.get('period') in (None, 2) and header['format']['regulation']['periods'] == 2,
            'provider did not confirm a regulation final')
    sides = {team['homeAway']: team for team in event['competitors']}
    require(len(event['competitors']) == 2 and set(sides) == {'home', 'away'}, 'ambiguous provider teams')
    periods = {n: {} for n in (1, 2)}
    for side, team in sides.items():
        require(row[side] == f"espn:{team['team']['id']}", f'provider {side} identity mismatch')
        half1, half2 = team['linescores']
        values = [score_value(h.get('value', h.get('displayValue'))) for h in (half1, half2)]
        for period, value in enumerate(values, start=1):
            periods[period][side] = value
        goals = row[f'{side}_goals']
        require(type(goals) is int and goals == sum(values) == score_value(team['score']),
                f'provider {side} half scores differ from normalized result')
    return {
        **{name: row[name] for name in IDENTITY},
        'score_basis': row['score_basis'],
        'home_goals': row['home_goals'],
        'away_goals': row['away_goals'],
        'status': status['type']['name'],
        'source': url,
        'period_scores': [{'period': period, **values} for period, values in periods.items()],
    }


def restore_snapshot(repo, evidence):
    evidence.mkdir(parents=True, exist_ok=True)
    snapshot = evidence / 'snapshot'
    manifest = read_json(Path(__file__).with_name('pinned-input-manifest.json'))
    commit = git(repo, 'rev-parse', DATA_COMMIT + '^{commit}').decode().strip()
    require(commit == manifest['data_commit'] == DATA_COMMIT, 'unexpected pinned data revision')
    cutoff = commit_time(repo, commit)
    require(cutoff == instant(manifest['data_commit_time']), 'unexpected pinned data timestamp')
    tree = {}
    for entry in git(repo, 'ls-tree', '-r', '-z', commit).split(b'\0'):
        if entry:
            metadata, name = entry.split(b'\t', 1)
            kind_and_oid = metadata.decode().split()
            tree[name.decode()] = tuple(kind_and_oid)
    files = manifest['snapshot_file_hashes']
    require(len(files) == 251 and len({item['git_blob'] for item in files.values()}) == 251,
            'the fixed replay needs 251 distinct pinned blob objects')
    core = {p for p in tree if p.startswith('forecasts/') or p in MEMBERS}
    require(core == {p for p in files if not p.startswith('raw/')}, 'fixed archive tree membership changed')
    for name, hashes in sorted(files.items()):
        mode, kind, oid = tree[name]
        require(mode in ('100644', '100755') and kind == 'blob' and oid == hashes['git_blob'],
                f'archive Git blob differs from manifest: {name}')
        raw = git(repo, 'cat-file', 'blob', oid)
        require(sha_git_blob(raw) == oid and sha256(raw) == hashes['file_sha256'],
                f'archive source bytes differ from manifest: {name}')
        target = (snapshot / name).resolve()
        require(target.is_relative_to(snapshot.resolve()), f'archive path escapes its output directory: {name}')
        retain(target, raw)
    return manifest, cutoff


def prepare(repo, evidence):
    """Restore only the 251 pinned blobs and recertify score input from raw provider responses."""
    manifest, cutoff = restore_snapshot(repo, evidence)
    snapshot = evidence / 'snapshot'
    files = manifest['snapshot_file_hashes']

    records = [read_json(p) for p in sorted(snapshot.glob('forecasts/issued-analyses/*/*.json'))]
    first = {r['match_id']: r for r in records if r['evaluation_slot'] == 'FIRST_PREMATCH'}
    lines = read_jsonl(snapshot / 'normalized-results.jsonl')
    cohort_rows = [(n, row) for n, row in enumerate(lines, start=1) if row['match_id'] in first]
    requests = read_jsonl(snapshot / 'requests.jsonl')
    requests_by_ref = {
        canonical_hash(request['raw']): (n, request)
        for n, request in enumerate(requests, start=1) if request['status'] == 'OK' and 'raw' in request
    }
    by_match = defaultdict(list)
    verified_results = []
    verified_raw_paths = set()
    for n, row in cohort_rows:
        ref = row['raw_reference']
        attempt = {'normalized_results_line': n, 'source': ref}
        by_match[row['match_id']].append(attempt)
        try:
            request_num, receipt = requests_by_ref[canonical_hash(ref)]
            attempt['request_line'] = request_num
            require(re.fullmatch(r'raw/[0-9a-f]{64}\.json\.gz', ref['path']) and ref['path'] in files,
                    'raw reference path is outside the pinned input manifest')
            body = (snapshot / ref['path']).read_bytes()
            result = raw_result(row, receipt, gzip.decompress(body), cutoff)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            attempt.update(status='REJECTED_RAW_PROOF', reason=str(exc))
            continue
        verified_raw_paths.add(ref['path'])
        attempt['status'] = 'VERIFIED_RAW_ESPN_REGULATION_FINAL'
        verified_results.append(result)
    require(verified_raw_paths == {name for name in files if name.startswith('raw/')}
            and len(verified_results) == len({row['match_id'] for row in verified_results}) == 74,
            'fixed replay results do not reconcile to the 74 uniquely certified raw finals')

    orphan_summary_ids = set()
    for req in requests:
        if req['status'] != 'OK' or not req.get('raw'):
            continue
        match = re.fullmatch(r'https://site\.api\.espn\.com/apis/site/v2/sports/soccer/[^/]+/summary\?event=(\d+)',
                             req['source_url'])
        if match:
            mid = f'espn:{match[1]}'
            if mid in first and mid not in by_match:
                orphan_summary_ids.add(mid)
    quarantine = defaultdict(set)
    for row in read_jsonl(snapshot / 'quarantine.jsonl'):
        mid = f"espn:{row.get('event_id')}"
        if mid in orphan_summary_ids:
            quarantine[mid].add(row['reason'])

    review_claims = defaultdict(list)
    for p in sorted(snapshot.glob('forecasts/reviews/*.json')):
        for row in read_json(p)['matches']:
            if row.get('settled') is True:
                review_claims[row['match_id']].append(p.name)

    result_index = {
        mid: {
            'normalized_result_proof': by_match[mid],
            'raw_summary_without_normalized_row': mid in orphan_summary_ids,
            'collector_quarantine_reasons': sorted(quarantine[mid]),
            'historical_review_claim_files': review_claims[mid],
        } for mid in sorted(first)
    }
    overview = {
        'data_commit': manifest['data_commit'],
        'data_commit_time': cutoff.isoformat(),
        'raw_result_verification': dict(Counter(x['status'] for a in by_match.values() for x in a)),
        'approved_archive_rows': len(lines),
        'approved_archive_rows_covering_frozen_matches': len(cohort_rows),
        'approved_archive_frozen_matches': len({row['match_id'] for _, row in cohort_rows}),
        'raw_verified_frozen_matches': len({r['match_id'] for r in verified_results}),
        'raw_summary_without_normalized_row': len(orphan_summary_ids),
        'raw_summary_without_normalized_row_with_quarantine': sum(bool(quarantine[mid]) for mid in orphan_summary_ids),
        'historical_review_settled_claim_unique_matches': len(review_claims),
        'historical_review_settled_claims_without_normalized_row': sum(not by_match[mid] for mid in review_claims),
        'result_provenance_by_match': result_index,
        'snapshot_file_hashes': files,
    }
    results_path = evidence / 'results-for-review.json'
    write_json(results_path, verified_results)
    overview['results_for_review_sha256'] = sha256(results_path.read_bytes())
    require(overview['results_for_review_sha256'] == manifest['results_for_review_sha256'],
            'independently certified results differ from the pinned result digest')
    write_json(evidence / 'result-provenance.json', overview)
    return overview
