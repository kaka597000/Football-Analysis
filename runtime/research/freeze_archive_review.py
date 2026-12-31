"""Append-only freeze archiver and post-match bucketed review for WCPP-SHARP-KERNEL-1.

Strictly read-only with respect to frozen predictions:
- Archive verifies every SHA-256 freeze record, append-only chain, and freeze_id
  uniqueness under an exclusive cross-process lock, publishing bytes atomically via
  os.link() without ever overwriting. Git commits use ``git commit --only`` scoped
    strictly to the archive targets.
- Review enforces ``formal_kpi_eligible is True`` and authentic bookmaker quote
  timestamps (never allowing ESPN capture-time proxy quotes into formal KPIs),
  displays both full-batch (total_batch) and eligible denominators side-by-side,
  and breaks down performance across in_primary_scope, calibration_domain,
  market_quality_tier, competition, match_alerts, and formal_kpi_eligibility.
"""
import argparse
import copy
from datetime import datetime, timedelta, timezone
import hashlib
from itertools import combinations
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.request
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

try:
    from runtime.quote_contract import (
        check_result_fixture_identity,
        has_proxy_time_metadata,
        quote_audit,
        quote_time_authenticity,
        resolve_fixture_team_identities,
    )
    from runtime.research.analysis_freeze import aware, digest, reject_credentials, verify
    from runtime.research.candidate_context import core_fixture
    from runtime.research.score_distribution_audit import (
        canonical_score as _canonical_score,
        extract_explicit_top3,
        normalize_and_validate_top3,
        resolve_authoritative_primary,
        resolve_authoritative_score_picks,
        resolve_top3_item_references,
        validate_displayed_top3,
    )
    from runtime.research.first_display_evidence import load_display_receipts, resolve_first_display
    from runtime.research.published_freeze_reference import published_model_reference
    from runtime.research.review_evidence_dimensions import qualification_dimensions
    from runtime.research.review_market_diagnostics import market_diagnostics_markdown, review_market_diagnostics
    from runtime.research.score_selectivity import (
        ERROR_CATEGORIES,
        SELECTIVE_SUBTIER_S,
        SELECTIVE_SUBTIER_A,
        SELECTIVE_TIER_POOL,
        classify_score_error,
        resolve_score_selectivity,
        summarize_score_errors,
    )
    from runtime.storage_lock import exclusive_lock
except ModuleNotFoundError:
    from quote_contract import (
        check_result_fixture_identity,
        has_proxy_time_metadata,
        quote_audit,
        quote_time_authenticity,
        resolve_fixture_team_identities,
    )
    from research.analysis_freeze import aware, digest, reject_credentials, verify
    from research.candidate_context import core_fixture
    from research.score_distribution_audit import (
        canonical_score as _canonical_score,
        extract_explicit_top3,
        normalize_and_validate_top3,
        resolve_authoritative_primary,
        resolve_authoritative_score_picks,
        resolve_top3_item_references,
        validate_displayed_top3,
    )
    from research.first_display_evidence import load_display_receipts, resolve_first_display
    from research.published_freeze_reference import published_model_reference
    from research.review_evidence_dimensions import qualification_dimensions
    from research.review_market_diagnostics import market_diagnostics_markdown, review_market_diagnostics
    from research.score_selectivity import (
        ERROR_CATEGORIES,
        SELECTIVE_SUBTIER_S,
        SELECTIVE_SUBTIER_A,
        SELECTIVE_TIER_POOL,
        classify_score_error,
        resolve_score_selectivity,
        summarize_score_errors,
    )
    from storage_lock import exclusive_lock


VERSION = 'WCPP-FREEZE-ARCHIVE-REVIEW-1'
DEFAULT_ISSUED_SUBDIR = 'forecasts/issued-analyses'
DEFAULT_SLATES_SUBDIR = 'forecasts/slates'
DEFAULT_REVIEWS_SUBDIR = 'forecasts/reviews'
DEFAULT_SINGLE_MODEL_TRACK = 'sharp-consensus-kernel'
MANIFEST_DIRS = ('slates', 'batch-manifests')
ARCHIVE_TRAILER = 'WCPP-Archive'
LEGACY_ARCHIVE_TAG = 'archive/pre-single-model-cleanup'
SHANGHAI_TZ = ZoneInfo('Asia/Shanghai')
EPS = 1e-12
STRICT_REGULATION_FT_STATUSES = frozenset({
    'ft',
    'full_time',
    'status_full_time',
    'regular_ft',
    'regulation_ft',
})
AET_PEN_STATUSES = frozenset({
    'aet',
    'ft_aet',
    'final_aet',
    'status_final_aet',
    'extra_time',
    'pen',
    'pens',
    'penalties',
    'ft_pen',
    'ft_pens',
    'final_pen',
    'status_final_pen',
    'pso',
})
GENERIC_FINAL_STATUSES = frozenset({
    'final',
    'completed',
    'finished',
    'ended',
})
DISRUPTED_STATUS_MAP = {
    'postponed': 'POSTPONED',
    'status_postponed': 'POSTPONED',
    'delayed': 'POSTPONED',
    'status_delayed': 'POSTPONED',
    'abandoned': 'ABANDONED',
    'status_abandoned': 'ABANDONED',
    'suspended': 'SUSPENDED',
    'status_suspended': 'SUSPENDED',
    'cancelled': 'CANCELLED',
    'canceled': 'CANCELLED',
    'status_canceled': 'CANCELLED',
    'status_cancelled': 'CANCELLED',
    'awarded': 'AWARDED',
    'forfeited': 'FORFEITED',
    'void': 'VOID',
    'walkover': 'VOID',
    'scheduled': 'NOT_FINISHED',
    'pre': 'NOT_FINISHED',
    'status_scheduled': 'NOT_FINISHED',
    'live': 'NOT_FINISHED',
    'in_progress': 'NOT_FINISHED',
    'halftime': 'NOT_FINISHED',
    'status_in_progress': 'NOT_FINISHED',
    'status_halftime': 'NOT_FINISHED',
}
FINAL_REGULATION_STATUSES = STRICT_REGULATION_FT_STATUSES
REVOKED_STATUSES = frozenset({'REVOKED', 'WITHDRAWN', 'CANCELLED'})
ABSTAIN_MARKERS = frozenset({
    '观望', '弃权', '不推', '不推荐', '放弃', '跳过', '无', '空', '暂不推荐',
    'abstain', 'observe', 'pass', 'none', 'null', 'skip', 'no_bet', 'nobet',
    'no_pick', 'nopick', 'hold', 'wait', 'watch', 'n/a', 'na', '-', '',
})
_WDL_MAP = {
    'home': 'home', 'draw': 'draw', 'away': 'away',
    '主胜': 'home', '平局': 'draw', '客胜': 'away',
}
_TOTAL_DIR_MAP = {
    'over': 'over', 'under': 'under',
    '大': 'over', '小': 'under',
}


def _sync_directory(path):
    if os.name != 'nt':
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _archive_lock_path(target_path):
    lock_dir = Path(tempfile.gettempdir()) / 'wcpp-archive-locks'
    lock_dir.mkdir(parents=True, exist_ok=True)
    key = digest(str(Path(target_path).resolve()))[:24]
    return lock_dir / f'{key}.lock'


def _append_only_write_bytes(path, content, *, expected_freeze_id=None, expected_sha256=None):
    """Exclusively write immutable bytes under a cross-process lock; never overwrite."""
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(_archive_lock_path(path)):
        if path.exists():
            if path.read_bytes() != content:
                raise FileExistsError(f'refusing to overwrite differing immutable file: {path}')
            return False
        if expected_freeze_id is not None:
            for existing_path in sorted(path.parent.glob('[0-9]*.json')):
                existing_rec = verify(json.loads(existing_path.read_text(encoding='utf-8')))
                if (existing_rec.get('freeze_id') == expected_freeze_id
                        and existing_rec.get('record_sha256') != expected_sha256):
                    raise FileExistsError(
                        f'freeze_id hash conflict for {expected_freeze_id}: '
                        f'existing={existing_rec.get("record_sha256")} incoming={expected_sha256}'
                    )
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.archive-')
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temp, path)
            except FileExistsError:
                if path.read_bytes() != content:
                    raise FileExistsError(f'concurrent conflicting immutable write rejected: {path}')
                return False
            _sync_directory(path.parent)
            return True
        finally:
            if os.path.exists(temp):
                os.unlink(temp)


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
    scope_dirs = (p for p in root.iterdir() if p.is_dir() and not p.name.startswith('.') and p.name not in MANIFEST_DIRS)
    for scope_dir in sorted(scope_dirs):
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
    try:
        return subprocess.run(
            ['git', '-C', str(repo), *args],
            capture_output=True,
            text=True,
            encoding='utf-8',
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        if exc.stderr:
            exc.add_note(exc.stderr.strip())
        raise


def _is_committed_cleanly_in_head(data_repo, relpath, has_head):
    """Return True iff relpath is committed in HEAD, matches working tree, and has clean git status."""
    if not has_head:
        return False
    disk_path = Path(data_repo) / relpath
    if not disk_path.is_file():
        return False
    ls_tree = subprocess.run(
        ['git', '-C', str(data_repo), 'ls-tree', '-r', '--name-only', 'HEAD', '--', relpath],
        capture_output=True,
        text=True,
        encoding='utf-8',
    )
    if ls_tree.returncode != 0 or not ls_tree.stdout.strip():
        return False
    diff_head = subprocess.run(
        ['git', '-C', str(data_repo), 'diff', '--quiet', 'HEAD', '--', relpath],
        capture_output=True,
    )
    if diff_head.returncode != 0:
        return False
    st = subprocess.run(
        ['git', '-C', str(data_repo), 'status', '--porcelain', '--untracked-files=all', '--', relpath],
        capture_output=True,
        text=True,
        encoding='utf-8',
    )
    if st.returncode != 0:
        raise subprocess.CalledProcessError(st.returncode, st.args, st.stdout, st.stderr)
    return not st.stdout.strip()


def _ensure_targets_committed(data_repo, target_relpaths, commit_message, archive_key):
    """Ensure every path in target_relpaths is committed in HEAD via git commit --only.

    Handles retry after a prior failed commit even when files already exist on disk
    (idempotent skip), never touches unrelated staged files, and fails closed if any
    target file still fails to appear cleanly in HEAD.
    """
    ordered = list(dict.fromkeys(target_relpaths))
    if not ordered:
        return None
    has_head = subprocess.run(
        ['git', '-C', str(data_repo), 'rev-parse', '--verify', 'HEAD'],
        capture_output=True,
    ).returncode == 0
    dirty = [rel for rel in ordered if not _is_committed_cleanly_in_head(data_repo, rel, has_head)]
    commit_sha = None
    if dirty:
        _git(data_repo, 'add', '--', *dirty)
        _git(data_repo, 'commit', '--only', '-m', commit_message, '-m', f'{ARCHIVE_TRAILER}: {archive_key}', '--', *dirty)
        commit_sha = _git(data_repo, 'rev-parse', 'HEAD').stdout.strip()
        has_head = True
    still_dirty = [rel for rel in ordered if not _is_committed_cleanly_in_head(data_repo, rel, has_head)]
    if still_dirty:
        raise RuntimeError(
            f'git --commit did not leave target file(s) cleanly committed in HEAD: {", ".join(still_dirty)}'
        )
    return commit_sha


def _commit_and_push_archive(data_repo, paths, commit_message, *, push):
    """Commit only archive paths and push only this operation, including its exact retry."""
    archive_key = digest({p: hashlib.sha256((data_repo / p).read_bytes()).hexdigest() for p in sorted(set(paths))})
    commit_sha = _ensure_targets_committed(data_repo, paths, commit_message, archive_key)
    if not push:
        return commit_sha

    remote_ref = _git(data_repo, 'symbolic-ref', 'HEAD').stdout.strip()
    branch = remote_ref.removeprefix('refs/heads/')
    fetch_url = _git(data_repo, 'remote', 'get-url', 'origin').stdout.strip()
    push_urls = _git(data_repo, 'remote', 'get-url', '--push', '--all', 'origin').stdout.splitlines()
    if push_urls != [fetch_url]:
        raise RuntimeError('automatic archive push refused: origin must push only to the verified upstream')
    upstream = _git(data_repo, 'ls-remote', '--refs', 'origin', remote_ref).stdout.split()
    if len(upstream) != 2 or upstream[1] != remote_ref:
        raise RuntimeError(f'automatic archive push requires existing origin/{branch}')
    remote_sha = upstream[0]
    head = _git(data_repo, 'rev-parse', 'HEAD').stdout.strip()
    if head == remote_sha:
        return commit_sha

    # One direct child is the only fast-forward that can contain just this operation.
    parents = _git(data_repo, 'rev-list', '--parents', '-n', '1', head).stdout.split()
    trailer = _git(data_repo, 'show', '-s', f'--format=%(trailers:key={ARCHIVE_TRAILER},valueonly)', head).stdout.strip()
    changed = _git(data_repo, 'diff-tree', '--no-commit-id', '--name-only', '-r', '-z', head).stdout
    changed_paths = set(changed.rstrip('\0').split('\0')) if changed else set()
    if parents != [head, remote_sha] or trailer != archive_key or not changed_paths or not changed_paths <= set(paths):
        raise RuntimeError(f'automatic archive push refused: origin/{branch}..HEAD must contain only this archive commit; '
                           'check for unrelated local commits or a diverged upstream')
    _git(data_repo, 'push', '--no-follow-tags', 'origin', f'{head}:{remote_ref}')
    return commit_sha


def _verify_archive_references(incoming, dest_root):
    referenced = [i['record'] for i in incoming if i['record']['stage'] == 'prematch'
                  and i['record']['track'] in ('comprehensive', 'top3-selection')]
    if not referenced:
        return
    existing = iter_freeze_records(dest_root) if dest_root.is_dir() else []
    index = {i['record']['record_sha256']: i['record'] for i in [*existing, *incoming]}
    for record in referenced:
        payload = record['payload']
        if record['track'] == 'top3-selection':
            picks = payload.get('top3') or []
        else:
            picks = [{'match_id': record['match_id'],
                      'comprehensive_reference': {'sha256': record['record_sha256'], 'freeze_id': record['freeze_id']}}]
        for pick in picks:
            cutoff = aware(record['fixture']['cutoff_at']) if record['track'] == 'top3-selection' else None
            resolve_top3_item_references(pick, cutoff=cutoff, verify_record=verify,
                                         reference_index=index, require_archived=True)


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

    # Reject duplicate freeze_id with conflicting hashes within the incoming batch itself.
    seen_freeze_ids = {}
    for item in verified:
        fid = item['record'].get('freeze_id')
        sha = item['record'].get('record_sha256')
        if fid in seen_freeze_ids and seen_freeze_ids[fid] != sha:
            raise FileExistsError(f'conflicting hashes for freeze_id {fid} in source batch')
        seen_freeze_ids[fid] = sha

    dest_root = data_repo / dest_subdir
    copied = []
    skipped = []
    target_relpaths = []
    slate_rel = None
    commit_sha = None
    pushed = False

    with exclusive_lock(_archive_lock_path(data_repo)):
        _verify_archive_references(verified, dest_root)
        for item in verified:
            rel = Path(dest_subdir) / item['scope_hash'] / item['filename']
            target = data_repo / rel
            rel_posix = rel.as_posix()
            target_relpaths.append(rel_posix)
            wrote = _append_only_write_bytes(
                target,
                item['raw_bytes'],
                expected_freeze_id=item['record'].get('freeze_id'),
                expected_sha256=item['record'].get('record_sha256'),
            )
            if wrote:
                copied.append(rel_posix)
            else:
                skipped.append(rel_posix)

        if slate_summary_path is not None:
            slate_src = Path(slate_summary_path)
            slate_raw = slate_src.read_bytes()
            slate_obj = json.loads(slate_raw.decode('utf-8'))
            reject_credentials(slate_obj)
            resolved_id = slate_id or slate_src.stem
            if '/' in resolved_id or '\\' in resolved_id or '..' in resolved_id:
                raise ValueError(f'invalid slate_id: {resolved_id}')
            slate_rel = (Path(DEFAULT_SLATES_SUBDIR) / f'{resolved_id}.json').as_posix()
            target_relpaths.append(slate_rel)
            _append_only_write_bytes(data_repo / slate_rel, slate_raw)

        if commit or push:
            msg = commit_message or (
                f'Archive {len(verified)} verified WCPP freeze record(s)'
                + (f' and slate {slate_id or Path(slate_summary_path).stem}' if slate_rel else '')
            )
            commit_sha = _commit_and_push_archive(data_repo, target_relpaths, msg, push=push)
            pushed = push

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


class CertifiedResultMap(dict):
    """Dict of settleable certified regulation-90 results plus non-settleable match diagnostics."""

    def __init__(self, *args, non_settleable=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.non_settleable = dict(non_settleable or {})
        self._sources = {mid: [entry] for mid, entry in (*self.items(), *self.non_settleable.items())}

    def merge(self, other):
        """Merge another result map/dict, converting conflicting match_ids to CONFLICTING_RESULTS."""
        if isinstance(other, CertifiedResultMap):
            for mid, sources in other._sources.items():
                for source in sources:
                    self._merge_one(mid, source)
        elif isinstance(other, dict):
            for mid, val in other.items():
                if isinstance(val, dict):
                    item = dict(val)
                    item.setdefault('match_id', mid)
                    self._merge_one(mid, certify_result(item))
        return self

    def _merge_one(self, mid, cert):
        sources = self._sources.setdefault(mid, [])
        if cert in sources:
            return
        sources.append(cert)
        combined = _combine_result_sources(mid, sources)
        if combined['settleable']:
            self.non_settleable.pop(mid, None)
            self[mid] = combined
        else:
            self.pop(mid, None)
            self.non_settleable[mid] = combined

    def certify_for_fixture(self, mid, fixture):
        sources = self._sources.get(mid)
        if not sources:
            return None
        checked = [certify_result(source, expected_fixture=fixture) for source in sources]
        return _combine_result_sources(mid, checked, fixture=fixture)


def _certified_result_signature(res):
    return (
        res.get('match_id'),
        res.get('home_goals'),
        res.get('away_goals'),
        res.get('score_basis'),
    )


def _combine_result_sources(mid, sources, *, fixture=None):
    if len(sources) == 1:
        return sources[0]
    ordered = sorted(sources, key=lambda row: json.dumps(row, sort_keys=True, ensure_ascii=False, default=str))
    seed = ordered[0]
    reasons = {reason for row in ordered for reason in row.get('reasons') or []}
    if not any(row['settleable'] for row in ordered):
        if len({row['certification_status'] for row in ordered}) == 1:
            return dict(seed, reasons=sorted(reasons))
    elif all(row['settleable'] for row in ordered):
        for left, right in combinations(ordered, 2):
            expected = right if fixture is None else dict(right, cutoff_at=fixture.get('cutoff_at'))
            if fixture is not None and not (right.get('competition') or right.get('cohort')):
                expected['competition'] = fixture.get('competition') or fixture.get('cohort')
            reasons.update(check_result_fixture_identity(left, expected))
        if not reasons and len({_certified_result_signature(row) for row in ordered}) == 1:
            for incoming in ordered[1:]:
                seed = _merge_consistent_certified_results(seed, incoming)
            return seed
    return {
        'match_id': mid,
        'settleable': False,
        'certification_status': 'CONFLICTING_RESULTS',
        'reasons': ['CONFLICTING_MATCH_RESULTS', *sorted(reasons - {'CONFLICTING_MATCH_RESULTS'})],
        'source': seed.get('source'),
        'status': seed.get('status'),
        'score_basis': None,
        'regulation_90_evidence': None,
    }


RESULT_IDENTITY_FIELDS = ('competition', 'cohort', 'stage', 'kickoff_at', 'group', 'group_id', 'competition_group',
                          'home', 'home_name', 'home_team', 'home_id', 'home_team_id',
                          'away', 'away_name', 'away_team', 'away_id', 'away_team_id', 'shootout_score')


def _merge_consistent_certified_results(existing, incoming):
    """Merge two agreeing regulation-90 certified results without falsely flagging conflict."""
    if existing == incoming:
        return existing
    merged = copy.deepcopy(existing)
    # Preserve identity fields present on either source.
    for key in RESULT_IDENTITY_FIELDS:
        if merged.get(key) is None and incoming.get(key) is not None:
            merged[key] = copy.deepcopy(incoming[key])
    # Preserve corroborating evidence when certification method or source differs.
    inc_ev = incoming.get('regulation_90_evidence')
    ex_ev = merged.get('regulation_90_evidence')
    if isinstance(ex_ev, dict) and isinstance(inc_ev, dict):
        inc_core = {k: v for k, v in inc_ev.items() if k != 'corroborating_evidence'}
        ex_core = {k: v for k, v in ex_ev.items() if k != 'corroborating_evidence'}
        if inc_core != ex_core:
            corroborating = list(ex_ev.get('corroborating_evidence') or [])
            if inc_core not in corroborating:
                corroborating.append(copy.deepcopy(inc_core))
            ex_ev['corroborating_evidence'] = corroborating
    return merged


def _extract_result_identity_fields(entry):
    """Keep contradictory claims visible so a second certification can check them again."""
    identity = {key: copy.deepcopy(entry[key]) for key in RESULT_IDENTITY_FIELDS if entry.get(key) is not None}
    sides = resolve_fixture_team_identities(entry)
    conflicts = ['RESULT_INTERNAL_IDENTITY_CONFLICT'] if any(side['identity_conflict'] for side in sides.values()) else []
    for side, claims in sides.items():
        if claims['name'] is not None:
            identity.setdefault(side, claims['name'])
    return identity, conflicts


def _preserve_raw_evidence_fields(target, entry, *, include_raw_score=False):
    """Retain raw score/period/event proof fields so re-certification is deterministic without shortcuts."""
    for key in ('final_score', 'period_scores', 'linescores', 'half_scores',
                'scoring_events', 'goal_events', 'keyEvents', 'summary_url'):
        if entry.get(key) is not None and key not in target:
            target[key] = copy.deepcopy(entry[key])
    if include_raw_score:
        for raw_key, src_keys in (
            ('raw_home_goals', ('home_goals', 'raw_home_goals')),
            ('raw_away_goals', ('away_goals', 'raw_away_goals')),
            ('raw_score', ('score', 'ft_score', 'raw_score')),
        ):
            for sk in src_keys:
                if entry.get(sk) is not None and raw_key not in target:
                    target[raw_key] = entry[sk]
                    break


def _parse_int_score_pair(entry):
    for home, away in (('home_goals', 'away_goals'), ('raw_home_goals', 'raw_away_goals')):
        hg, ag = entry.get(home), entry.get(away)
        if type(hg) is int and type(ag) is int and hg >= 0 and ag >= 0:
            return hg, ag
    for key in ('score', 'ft_score', 'raw_score'):
        score = entry.get(key)
        if isinstance(score, str) and '-' in score:
            home, away = (part.strip() for part in score.split('-', 1))
            if home.isdecimal() and away.isdecimal():
                return int(home), int(away)
    return None, None


def _has_valid_result_source(entry):
    src = entry.get('source')
    if isinstance(src, str) and src.strip():
        return True
    if isinstance(src, dict) and any(isinstance(src.get(k), str) and src[k].strip() for k in ('url', 'provider', 'name')):
        return True
    return False


def _extract_reg90_from_periods(raw_periods, *, final_hg=None, final_ag=None):
    if isinstance(raw_periods, dict):
        p1 = raw_periods.get('p1') or raw_periods.get('1') or raw_periods.get('first_half') or raw_periods.get('h1')
        p2 = raw_periods.get('p2') or raw_periods.get('2') or raw_periods.get('second_half') or raw_periods.get('h2')
        if isinstance(p1, dict) and isinstance(p2, dict):
            h1, a1 = p1.get('home'), p1.get('away')
            h2, a2 = p2.get('home'), p2.get('away')
            if all(type(x) is int and x >= 0 for x in (h1, a1, h2, a2)):
                reg_h, reg_a = h1 + h2, a1 + a2
                et_h = et_a = 0
                has_et = False
                for k in ('et', 'et1', 'et2', 'p3', 'p4', '3', '4', 'extra_time'):
                    ev = raw_periods.get(k)
                    if isinstance(ev, dict) and type(ev.get('home')) is int and type(ev.get('away')) is int:
                        et_h += ev['home']
                        et_a += ev['away']
                        has_et = True
                if final_hg is not None and final_ag is not None:
                    if reg_h > final_hg or reg_a > final_ag:
                        return None, None, None
                    if has_et and (reg_h + et_h != final_hg or reg_a + et_a != final_ag):
                        return None, None, None
                return reg_h, reg_a, {
                    'method': 'period_scores',
                    'regulation_90_score': f'{reg_h}-{reg_a}',
                    'periods_used': [1, 2],
                    'extra_time_goals': f'{et_h}-{et_a}' if has_et else None,
                    'final_score': f'{final_hg}-{final_ag}' if (final_hg is not None and final_ag is not None) else None,
                }
    elif isinstance(raw_periods, list) and raw_periods:
        by_p = {}
        for row in raw_periods:
            if not isinstance(row, dict):
                continue
            pnum = row.get('period')
            h = row.get('home')
            a = row.get('away')
            if type(pnum) is int and type(h) is int and type(a) is int and h >= 0 and a >= 0:
                by_p[pnum] = (h, a)
        if 1 in by_p and 2 in by_p:
            reg_h = by_p[1][0] + by_p[2][0]
            reg_a = by_p[1][1] + by_p[2][1]
            et_h = sum(v[0] for k, v in by_p.items() if k in (3, 4))
            et_a = sum(v[1] for k, v in by_p.items() if k in (3, 4))
            has_et = any(k in by_p for k in (3, 4))
            if final_hg is not None and final_ag is not None:
                if reg_h > final_hg or reg_a > final_ag:
                    return None, None, None
                if has_et and (reg_h + et_h != final_hg or reg_a + et_a != final_ag):
                    return None, None, None
            return reg_h, reg_a, {
                'method': 'period_scores',
                'regulation_90_score': f'{reg_h}-{reg_a}',
                'periods_used': [1, 2],
                'extra_time_goals': f'{et_h}-{et_a}' if has_et else None,
                'final_score': f'{final_hg}-{final_ag}' if (final_hg is not None and final_ag is not None) else None,
            }
    return None, None, None


def _extract_reg90_from_scoring_events(entry, raw_events, *, final_hg=None, final_ag=None):
    # Without an explicit non-shootout final score to reconcile against, an event list
    # (especially shootout-only period 5 events) can NEVER certify a 90-minute score.
    if not isinstance(raw_events, list) or final_hg is None or final_ag is None:
        return None, None, None
    home_tid = str(entry.get('home_team_id', '')).strip()
    away_tid = str(entry.get('away_team_id', '')).strip()
    reg_h = reg_a = et_h = et_a = 0
    reg_count = et_count = 0
    for ev in raw_events:
        if not isinstance(ev, dict):
            return None, None, None
        if 'scoringPlay' in ev and ev.get('scoringPlay') is not True:
            continue
        p_raw = ev.get('period')
        pnum = p_raw.get('number') if isinstance(p_raw, dict) else p_raw
        if type(pnum) is not int or pnum < 1:
            return None, None, None
        if pnum >= 5:
            continue
        side = ev.get('side')
        if side not in ('home', 'away'):
            ev_tid = str((ev.get('team') or {}).get('id') if isinstance(ev.get('team'), dict) else ev.get('team_id', '')).strip()
            if ev_tid and ev_tid == home_tid:
                side = 'home'
            elif ev_tid and ev_tid == away_tid:
                side = 'away'
            else:
                return None, None, None
        if pnum in (1, 2):
            reg_count += 1
            if side == 'home':
                reg_h += 1
            else:
                reg_a += 1
        elif pnum in (3, 4):
            et_count += 1
            if side == 'home':
                et_h += 1
            else:
                et_a += 1
    if reg_h + et_h != final_hg or reg_a + et_a != final_ag:
        return None, None, None
    method = 'scoring_events'
    evidence = {
        'method': method,
        'regulation_90_score': f'{reg_h}-{reg_a}',
        'regulation_goal_events': reg_count,
        'extra_time_goal_events': et_count,
        'extra_time_goals': f'{et_h}-{et_a}',
        'final_score': f'{final_hg}-{final_ag}',
    }
    if entry.get('summary_url') and entry.get('summary_url') == entry.get('source'):
        evidence['method'] = 'espn_summary_events'
        evidence['summary_url'] = entry['summary_url']
    return reg_h, reg_a, evidence


def _extract_reg90_from_evidence(entry, *, final_hg=None, final_ag=None):
    """Independently verify or extract 90-minute score strictly from raw period or scoring-event proof.

    NEVER trusts caller-supplied ``regulation_90_evidence`` as standalone proof; instead checks
    raw period breakdowns and scoring events directly and flags any contradiction.
    """
    raw_periods = entry.get('period_scores') or entry.get('linescores') or entry.get('half_scores')
    p_h, p_a, p_ev = _extract_reg90_from_periods(raw_periods, final_hg=final_hg, final_ag=final_ag)

    raw_events = entry.get('scoring_events')
    if raw_events is None:
        raw_events = entry.get('goal_events')
    if raw_events is None:
        raw_events = entry.get('keyEvents')
    e_h, e_a, e_ev = _extract_reg90_from_scoring_events(entry, raw_events, final_hg=final_hg, final_ag=final_ag)

    if p_ev is not None and e_ev is not None and (p_h != e_h or p_a != e_a):
        return None, None, {'conflict': True, 'reason': 'CONFLICTING_REGULATION_90_EVIDENCE'}
    if p_ev is not None:
        return p_h, p_a, p_ev
    if e_ev is not None:
        return e_h, e_a, e_ev
    return None, None, None


def _external_evidence_conflicts(entry, verified_h, verified_a):
    """Return True if a caller-supplied regulation_90_evidence summary contradicts the verified 90m score."""
    existing_ev = entry.get('regulation_90_evidence')
    if not isinstance(existing_ev, dict):
        return False
    claimed = existing_ev.get('regulation_90_score')
    if claimed is None:
        return False
    expected = f'{verified_h}-{verified_a}'
    if not isinstance(claimed, str) or claimed.strip() != expected:
        return True
    return False


def _final_score_for_reg90_extraction(entry, basis):
    final_hg, final_ag = _parse_int_score_pair({'score': entry.get('final_score')})
    if final_hg is not None and final_ag is not None:
        return final_hg, final_ag
    # A regulation-90 claim describes score/home_goals/away_goals, including our own
    # certified output. Independent period/event evidence is still required below.
    if basis == 'regulation_90':
        return None, None
    return _parse_int_score_pair(entry)


def _reported_reg90_conflicts(entry, basis, verified_h, verified_a):
    if _external_evidence_conflicts(entry, verified_h, verified_a):
        return True
    if basis != 'regulation_90':
        return False
    reported = _parse_int_score_pair(entry)
    return reported != (None, None) and reported != (verified_h, verified_a)


def certify_result(entry, *, expected_fixture=None):
    """Unified 90-minute regulation-time result certification shared by all result & review entrypoints.

    Never silently defaults missing/blank score_basis to regulation_90, never invents a source,
    never trusts caller-supplied regulation_90_evidence summaries over raw period/event proof,
    preserves full identity and raw proof fields for deterministic re-certification, and
    classifies disrupted/generic/insufficient/conflicting results explicitly.
    """
    if not isinstance(entry, dict):
        return {
            'match_id': None,
            'settleable': False,
            'certification_status': 'INVALID_RESULT_OBJECT',
            'reasons': ['INVALID_RESULT_OBJECT'],
            'source': None,
            'status': None,
            'score_basis': None,
            'regulation_90_evidence': None,
        }
    match_id = entry.get('match_id')
    if not isinstance(match_id, str) or not match_id.strip():
        return {
            'match_id': None,
            'settleable': False,
            'certification_status': 'MISSING_MATCH_ID',
            'reasons': ['MISSING_MATCH_ID'],
            'source': entry.get('source'),
            'status': entry.get('status'),
            'score_basis': entry.get('score_basis'),
            'regulation_90_evidence': None,
        }

    identity_fields, internal_id_conflicts = _extract_result_identity_fields(entry)

    def _non_settleable(cert_status, reasons, *, status_val=None, basis_val=None):
        out = {
            'match_id': match_id,
            'settleable': False,
            'certification_status': cert_status,
            'reasons': list(dict.fromkeys(reasons)),
            'source': entry.get('source'),
            'status': entry.get('status') if status_val is None else status_val,
            'score_basis': entry.get('score_basis') if basis_val is None else basis_val,
            'regulation_90_evidence': None,
        }
        if entry.get('original_status') is not None:
            out['original_status'] = entry['original_status']
        out.update(identity_fields)
        _preserve_raw_evidence_fields(out, entry, include_raw_score=True)
        return out

    if entry.get('certification_status') == 'CONFLICTING_RESULTS':
        return _non_settleable(
            'CONFLICTING_RESULTS',
            list(entry.get('reasons') or ['CONFLICTING_MATCH_RESULTS']),
            basis_val=None,
        )

    if internal_id_conflicts:
        return _non_settleable('RESULT_FIXTURE_IDENTITY_MISMATCH', internal_id_conflicts)

    if expected_fixture is not None:
        normalized_for_id = dict(entry)
        normalized_for_id.update(identity_fields)
        id_reasons = check_result_fixture_identity(normalized_for_id, expected_fixture)
        if id_reasons:
            return _non_settleable('RESULT_FIXTURE_IDENTITY_MISMATCH', id_reasons)

    raw_status = entry.get('status')
    orig_status = entry.get('original_status') or raw_status
    status_norm = str(raw_status).strip().casefold() if isinstance(raw_status, str) and raw_status.strip() else ''
    orig_norm = str(orig_status).strip().casefold() if isinstance(orig_status, str) and orig_status.strip() else ''
    raw_basis = entry.get('score_basis')
    basis_norm = str(raw_basis).strip().casefold() if isinstance(raw_basis, str) and raw_basis.strip() else ''
    has_source = _has_valid_result_source(entry)

    # Disrupted / non-completed match statuses are explicitly classified and never scored as normal W/L.
    if status_norm in DISRUPTED_STATUS_MAP:
        cls = DISRUPTED_STATUS_MAP[status_norm]
        return _non_settleable(cls, [f'MATCH_{cls}'])

    missing_reasons = []
    if not status_norm:
        missing_reasons.append('MISSING_COMPLETION_STATUS')
    if not has_source:
        missing_reasons.append('MISSING_RESULT_SOURCE')

    # Case A: Extra-time / Penalty shootout result (always re-verified from raw period/event proof)
    is_aet_pen = status_norm in AET_PEN_STATUSES or orig_norm in AET_PEN_STATUSES
    if is_aet_pen:
        final_hg, final_ag = _final_score_for_reg90_extraction(entry, basis_norm)
        reg_h, reg_a, evidence = _extract_reg90_from_evidence(entry, final_hg=final_hg, final_ag=final_ag)
        if isinstance(evidence, dict) and evidence.get('conflict'):
            return _non_settleable('CONFLICTING_RESULTS', [evidence['reason']], basis_val=None)
        if reg_h is None or reg_a is None or evidence is None:
            return _non_settleable('AET_OR_PEN_MISSING_REG90_PROOF', ['AET_OR_PEN_MISSING_REG90_PROOF', *missing_reasons])
        if _reported_reg90_conflicts(entry, basis_norm, reg_h, reg_a):
            return _non_settleable('CONFLICTING_RESULTS', ['CONFLICTING_REGULATION_90_EVIDENCE'], basis_val=None)
        if missing_reasons:
            return _non_settleable('INSUFFICIENT_RESULT_EVIDENCE', missing_reasons)
        wdl = 'home' if reg_h > reg_a else ('away' if reg_h < reg_a else 'draw')
        certified = {
            'match_id': match_id,
            'settleable': True,
            'certification_status': 'CERTIFIED_REGULATION_90_EXTRACTED',
            'reasons': [],
            'home_goals': reg_h,
            'away_goals': reg_a,
            'score': f'{reg_h}-{reg_a}',
            'total_goals': reg_h + reg_a,
            'margin': abs(reg_h - reg_a),
            'wdl': wdl,
            'score_basis': 'regulation_90',
            'status': raw_status,
            'original_status': orig_status,
            'source': entry.get('source'),
            'regulation_90_evidence': evidence,
        }
        if final_hg is not None and final_ag is not None:
            certified['final_score'] = f'{final_hg}-{final_ag}'
        certified.update(identity_fields)
        _preserve_raw_evidence_fields(certified, entry, include_raw_score=False)
        return certified

    # Case B: Generic final status (e.g. 'final'/'completed') cannot prove 90-minute regular time alone
    if status_norm in GENERIC_FINAL_STATUSES:
        final_hg, final_ag = _final_score_for_reg90_extraction(entry, basis_norm)
        reg_h, reg_a, evidence = _extract_reg90_from_evidence(entry, final_hg=final_hg, final_ag=final_ag)
        if isinstance(evidence, dict) and evidence.get('conflict'):
            return _non_settleable('CONFLICTING_RESULTS', [evidence['reason']], basis_val=None)
        if reg_h is not None and reg_a is not None and evidence is not None and evidence.get('method') != 'regulation_ft':
            if _reported_reg90_conflicts(entry, basis_norm, reg_h, reg_a):
                return _non_settleable('CONFLICTING_RESULTS', ['CONFLICTING_REGULATION_90_EVIDENCE'], basis_val=None)
            if missing_reasons:
                return _non_settleable('INSUFFICIENT_RESULT_EVIDENCE', missing_reasons)
            wdl = 'home' if reg_h > reg_a else ('away' if reg_h < reg_a else 'draw')
            certified = {
                'match_id': match_id,
                'settleable': True,
                'certification_status': 'CERTIFIED_REGULATION_90_EXTRACTED',
                'reasons': [],
                'home_goals': reg_h,
                'away_goals': reg_a,
                'score': f'{reg_h}-{reg_a}',
                'total_goals': reg_h + reg_a,
                'margin': abs(reg_h - reg_a),
                'wdl': wdl,
                'score_basis': 'regulation_90',
                'status': raw_status,
                'original_status': orig_status,
                'source': entry.get('source'),
                'regulation_90_evidence': evidence,
            }
            if final_hg is not None and final_ag is not None:
                certified['final_score'] = f'{final_hg}-{final_ag}'
            certified.update(identity_fields)
            _preserve_raw_evidence_fields(certified, entry, include_raw_score=False)
            return certified
        reasons = ['UNVERIFIED_GENERIC_FINAL_SCORE']
        if not basis_norm:
            reasons.append('MISSING_SCORE_BASIS')
        elif basis_norm != 'regulation_90':
            reasons.append('NON_REGULATION_SCORE_BASIS')
        reasons.extend(missing_reasons)
        return _non_settleable('UNVERIFIED_GENERIC_FINAL_SCORE', reasons)

    # Case C: Non-regulation score_basis explicitly supplied (e.g. extra_time_120, including_extra_time)
    if basis_norm and basis_norm != 'regulation_90':
        return _non_settleable('UNVERIFIED_GENERIC_FINAL_SCORE', ['NON_REGULATION_SCORE_BASIS', *missing_reasons])

    if not basis_norm:
        missing_reasons.append('MISSING_SCORE_BASIS')

    # Case D: Strict regular-time FT status required
    if status_norm and status_norm not in STRICT_REGULATION_FT_STATUSES:
        return _non_settleable('UNRECOGNIZED_RESULT_STATUS', ['UNRECOGNIZED_RESULT_STATUS', *missing_reasons])

    hg, ag = _parse_int_score_pair(entry)
    if hg is None or ag is None:
        missing_reasons.append('MISSING_OR_INVALID_SCORE')

    if missing_reasons:
        return _non_settleable('INSUFFICIENT_RESULT_EVIDENCE', missing_reasons)

    # If raw period/event proof is also attached to an FT result, it must not contradict the FT score.
    ev_h, ev_a, ev_proof = _extract_reg90_from_evidence(entry, final_hg=hg, final_ag=ag)
    if isinstance(ev_proof, dict) and ev_proof.get('conflict'):
        return _non_settleable('CONFLICTING_RESULTS', [ev_proof['reason']], basis_val=None)
    if ev_proof is not None and (ev_h != hg or ev_a != ag):
        return _non_settleable('CONFLICTING_RESULTS', ['CONFLICTING_REGULATION_90_EVIDENCE'], basis_val=None)
    if _external_evidence_conflicts(entry, hg, ag):
        return _non_settleable('CONFLICTING_RESULTS', ['CONFLICTING_REGULATION_90_EVIDENCE'], basis_val=None)

    wdl = 'home' if hg > ag else ('away' if hg < ag else 'draw')
    reg_evidence = {
        'method': 'regulation_ft',
        'regulation_90_score': f'{hg}-{ag}',
        'status': raw_status,
        'source': entry.get('source'),
    }
    certified = {
        'match_id': match_id,
        'settleable': True,
        'certification_status': 'CERTIFIED_REGULATION_90',
        'reasons': [],
        'home_goals': hg,
        'away_goals': ag,
        'score': f'{hg}-{ag}',
        'total_goals': hg + ag,
        'margin': abs(hg - ag),
        'wdl': wdl,
        'score_basis': 'regulation_90',
        'status': raw_status,
        'original_status': orig_status,
        'source': entry.get('source'),
        'regulation_90_evidence': reg_evidence,
    }
    certified.update(identity_fields)
    _preserve_raw_evidence_fields(certified, entry, include_raw_score=False)
    return certified


def normalize_result(entry, *, expected_fixture=None):
    """Validate and certify a regulation-90 result; return certified dict if settleable else None."""
    certified = certify_result(entry, expected_fixture=expected_fixture)
    return certified if certified.get('settleable') else None


def collect_certified_results(entries):
    """Certify a sequence of result dicts into a CertifiedResultMap, flagging conflicting match_ids."""
    result_map = CertifiedResultMap()
    for entry in entries:
        cert = certify_result(entry)
        mid = cert.get('match_id')
        if not mid:
            continue
        result_map._merge_one(mid, cert)
    return result_map


def load_results(path):
    """Load and certify regulation-90 results from a JSON or JSONL file."""
    path = Path(path)
    text = path.read_text(encoding='utf-8').strip()
    if not text:
        return CertifiedResultMap()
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
    return collect_certified_results(entries)


def _fetch_espn_summary_reg90(comp, event_id, *, timeout=15):
    """Fetch ESPN summary keyEvents to extract certified 90-minute score for AET/PEN cup matches."""
    summary_url = f'https://site.api.espn.com/apis/site/v2/sports/soccer/{comp}/summary?event={event_id}'
    req = urllib.request.Request(summary_url, headers={'User-Agent': 'WCPP-Review/1.0'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode('utf-8'))
    header = data.get('header') or {}
    comps = header.get('competitions') or []
    comp_obj = comps[0] if comps else {}
    status_name = ((comp_obj.get('status') or {}).get('type') or {}).get('name')
    competitors = comp_obj.get('competitors') or []
    home_c = next((c for c in competitors if c.get('homeAway') == 'home'), {})
    away_c = next((c for c in competitors if c.get('homeAway') == 'away'), {})
    home_id = str((home_c.get('team') or {}).get('id') or home_c.get('id') or '').strip()
    away_id = str((away_c.get('team') or {}).get('id') or away_c.get('id') or '').strip()
    home_name = (home_c.get('team') or {}).get('displayName')
    away_name = (away_c.get('team') or {}).get('displayName')
    final_h = int(home_c['score']) if str(home_c.get('score', '')).isdigit() else None
    final_a = int(away_c['score']) if str(away_c.get('score', '')).isdigit() else None
    shootout_h = home_c.get('shootoutScore')
    shootout_a = away_c.get('shootoutScore')
    key_events = data.get('keyEvents')
    if not isinstance(key_events, list):
        return None
    entry = {
        'match_id': f'espn:{event_id}',
        'competition': comp,
        'home': home_name,
        'away': away_name,
        'home_team_id': home_id,
        'away_team_id': away_id,
        'kickoff_at': comp_obj.get('date'),
        'home_goals': final_h,
        'away_goals': final_a,
        'status': status_name,
        'source': summary_url,
        'summary_url': summary_url,
        'keyEvents': key_events,
    }
    if shootout_h is not None or shootout_a is not None:
        entry['shootout_score'] = f'{shootout_h}-{shootout_a}'
    return certify_result(entry)


def fetch_espn_results(records, *, timeout=15):
    """Fetch official ESPN 90-minute results (including AET/PEN verified via summary keyEvents)."""
    queries = set()
    wanted_ids = set()
    comp_by_mid = {}
    for item in records:
        rec = item['record'] if isinstance(item, dict) and 'record' in item else item
        if not isinstance(rec, dict):
            continue
        if rec.get('display_contract_error') and (rec.get('payload') or {}).get('status') != 'AVAILABLE':
            continue
        mid = rec.get('match_id', '')
        if not isinstance(mid, str) or not mid.startswith('espn:'):
            continue
        fixture = rec.get('fixture') or {}
        comp = fixture.get('competition') or (rec.get('payload') or {}).get('competition')
        kickoff = fixture.get('kickoff_at')
        if not comp or not kickoff:
            continue
        wanted_ids.add(mid)
        comp_by_mid[mid] = comp
        dt_utc = aware(kickoff).astimezone(timezone.utc)
        for delta_days in (-1, 0, 1):
            day = (dt_utc + timedelta(days=delta_days)).strftime('%Y%m%d')
            queries.add((comp, day))

    results = CertifiedResultMap()
    for comp, day in sorted(queries):
        url = f'https://site.api.espn.com/apis/site/v2/sports/soccer/{comp}/scoreboard?dates={day}'
        req = urllib.request.Request(url, headers={'User-Agent': 'WCPP-Review/1.0'})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8'))
        for event in data.get('events') or []:
            raw_ev_id = str(event.get('id', '')).strip()
            mid = f'espn:{raw_ev_id}'
            if mid not in wanted_ids:
                continue
            competitions = event.get('competitions') or []
            if not competitions:
                continue
            comp_obj = competitions[0]
            status_name = ((comp_obj.get('status') or {}).get('type') or {}).get('name')
            status_norm = str(status_name).strip().casefold() if isinstance(status_name, str) else ''
            home_goals = away_goals = None
            home_name = away_name = None
            for competitor in comp_obj.get('competitors') or []:
                score_str = competitor.get('score')
                tname = (competitor.get('team') or {}).get('displayName')
                if competitor.get('homeAway') == 'home':
                    home_name = tname
                    if score_str is not None and str(score_str).isdigit():
                        home_goals = int(score_str)
                elif competitor.get('homeAway') == 'away':
                    away_name = tname
                    if score_str is not None and str(score_str).isdigit():
                        away_goals = int(score_str)

            if status_norm in STRICT_REGULATION_FT_STATUSES:
                if home_goals is not None and away_goals is not None:
                    cert = certify_result({
                        'match_id': mid,
                        'competition': comp,
                        'home': home_name,
                        'away': away_name,
                        'kickoff_at': event.get('date') or comp_obj.get('date'),
                        'home_goals': home_goals,
                        'away_goals': away_goals,
                        'score_basis': 'regulation_90',
                        'status': status_name,
                        'source': url,
                    })
                    results._merge_one(mid, cert)
            elif status_norm in AET_PEN_STATUSES:
                extracted = None
                try:
                    extracted = _fetch_espn_summary_reg90(comp_by_mid.get(mid, comp), raw_ev_id, timeout=timeout)
                except Exception:
                    extracted = None
                if extracted is not None:
                    results._merge_one(mid, extracted)
                else:
                    results._merge_one(mid, certify_result({
                        'match_id': mid,
                        'competition': comp,
                        'home': home_name,
                        'away': away_name,
                        'kickoff_at': event.get('date') or comp_obj.get('date'),
                        'home_goals': home_goals,
                        'away_goals': away_goals,
                        'status': status_name,
                        'source': url,
                    }))
            elif status_norm in DISRUPTED_STATUS_MAP:
                results._merge_one(mid, certify_result({
                    'match_id': mid,
                    'competition': comp,
                    'home': home_name,
                    'away': away_name,
                    'kickoff_at': event.get('date') or comp_obj.get('date'),
                    'status': status_name,
                    'source': url,
                }))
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
            payload = chosen.get('payload') or {}
            if (payload.get('revoked') is True
                    or str(payload.get('status', '')).upper() in REVOKED_STATUSES):
                continue
        selected.append(chosen)
    selected.sort(key=lambda r: ((r.get('fixture') or {}).get('kickoff_at', ''), r.get('match_id', '')))
    return selected


def _batch_result_targets(verified, *, revision_policy):
    chosen = _select_records(verified, revision_policy=revision_policy)
    if revision_policy == 'latest':
        # The formal ledger still settles the first qualified freeze when the latest view withdraws it.
        # The result adapter deduplicates scoreboard queries by competition and match date.
        chosen.extend(item['record'] for item in verified if item['record']['track'] == DEFAULT_SINGLE_MODEL_TRACK)
    return chosen


def _safe_rate(num, den):
    return round(num / den, 6) if den else None


def _is_abstain_value(value):
    if value is None:
        return True
    if isinstance(value, str) and value.strip().casefold() in ABSTAIN_MARKERS:
        return True
    return False


def _evaluate_formal_kpi_eligibility(rec, *, batch_formal_kpi_eligible=None):
    """Strictly verify positive formal KPI credentials, certified quote hosts, and batch-level veto."""
    payload = rec.get('payload') or {}
    fixture = rec.get('fixture') or {}
    status = payload.get('status', 'UNKNOWN')
    reasons = []
    if status != 'AVAILABLE':
        reasons.append('STATUS_NOT_AVAILABLE')
    if batch_formal_kpi_eligible is not None and batch_formal_kpi_eligible is not True:
        reasons.append('BATCH_FORMAL_KPI_VETOED')
    if 'formal_kpi_eligible' in rec and rec.get('formal_kpi_eligible') is not True:
        reasons.append('EXPLICIT_FORMAL_KPI_FALSE')
    flag = payload.get('formal_kpi_eligible')
    if flag is False:
        reasons.append('EXPLICIT_FORMAL_KPI_FALSE')
    elif flag is not True:
        reasons.append('MISSING_EXPLICIT_FORMAL_KPI_TRUE')
    sel_audit = rec.get('selection_audit') or {}
    if 'formal_kpi_eligible' in sel_audit and sel_audit.get('formal_kpi_eligible') is not True:
        reasons.append('SELECTION_AUDIT_FORMAL_KPI_FALSE')
    # Optional shadow evidence has its own time checks. Keep the formal quote
    # gate on the same inputs that were available to the active model.
    quote_payload = {key: value for key, value in payload.items() if key != 'candidate_arms'}
    if 'input' in quote_payload:
        quote_payload['input'] = core_fixture(quote_payload['input'])
    model = quote_payload.get('model')
    if isinstance(model, dict) and 'input' in model:
        quote_payload['model'] = dict(model, input=core_fixture(model['input']))
    if has_proxy_time_metadata(quote_payload):
        reasons.append('PROXY_OR_UNVERIFIED_QUOTE_TIME_BASIS')

    sources = [src for src in (core_fixture(fixture), quote_payload.get('input')) if isinstance(src, dict)]
    if not sources:
        reasons.append('MISSING_CERTIFIED_QUOTE_EVIDENCE')
    else:
        any_quote_evidence = False
        for src in sources:
            has_q = isinstance(src.get('total_quote'), dict) or bool(src.get('market_snapshots'))
            if has_q:
                any_quote_evidence = True
            auth = quote_time_authenticity(src, src.get('total_quote'), require_quote_evidence=has_q)
            if not auth['authentic']:
                reasons.extend(auth['reasons'])
        if not any_quote_evidence:
            reasons.append('MISSING_CERTIFIED_QUOTE_EVIDENCE')

    dedup = list(dict.fromkeys(reasons))
    return (not dedup), dedup


def _summarize_rows(rows, *, require_formal_kpi=True):
    total_batch = len(rows)
    quarantined_rows = [r for r in rows if r.get('display_contract_error')]
    available = sum(1 for r in rows if r['status'] == 'AVAILABLE')
    eligible_rows = [
        r for r in rows
        if r['status'] == 'AVAILABLE' and r['formal_kpi_eligible'] is True
    ]
    informal_rows = [
        r for r in rows
        if r['status'] == 'AVAILABLE' and r['formal_kpi_eligible'] is not True
    ]
    abstained_rows = [r for r in rows if r['status'] != 'AVAILABLE' and not r.get('display_contract_error')]

    settled = [r for r in rows if r['settled']]
    settled_eligible = [
        r for r in settled
        if r['status'] == 'AVAILABLE'
        and (r['formal_kpi_eligible'] is True or not require_formal_kpi)
    ]
    settled_informal = [
        r for r in settled
        if r['status'] == 'AVAILABLE' and r['formal_kpi_eligible'] is not True
    ]
    settled_abstained = [r for r in settled if r['status'] != 'AVAILABLE' and not r.get('display_contract_error')]

    top1_eval = [r for r in settled_eligible if r['exact_primary_hit'] is not None]
    top3_eval = [r for r in settled_eligible if r['top3_hit'] is not None]
    cons_top3_eval = [r for r in settled_eligible if r['consensus_top3_hit'] is not None]
    wdl_eval = [r for r in settled_eligible if r['wdl_hit'] is not None]

    exact_hits = sum(1 for r in top1_eval if r['exact_primary_hit'] is True)
    top3_hits = sum(1 for r in top3_eval if r['top3_hit'] is True)
    cons_top3_hits = sum(1 for r in cons_top3_eval if r['consensus_top3_hit'] is True)
    wdl_hits = sum(1 for r in wdl_eval if r['wdl_hit'] is True)

    briers = [r['wdl_brier'] for r in settled_eligible if r['wdl_brier'] is not None]
    logloss = [r['wdl_log_loss'] for r in settled_eligible if r['wdl_log_loss'] is not None]

    total_counts = {'win': 0, 'half_win': 0, 'push': 0, 'half_loss': 0, 'loss': 0}
    total_eval = 0
    for r in settled_eligible:
        outcome = r['asian_total_outcome']
        if outcome in total_counts:
            total_counts[outcome] += 1
            total_eval += 1
    non_push_total = total_eval - total_counts['push']
    full_batch_non_push = len(settled) - total_counts['push']

    obs_totals = [r['actual_total_goals'] for r in settled if r['actual_total_goals'] is not None]
    ge4 = sum(1 for r in settled if r['actual_total_ge_4'])
    ge5 = sum(1 for r in settled if r['actual_total_ge_5'])
    m3 = sum(1 for r in settled if r['actual_margin_ge_3'])
    fav_rows = [r for r in settled if r['favorite_side'] in ('home', 'away')]
    fav_upsets = sum(1 for r in fav_rows if r['actual_favorite_upset'])

    elig_count = len(eligible_rows) if require_formal_kpi else available
    elig_settled_count = len(settled_eligible)
    non_settleable_counts = {}
    for r in rows:
        if not r['settled']:
            st = r.get('result_status') or 'UNSETTLED'
            non_settleable_counts[st] = non_settleable_counts.get(st, 0) + 1

    return {
        'total_batch_count': total_batch,
        'issued_count': total_batch,
        'eligible_count': elig_count,
        'formal_kpi_eligible_count': len(eligible_rows),
        'available_count': available,
        'informal_research_count': len(informal_rows),
        'abstained_count': len(abstained_rows),
        'quarantined_count': len(quarantined_rows),
        'coverage': _safe_rate(elig_count, total_batch),
        'available_coverage': _safe_rate(available, total_batch),
        'settled_batch_count': len(settled),
        'settled_count': len(settled),
        'eligible_settled_count': elig_settled_count,
        'settled_available_count': elig_settled_count,
        'informal_settled_count': len(settled_informal),
        'abstained_settled_count': len(settled_abstained),
        'unsettled_count': total_batch - len(settled),
        'non_settleable_result_counts': dict(sorted(non_settleable_counts.items())),
        'top1_evaluated_count': len(top1_eval),
        'top1_hits': exact_hits,
        'top1_rate': _safe_rate(exact_hits, len(top1_eval)),
        'top1_rate_full_batch': _safe_rate(exact_hits, len(settled)),
        'exact_primary_hits': exact_hits,
        'exact_primary_rate': _safe_rate(exact_hits, len(top1_eval)),
        'exact_primary_rate_full_denominator': _safe_rate(exact_hits, len(settled)),
        'top3_evaluated_count': len(top3_eval),
        'top3_hits': top3_hits,
        'top3_rate': _safe_rate(top3_hits, len(top3_eval)),
        'top3_rate_full_batch': _safe_rate(top3_hits, len(settled)),
        'consensus_top3_evaluated_count': len(cons_top3_eval),
        'consensus_top3_hits': cons_top3_hits,
        'consensus_top3_rate': _safe_rate(cons_top3_hits, len(cons_top3_eval)),
        'wdl_evaluated_count': len(wdl_eval),
        'wdl_hits': wdl_hits,
        'wdl_rate': _safe_rate(wdl_hits, len(wdl_eval)),
        'wdl_rate_full_batch': _safe_rate(wdl_hits, len(settled)),
        'wdl_brier_mean': round(sum(briers) / len(briers), 6) if briers else None,
        'wdl_log_loss_mean': round(sum(logloss) / len(logloss), 6) if logloss else None,
        'asian_total': {
            'evaluated_count': total_eval,
            'non_push_count': non_push_total,
            'win': total_counts['win'],
            'strict_full_win': total_counts['win'],
            'strict_full_win_rate': _safe_rate(total_counts['win'], non_push_total),
            'strict_full_win_rate_all': _safe_rate(total_counts['win'], total_eval),
            'strict_full_win_rate_full_batch': _safe_rate(total_counts['win'], full_batch_non_push) if full_batch_non_push > 0 else None,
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


def _bucket_breakdown(rows, key_fn, *, require_formal_kpi=True):
    groups = {}
    for row in rows:
        bucket = key_fn(row)
        groups.setdefault(bucket, []).append(row)
    return {
        bucket: _summarize_rows(items, require_formal_kpi=require_formal_kpi)
        for bucket, items in sorted(groups.items())
    }


WDL_HIGH_CONFIDENCE_THRESHOLD = 0.55


def _predicted_wdl_probability(status, pred_wdl, wdl_probs):
    """Extract finite probability for the predicted 1X2 outcome, or None if unavailable."""
    if status != 'AVAILABLE' or pred_wdl not in ('home', 'draw', 'away') or not isinstance(wdl_probs, dict):
        return None
    raw = wdl_probs.get(pred_wdl)
    if type(raw) not in (int, float) or not math.isfinite(raw):
        return None
    prob = float(raw)
    if not (0.0 <= prob <= 1.0):
        return None
    return prob


def _wdl_confidence_tier(status, predicted_wdl_prob, upset_alert_level):
    """Classify match into read-only WDL confidence x upset-alert tier."""
    if status != 'AVAILABLE' or predicted_wdl_prob is None:
        return 'unknown'
    if predicted_wdl_prob >= WDL_HIGH_CONFIDENCE_THRESHOLD:
        return 'high_conf_upset_alert' if upset_alert_level == 'high' else 'high_conf_clean'
    return 'low_conf_tossup'


def _total_line_type(line):
    """Classify the frozen goals line without rounding unsupported increments."""
    if type(line) not in (int, float) or not math.isfinite(line):
        return 'unknown'
    return {0: 'whole', 0.25: 'quarter', 0.5: 'half', 0.75: 'quarter'}.get(line % 1, 'unknown')


def _strict_full_win_probability(status, full_win_total):
    """Read the strict side's win mass, independently of the selected settlement side."""
    direction = full_win_total.get('strict_full_win_direction')
    settlements = full_win_total.get('settlements')
    if status != 'AVAILABLE' or direction not in ('over', 'under') or not isinstance(settlements, dict):
        return None
    side = settlements.get(direction)
    prob = side.get('win') if isinstance(side, dict) else None
    return prob if type(prob) in (int, float) and 0 <= prob <= 1 else None


def _total_confidence_tier(status, line_type, strict_full_win_prob):
    """Read-only confidence label, never a filter on the original total pick."""
    if (status != 'AVAILABLE' or line_type not in ('half', 'quarter', 'whole')
            or type(strict_full_win_prob) not in (int, float) or not 0 <= strict_full_win_prob <= 1):
        return 'unknown'
    if line_type == 'half':
        if strict_full_win_prob >= 0.55:
            return 'high_conf_half_line'
        if strict_full_win_prob >= 0.50:
            return 'medium_conf_half_line'
    return 'low_conf_quarter_or_whole'


def _extract_favorite_side(payload, upset):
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


def _batch_manifest_vetoes(freeze_root):
    if freeze_root is None:
        return False, set()
    root = Path(freeze_root)
    root_names = ('manifest.json', 'batch-manifest.json', 'batch_manifest.json',
                  'slate.json', 'slate-summary.json', 'slate_summary.json')
    local = {root / name for name in root_names if (root / name).is_file()}
    shared = {path for dirname in MANIFEST_DIRS for path in (root / dirname).glob('*.json')}
    if root.name == Path(DEFAULT_ISSUED_SUBDIR).name:
        shared.update((root.parent / Path(DEFAULT_SLATES_SUBDIR).name).glob('*.json'))
    all_records = False
    vetoed = set()
    for path in sorted(local | shared):
        manifest = json.loads(path.read_bytes())
        if not isinstance(manifest, dict) or 'formal_kpi_eligible' not in manifest or manifest['formal_kpi_eligible'] is True:
            continue
        fields = ('match_ids', 'freeze_ids', 'matches', 'fixtures', 'records', 'forecasts')
        members = []
        for key in fields:
            if key in manifest:
                entries = manifest[key]
                if not isinstance(entries, list):
                    raise ValueError(f'invalid batch membership in {path.name}: {key} must be a list')
                members.extend(entries)
        if not any(key in manifest for key in fields):
            if path not in local:
                raise ValueError(f'unscoped formal KPI veto in shared batch manifest {path.name}')
            all_records = True
        for member in members:
            identity = (member.get('freeze_id') or member.get('match_id')) if isinstance(member, dict) else member
            if not isinstance(identity, str) or not identity.strip():
                raise ValueError(f'missing freeze or match identity in batch manifest {path.name}')
            vetoed.add(identity)
    return all_records, vetoed


def _model_quote_reference(quote):
    if not isinstance(quote, dict):
        return {}
    fields = ('line', 'source_sha256', 'bookmaker', 'verified', 'match_id', 'quoted_at')
    reference = {key: quote[key] for key in fields if key in quote}
    try:
        source = urlsplit(quote.get('source_url') or '')
        if source.scheme in ('http', 'https') and source.hostname:
            reference['source_url'] = f'{source.scheme}://{source.hostname}'
    except (TypeError, ValueError):
        pass
    return reference


def _bound_total_matches(source, fixture, line):
    """Verify the displayed line against the original match's frozen two-sided total quote."""
    quote = source.get('total_quote')
    if (type(line) not in (int, float) or not isinstance(quote, dict) or quote.get('line') != line
            or source.get('match_id') != fixture.get('match_id')):
        return False
    if source is not fixture and check_result_fixture_identity(source, fixture):
        return False
    # Other markets cannot vouch for this line. Use the issuing fixture's cutoff, including
    # when the quote and its original response were retained only in the model input.
    proof = dict(core_fixture(source), cutoff_at=fixture.get('cutoff_at'), market_snapshots=[])
    return quote_audit(proof)['eligible'] and quote_time_authenticity(proof, quote)['authentic']


def _score_record(rec, results_by_match_id, *, track, batch_formal_kpi_eligible=None,
                  verified_chain=False, display_dimension=None, picks_payload=None, publication=False):
    """Score a single set of picks using the original fixture and its certified result."""
    _guard_legacy_dual_model(rec, track=track)
    fixture = rec.get('fixture') or {}
    payload = rec.get('payload') or {}
    picks = payload if picks_payload is None else picks_payload
    mid = rec['match_id']
    display_contract_error = rec.get('display_contract_error')
    score_picks = {'primary': None, 'top3': [], 'consensus_top3': []}
    try:
        if display_contract_error is None:
            validate_displayed_top3(picks)
            score_picks = resolve_authoritative_score_picks(picks)
    except ValueError as exc:
        display_contract_error = str(exc)
    if display_contract_error is not None:
        try:
            score_picks['primary'] = resolve_authoritative_primary(picks)
        except ValueError:
            pass
    cert_res = None
    if isinstance(results_by_match_id, CertifiedResultMap):
        cert_res = results_by_match_id.certify_for_fixture(mid, fixture)
    elif isinstance(results_by_match_id, dict) and mid in results_by_match_id:
        raw_res = results_by_match_id[mid]
        if isinstance(raw_res, dict):
            raw_res = {'match_id': mid, **raw_res}
        cert_res = certify_result(raw_res, expected_fixture=fixture)
    if cert_res is not None:
        res = cert_res if cert_res.get('settleable') else None
        result_status = cert_res['certification_status']
        result_reasons = list(cert_res.get('reasons') or [])
        reg90_evidence = cert_res.get('regulation_90_evidence')
    else:
        res = None
        result_status = 'UNSETTLED'
        result_reasons = ['RESULT_NOT_PROVIDED']
        reg90_evidence = None
    status = payload.get('status', 'UNKNOWN')
    formal_ok, formal_reasons = _evaluate_formal_kpi_eligibility(
        rec,
        batch_formal_kpi_eligible=batch_formal_kpi_eligible,
    )
    kpi_bucket = (
        'invalid_display_contract' if display_contract_error is not None and status != 'AVAILABLE'
        else ('abstain' if status != 'AVAILABLE'
              else ('formal_kpi' if formal_ok else 'informal_research'))
    )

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

    alerts = payload.get('match_alerts')
    if not isinstance(alerts, dict):
        alerts = {}
    hs_alert = alerts.get('high_scoring_alert')
    if not isinstance(hs_alert, dict):
        hs_alert = {}
    up_alert = alerts.get('upset_alert')
    if not isinstance(up_alert, dict):
        up_alert = {}
    hs_level = hs_alert.get('level') if hs_alert.get('status') == 'AVAILABLE' else 'unavailable'
    up_level = up_alert.get('level') if up_alert.get('status') in ('AVAILABLE', 'NO_CLEAR_FAVORITE') else 'unavailable'

    primary = score_picks['primary']
    top3 = score_picks['top3']
    cons_top3 = score_picks['consensus_top3']

    raw_wdl = picks.get('wdl')
    pred_wdl = (
        None if _is_abstain_value(raw_wdl)
        else _WDL_MAP.get(str(raw_wdl).strip().casefold(), _WDL_MAP.get(str(raw_wdl).strip()))
    )

    wdl_probs = picks.get('wdl_probabilities') or {}
    pred_wdl_prob = _predicted_wdl_probability(status, pred_wdl, wdl_probs)
    wdl_conf_tier = _wdl_confidence_tier(status, pred_wdl_prob, up_level)
    fwt = picks.get('full_win_total') or {}
    raw_line = fwt.get('line')
    total_line = None if _is_abstain_value(raw_line) else raw_line
    line_type = _total_line_type(total_line)
    strict_prob = _strict_full_win_probability(status, fwt)
    raw_total_dir = fwt['selected_direction'] if 'selected_direction' in fwt else fwt.get('strict_full_win_direction')
    total_dir = (
        None if _is_abstain_value(raw_total_dir)
        else _TOTAL_DIR_MAP.get(str(raw_total_dir).strip().casefold(), _TOTAL_DIR_MAP.get(str(raw_total_dir).strip()))
    )
    fav_side = _extract_favorite_side(payload, up_alert)

    selection = track == 'top3-selection'
    original = (payload.get('model_output') or {}) if selection and picks_payload is None else _frozen_model(payload)
    model_input = original.get('input') or payload.get('input') or {}
    raw_quote = model_input.get('total_quote') or fixture.get('total_quote') or {}
    total_exclusion = None
    if selection or publication:
        quote_source = fixture if fixture.get('total_quote') is not None else model_input
        raw_quote = quote_source.get('total_quote')
        if total_line is not None and not _bound_total_matches(quote_source, fixture, total_line):
            total_exclusion = ('SELECTED_TOTAL_LINE_NOT_IN_BOUND_QUOTE' if selection
                               else 'PUBLISHED_TOTAL_LINE_NOT_IN_BOUND_QUOTE')
    original_total = original.get('full_win_total') or {}
    selectivity = resolve_score_selectivity(payload, fixture=fixture)
    selectivity_summary = {
        key: selectivity.get(key)
        for key in (
            'status',
            'selective_score_tier',
            'selective_score_subtier',
            'subtier_reasons',
            'matrix_shannon_entropy',
            'top3_cumulative_prob',
            'total_goals_std',
            'expected_goals',
            'clean_sheet_any_prob',
            'btts_yes_prob',
            'score_regime',
            'reasons',
        )
    }
    if selectivity.get('reason') is not None:
        selectivity_summary['reason'] = selectivity['reason']
    row = {
        'match_id': mid,
        'freeze_id': rec.get('freeze_id'),
        'recorded_at': rec.get('recorded_at'),
        'record_sha256': rec.get('record_sha256'),
        'revision': rec.get('revision'),
        'qualification': qualification_dimensions(
            rec, formal_ok=formal_ok, formal_reasons=formal_reasons,
            certified_result=cert_res, verified_chain=verified_chain, display=display_dimension,
        ),
        'primary_probability': original.get('primary_probability') if primary and primary == original.get('primary') else None,
        'model_total_quote': _model_quote_reference(raw_quote),
        'model_full_win_total': {
            k: original_total[k]
            for k in (
                'line',
                'selected_direction',
                'direction_objective',
                'strict_full_win_direction',
                'legacy_net_direction',
                'quarter_line_asymmetry_flip',
            )
            if k in original_total
        },
        'kickoff_at': fixture.get('kickoff_at'),
        'competition': comp,
        'home': fixture.get('home'),
        'away': fixture.get('away'),
        'status': status,
        'formal_kpi_eligible': formal_ok,
        'formal_kpi_ineligible_reasons': formal_reasons,
        'display_contract_error': display_contract_error,
        'kpi_bucket': kpi_bucket,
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
        'underlying_model_primary': payload.get('underlying_model_primary', original.get('primary')),
        'predicted_top3': top3,
        'predicted_consensus_top3': cons_top3,
        'predicted_wdl': pred_wdl,
        'predicted_wdl_probability': pred_wdl_prob,
        'wdl_confidence_tier': wdl_conf_tier,
        'selective_score_tier': selectivity_summary['selective_score_tier'] or 'UNAVAILABLE',
        'selective_score_subtier': selectivity_summary['selective_score_subtier'],
        'score_selectivity': selectivity_summary,
        'predicted_total_line': total_line,
        'predicted_total_direction': total_dir,
        'total_line_type': line_type,
        'strict_full_win_prob': strict_prob,
        'total_confidence_tier': _total_confidence_tier(status, line_type, strict_prob),
        'settled': False,
        'result_status': result_status,
        'result_reasons': result_reasons,
        'regulation_90_evidence': reg90_evidence,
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
        'score_error_category': 'UNAVAILABLE',
        'score_error_is_extreme_tail': None,
        'score_error_detail': None,
    }

    if total_exclusion:
        row['total_exclusion_reason'] = total_exclusion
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
            row['exact_primary_hit'] = (primary == res['score']) if (isinstance(primary, str) and '-' in primary) else None
            row['top3_hit'] = (res['score'] in top3) if top3 else None
            row['consensus_top3_hit'] = (res['score'] in cons_top3) if cons_top3 else None
            row['wdl_hit'] = (pred_wdl == res['wdl']) if pred_wdl in ('home', 'draw', 'away') else None
            if isinstance(wdl_probs, dict) and {'home', 'draw', 'away'}.issubset(wdl_probs):
                p_true = max(float(wdl_probs[res['wdl']]), EPS)
                row['wdl_log_loss'] = round(-math.log(p_true), 6)
                brier = sum(
                    (float(wdl_probs[s]) - (1.0 if s == res['wdl'] else 0.0)) ** 2
                    for s in ('home', 'draw', 'away')
                )
                row['wdl_brier'] = round(brier, 6)
            if total_line is not None and total_dir in ('over', 'under') and not total_exclusion:
                row['asian_total_outcome'] = settle_asian_total(res['total_goals'], total_line, total_dir)
            frozen_model = _frozen_model(payload)
            err_matrix = None
            for candidate_obj in (frozen_model, original, payload):
                if isinstance(candidate_obj, dict) and candidate_obj.get('matrix') is not None:
                    err_matrix = candidate_obj['matrix']
                    break
            err_payload = {
                'status': status,
                'primary': primary,
                'top3': top3,
                'matrix': err_matrix,
            }
            err_detail = classify_score_error(err_payload, res['score'], primary=primary, top3=top3)
            row['score_error_category'] = err_detail['error_category']
            row['score_error_is_extreme_tail'] = err_detail['is_extreme_tail']
            row['score_error_detail'] = err_detail
    return row


def _delivery_for_version(record, displays):
    receipt = displays.get(record['match_id'])
    if not receipt:
        return None
    dimension = receipt['dimension']
    if dimension['status'] == 'PASS' and receipt['record_sha256'] != record.get('record_sha256'):
        return {'status': 'FAIL', 'reasons': ['FIRST_DISPLAY_REFERENCES_ANOTHER_REVISION'],
                'evidence': dimension['evidence']}
    return dimension


def _frozen_model(payload):
    # The issuance service stores the kernel output inside its envelope. Old freezes are flat.
    model = payload.get('model')
    return model if isinstance(model, dict) and 'primary' in model else payload


def _model_picks_payload(record):
    model = _frozen_model(record.get('payload') or {})
    return {key: model[key] for key in ('primary', 'top3', 'decoupled_top3', 'consensus_top3',
                                        'wdl', 'wdl_probabilities', 'full_win_total') if key in model}


def _published_picks(receipt):
    picks = (receipt.get('picks') or {}) if receipt and receipt['dimension']['status'] == 'PASS' else {}
    return {
        'primary': picks.get('primary'), 'top3': picks.get('top3') or [], 'wdl': picks.get('wdl'),
        'full_win_total': {
            'line': picks.get('total_line'),
            'selected_direction': picks.get('total_direction'),
            'strict_full_win_direction': picks.get('total_direction'),
        },
    }


def _publication_row(target, registered, receipt, archive, review):
    display = receipt['dimension'] if receipt else None
    picks = _published_picks(receipt)
    if target is None:
        row = review(registered, display_dimension=display, picks_payload=picks)
        # The fixture contributes to the full batch and to result coverage even without a delivery.
        row.update(status='UNKNOWN', model_total_quote={}, model_full_win_total={})
        for field in ('freeze_id', 'revision', 'record_sha256', 'recorded_at', 'underlying_model_primary'):
            row[field] = None
        for key in ('Q', 'F'):
            row['qualification'][key] = {'status': 'UNKNOWN', 'reasons': ['NO_BOUND_PUBLISHED_FREEZE'], 'evidence': []}
        return row

    model, reasons = published_model_reference(target, archive)
    if model is None:
        row = review(target, display_dimension=display, picks_payload=picks, publication_target=target)
        status = 'UNKNOWN' if all(code.endswith('_MISSING') for code in reasons) else 'FAIL'
        row['qualification']['Q'] = {'status': status, 'reasons': reasons,
                                     'evidence': row['qualification']['F']['evidence']}
        return row

    row = review(model, display_dimension=display, picks_payload=picks, publication_target=target)
    if target['record_sha256'] != model['record_sha256']:
        row['model_freeze_id'] = model['freeze_id']
        row['model_record_sha256'] = model['record_sha256']
        # Both the quote-bearing model and the exact published version must have a verified chain.
        bound_f = qualification_dimensions(target, formal_ok=False, formal_reasons=[], certified_result=None,
                                           verified_chain=True, display=None)['F']
        model_f = row['qualification']['F']
        combined = bound_f if bound_f['status'] != 'PASS' else model_f
        row['qualification']['F'] = {**combined, 'evidence': model_f['evidence'] + bound_f['evidence']}
        for field in ('freeze_id', 'revision', 'record_sha256', 'recorded_at'):
            row[field] = target[field]
    return row


def _formal_review(models, displays, review, archive):
    """Choose both revisions from prematch evidence; a result can only settle those choices."""
    grouped = {}
    for record in models:
        grouped.setdefault(record['match_id'], []).append(record)
    scopes = {'model': {'criteria': ['Q', 'F', 'R'], 'matches': []},
              'publication': {'criteria': ['Q', 'F', 'D', 'R'], 'matches': []}}
    for mid, revisions in sorted(grouped.items()):
        revisions.sort(key=lambda r: r.get('revision', 0))
        first_row = None
        for record in revisions:
            row = review(record, display_dimension=_delivery_for_version(record, displays),
                         picks_payload=_model_picks_payload(record))
            if first_row is None:
                first_row = row
            if all(row['qualification'][key]['status'] == 'PASS' for key in ('Q', 'F')):
                first_row = row
                break
        scopes['model']['matches'].append(first_row)

        receipt = displays.get(mid)
        bound_sha = receipt.get('record_sha256') if receipt else None
        target = archive.get(bound_sha)
        published = _publication_row(target, revisions[0], receipt, archive, review)
        scopes['publication']['matches'].append(published)

    for scope in scopes.values():
        rows = scope['matches']
        for row in rows:
            dims = row['qualification']
            missing = [k for k in scope['criteria'] if dims[k]['status'] != 'PASS']
            row['formal_kpi_eligible'] = not missing
            row['formal_kpi_ineligible_reasons'] = [code for k in missing for code in dims[k]['reasons']]
            row['kpi_bucket'] = 'formal_kpi' if not missing else 'outside_formal_kpi'
        scope['overall'] = _summarize_rows(rows)
        scope['dimension_counts'] = {
            key: {status: sum(row['qualification'][key]['status'] == status for row in rows)
                  for status in ('PASS', 'FAIL', 'PENDING', 'UNKNOWN')}
            for key in ('Q', 'F', 'D', 'R')
        }
    return scopes


def evaluate_records(
    selected_records,
    results_by_match_id,
    *,
    freeze_root=None,
    stage='prematch',
    track=DEFAULT_SINGLE_MODEL_TRACK,
    revision_policy='first',
    revoked_match_ids=(),
    batch_formal_kpi_eligible=None,
    display_receipts=None,
):
    """Score supplied records. Archive-based qualification requires their original verified chain."""
    selected = list(selected_records)
    archive = None
    if freeze_root is not None and track != 'top3-selection':
        wanted = {r['match_id'] for r in selected}
        archive = [item['record'] for item in iter_freeze_records(freeze_root, stage=stage)
                   if item['record']['match_id'] in wanted]
    return _evaluate_review(selected, results_by_match_id, freeze_root=freeze_root, stage=stage, track=track,
                            revision_policy=revision_policy, revoked_match_ids=revoked_match_ids,
                            batch_formal_kpi_eligible=batch_formal_kpi_eligible,
                            display_receipts=display_receipts, archive_records=archive)


def _evaluate_review(
    selected_records,
    results_by_match_id,
    *,
    freeze_root=None,
    stage='prematch',
    track=DEFAULT_SINGLE_MODEL_TRACK,
    revision_policy='first',
    revoked_match_ids=(),
    batch_formal_kpi_eligible=None,
    display_receipts=None,
    archive_records=None,
    candidate_match_ids=None,
):
    """Keep the requested revision view and independently account for the two formal tracks."""
    selected_records = list(selected_records)
    archive = archive_records if archive_records is not None else []
    verified = {r['record_sha256']: r for r in archive}
    veto_all, vetoed_ids = _batch_manifest_vetoes(freeze_root if track != 'top3-selection' else None)

    def review(rec, *, display_dimension=None, picks_payload=None, publication_target=None):
        vetoed = veto_all or rec['match_id'] in vetoed_ids or rec.get('freeze_id') in vetoed_ids
        if publication_target is not None and publication_target is not rec:
            target = publication_target
            vetoed = vetoed or target.get('freeze_id') in vetoed_ids or any(
                'formal_kpi_eligible' in obj and obj['formal_kpi_eligible'] is not True
                for obj in (target, target.get('payload') or {}, target.get('selection_audit') or {})
            )
        return _score_record(
            rec, results_by_match_id, track=track, picks_payload=picks_payload, publication=publication_target is not None,
            verified_chain=bool(verified) and verified.get(rec.get('record_sha256')) == rec,
            display_dimension=display_dimension,
            batch_formal_kpi_eligible=False if vetoed else batch_formal_kpi_eligible,
        )

    models = [rec for rec in (archive if archive_records is not None else selected_records)
              if rec.get('track') == DEFAULT_SINGLE_MODEL_TRACK and track != 'top3-selection']
    receipts = load_display_receipts(display_receipts) if isinstance(display_receipts, (str, Path)) else display_receipts
    displays = resolve_first_display(archive, receipts, match_ids={r['match_id'] for r in models})
    rows = [review(rec, display_dimension=_delivery_for_version(rec, displays)) for rec in selected_records]
    if candidate_match_ids is None:
        candidate_match_ids = {rec['match_id'] for rec in selected_records if rec.get('track') != 'top3-selection'}
    candidate_batch_rows = dict.fromkeys(candidate_match_ids)
    candidate_batch_rows.update((row['match_id'], row) for row in rows if row['match_id'] in candidate_batch_rows)
    quarantined_records = [
        {'match_id': row['match_id'], 'freeze_id': row['freeze_id'], 'error': row['display_contract_error'],
         'scope': 'scores' if row['status'] == 'AVAILABLE' else 'selection'}
        for row in rows if row['display_contract_error'] is not None
    ]
    formal_kpis = _formal_review(models, displays, review, verified)
    informal_rows = [r for r in rows if r['kpi_bucket'] == 'informal_research']
    pool_rows = [r for r in rows if r['selective_score_tier'] == SELECTIVE_TIER_POOL]
    eligibility_buckets = {}
    for bucket_name, req_formal in (
        ('formal_kpi', True),
        ('informal_research', False),
        ('abstain', True),
        ('invalid_display_contract', True),
    ):
        subset = [r for r in rows if r['kpi_bucket'] == bucket_name]
        if subset:
            eligibility_buckets[bucket_name] = _summarize_rows(subset, require_formal_kpi=req_formal)

    return {
        'version': VERSION,
        'model_version': 'WCPP-SHARP-KERNEL-1',
        'generated_at': datetime.now(SHANGHAI_TZ).isoformat(),
        'freeze_root': str(Path(freeze_root).resolve()) if freeze_root else None,
        'stage': stage,
        'track': track,
        'revision_policy': revision_policy,
        'revoked_match_ids': sorted(set(revoked_match_ids)),
        'quarantined_records': quarantined_records,
        'legacy_dual_model_archive_tag': LEGACY_ARCHIVE_TAG,
        'overall': _summarize_rows(rows, require_formal_kpi=True),
        'formal_kpis': formal_kpis,
        'market_diagnostics': review_market_diagnostics(
            formal_kpis['model']['matches'], frozen_records=verified, candidate_batch_rows=candidate_batch_rows,
        ),
        'informal_research': _summarize_rows(informal_rows, require_formal_kpi=False),
        'buckets': {
            'formal_kpi_eligibility': eligibility_buckets,
            'in_primary_scope': _bucket_breakdown(rows, lambda r: r['primary_scope_bucket']),
            'calibration_domain': _bucket_breakdown(rows, lambda r: r['calibration_domain']),
            'market_quality_tier': _bucket_breakdown(rows, lambda r: r['market_quality_tier']),
            'competition': _bucket_breakdown(rows, lambda r: r['competition']),
            'high_scoring_alert': _bucket_breakdown(rows, lambda r: r['high_scoring_alert_level']),
            'upset_alert': _bucket_breakdown(rows, lambda r: r['upset_alert_level']),
            'wdl_confidence_tier': _bucket_breakdown(rows, lambda r: r['wdl_confidence_tier']),
            'selective_score_tier': _bucket_breakdown(rows, lambda r: r['selective_score_tier']),
            'selective_score_subtier': {
                subtier: _summarize_rows([r for r in pool_rows if r['selective_score_subtier'] == subtier])
                for subtier in (SELECTIVE_SUBTIER_S, SELECTIVE_SUBTIER_A)
            },
            'total_line_type': _bucket_breakdown(rows, lambda r: r['total_line_type']),
            'total_confidence_tier': _bucket_breakdown(rows, lambda r: r['total_confidence_tier']),
        },
        'score_error_taxonomy': {
            'full_batch': summarize_score_errors(rows),
            'selective_score_pool': summarize_score_errors(pool_rows),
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
    batch_formal_kpi_eligible=None,
    display_receipts=None,
    match_ids=None,
):
    """Evaluate verified frozen predictions against regulation-90 results with bucket breakdowns."""
    if track == 'current-test-pair':
        raise ValueError(
            'Legacy dual-model track "current-test-pair" is archived; '
            f'checkout git tag {LEGACY_ARCHIVE_TAG} to replay historical dual-model freezes.'
        )
    verified = iter_freeze_records(freeze_root, stage=stage)
    candidate_match_ids = set(match_ids) if match_ids is not None else None
    if candidate_match_ids is not None:
        verified = [item for item in verified if item['record']['match_id'] in candidate_match_ids]
    requested = [item for item in verified if track is None or item['record']['track'] == track]
    if candidate_match_ids is None:
        candidate_match_ids = {item['record']['match_id'] for item in requested
                               if item['record']['track'] != 'top3-selection'}
    selected = _select_records(requested, revision_policy=revision_policy)
    return _evaluate_review(
        selected,
        results_by_match_id,
        freeze_root=freeze_root,
        stage=stage,
        track=track,
        display_receipts=display_receipts,
        archive_records=[item['record'] for item in verified],
        candidate_match_ids=candidate_match_ids,
        revision_policy=revision_policy,
        batch_formal_kpi_eligible=batch_formal_kpi_eligible,
    )


def _fmt_pct(value):
    return f'{value * 100:.1f}%' if value is not None else '-'


def _formal_kpi_markdown(scopes):
    if not scopes:
        return []
    lines = [
        '## 正式 KPI 双口径', '',
        '模型取赛前首个 Q、F 均合格的冻结版本。发布取首条可核验实际发送的内容，按其所引冻结版本结算。各项观望保留在全批内。', '',
        '| 口径 | 全批 | 90 分钟已认证 | 正式已结算 | 首选 命中/有效 | 三选 命中/有效 | 胜平负 命中/有效 | 大小球 全赢/非走盘 |',
        '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |',
    ]
    labels = {'model': '模型正式 Q/F/R', 'publication': '发布正式 Q/F/D/R'}
    for key, label in labels.items():
        stats = scopes[key]['overall']
        cells = [f"{stats[m + '_hits']}/{stats[m + '_evaluated_count']}（{_fmt_pct(stats[m + '_rate'])}）"
                 for m in ('top1', 'top3', 'wdl')]
        total = stats['asian_total']
        cells.append(f"{total['strict_full_win']}/{total['non_push_count']}（{_fmt_pct(total['strict_full_win_rate'])}）")
        lines.append(f"| {label} | {stats['total_batch_count']} | {stats['settled_batch_count']} | {stats['eligible_settled_count']} | "
                     + ' | '.join(cells) + ' |')
    lines.extend(['', '| 口径 | 证据 | PASS | FAIL | PENDING | UNKNOWN |',
                  '| --- | --- | ---: | ---: | ---: | ---: |'])
    for key, label in labels.items():
        for dim, counts in scopes[key]['dimension_counts'].items():
            lines.append(f"| {label} | {dim} | {counts['PASS']} | {counts['FAIL']} | {counts['PENDING']} | {counts['UNKNOWN']} |")
    lines.append('')
    return lines


def review_console_summary(report):
    summary = dict(report['overall'])
    if 'formal_kpis' in report:
        summary['formal_kpis'] = {k: {'overall': v['overall'], 'dimension_counts': v['dimension_counts']}
                                  for k, v in report['formal_kpis'].items()}
    if 'selected_three_summary' in report:
        summary['selected_three_summary'] = report['selected_three_summary']
    return summary


def render_markdown(report):
    """Render a concise Chinese Markdown post-match bucketed review with dual denominators."""
    overall = report['overall']
    tot_all = overall['asian_total']
    lines = [
        '# WCPP-SHARP-KERNEL-1 赛后分桶复盘报告',
        '',
        f"- 生成时间（北京时间）：`{report['generated_at']}`",
        f"- 冻结目录：`{report['freeze_root']}`",
        f"- 评估口径：`{report['stage']}` / `revision_policy={report['revision_policy']}`（正式 KPI 严格过滤 `formal_kpi_eligible=True`，并列展示全批分母与正式有效分母）",
        '',
        *_formal_kpi_markdown(report.get('formal_kpis')),
        '## 1. 所选版本逐场汇总（双分母并列）',
        '',
        '下表保留所选修订版的既有逐场统计。正式签发以双口径表为准。',
        '',
        '| 指标 | 正式有效分母 (`eligible_settled`) | 正式命中 / 全批完场分母 (`settled_batch / total_batch`) |',
        '| --- | --- | --- |',
        f"| 场次构成（全批 / 正式有效 / 非正式研究 / 弃权） | 正式有效 `{overall['eligible_count']}/{overall['total_batch_count']}`（正式覆盖率 {_fmt_pct(overall['coverage'])}） | 全批 `{overall['total_batch_count']}`（非正式 `{overall['informal_research_count']}` / 弃权 `{overall['abstained_count']}`） |",
        f"| 结算进度（已完场 / 未完场） | 正式有效已完场 `{overall['eligible_settled_count']}` | 全批已完场 `{overall['settled_batch_count']}/{overall['total_batch_count']}`（未完场 `{overall['unsettled_count']}`） |",
        f"| Top1 精确比分命中 | `{overall['top1_hits']}/{overall.get('top1_evaluated_count', overall['eligible_settled_count'])}`（{_fmt_pct(overall['top1_rate'])}） | `{overall['top1_hits']}/{overall['settled_batch_count']}`（{_fmt_pct(overall['top1_rate_full_batch'])}） |",
        f"| Top3 三选命中 | `{overall['top3_hits']}/{overall.get('top3_evaluated_count', overall['eligible_settled_count'])}`（{_fmt_pct(overall['top3_rate'])}） | `{overall['top3_hits']}/{overall['settled_batch_count']}`（{_fmt_pct(overall['top3_rate_full_batch'])}） |",
        f"| 1X2 胜平负命中 | `{overall['wdl_hits']}/{overall.get('wdl_evaluated_count', overall['eligible_settled_count'])}`（{_fmt_pct(overall['wdl_rate'])}） | `{overall['wdl_hits']}/{overall['settled_batch_count']}`（{_fmt_pct(overall['wdl_rate_full_batch'])}） |",
        f"| 亚盘大小球严格全赢 `win/(total-push)` | `{tot_all['strict_full_win']}/{tot_all['non_push_count']}`（{_fmt_pct(tot_all['strict_full_win_rate'])}；赢 `{tot_all['win']}` / 半赢 `{tot_all['half_win']}` / 走 `{tot_all['push']}` / 半输 `{tot_all['half_loss']}` / 输 `{tot_all['loss']}`） | 全批非走盘 `{tot_all['strict_full_win']}/{max(overall['settled_batch_count'] - tot_all['push'], 0)}`（{_fmt_pct(tot_all['strict_full_win_rate_full_batch'])}） |",
    ]

    informal = report.get('informal_research') or {}
    if informal.get('total_batch_count', 0) > 0:
        inf_tot = informal.get('asian_total') or {}
        lines.extend([
            '',
            '### 非正式 / 研究记录独立统计（不计入正式 KPI）',
            '',
            f"- 场次：`{informal['total_batch_count']}`（已完场 `{informal['settled_batch_count']}`）｜首选 `{informal['top1_hits']}/{informal['settled_batch_count']}`（{_fmt_pct(informal['top1_rate'])}）｜Top3 `{informal['top3_hits']}/{informal['settled_batch_count']}`（{_fmt_pct(informal['top3_rate'])}）｜1X2 `{informal['wdl_hits']}/{informal['settled_batch_count']}`（{_fmt_pct(informal['wdl_rate'])}）｜大小球严格全赢 `{inf_tot.get('strict_full_win', 0)}/{inf_tot.get('non_push_count', 0)}`（{_fmt_pct(inf_tot.get('strict_full_win_rate'))}）",
        ])

    quarantined = report.get('quarantined_records') or []
    if quarantined:
        lines.extend([
            '',
            '### 已隔离的异常展示契约',
            '',
            '比分异常只影响出错的比分项。有效首选、胜平负及大小球分别结算。',
            '',
        ])
        for qrec in quarantined:
            lines.append(
                f"- `{qrec.get('match_id')}` (`{qrec.get('freeze_id')}`): {qrec.get('error')}"
            )

    lines.extend(['', '## 2. 自动分桶统计'])
    bucket_titles = [
        ('in_primary_scope', '优先赛事范围 (`in_primary_scope`)'),
        ('calibration_domain', '校准域 (`calibration_domain`)'),
        ('market_quality_tier', '盘口质量分层 (`market_quality_tier`)'),
        ('competition', '分联赛 (`competition`)'),
        ('high_scoring_alert', '大比分/打穿预警 (`high_scoring_alert`)'),
        ('upset_alert', '冷门预警 (`upset_alert`)'),
        ('wdl_confidence_tier', '胜平负置信度×冷门预警分层 (`wdl_confidence_tier`)'),
        ('selective_score_tier', '比分精选池分桶 (`selective_score_tier`)'),
        ('selective_score_subtier', '比分精选池子分层（仅池内） (`selective_score_subtier`)'),
        ('total_line_type', '大小球盘口类型 (`total_line_type`)'),
        ('total_confidence_tier', '大小球全赢置信度分层 (`total_confidence_tier`)'),
    ]
    for key, title in bucket_titles:
        lines.extend([
            '',
            f'### {title}',
            '',
            '| 分桶 | 全批/已完场/正式有效完场 | 首选(有效 / 全批) | Top3(有效 / 全批) | 1X2(有效 / 全批) | 大小球全赢 `win/(n-push)` | 实测4+球 / 净胜3+ / 冷门率 |',
            '| --- | --- | --- | --- | --- | --- | --- |',
        ])
        for name, stats in report['buckets'].get(key, {}).items():
            obs = stats['observed_outcomes']
            tot = stats['asian_total']
            lines.append(
                f"| `{name}` | `{stats['total_batch_count']}/{stats['settled_batch_count']}/{stats['eligible_settled_count']}` "
                f"| `{stats['top1_hits']}/{stats.get('top1_evaluated_count', stats['eligible_settled_count'])}` ({_fmt_pct(stats['top1_rate'])}) / `{stats['top1_hits']}/{stats['settled_batch_count']}` ({_fmt_pct(stats['top1_rate_full_batch'])}) "
                f"| `{stats['top3_hits']}/{stats.get('top3_evaluated_count', stats['eligible_settled_count'])}` ({_fmt_pct(stats['top3_rate'])}) / `{stats['top3_hits']}/{stats['settled_batch_count']}` ({_fmt_pct(stats['top3_rate_full_batch'])}) "
                f"| `{stats['wdl_hits']}/{stats.get('wdl_evaluated_count', stats['eligible_settled_count'])}` ({_fmt_pct(stats['wdl_rate'])}) / `{stats['wdl_hits']}/{stats['settled_batch_count']}` ({_fmt_pct(stats['wdl_rate_full_batch'])}) "
                f"| `{tot['strict_full_win']}/{tot['non_push_count']}` ({_fmt_pct(tot['strict_full_win_rate'])}) "
                f"| {_fmt_pct(obs['total_ge_4_rate'])} / {_fmt_pct(obs['margin_ge_3_rate'])} / {_fmt_pct(obs['favorite_upset_rate'])} |"
            )

    error_taxonomy = report.get('score_error_taxonomy')
    if isinstance(error_taxonomy, dict):
        full_err = error_taxonomy.get('full_batch') or {}
        pool_err = error_taxonomy.get('selective_score_pool') or {}
        err_labels = {
            'HIT_TOP1': '首选命中 (`HIT_TOP1`)',
            'RANKING_ERROR': '排序误差：中Top3未中首选 (`RANKING_ERROR`)',
            'TOTAL_UNDERESTIMATED': '总球低估 (`TOTAL_UNDERESTIMATED`)',
            'TOTAL_OVERESTIMATED': '总球高估 (`TOTAL_OVERESTIMATED`)',
            'CLEAN_SHEET_MISS': '零封/双方进球判反 (`CLEAN_SHEET_MISS`)',
            'SPLIT_MISS': '主客比分分配错 (`SPLIT_MISS`)',
            'UNAVAILABLE': '不可用/未结算/弃权 (`UNAVAILABLE`)',
        }
        lines.extend([
            '',
            '### 赛后比分错误归因统计 (`score_error_taxonomy`)',
            '',
            '各类错误互斥统计；非 `UNAVAILABLE` 类别占比以已评估完场数为分母，极端长尾（实测总球 ≥ 6 或矩阵概率 < 1%）作为独立叠加标记另列。',
            '',
            '| 错误类别 | 全批（次数 / 占比） | 比分精选池 `SELECTIVE_SCORE_POOL`（次数 / 占比） |',
            '| --- | --- | --- |',
        ])
        full_cats = full_err.get('categories') or {}
        pool_cats = pool_err.get('categories') or {}
        for cat in ERROR_CATEGORIES:
            fc = full_cats.get(cat) or {'count': 0, 'rate': None}
            pc = pool_cats.get(cat) or {'count': 0, 'rate': None}
            lines.append(
                f"| {err_labels.get(cat, cat)} "
                f"| `{fc['count']}` ({_fmt_pct(fc['rate'])}) "
                f"| `{pc['count']}` ({_fmt_pct(pc['rate'])}) |"
            )
        lines.append(
            f"| 极端长尾叠加标记 (`is_extreme_tail`) "
            f"| `{full_err.get('extreme_tail_count', 0)}/{full_err.get('evaluated_count', 0)}` ({_fmt_pct(full_err.get('extreme_tail_rate'))}) "
            f"| `{pool_err.get('extreme_tail_count', 0)}/{pool_err.get('evaluated_count', 0)}` ({_fmt_pct(pool_err.get('extreme_tail_rate'))}) |"
        )

    lines.extend([
        '',
        '## 3. 逐场明细',
        '',
        '| 赛事 | 对阵 | KPI资格 | 分层 | 预警(HS/UP) | 展示预测(首选 / Top3 / 1X2 / 大小) | 实测赛果 | 命中(首选/Top3/1X2/大小) |',
        '| --- | --- | --- | --- | --- | --- | --- | --- |',
    ])
    def _fmt_hit(flag):
        return '-' if flag is None else ('Y' if flag else 'N')

    for m in report['matches']:
        pred_total = (
            f"{m['predicted_total_direction']} {m['predicted_total_line']}"
            if (m['predicted_total_line'] is not None and m['predicted_total_direction'] is not None)
            else '-'
        )
        if m['settled']:
            actual = m['actual_score']
        elif m.get('result_status') in (None, 'UNSETTLED', 'NOT_FINISHED'):
            actual = '未完场'
        else:
            actual = f"未结算({m['result_status']})"
        hits = (
            f"{_fmt_hit(m['exact_primary_hit'])}/"
            f"{_fmt_hit(m['top3_hit'])}/"
            f"{_fmt_hit(m['wdl_hit'])}/"
            f"{m['asian_total_outcome'] or '-'}"
            if m['settled'] else '-'
        )
        lines.append(
            f"| `{m['competition']}` | {m['home']} vs {m['away']} | `{m['kpi_bucket']}` | `{m['market_quality_tier']}` "
            f"| `{m['high_scoring_alert_level']}/{m['upset_alert_level']}` "
            f"| `{m['predicted_primary'] or '-'}` / `{','.join(m['predicted_top3']) or '-'}` / `{m['predicted_wdl'] or '-'}` / `{pred_total}` "
            f"| `{actual}` | `{hits}` |"
        )
    if report.get('market_diagnostics') is not None:
        lines.extend(market_diagnostics_markdown(report['market_diagnostics']))
    if 'selected_three_summary' in report:
        try:
            from runtime.research.selected_three_ledger import selected_three_markdown
        except ModuleNotFoundError:
            from research.selected_three_ledger import selected_three_markdown
        lines.extend(selected_three_markdown(report))
    return '\n'.join(lines) + '\n'


def _sanitize_freeze_root(freeze_root, data_repo):
    """Convert freeze_root to a repo-relative POSIX path without local host path leakage."""
    if not isinstance(freeze_root, str) or not freeze_root.strip():
        return freeze_root
    raw = freeze_root.strip()
    data_root = Path(data_repo).resolve()
    try:
        resolved = Path(raw).resolve()
        if resolved.is_relative_to(data_root):
            rel = resolved.relative_to(data_root).as_posix()
            return rel if rel and rel != '.' else DEFAULT_ISSUED_SUBDIR
    except (OSError, ValueError):
        pass
    posix_raw = raw.replace('\\', '/')
    lower = posix_raw.casefold()
    for marker in (f'/{DEFAULT_ISSUED_SUBDIR}', '/forecasts/'):
        idx = lower.rfind(marker)
        if idx != -1:
            return posix_raw[idx + 1:].strip('/')
    is_windows_abs = len(posix_raw) >= 2 and posix_raw[1] == ':' and posix_raw[0].isalpha()
    if is_windows_abs or posix_raw.startswith('/'):
        parts = [p for p in posix_raw.split('/') if p and not (len(p) == 2 and p[1] == ':')]
        if parts and parts[-1] == 'issued-analyses':
            return DEFAULT_ISSUED_SUBDIR
        return parts[-1] if parts else DEFAULT_ISSUED_SUBDIR
    return posix_raw.strip('/')


def _sanitize_report_for_archive(report, data_repo):
    """Return a deep copy of report with repo-relative paths safe for data-repo archival."""
    sanitized = copy.deepcopy(report)
    if 'freeze_root' in sanitized:
        sanitized['freeze_root'] = _sanitize_freeze_root(sanitized.get('freeze_root'), data_repo)
    return sanitized


def _review_content_sha(report):
    return digest({key: value for key, value in report.items() if key != 'generated_at'})


def archive_review_report(
    report,
    data_repo,
    *,
    review_id=None,
    dest_subdir=DEFAULT_REVIEWS_SUBDIR,
    commit=True,
    push=True,
    commit_message=None,
):
    """Append a sanitized JSON+Markdown post-match review into data_repo, commit --only, and push."""
    data_repo = Path(data_repo).resolve()
    if not data_repo.is_dir():
        raise FileNotFoundError(f'data repository not found: {data_repo}')
    if not isinstance(report, dict) or 'overall' not in report:
        raise ValueError('valid review report object required')
    reject_credentials(report)

    sanitized_report = _sanitize_report_for_archive(report, data_repo)
    content_sha = _review_content_sha(sanitized_report)
    mode = sanitized_report.get('mode') or ('top3' if sanitized_report.get('track') == 'top3-selection' else 'batch')
    resolved_id = review_id if review_id is not None else f'{mode}-{content_sha[:16]}'
    if not isinstance(resolved_id, str) or not resolved_id.strip() or any(
        bad in resolved_id for bad in ('/', '\\', '..')
    ):
        raise ValueError(f'invalid review_id: {resolved_id}')

    json_rel = (Path(dest_subdir) / f'{resolved_id}.json').as_posix()
    md_rel = (Path(dest_subdir) / f'{resolved_id}.md').as_posix()

    written = []
    skipped = []
    commit_sha = None
    pushed = False
    target_rels = [json_rel, md_rel]

    with exclusive_lock(_archive_lock_path(data_repo)):
        json_path = data_repo / json_rel
        original = sanitized_report
        if json_path.exists():
            json_bytes = json_path.read_bytes()
            try:
                original = json.loads(json_bytes)
                if not isinstance(original, dict) or _review_content_sha(original) != content_sha:
                    raise ValueError('review content differs')
            except ValueError as exc:
                raise FileExistsError(f'refusing to overwrite differing immutable review: {json_rel}') from exc
        else:
            json_bytes = (json.dumps(original, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        md_bytes = render_markdown(original).encode('utf-8')
        for rel, content in ((json_rel, json_bytes), (md_rel, md_bytes)):
            if _append_only_write_bytes(data_repo / rel, content):
                written.append(rel)
            else:
                skipped.append(rel)

        if commit or push:
            ov = sanitized_report['overall']
            msg = commit_message or (
                f"Archive post-match review {resolved_id} "
                f"(settled {ov.get('settled_batch_count', 0)}/{ov.get('total_batch_count', 0)})"
            )
            commit_sha = _commit_and_push_archive(data_repo, target_rels, msg, push=push)
            pushed = push

    return {
        'version': VERSION,
        'archived_at': datetime.now(SHANGHAI_TZ).isoformat(),
        'data_repo': str(data_repo),
        'review_id': resolved_id,
        'json_file': json_rel,
        'markdown_file': md_rel,
        'written_files': written,
        'skipped_files': skipped,
        'commit_sha': commit_sha,
        'pushed': pushed,
    }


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
    p_rev.add_argument('--mode', choices=['batch', 'top3'], default='batch')
    p_rev.add_argument('--display-receipts', help='经独立留存的首次实际展示回执 JSON')
    p_rev.add_argument('--results', default=None, help='JSON or JSONL file of settled regulation-90 match results')
    p_rev.add_argument('--fetch-espn', action='store_true', help='Fetch settled regulation-90 scores from ESPN scoreboards')
    p_rev.add_argument('--stage', default='prematch')
    p_rev.add_argument('--track', default=None)
    p_rev.add_argument('--revision-policy', choices=['first', 'latest'], default='first')
    p_rev.add_argument('--out', default=None, help='Optional output path for JSON review report')
    p_rev.add_argument('--markdown-out', default=None, help='Optional output path for Markdown review report')
    p_rev.add_argument('--archive-data-repo', default=None,
                       help='Auto-archive review JSON+MD to Football-Analysis-Data, commit --only, and push')
    p_rev.add_argument('--review-id', default=None, help='Filename stem when archiving review to data repo')
    p_rev.add_argument('--no-push', action='store_true', help='Commit archived review locally without git push')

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

    if args.mode == 'top3':
        try:
            from runtime.single_model_review import resolve_top3_eval_records, review_top3_selections
        except ModuleNotFoundError:
            from single_model_review import resolve_top3_eval_records, review_top3_selections
        results = CertifiedResultMap()
        if args.fetch_espn:
            resolved, _ = resolve_top3_eval_records(args.freeze_root, revision_policy=args.revision_policy, include_first_for_fetch=True)
            results.merge(fetch_espn_results(resolved))
        if args.results:
            results.merge(load_results(args.results))
        report = review_top3_selections(
            args.freeze_root,
            results,
            revision_policy=args.revision_policy,
            display_receipts=args.display_receipts,
        )
    else:
        results = CertifiedResultMap()
        if args.fetch_espn:
            verified = iter_freeze_records(args.freeze_root, stage=args.stage, track=args.track)
            selected = _batch_result_targets(verified, revision_policy=args.revision_policy)
            results.merge(fetch_espn_results(selected))
        if args.results:
            results.merge(load_results(args.results))
        report = evaluate_freezes(
            args.freeze_root,
            results,
            stage=args.stage,
            track=args.track,
            revision_policy=args.revision_policy,
            display_receipts=args.display_receipts,
        )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if args.markdown_out:
        md_path = Path(args.markdown_out)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render_markdown(report), encoding='utf-8')
    if args.archive_data_repo:
        receipt = archive_review_report(
            report,
            args.archive_data_repo,
            review_id=args.review_id,
            commit=True,
            push=not args.no_push,
        )
        print(json.dumps({'overall': review_console_summary(report), 'archive_receipt': receipt}, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(review_console_summary(report), ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
