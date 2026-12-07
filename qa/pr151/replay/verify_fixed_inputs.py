#!/usr/bin/env python3
"""Reconcile the replay snapshot to its pinned Git objects and check original cutoff clocks."""

from collections import Counter
from datetime import timedelta, timezone

from prepare_results import (
    DATA_COMMIT, canonical_hash, commit_time, git, instant, read_json, require, sha256, sha_git_blob,
)


BEIJING = timezone(timedelta(hours=8))


def beijing(stamp):
    return stamp.astimezone(BEIJING).isoformat()


def verify(data_repo, evidence):
    provenance = read_json(evidence / 'result-provenance.json')
    require(provenance['data_commit'] == DATA_COMMIT, 'unexpected data commit')
    archive_clock = commit_time(data_repo, DATA_COMMIT)
    require(archive_clock == instant('2026-12-07T07:38:11+08:00'), 'unexpected archive cutoff')
    require(archive_clock == instant(provenance['data_commit_time']), 'archive provenance cutoff differs from Git')
    require(provenance['raw_result_verification'] == {'VERIFIED_RAW_ESPN_REGULATION_FINAL': 74},
            'verification of archive results changed')
    objects = {}
    for item in git(data_repo, 'ls-tree', '-r', '-z', DATA_COMMIT).split(b'\0'):
        if item:
            metadata, name = item.split(b'\t', 1)
            _, object_type, object_id = metadata.split()
            require(object_type == b'blob', f'non-file Git entry: {name!r}')
            objects[name.decode()] = object_id.decode()

    snapshot = evidence / 'snapshot'
    results = evidence / 'results-for-review.json'
    results_bytes = results.read_bytes()
    require(sha256(results_bytes) == provenance['results_for_review_sha256'], 'score inputs hash differs')
    fixture_clocks = {}
    slots = Counter()
    for relative, hashes in sorted(provenance['snapshot_file_hashes'].items()):
        raw = (snapshot / relative).read_bytes()
        require(sha_git_blob(raw) == hashes['git_blob'] == objects[relative], f'Git object changed: {relative}')
        require(sha256(raw) == hashes['file_sha256'], f'snapshot SHA-256 changed: {relative}')
        if not relative.startswith('forecasts/issued-analyses/') or not relative.endswith('.json'):
            continue
        freeze = read_json(snapshot / relative)
        fixture = freeze['fixture']
        cutoff = instant(fixture['cutoff_at'])
        kickoff = instant(fixture['kickoff_at'])
        saved = instant(freeze['recorded_at'])
        require(cutoff <= saved < kickoff and saved <= archive_clock, f'prematch clock order changed: {relative}')
        require(freeze['freeze_id'] not in fixture_clocks, f'duplicate freeze ID: {relative}')
        fixture_clocks[freeze['freeze_id']] = {
            'match_id': freeze['match_id'],
            'slot': freeze['evaluation_slot'],
            'reused_fixture_cutoff_at': beijing(cutoff),
            'recorded_at': beijing(saved),
            'kickoff_at': beijing(kickoff),
            'record_sha256': freeze['record_sha256'],
            'fixture_sha256': canonical_hash(fixture),
            'archive_path': relative,
            'archive_file_sha256': hashes['file_sha256'],
            'archive_git_blob': hashes['git_blob'],
        }
        slots[freeze['evaluation_slot']] += 1
    paths = {str(path.relative_to(snapshot)) for path in snapshot.rglob('*') if path.is_file()}
    require(paths == provenance['snapshot_file_hashes'].keys(), 'snapshot includes unverified files')
    require(slots == Counter({'FIRST_PREMATCH': 123, 'SEPARATE_REVISION_OR_STAGE': 4}),
            'expected 123 first freezes and 4 revisions')
    finals_captured = [
        instant(p['source']['captured_at'])
        for row in provenance['result_provenance_by_match'].values()
        for p in row['normalized_result_proof'] if p['status'] == 'VERIFIED_RAW_ESPN_REGULATION_FINAL'
    ]
    return {
        'data_commit': DATA_COMMIT,
        'archive_cutoff_at': beijing(archive_clock),
        'snapshot_file_count': len(paths),
        'pinned_git_blob_and_sha256_match_count': len(paths),
        'snapshot_file_hashes_sha256': canonical_hash(provenance['snapshot_file_hashes']),
        'results_for_review_sha256': provenance['results_for_review_sha256'],
        'verified_regulation_finals': len(finals_captured),
        'verified_result_capture_range': [beijing(min(finals_captured)), beijing(max(finals_captured))],
        'prematch_fixture_count': len(fixture_clocks),
        'slots': dict(slots),
        'fixture_cutoff_range': [
            min(row['reused_fixture_cutoff_at'] for row in fixture_clocks.values()),
            max(row['reused_fixture_cutoff_at'] for row in fixture_clocks.values()),
        ],
        'fixture_clocks': fixture_clocks,
    }
