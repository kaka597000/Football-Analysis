"""Attach retained, identity-bound multi-book market bundles to prematch inputs.

This reader makes no network request and writes no freeze. It verifies retained
snapshot and source bytes again; provider adapters remain responsible for the
truthful interpretation of their source identity and quote timestamp fields.

Both `attach_market_bundle()` and the backward-compatible `attach_total_quote()`
collect all verified same-match 1X2 and same-line totals quotes within the locked
1-hour pre-cutoff window into `fixture['market_snapshots']` so WCPP-SHARP-KERNEL-1
can pool sharp bookmakers for Tier 1 consensus. Earlier verified captures can
supply separate 1X2 history for the upset alert.
"""
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path

try:
    from runtime.quote_contract import canonical_bookmaker as _canonical_bookmaker
    from runtime.quote_contract import (
        CAPTURE_CLOCK_FIELDS, aware, capture_receipt_fields, digest, has_proxy_time_metadata, is_certified_quote_host,
        normalize_host, public_url, quote_audit, quote_time_authenticity, retained_capture_time,
        safe_content, snapshot,
    )
except ModuleNotFoundError:
    from quote_contract import canonical_bookmaker as _canonical_bookmaker
    from quote_contract import (
        CAPTURE_CLOCK_FIELDS, aware, capture_receipt_fields, digest, has_proxy_time_metadata, is_certified_quote_host,
        normalize_host, public_url, quote_audit, quote_time_authenticity, retained_capture_time,
        safe_content, snapshot,
    )


MAXIMUM_QUOTE_AGE_SECONDS = 3600
ALERT_HISTORY_LOOKBACK = timedelta(hours=24)
SHARP_BOOKMAKER_ORDER = ('pinnacle', 'betfair exchange', 'betfair', 'bet365')
TIER1_MIN_SHARP_BOOKS = 2
TIER1_MAX_H2H_OVERROUND = 1.05
_AUX_RECEIPTS = (('identity_evidence', 'identity_receipt', 'identity'),
                 ('provider_event_evidence', 'provider_event_receipt', 'events'))
_CAPTURE_PROVENANCE = (
    'capture_receipt', 'identity_receipt', 'provider_event_receipt', 'origin_cutoff_at',
    'origin_created_at', 'origin_market_max_age_seconds', 'origin_snapshot_sha256', 'origin_channel_created_at',
)


def _sharp_family(name):
    if not isinstance(name, str):
        return None
    key = _canonical_bookmaker(name).strip().casefold()
    if key == 'pinnacle':
        return 'pinnacle'
    if key in ('betfair', 'betfair exchange'):
        return 'betfair'
    if key == 'bet365':
        return 'bet365'
    return None


def _market_kind(raw_market):
    if not isinstance(raw_market, str):
        return None
    key = raw_market.strip().casefold()
    if key in ('h2h', '1x2'):
        return '1x2'
    if key == 'totals':
        return 'totals'
    return None


def _valid_odds(odds, expected):
    return (
        isinstance(odds, dict)
        and set(odds) == expected
        and all(type(v) in (int, float) and math.isfinite(v) and v > 1.0 for v in odds.values())
    )


def _source_bytes(root, metadata):
    relative = Path(metadata['file'])
    path = (root / relative).resolve()
    if relative.is_absolute() or not path.is_relative_to(root.resolve()):
        raise ValueError('retained source path outside channel')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != metadata['sha256']:
        raise ValueError('retained source checksum mismatch')
    public_url(metadata['url'])
    return raw


def _source(root, metadata, cutoff):
    _source_bytes(root, metadata)
    if aware(metadata['captured_at']) > cutoff:
        raise ValueError('retained source unavailable at cutoff')


def _matches(target, fixture):
    keys = {'match_id': 'match_id', 'cohort': 'cohort', 'stage': 'stage',
            'home_id': 'home', 'away_id': 'away'}
    if any(not target.get(a) or target[a] != fixture.get(b) for a, b in keys.items()):
        return False
    if fixture.get('competition') and target.get('competition') != fixture['competition']:
        return False
    return aware(target['kickoff_at']) == aware(fixture['kickoff_at'])


def _snapshot_dedup_key(row):
    odds = row.get('decimal_odds') or {}
    return (
        str(row.get('bookmaker', '')).strip().casefold(),
        row.get('market'),
        row.get('line'),
        row.get('provider_match_id'),
        row.get('source_sha256'),
        row.get('query_time'),
        row.get('quoted_at'),
        tuple(sorted(odds.items())),
    )


def _market_snapshot_row(row, match_id, market):
    value, evidence = row['value'], row['evidence']
    result = {
        'match_id': match_id,
        'provider_match_id': row.get('provider_match_id') or f"{row['provider']}:{match_id}",
        'provider': row['provider'],
        'bookmaker': _canonical_bookmaker(value['bookmaker']),
        'market': market,
        'period': row.get('period', 'regulation_90'),
        'line': None if market == '1x2' else value['line'],
        'decimal_odds': dict(value['odds']),
        'quoted_at': value['quoted_at'],
        'query_time': row['observed_at'],
        'source_url': evidence['url'],
        'source_sha256': evidence['sha256'],
    }
    basis = value.get('quote_time_basis')
    if isinstance(basis, str) and basis.strip():
        result['quote_time_basis'] = basis
        for key in ('identity_alias_review', 'identity_alias_reviews'):
            if row.get(key):
                result[key] = row[key]
    return result


def _unique_metadata_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('ambiguous source metadata fields')
    return result


def _channel_source_metadata(root):
    path = root / 'source-metadata.json'
    try:
        if not path.exists() and not path.is_symlink():
            return None
        if path.is_file() and path.resolve().is_relative_to(root.resolve()):
            parsed = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_metadata_object)
            if isinstance(parsed, dict):
                return parsed
    except (OSError, RecursionError, ValueError):
        pass
    return {}


def _capture_receipt(metadata, cutoff, *, expected=None, records=None):
    if has_proxy_time_metadata(metadata):
        raise ValueError('invalid retained capture timing')
    captured_at = retained_capture_time(metadata, cutoff=cutoff, expected=expected)
    embedded = capture_receipt_fields(metadata.get('capture_receipt', metadata))
    if records is None:
        return embedded

    matches = [entry for entry in records if isinstance(entry, dict) and entry.get('file') == metadata['file']]
    if len(matches) != 1:
        raise ValueError('missing or ambiguous channel capture metadata')
    original, = matches
    if (original.get('sha256') != metadata['sha256'] or original.get('url') != metadata['url']
            or has_proxy_time_metadata(original)):
        raise ValueError('channel metadata disagrees with retained source')
    retained_capture_time(original, cutoff=cutoff, expected=captured_at)
    receipt = capture_receipt_fields(original.get('capture_receipt', original))
    if 'captured_at' not in metadata and 'capture_receipt' not in metadata:
        # Legacy odds observations projected requested_at into request_started_at.
        return receipt
    for key in CAPTURE_CLOCK_FIELDS:
        if embedded.get(key) is not None and receipt.get(key) is not None and aware(embedded[key]) != aware(receipt[key]):
            raise ValueError('conflicting original capture metadata')
        if receipt.get(key) is None and key in embedded:
            receipt[key] = embedded[key]
    return receipt


def _inline_capture(root, metadata, receipt, *, payload_cache=None):
    key = (root.resolve(), metadata['file'], metadata['sha256'], metadata['url'])
    if payload_cache is not None and key in payload_cache:
        payload = payload_cache[key]
    else:
        payload = _source_bytes(root, metadata).decode('utf-8')
        safe_content(json.loads(payload), allow_business_key=True)
        if payload_cache is not None:
            payload_cache[key] = payload
    return dict(receipt, payload=payload)


def _history_evidence_compatible(pool, additions):
    for sha, entry in additions.items():
        if sha not in pool:
            continue
        existing = pool[sha]
        if (not isinstance(existing, dict)
                or existing.get('sha256', sha) != sha
                or existing.get('url') != entry['url']
                or not isinstance(existing.get('payload'), str)
                or existing['payload'] != entry['payload']
                or hashlib.sha256(existing['payload'].encode('utf-8')).hexdigest() != sha):
            return False
    return True


def _alert_origin(channel, saved, cutoff):
    if (channel.get('tls_verification_disabled') or channel.get('quote_time_inferred_from_capture')
            or has_proxy_time_metadata(saved.get('claims'))):
        return None
    origin = {
        'origin_cutoff_at': saved['target']['cutoff_at'],
        'origin_created_at': saved['created_at'],
        'origin_market_max_age_seconds': saved['policy']['market_max_age_seconds'],
        'origin_snapshot_sha256': saved['snapshot_sha256'],
    }
    if 'created_at' in channel:
        try:
            if not aware(saved['created_at']) <= aware(channel['created_at']) <= cutoff:
                return None
        except ValueError:
            return None
        origin['origin_channel_created_at'] = channel['created_at']
    return origin


def _alert_capture_receipts(row, origin_cutoff, source_metadata):
    receipts = {}
    for evidence_key, receipt_key, source in (('evidence', 'capture_receipt', 'odds'), *_AUX_RECEIPTS):
        if evidence_key in row:
            records = source_metadata.get(source, ()) if source_metadata is not None else None
            if isinstance(records, dict):
                records = (records,)
            if source_metadata is not None and not isinstance(records, (list, tuple)):
                raise ValueError('invalid channel capture metadata')
            expected = aware(row['observed_at']) if source == 'odds' else None
            receipts[receipt_key] = _capture_receipt(row[evidence_key], origin_cutoff, expected=expected, records=records)
    return receipts


def _history_group(row):
    return (normalize_host(row['source_url']), row['provider_match_id'],
            _canonical_bookmaker(row['bookmaker']).strip().casefold())


def _compatible_capture_proof(proof, receipt, cutoff, *, shared_cutoff=None):
    if (not isinstance(proof, dict) or not isinstance(receipt, dict)
            or proof.get('sha256', receipt['sha256']) != receipt['sha256']):
        return False
    try:
        same_capture = True
        if 'capture_receipt' in proof or any(key in proof for key in CAPTURE_CLOCK_FIELDS):
            expected = retained_capture_time(receipt, cutoff=cutoff)
            actual = retained_capture_time(proof, cutoff=shared_cutoff or cutoff)
            same_capture = actual == expected
            if not same_capture and shared_cutoff is None:
                return False
        if same_capture and (
            proof.get('url', receipt['url']) != receipt['url']
            or any(proof.get(key) is not None and receipt.get(key) is not None and aware(proof[key]) != aware(receipt[key])
                   for key in CAPTURE_CLOCK_FIELDS)
        ):
            return False
        if 'payload' in proof:
            payload = proof['payload']
            checksum = hashlib.sha256(payload.encode('utf-8')).hexdigest() if isinstance(payload, str) else digest(payload)
            return checksum == receipt['sha256']
        return 'file' not in proof
    except (TypeError, ValueError):
        return False


def _restore_capture_provenance(existing, fresh, saved_evidence, cutoff):
    receipt = fresh.get('capture_receipt')
    if fresh['market'] != '1x2' or not isinstance(receipt, dict):
        return
    identity_fields = ('source_url', 'provider', 'match_id', 'period', 'quote_time_basis')
    matches = [row for row in existing if all(row.get(key) == fresh.get(key) for key in identity_fields)]
    if not matches:
        return
    origin_cutoff, captured = aware(fresh['origin_cutoff_at']), aware(fresh['query_time'])
    sha = fresh['source_sha256']
    if (isinstance(saved_evidence, dict) and sha in saved_evidence
            and not _compatible_capture_proof(saved_evidence[sha], receipt, origin_cutoff, shared_cutoff=cutoff)):
        # The live byte cache can replace metadata about this response on reattach.
        for row in matches:
            row['capture_receipt'] = None
        return
    provenance = {key: fresh[key] for key in _CAPTURE_PROVENANCE if key in fresh}
    if not any(provenance.keys() - row.keys() for row in matches):
        return
    for row in matches:
        if any(key in row and (key not in provenance or row[key] != provenance[key]) for key in _CAPTURE_PROVENANCE):
            return
        try:
            retained_capture_time(row, cutoff=origin_cutoff, expected=captured)
        except ValueError:
            return
        proof_fields = (('source_evidence', 'capture_receipt'), ('evidence', 'capture_receipt'),
                        *((key, receipt_key) for key, receipt_key, _ in _AUX_RECEIPTS))
        if any(key in row and not _compatible_capture_proof(row[key], provenance.get(receipt_key), origin_cutoff)
               for key, receipt_key in proof_fields):
            return
    for row in matches:
        for key, value in provenance.items():
            row.setdefault(key, value)


def _retain_alert_history(result, archives, cutoff):
    """Keep exact archived 1X2 captures available before a comparable live quote."""
    context = result.get('source_evidence', {})
    if not archives or not isinstance(context, dict):
        return
    history = context.get('alert_history_1x2', [])
    if not isinstance(history, list):
        return
    existing_evidence = context.get('alert_history_evidence', {})
    if not isinstance(existing_evidence, dict):
        return
    anchors = defaultdict(list)
    seen = set()
    oldest_live_quote = cutoff - timedelta(seconds=MAXIMUM_QUOTE_AGE_SECONDS)
    for row in result.get('market_snapshots') or ():
        try:
            if (row['market'] != '1x2' or row.get('line') is not None
                    or row.get('match_id') != result['match_id']
                    or row.get('period', 'regulation_90') != 'regulation_90'):
                continue
            key = _snapshot_dedup_key(row)
            quote, capture = aware(row['quoted_at']), aware(row['query_time'])
            if oldest_live_quote <= quote < capture <= cutoff:
                anchors[_history_group(row)].append((quote, capture, row['source_sha256']))
                seen.add(key)
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    if not anchors:
        return

    retained = []
    staged_evidence = dict(existing_evidence)
    payload_cache = {}
    oldest_history_quote = cutoff - ALERT_HISTORY_LOOKBACK
    for root, source_metadata, origin_provenance, saved, rows in archives:
        origin = saved['target']
        origin_cutoff = aware(origin['cutoff_at'])
        age_limit = saved['policy']['market_max_age_seconds']
        available_at = aware(origin_provenance.get('origin_channel_created_at', saved['created_at']))
        try:
            checked = snapshot(rows, origin, root, provider=saved['provider'],
                               market_max_age_seconds=age_limit, now=aware(saved['created_at']))
        except (OSError, AttributeError, KeyError, TypeError, ValueError):
            continue
        origin_fixture = dict(origin, home=origin['home_id'], away=origin['away_id'])
        for row in checked['observations']:
            if (row['field'] != 'market_quote' or row['value']['market'] != 'h2h'
                    or row['value'].get('line') is not None or has_proxy_time_metadata(row)):
                continue
            try:
                snap = _market_snapshot_row(row, result['match_id'], '1x2')
                quote, capture = aware(snap['quoted_at']), aware(snap['query_time'])
                key = _snapshot_dedup_key(snap)
                if quote < oldest_history_quote or key in seen:
                    continue
                if not any(
                    quote < final_quote and capture < final_capture and available_at <= final_capture
                    and snap['source_sha256'] != final_sha
                    for final_quote, final_capture, final_sha in anchors.get(_history_group(snap), ())
                ):
                    continue
                receipts = _alert_capture_receipts(row, origin_cutoff, source_metadata)
                quote_inline = _inline_capture(root, row['evidence'], receipts['capture_receipt'],
                                               payload_cache=payload_cache)
                probe = dict(snap, source_evidence=quote_inline)
                additions = {
                    receipts['capture_receipt']['sha256']: {
                        'sha256': receipts['capture_receipt']['sha256'],
                        'url': receipts['capture_receipt']['url'],
                        'payload': quote_inline['payload'],
                    },
                }
                for aux_key, receipt_key, _ in _AUX_RECEIPTS:
                    if aux_key in row:
                        aux_inline = _inline_capture(root, row[aux_key], receipts[receipt_key],
                                                     payload_cache=payload_cache)
                        probe[aux_key] = aux_inline
                        aux_sha = receipts[receipt_key]['sha256']
                        aux_entry = {
                            'sha256': aux_sha,
                            'url': receipts[receipt_key]['url'],
                            'payload': aux_inline['payload'],
                        }
                        if aux_sha in additions and additions[aux_sha] != aux_entry:
                            raise ValueError('conflicting alert history evidence within capture')
                        additions[aux_sha] = aux_entry
                if not quote_time_authenticity(origin_fixture, probe)['authentic']:
                    continue
                if not _history_evidence_compatible(staged_evidence, additions):
                    continue
                for sha, entry in additions.items():
                    staged_evidence.setdefault(sha, entry)
                snap.update(origin_provenance, **receipts)
                retained.append(snap)
                seen.add(key)
            except (OSError, AttributeError, KeyError, TypeError, ValueError):
                continue
    if retained:
        context['alert_history_1x2'] = history + [row for row in retained if row not in history]
        context['alert_history_evidence'] = staged_evidence
        result['source_evidence'] = context


def attach_market_bundle(fixture, market_dir, *, provider_order=(), bookmaker_order=(), now=None):
    """Attach primary total_quote plus all verified same-match 1X2 & same-line totals snapshots.

    Preference lists are operational, fixed before inference. When ``bookmaker_order``
    is omitted, aligned two-market sharp books (pinnacle / betfair exchange / betfair /
    bet365) are preferred before lexical order. Every verified 1X2 quote and every
    verified same-line totals quote within the 1-hour pre-cutoff window is appended to
    ``result['market_snapshots']`` alongside explicit rejection diagnostics.
    A comparable earlier 1X2 capture can populate ``source_evidence.alert_history_1x2``.
    """
    now = now or datetime.now(timezone.utc)
    cutoff, kickoff = aware(fixture['cutoff_at']), aware(fixture['kickoff_at'])
    if not cutoff <= now < kickoff:
        raise ValueError('market attachment requires an actual prematch cutoff')
    target = dict(fixture, home_id=fixture['home'], away_id=fixture['away'])
    result = deepcopy(fixture)
    excluded = Counter()
    rejected_quotes = []
    total_candidates = []
    h2h_candidates = []
    history_archives = []
    source_evidence = {}
    aux_hashes_by_source = defaultdict(set)
    files = sorted(Path(market_dir).rglob('market-channel.json'))

    for path in files:
        try:
            channel = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(channel, dict):
                raise ValueError('market channel object required')
            if channel.get('retrospective_identity_replay'):
                excluded['RETROSPECTIVE_IDENTITY_REPLAY'] += 1
                continue
            retained = channel.get('snapshots', [])
            if (not isinstance(retained, list)
                    or retained and channel.get('schema') != 'WCPP-MARKET-CHANNEL-1'):
                raise ValueError('market snapshots must be a list')
        except (OSError, ValueError, TypeError):
            excluded['INVALID_MARKET_CHANNEL'] += 1
            continue

        source_metadata = _channel_source_metadata(path.parent) if retained else None
        for saved in retained:
            try:
                if (saved.get('schema') != 'WCPP-V2-FEATURE-SNAPSHOT-1'
                        or saved.get('snapshot_sha256') != digest({k: v for k, v in saved.items()
                                                                   if k != 'snapshot_sha256'})):
                    raise ValueError('retained snapshot checksum mismatch')
                if not _matches(saved['target'], fixture):
                    excluded['FIXTURE_IDENTITY_OR_STAGE_MISMATCH'] += 1
                    continue
                if saved.get('claims', {}).get('retrospective_identity_replay'):
                    excluded['RETROSPECTIVE_IDENTITY_REPLAY'] += 1
                    continue
                origin_cutoff = aware(saved['target']['cutoff_at'])
                origin_created = aware(saved['created_at'])
                if not origin_cutoff <= origin_created <= cutoff:
                    raise ValueError('snapshot unavailable at prediction cutoff')
                age_limit = saved['policy']['market_max_age_seconds']
                if type(age_limit) not in (int, float) or not 0 <= age_limit <= MAXIMUM_QUOTE_AGE_SECONDS:
                    raise ValueError('source freshness policy exceeds locked one-hour limit')

                rows = []
                for row in saved['observations']:
                    if row['field'] == 'market_quote':
                        reviews = list(row.get('identity_alias_reviews', ()))
                        if row.get('identity_alias_review'):
                            reviews.append(row['identity_alias_review'])
                        if any(aware(review['reviewed_at']) > cutoff for review in reviews):
                            excluded['ALIAS_REVIEW_AFTER_CUTOFF'] += 1
                            continue
                        if any(row.get(key, {}).get('capture_time_basis') == 'legacy_query_time_proxy_REPLAY_ONLY'
                               for key in ('identity_evidence', 'provider_event_evidence', 'evidence')):
                            excluded['REPLAY_ONLY_CAPTURE_TIME'] += 1
                            continue
                        _source(path.parent, row['identity_evidence'], cutoff)
                        # Infer and API-Football odds bind only an event ID. Their retained
                        # events/fixtures response supplies the provider teams/league/kickoff link.
                        if row['provider'] in ('infersports', 'api-football') or 'provider_event_evidence' in row:
                            _source(path.parent, row['provider_event_evidence'], cutoff)
                    rows.append(row)

                checked = snapshot(rows, target, path.parent, provider=saved['provider'],
                                   market_max_age_seconds=age_limit, now=now)
                excluded.update(checked['excluded'])
                origin_provenance = _alert_origin(channel, saved, cutoff)
                if origin_provenance and cutoff - ALERT_HISTORY_LOOKBACK <= origin_cutoff < cutoff:
                    history_archives.append((path.parent, source_metadata, origin_provenance, saved, rows))

                # Record per-row freshness/cutoff rejections for transparent auditing.
                retained_digests = {digest(r) for r in checked['observations']}
                for row in rows:
                    if row.get('field') != 'market_quote' or digest(row) in retained_digests:
                        continue
                    val = row.get('value') or {}
                    try:
                        q_dt = aware(val.get('quoted_at'))
                        obs_dt = aware(row.get('observed_at'))
                        if obs_dt > cutoff:
                            reason = 'CAPTURED_AFTER_CUTOFF'
                        elif (cutoff - q_dt).total_seconds() > age_limit:
                            reason = 'STALE_OVER_WINDOW'
                        else:
                            reason = 'EXCLUDED_BY_SNAPSHOT_POLICY'
                    except (ValueError, TypeError):
                        reason = 'INVALID_QUOTE_TIMESTAMP'
                    rejected_quotes.append({
                        'reason': reason,
                        'provider': row.get('provider'),
                        'bookmaker': _canonical_bookmaker(val.get('bookmaker')),
                        'market': _market_kind(val.get('market')) or val.get('market'),
                        'line': val.get('line'),
                        'quoted_at': val.get('quoted_at'),
                    })

                for row in checked['observations']:
                    if row['field'] != 'market_quote':
                        continue
                    value, evidence = row['value'], row['evidence']
                    market_kind = _market_kind(value.get('market'))
                    if market_kind is None:
                        excluded['UNSUPPORTED_MARKET'] += 1
                        continue
                    bookmaker = _canonical_bookmaker(value['bookmaker'])
                    quoted_dt = aware(value['quoted_at'])
                    query_dt = aware(row['observed_at'])
                    if not (quoted_dt <= query_dt <= cutoff < kickoff):
                        excluded['QUOTE_CAPTURE_CUTOFF_CONFLICT'] += 1
                        rejected_quotes.append({
                            'reason': 'QUOTE_CAPTURE_CUTOFF_CONFLICT',
                            'provider': row['provider'],
                            'bookmaker': bookmaker,
                            'market': market_kind,
                            'line': value.get('line'),
                            'quoted_at': value.get('quoted_at'),
                        })
                        continue
                    if (cutoff - quoted_dt).total_seconds() > MAXIMUM_QUOTE_AGE_SECONDS:
                        excluded['STALE_OVER_1H'] += 1
                        rejected_quotes.append({
                            'reason': 'STALE_OVER_1H',
                            'provider': row['provider'],
                            'bookmaker': bookmaker,
                            'market': market_kind,
                            'line': value.get('line'),
                            'quoted_at': value.get('quoted_at'),
                        })
                        continue

                    snap_row = _market_snapshot_row(row, fixture['match_id'], market_kind)
                    provider_match_id = snap_row['provider_match_id']
                    if 'quote_time_basis' in snap_row:
                        checksum = evidence['sha256']
                        if checksum not in source_evidence and is_certified_quote_host(evidence['url']):
                            # snapshot() confined the evidence file to the channel root and verified its SHA.
                            try:
                                raw = (path.parent / evidence['file']).read_bytes()
                                if hashlib.sha256(raw).hexdigest() != checksum:
                                    raise ValueError('quote source changed after snapshot verification')
                                payload = raw.decode('utf-8')
                                safe_content(json.loads(payload), allow_business_key=True)
                            except (OSError, ValueError):
                                excluded['MISSING_OR_UNSAFE_RAW_QUOTE_EVIDENCE'] += 1
                            else:
                                source_evidence[checksum] = {'payload': payload}
                        # Also retain auxiliary identity / provider event evidence for portable event binding.
                        for aux_key in ('identity_evidence', 'provider_event_evidence'):
                            aux_meta = row.get(aux_key)
                            if isinstance(aux_meta, dict) and aux_meta.get('file') and aux_meta.get('sha256'):
                                aux_sha = aux_meta['sha256']
                                try:
                                    aux_raw = (path.parent / aux_meta['file']).read_bytes()
                                    if hashlib.sha256(aux_raw).hexdigest() == aux_sha:
                                        aux_payload = aux_raw.decode('utf-8')
                                        aux_parsed = json.loads(aux_payload)
                                        safe_content(aux_parsed, allow_business_key=True)
                                        if isinstance(aux_parsed, dict) and (
                                            isinstance(aux_parsed.get('events'), list)
                                            or isinstance(aux_parsed.get('data'), list)
                                            or isinstance(aux_parsed.get('response'), list)
                                            or 'scheduled_at' in aux_parsed
                                        ):
                                            source_evidence.setdefault(aux_sha, {
                                                'payload': aux_payload,
                                                'sha256': aux_sha,
                                                'url': aux_meta['url'],
                                                'captured_at': aux_meta['captured_at'],
                                            })
                                            aux_hashes_by_source[checksum].add(aux_sha)
                                except (OSError, ValueError):
                                    pass
                    if market_kind == '1x2':
                        if not _valid_odds(value.get('odds'), {'home', 'draw', 'away'}):
                            excluded['INVALID_1X2_ODDS'] += 1
                            rejected_quotes.append({
                                'reason': 'INVALID_1X2_ODDS',
                                'provider': row['provider'],
                                'bookmaker': bookmaker,
                                'market': '1x2',
                                'line': None,
                                'quoted_at': value.get('quoted_at'),
                            })
                            continue
                        if 'quote_time_basis' in snap_row and is_certified_quote_host(evidence['url']):
                            # Receipt failure affects diagnostic reuse only. Leave live eligibility intact.
                            snap_row['capture_receipt'] = None
                            if origin_provenance and not has_proxy_time_metadata(row):
                                try:
                                    receipts = _alert_capture_receipts(row, origin_cutoff, source_metadata)
                                    snap_row.update(origin_provenance, **receipts)
                                except (AttributeError, KeyError, TypeError, ValueError):
                                    pass
                        h2h_candidates.append({
                            'snap': snap_row,
                            'channel_path': str(path.resolve()),
                            'snapshot_sha256': saved['snapshot_sha256'],
                            'observation_sha256': digest(row),
                            'evidence_file': evidence['file'],
                        })
                        continue

                    quote = {
                        'verified': True,
                        'match_id': fixture['match_id'],
                        'bookmaker': bookmaker,
                        'market': 'standard_total',
                        'line': value['line'],
                        'over_odds': value['odds']['over'],
                        'under_odds': value['odds']['under'],
                        'quoted_at': value['quoted_at'],
                        'query_time': row['observed_at'],
                        'source_url': evidence['url'],
                        'source_sha256': evidence['sha256'],
                        'provider': row['provider'],
                        'provider_match_id': provider_match_id,
                    }
                    if isinstance(value.get('quote_time_basis'), str) and value['quote_time_basis'].strip():
                        quote['quote_time_basis'] = value['quote_time_basis']
                    if not quote_audit(dict(fixture, total_quote=quote))['eligible']:
                        excluded['INELIGIBLE_LOCKED_TOTAL_QUOTE'] += 1
                        rejected_quotes.append({
                            'reason': 'INELIGIBLE_LOCKED_TOTAL_QUOTE',
                            'provider': row['provider'],
                            'bookmaker': bookmaker,
                            'market': 'totals',
                            'line': value.get('line'),
                            'quoted_at': value.get('quoted_at'),
                        })
                        continue
                    total_candidates.append({
                        'quote': quote,
                        'snap': snap_row,
                        'channel_path': str(path.resolve()),
                        'snapshot_sha256': saved['snapshot_sha256'],
                        'observation_sha256': digest(row),
                        'evidence_file': evidence['file'],
                    })
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                excluded['INVALID_SNAPSHOT_OR_SOURCE_EVIDENCE'] += 1

    # Resolve latest unambiguous 1X2 quote per (provider, bookmaker).
    h2h_groups = defaultdict(list)
    for item in h2h_candidates:
        s = item['snap']
        h2h_groups[(s['provider'], s['bookmaker'].strip().casefold())].append(item)
    eligible_h2h = []
    aligned_h2h_keys = set()
    for values in h2h_groups.values():
        latest = max(aware(v['snap']['quoted_at']) for v in values)
        recent = [v for v in values if aware(v['snap']['quoted_at']) == latest]
        signatures = {
            (v['snap']['decimal_odds']['home'], v['snap']['decimal_odds']['draw'], v['snap']['decimal_odds']['away'])
            for v in recent
        }
        if len(signatures) != 1:
            excluded['AMBIGUOUS_LATEST_BOOK_1X2_PRICE'] += 1
            sample = recent[0]['snap']
            rejected_quotes.append({
                'reason': 'AMBIGUOUS_LATEST_BOOK_1X2_PRICE',
                'provider': sample['provider'],
                'bookmaker': sample['bookmaker'],
                'market': '1x2',
                'line': None,
                'quoted_at': sample['quoted_at'],
            })
            continue
        chosen = max(recent, key=lambda v: (aware(v['snap']['query_time']), v['snapshot_sha256']))
        eligible_h2h.append(chosen)
        s = chosen['snap']
        aligned_h2h_keys.add((
            s['provider'],
            s['bookmaker'].strip().casefold(),
            s['source_sha256'],
            aware(s['query_time']),
            s['provider_match_id'],
        ))

    # Resolve latest unambiguous totals quote per (provider, bookmaker).
    total_groups = defaultdict(list)
    for item in total_candidates:
        q = item['quote']
        total_groups[(q['provider'], q['bookmaker'].strip().casefold())].append(item)
    eligible_totals = []
    for values in total_groups.values():
        latest = max(aware(v['quote']['quoted_at']) for v in values)
        recent = [v for v in values if aware(v['quote']['quoted_at']) == latest]
        signatures = {(v['quote']['line'], v['quote']['over_odds'], v['quote']['under_odds']) for v in recent}
        if len(signatures) != 1:
            excluded['AMBIGUOUS_LATEST_BOOK_LINE_OR_PRICE'] += 1
            sample = recent[0]['quote']
            rejected_quotes.append({
                'reason': 'AMBIGUOUS_LATEST_BOOK_LINE_OR_PRICE',
                'provider': sample['provider'],
                'bookmaker': sample['bookmaker'],
                'market': 'totals',
                'line': sample['line'],
                'quoted_at': sample['quoted_at'],
            })
            continue
        eligible_totals.append(max(recent, key=lambda v: (aware(v['quote']['query_time']), v['snapshot_sha256'])))

    def priority(value, order):
        return (order.index(value) if value in order else len(order), value)

    def total_rank(item):
        q = item['quote']
        bk_lower = q['bookmaker'].strip().casefold()
        if provider_order or bookmaker_order:
            return (
                priority(q['provider'], provider_order),
                priority(q['bookmaker'], bookmaker_order),
            )
        has_aligned_1x2 = (
            q['provider'],
            bk_lower,
            q['source_sha256'],
            aware(q['query_time']),
            q['provider_match_id'],
        ) in aligned_h2h_keys
        return (
            0 if has_aligned_1x2 else 1,
            priority(bk_lower, SHARP_BOOKMAKER_ORDER),
            q['provider'],
            q['bookmaker'],
        )

    selected = min(eligible_totals, key=total_rank) if eligible_totals else None
    primary_line = (
        selected['quote']['line'] if selected
        else (result.get('total_quote') or {}).get('line')
    )

    # Assemble multi-book market_snapshots: all verified 1X2 + all verified same-line totals.
    bundle_snapshots = []
    seen_keys = set()
    for item in eligible_h2h:
        snap_row = item['snap']
        key = _snapshot_dedup_key(snap_row)
        if key not in seen_keys:
            seen_keys.add(key)
            bundle_snapshots.append(snap_row)

    for item in eligible_totals:
        snap_row = item['snap']
        if primary_line is not None and snap_row['line'] != primary_line:
            excluded['TOTAL_LINE_MISMATCH_WITH_PRIMARY'] += 1
            rejected_quotes.append({
                'reason': 'TOTAL_LINE_MISMATCH_WITH_PRIMARY',
                'provider': snap_row['provider'],
                'bookmaker': snap_row['bookmaker'],
                'market': 'totals',
                'line': snap_row['line'],
                'expected_line': primary_line,
                'quoted_at': snap_row['quoted_at'],
            })
            continue
        key = _snapshot_dedup_key(snap_row)
        if key not in seen_keys:
            seen_keys.add(key)
            bundle_snapshots.append(snap_row)

    # Merge any newly qualified snapshots with pre-existing snapshots without duplicating.
    if bundle_snapshots:
        existing_snaps = list(result.get('market_snapshots') or [])
        existing_by_key = defaultdict(list)
        for row in existing_snaps:
            if isinstance(row, dict):
                existing_by_key[_snapshot_dedup_key(row)].append(row)
        for snap_row in bundle_snapshots:
            key = _snapshot_dedup_key(snap_row)
            if key not in existing_by_key:
                existing_snaps.append(snap_row)
                existing_by_key[key].append(snap_row)
            else:
                _restore_capture_provenance(existing_by_key[key], snap_row, result.get('quote_source_evidence'), cutoff)
        result['market_snapshots'] = existing_snaps

    attached_1x2 = [r for r in bundle_snapshots if r['market'] == '1x2']
    attached_totals = [r for r in bundle_snapshots if r['market'] == 'totals']
    attached_1x2_books = sorted({r['bookmaker'].strip().casefold() for r in attached_1x2})
    attached_total_books = sorted({r['bookmaker'].strip().casefold() for r in attached_totals})
    sharp_families = sorted({
        fam for bk in attached_1x2_books
        if (fam := _sharp_family(bk)) is not None
    })

    primary_h2h_overround = None
    primary_has_aligned_1x2 = False
    if selected:
        sel_q = selected['quote']
        sel_bk = sel_q['bookmaker'].strip().casefold()
        matching_1x2 = [
            r for r in attached_1x2
            if (r['bookmaker'].strip().casefold() == sel_bk
                and r['source_sha256'] == sel_q['source_sha256']
                and aware(r['query_time']) == aware(sel_q['query_time'])
                and r['provider_match_id'] == sel_q['provider_match_id'])
        ]
        if matching_1x2:
            primary_has_aligned_1x2 = True
            odds = matching_1x2[0]['decimal_odds']
            primary_h2h_overround = float(sum(1.0 / float(odds[k]) for k in ('home', 'draw', 'away')))

    tier1_gap_reasons = []
    if not selected:
        tier1_gap_reasons.append('NO_ELIGIBLE_TOTAL_QUOTE')
    if not attached_1x2:
        tier1_gap_reasons.append('NO_1X2_QUOTES')
    elif selected and not primary_has_aligned_1x2:
        tier1_gap_reasons.append('PRIMARY_BOOK_MISSING_ALIGNED_1X2')
    if len(sharp_families) < TIER1_MIN_SHARP_BOOKS:
        tier1_gap_reasons.append('INSUFFICIENT_SHARP_BOOKS')
    if primary_h2h_overround is not None and primary_h2h_overround > TIER1_MAX_H2H_OVERROUND + 1e-12:
        tier1_gap_reasons.append('H2H_OVERROUND_ABOVE_1_05')

    if selected and primary_has_aligned_1x2 and not tier1_gap_reasons:
        expected_tier = 'tier1_sharp_consensus'
    elif selected and primary_has_aligned_1x2:
        expected_tier = 'tier2_standard'
    else:
        expected_tier = 'incomplete_two_market'

    audit = {
        'schema': 'WCPP-MARKET-ATTACHMENT-1',
        'status': 'ATTACHED' if selected else 'NO_ELIGIBLE_RETAINED_TOTAL_QUOTE',
        'market_channels_examined': len(files),
        'eligible_provider_books': len(eligible_totals),
        'eligible_1x2_provider_books': len(eligible_h2h),
        'attached_snapshot_count': len(bundle_snapshots),
        'attached_1x2_books': attached_1x2_books,
        'attached_total_books': attached_total_books,
        'sharp_1x2_books': sharp_families,
        'sharp_book_count': len(sharp_families),
        'primary_h2h_overround': primary_h2h_overround,
        'expected_market_quality_tier': expected_tier,
        'tier1_gap_reasons': tier1_gap_reasons,
        'excluded': dict(excluded),
        'rejected_quotes': rejected_quotes,
        'provider_order': list(provider_order),
        'bookmaker_order': list(bookmaker_order),
        'source_time_inferred': False,
        'first_freeze_backfilled': False,
        'numeric_weights_changed': False,
    }
    if selected:
        result['total_quote'] = selected['quote']
        audit['selected'] = {k: v for k, v in selected.items() if k not in ('quote', 'snap')}
        audit['selected'].update(
            provider=selected['quote']['provider'],
            bookmaker=selected['quote']['bookmaker'],
            line=selected['quote']['line'],
        )
    attached_hashes = {row['source_sha256'] for row in bundle_snapshots}
    if selected:
        attached_hashes.add(selected['quote']['source_sha256'])
    for sha in list(attached_hashes):
        attached_hashes.update(aux_hashes_by_source.get(sha, ()))
    retained = {sha: source_evidence[sha] for sha in sorted(attached_hashes & source_evidence.keys())}
    if retained:
        previous = result.get('quote_source_evidence')
        result['quote_source_evidence'] = {**(previous if isinstance(previous, dict) else {}), **retained}
    _retain_alert_history(result, history_archives, cutoff)
    result['market_attachment'] = audit
    return result, audit


def attach_total_quote(fixture, market_dir, *, provider_order=(), bookmaker_order=(), now=None):
    """Backward-compatible entrypoint delegating to attach_market_bundle()."""
    return attach_market_bundle(
        fixture,
        market_dir,
        provider_order=provider_order,
        bookmaker_order=bookmaker_order,
        now=now,
    )
