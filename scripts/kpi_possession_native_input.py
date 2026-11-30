"""Observe and verify immutable StatsBomb raw bytes for a prospective fixture."""
from datetime import datetime, timezone
from hashlib import sha1, sha256
import json
from pathlib import Path
import re

from research_program.kpi_possession_identity import bind_events
from scripts import kpi_possession_statsbomb as sb


class NativeArchive:
    def __init__(self, path, lock):
        self.path = Path(path)
        self.pin = lock.get('statsbomb_open_data', {
            'commit': sb.COMMIT, 'tree_fingerprint_sha256': sb.TREE_FINGERPRINT})
        if not re.fullmatch('[0-9a-f]{40}', self.pin['commit']):
            raise ValueError('invalid locked StatsBomb commit')
        tree = json.loads((self.path / 'git-tree.json').read_bytes())
        entries = sorted((r['path'], r['mode'], r['type'], r['sha'], r.get('size')) for r in tree['tree'])
        if (tree.get('truncated') is not False
                or sha256(sb.compact(entries)).hexdigest() != self.pin['tree_fingerprint_sha256']):
            raise ValueError('StatsBomb tree differs from selection lock')
        self.blobs = {path: (blob, size) for path, _, kind, blob, size in entries if kind == 'blob'}
        catalog, self.catalog_proof = self.read('data/competitions.json')
        self.catalog = json.loads(catalog)

    def read(self, path):
        blob, size = self.blobs[path]
        raw = (self.path / path).read_bytes()
        if (len(raw) != size or sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest() != blob):
            raise ValueError(f'corrupt native archive blob {path}')
        proof = {'source_url': f'https://raw.githubusercontent.com/statsbomb/open-data/{self.pin["commit"]}/{path}',
                 'source_git_blob': blob, 'source_bytes': size, 'source_sha256': sha256(raw).hexdigest()}
        return raw, proof

    def for_window(self, prior, cohort, year, schedule):
        audit = {'snapshot': self.pin, 'catalog': self.catalog_proof, 'match_catalogs': [],
                 'reason_by_match': {}, 'verified': {}}
        fixtures = []
        for group in self.catalog:
            cid = group['competition_id']
            if (sb.LEAGUES.get(cid, (None,))[0] != cohort or group['competition_gender'] != 'male'
                    or group['season_name'] != f'{year}/{year+1}'):
                continue
            raw, proof = self.read(f'data/matches/{cid}/{group["season_id"]}.json')
            audit['match_catalogs'].append(proof)
            fixtures.extend(sb.league_season(group, json.loads(raw), proof))
        bound, _ = bind_events(schedule, [f.record for f in fixtures])
        lookup = {f.record['source_match_id']: f for f in fixtures}
        accepted = {}
        for r in prior:
            mid = r['match_id']
            reason = 'NO_NATIVE_SEASON_IN_SNAPSHOT' if not audit['match_catalogs'] else 'NO_UNIQUE_NATIVE_MATCH'
            if mid in bound:
                source_id = bound[mid]['source_match_id']
                fixture = lookup[source_id]
                if tuple(r[f'{s}_goals'] for s in sb.SIDES) != fixture.goals:
                    reason = 'NATIVE_SCORE_CONFLICT'
                elif f'data/events/{source_id}.json' not in self.blobs:
                    reason = 'NATIVE_EVENTS_ABSENT_FROM_SNAPSHOT'
                elif not (self.path / f'data/events/{source_id}.json').is_file():
                    reason = 'NATIVE_EVENTS_NOT_CACHED'
                else:
                    source, _, diagnostics = sb.build_match(self, fixture)
                    if source['paired_usable']:
                        accepted[mid] = source
                        audit['verified'][mid] = {k: source[k] for k in (
                            'source_match_id', 'source_url', 'source_git_blob', 'source_sha256',
                            'metadata_source_sha256', 'event_count')}
                        continue
                    reason = 'NATIVE_EVENTS_UNVERIFIED'
                    audit.setdefault('native_issues', {})[mid] = diagnostics['unavailable_sides']
            audit['reason_by_match'][mid] = reason
        audit['observed_at'] = datetime.now(timezone.utc).isoformat()
        return accepted, audit
