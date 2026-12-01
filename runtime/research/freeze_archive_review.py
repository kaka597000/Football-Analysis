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
    from runtime.quote_contract import has_proxy_time_metadata, quote_time_authenticity
    from runtime.research.analysis_freeze import aware, digest, reject_credentials, verify
    from runtime.research.score_distribution_audit import resolve_top3_item_references, validate_displayed_top3
    from runtime.storage_lock import exclusive_lock
except ModuleNotFoundError:
    from quote_contract import has_proxy_time_metadata, quote_time_authenticity
    from research.analysis_freeze import aware, digest, reject_credentials, verify
    from research.score_distribution_audit import resolve_top3_item_references, validate_displayed_top3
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
FINAL_REGULATION_STATUSES = {
    None,
    '',
    'final',
    'ft',
    'full_time',
    'status_full_time',
    'completed',
}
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
        rec = item['record'] if isinstance(item, dict) and 'record' in item else item
        if not isinstance(rec, dict):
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
            payload = chosen.get('payload') or {}
            if (payload.get('revoked') is True
                    or str(payload.get('status', '')).upper() in REVOKED_STATUSES):
                continue
        selected.append(chosen)
    selected.sort(key=lambda r: ((r.get('fixture') or {}).get('kickoff_at', ''), r.get('match_id', '')))
    return selected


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
    if has_proxy_time_metadata(payload):
        reasons.append('PROXY_OR_UNVERIFIED_QUOTE_TIME_BASIS')

    sources = [src for src in (fixture, payload.get('input')) if isinstance(src, dict)]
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
    available = sum(1 for r in rows if r['status'] == 'AVAILABLE')
    eligible_rows = [r for r in rows if r['status'] == 'AVAILABLE' and r['formal_kpi_eligible'] is True]
    informal_rows = [r for r in rows if r['status'] == 'AVAILABLE' and r['formal_kpi_eligible'] is not True]
    abstained_rows = [r for r in rows if r['status'] != 'AVAILABLE']

    settled = [r for r in rows if r['settled']]
    settled_eligible = [
        r for r in settled
        if r['status'] == 'AVAILABLE' and (r['formal_kpi_eligible'] is True or not require_formal_kpi)
    ]
    settled_informal = [r for r in settled if r['status'] == 'AVAILABLE' and r['formal_kpi_eligible'] is not True]
    settled_abstained = [r for r in settled if r['status'] != 'AVAILABLE']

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

    return {
        'total_batch_count': total_batch,
        'issued_count': total_batch,
        'eligible_count': elig_count,
        'formal_kpi_eligible_count': len(eligible_rows),
        'available_count': available,
        'informal_research_count': len(informal_rows),
        'abstained_count': len(abstained_rows),
        'coverage': _safe_rate(elig_count, total_batch),
        'available_coverage': _safe_rate(available, total_batch),
        'settled_batch_count': len(settled),
        'settled_count': len(settled),
        'eligible_settled_count': elig_settled_count,
        'settled_available_count': elig_settled_count,
        'informal_settled_count': len(settled_informal),
        'abstained_settled_count': len(settled_abstained),
        'unsettled_count': total_batch - len(settled),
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
):
    """Evaluate selected verified single-model records against 90-minute results."""
    veto_all, vetoed_ids = _batch_manifest_vetoes(freeze_root if track != 'top3-selection' else None)
    rows = []
    for rec in selected_records:
        _guard_legacy_dual_model(rec, track=track)
        fixture = rec.get('fixture') or {}
        payload = rec.get('payload') or {}
        validate_displayed_top3(payload)
        mid = rec['match_id']
        res = results_by_match_id.get(mid)
        status = payload.get('status', 'UNKNOWN')
        vetoed = veto_all or mid in vetoed_ids or rec.get('freeze_id') in vetoed_ids
        formal_ok, formal_reasons = _evaluate_formal_kpi_eligibility(
            rec,
            batch_formal_kpi_eligible=False if vetoed else batch_formal_kpi_eligible,
        )
        kpi_bucket = (
            'abstain' if status != 'AVAILABLE'
            else ('formal_kpi' if formal_ok else 'informal_research')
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

        alerts = payload.get('match_alerts') or {}
        hs_alert = alerts.get('high_scoring_alert') or {}
        up_alert = alerts.get('upset_alert') or {}
        hs_level = hs_alert.get('level') if hs_alert.get('status') == 'AVAILABLE' else 'unavailable'
        up_level = up_alert.get('level') if up_alert.get('status') in ('AVAILABLE', 'NO_CLEAR_FAVORITE') else 'unavailable'

        raw_top3 = payload.get('displayed_top3', payload.get('decoupled_top3', payload.get('top3')))
        top3 = [str(s).strip() for s in raw_top3 if not _is_abstain_value(s)] if isinstance(raw_top3, list) else []
        raw_cons_top3 = payload.get('consensus_top3') if 'consensus_top3' in payload else top3
        cons_top3 = [str(s).strip() for s in raw_cons_top3 if not _is_abstain_value(s)] if isinstance(raw_cons_top3, list) else []

        raw_primary = payload.get('primary')
        primary = None if _is_abstain_value(raw_primary) else str(raw_primary).strip()

        raw_wdl = payload.get('wdl')
        pred_wdl = (
            None if _is_abstain_value(raw_wdl)
            else _WDL_MAP.get(str(raw_wdl).strip().casefold(), _WDL_MAP.get(str(raw_wdl).strip()))
        )

        wdl_probs = payload.get('wdl_probabilities') or {}
        fwt = payload.get('full_win_total') or {}
        raw_line = fwt.get('line')
        total_line = None if _is_abstain_value(raw_line) else raw_line
        raw_total_dir = fwt.get('strict_full_win_direction')
        total_dir = (
            None if _is_abstain_value(raw_total_dir)
            else _TOTAL_DIR_MAP.get(str(raw_total_dir).strip().casefold(), _TOTAL_DIR_MAP.get(str(raw_total_dir).strip()))
        )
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
            'formal_kpi_eligible': formal_ok,
            'formal_kpi_ineligible_reasons': formal_reasons,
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
            'underlying_model_primary': payload.get('underlying_model_primary', primary),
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
                if total_line is not None and total_dir in ('over', 'under'):
                    row['asian_total_outcome'] = settle_asian_total(res['total_goals'], total_line, total_dir)
        rows.append(row)

    informal_rows = [r for r in rows if r['kpi_bucket'] == 'informal_research']
    eligibility_buckets = {}
    for bucket_name, req_formal in (
        ('formal_kpi', True),
        ('informal_research', False),
        ('abstain', True),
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
        'legacy_dual_model_archive_tag': LEGACY_ARCHIVE_TAG,
        'overall': _summarize_rows(rows, require_formal_kpi=True),
        'informal_research': _summarize_rows(informal_rows, require_formal_kpi=False),
        'buckets': {
            'formal_kpi_eligibility': eligibility_buckets,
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
    batch_formal_kpi_eligible=None,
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
        batch_formal_kpi_eligible=batch_formal_kpi_eligible,
    )


def _fmt_pct(value):
    return f'{value * 100:.1f}%' if value is not None else '-'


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
        '## 1. 总体汇总（双分母并列）',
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

    lines.extend(['', '## 2. 自动分桶统计'])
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
        actual = m['actual_score'] if m['settled'] else '未完场'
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
        results = {}
        if args.fetch_espn:
            resolved, _ = resolve_top3_eval_records(args.freeze_root, revision_policy=args.revision_policy)
            results.update(fetch_espn_results(resolved))
        if args.results:
            results.update(load_results(args.results))
        report = review_top3_selections(
            args.freeze_root,
            results,
            revision_policy=args.revision_policy,
        )
    else:
        results = {}
        if args.fetch_espn:
            verified = iter_freeze_records(args.freeze_root, stage=args.stage, track=args.track)
            selected = _select_records(verified, revision_policy=args.revision_policy)
            results.update(fetch_espn_results(selected))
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
    if args.archive_data_repo:
        receipt = archive_review_report(
            report,
            args.archive_data_repo,
            review_id=args.review_id,
            commit=True,
            push=not args.no_push,
        )
        print(json.dumps({'overall': report['overall'], 'archive_receipt': receipt}, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(report['overall'], ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
