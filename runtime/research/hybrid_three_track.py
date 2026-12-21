"""Append isolated WCPP/Astra decisions and review first revisions against verified 90m scores.

freeze --wcpp-freeze-path PATH --input decision.json [--root forecasts/hybrid-experiments]
review --results normalized-results.jsonl --output-dir REPORTS [--root ...]
Input contains wcpp_record_sha256 (from the blind packet), astra_independent and
hybrid_decision. Both tracks use primary, top3, wdl (home/draw/away),
total_direction (over/under) and recorded_at (ISO with offset).
"""
import argparse
from collections import defaultdict
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import zlib
from zoneinfo import ZoneInfo

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from runtime.research.astra_packet_export import (
    SELECTIVE_TIER_POOL, blind_packet, load_wcpp, output_dir, read_json, selective_tier,
)
from runtime.quote_contract import aware, check_result_fixture_identity
from runtime.research import candidate_elo
from runtime.research.analysis_freeze import digest, encoded, reject_credentials, verify
from runtime.research.freeze_archive_review import certify_result, settle_asian_total
from runtime.research.score_distribution_audit import canonical_score, normalize_and_validate_top3
from runtime.sharp_consensus_kernel import resolve_total_direction
from runtime.storage_lock import exclusive_lock

DEFAULT_ROOT = Path('forecasts/hybrid-experiments')
WCPP, ASTRA, HYBRID = TRACKS = ('wcpp_baseline', 'astra_independent', 'hybrid_decision')
METRICS = ('top1', 'top3', '1x2')
TOTAL_OUTCOMES = ('win', 'half_win', 'push', 'half_loss', 'loss')
RATINGS = ('S', 'A', 'B', 'D')
PICKS = {'primary', 'top3', 'wdl', 'total_direction'}
ASTRA_FIELDS = PICKS | {'recorded_at', 'blind_to_wcpp_odds', 'evidence_sources'}
HYBRID_FIELDS = PICKS | {'recorded_at', 'rating', 'override_applied', 'override_reason',
                         'evidence_timestamps', 'already_priced_by_market_checked'}


def disagreement_type(wcpp, astra):
    """Score agreement takes precedence over the independently issued WDL."""
    common = len(set(wcpp['top3']) & set(astra['top3']))
    if wcpp['primary'] == astra['primary'] and common >= 2:
        return 'A'
    if common == 3:
        return 'B'
    return 'C' if wcpp['wdl'] == astra['wdl'] else 'D'


def _picks(track):
    primary = canonical_score(track['primary'])
    top3 = normalize_and_validate_top3(track['top3'], primary=primary)
    if (not top3 or track['wdl'] not in ('home', 'draw', 'away')
            or track['total_direction'] not in ('over', 'under')):
        raise ValueError('three scores, WDL and total direction required')
    return dict(track, primary=primary, top3=top3)


def _fields(wcpp, astra, hybrid, recorded_at):
    if set(astra) != ASTRA_FIELDS or set(hybrid) != HYBRID_FIELDS:
        raise ValueError('unexpected or missing decision fields')
    flags = [astra['blind_to_wcpp_odds'], hybrid['override_applied'],
             hybrid['already_priced_by_market_checked']]
    if hybrid['rating'] not in RATINGS or any(type(x) is not bool for x in flags):
        raise ValueError('invalid rating or decision flags')
    if not isinstance(astra['evidence_sources'], list) or not isinstance(hybrid['evidence_timestamps'], list):
        raise ValueError('evidence lists required')
    reason = hybrid['override_reason']
    if hybrid['override_applied'] and (not isinstance(reason, str) or not reason.strip()):
        raise ValueError('override reason required')

    p = wcpp['payload']
    base = _picks(dict(primary=p['primary'], top3=p['top3'], wdl=p['wdl'],
                       total_direction=resolve_total_direction(p['full_win_total'])))
    astra, hybrid = _picks(astra), _picks(hybrid)
    changed = (any(base[k] != hybrid[k] for k in ('primary', 'wdl', 'total_direction'))
               or set(base['top3']) != set(hybrid['top3']))
    if hybrid['override_applied'] != changed:
        raise ValueError('override flag inconsistent with WCPP picks')
    identity = blind_packet(wcpp)
    kickoff = aware(identity['kickoff_at'])
    decision = aware(hybrid['recorded_at'])
    evidence = [aware(t) for t in hybrid['evidence_timestamps']]
    independent = aware(astra['recorded_at'])
    eligible = (astra['blind_to_wcpp_odds'] and independent <= decision
                and aware(wcpp['recorded_at']) <= decision <= aware(recorded_at) < kickoff
                and (not changed or bool(evidence))
                and all(t <= decision for t in evidence))
    return {
        **identity, WCPP: base, ASTRA: astra, HYBRID: hybrid, 'recorded_at': recorded_at,
        'selective_score_tier': selective_tier(p),
        'disagreement_type': disagreement_type(base, astra), 'prematch_eligible': eligible,
    }


def _chain(folder):
    previous = None
    for n, path in enumerate(sorted(folder.glob('*.json')), 1):
        row = verify(read_json(path))
        if (row['schema'] != 'WCPP-HYBRID-1' or path.name != f'{n:06d}.json' or row['revision'] != n
                or row['previous_sha256'] != previous or digest(row['match_id']) != folder.name):
            raise ValueError(f'invalid hybrid chain at {path}')
        previous = row['record_sha256']
        yield row


def freeze(wcpp_freeze_path, entry, root=DEFAULT_ROOT):
    if set(entry) != {'wcpp_record_sha256', ASTRA, HYBRID} or not entry['wcpp_record_sha256']:
        raise ValueError('supply only the WCPP hash and two decision tracks')
    reject_credentials(entry)
    source = Path(wcpp_freeze_path).resolve()
    wcpp = load_wcpp(source, entry['wcpp_record_sha256'])
    root = output_dir(root)
    folder = output_dir(root / digest(wcpp['match_id']))
    try:
        reference = Path(os.path.relpath(source, root)).as_posix()
    except ValueError:  # Different Windows volumes
        reference = source.as_posix()
    with exclusive_lock(folder / '.lock'):
        history = list(_chain(folder))
        version = len(history) + 1
        row = _fields(wcpp, entry[ASTRA], entry[HYBRID], datetime.now(ZoneInfo('Asia/Shanghai')).isoformat())
        row.update(schema='WCPP-HYBRID-1', revision=version, wcpp_freeze_path=reference,
                   previous_sha256=history[-1]['record_sha256'] if history else None)
        row['record_sha256'] = digest(row)
        path = folder / f'{version:06d}.json'
        # Link a complete file without ever replacing an existing revision.
        fd, tmp = tempfile.mkstemp(dir=folder)
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(encoded(row))
                handle.flush()
                os.fsync(handle.fileno())
            if row['prematch_eligible'] and datetime.now(ZoneInfo('Asia/Shanghai')) >= aware(row['kickoff_at']):
                raise ValueError('kickoff crossed while freezing, retry as ineligible')
            os.link(tmp, path)
        finally:
            os.unlink(tmp)
    return path


def _score(entry, fixture, data_root):
    """Accept certified FT rows or recheck collector receipts against retained ESPN bytes."""
    if entry.get('score_basis') != 'regulation_90' or check_result_fixture_identity(entry, fixture):
        return None
    if 'raw_reference' not in entry:
        cert = certify_result(entry, expected_fixture=fixture)
        return cert['score'] if cert['settleable'] else None

    if any(type(entry[k]) is not int for k in ('home_goals', 'away_goals')):
        return None
    ref = entry['raw_reference']
    receipt = candidate_elo._receipt(dict(ref, url=ref['source_url']))
    endpoint = candidate_elo._endpoint(receipt.url)
    if (ref['path'] != f'raw/{receipt.sha256}.json.gz'
            or endpoint.kind != 'summary' or endpoint.competition != entry['competition']
            or receipt.url != entry['source_url'] or receipt.captured_at <= aware(entry['kickoff_at'])):
        return None
    raw = candidate_elo._archive_bytes(data_root, receipt.sha256)
    match, = candidate_elo._native_results(raw, endpoint)
    if (match.kickoff != aware(entry['kickoff_at'])
            or any(entry[k] != getattr(match, k) for k in ('match_id', 'home', 'away', 'home_goals', 'away_goals'))):
        return None
    return f'{match.home_goals}-{match.away_goals}'


def _settle(row, entries, wcpp, data_root):
    scores = set()
    for entry in entries:
        try:
            scores.add(_score(entry, wcpp['fixture'], data_root))
        except (ValueError, OSError, KeyError, TypeError, IndexError, EOFError, zlib.error):
            return None
    if len(scores) != 1 or None in scores:
        return None
    score = scores.pop()
    home, away = map(int, score.split('-'))
    wdl = 'home' if home > away else 'away' if away > home else 'draw'
    # A missing or invalid line excludes only the total, never the verified score.
    line = wcpp['payload']['full_win_total'].get('line')
    totals = {}
    if type(line) in (int, float):
        try:
            totals = {name: settle_asian_total(home + away, line, row[name]['total_direction'])
                      for name in TRACKS}
        except (ValueError, OverflowError):
            pass
    hits = {}
    for name in TRACKS:
        picks = row[name]
        hits[name] = {'top1': picks['primary'] == score, 'top3': score in picks['top3'],
                      '1x2': picks['wdl'] == wdl, 'asian_total': totals.get(name)}
    return hits


def _rate(count, n):
    return count / n if n else None


def _comparison(outcomes):
    gained, lost = outcomes.count((False, True)), outcomes.count((True, False))
    return dict(gained=gained, lost=lost, both_hit=outcomes.count((True, True)),
                both_miss=outcomes.count((False, False)), net_gain=gained - lost)


def _summary(batch):
    changes = sum(row[HYBRID]['override_applied'] for row, _ in batch)
    promotion = {'override_count': changes, 'override_rate': _rate(changes, len(batch))}
    pairs = [hits for _, hits in batch if hits is not None]
    # A single shared line makes a push simultaneous across over and under.
    totals = [hits for hits in pairs if hits[WCPP]['asian_total'] is not None]
    non_push = [hits for hits in totals if hits[WCPP]['asian_total'] != 'push']
    tracks = {}
    for name in TRACKS:
        tracks[name] = {}
        for metric in METRICS:
            count = sum(hits[name][metric] for hits in pairs)
            tracks[name][metric] = {'hits': count, 'rate': _rate(count, len(pairs))}
        outcomes = [hits[name]['asian_total'] for hits in totals]
        counts = {key: outcomes.count(key) for key in TOTAL_OUTCOMES}
        tracks[name]['asian_total'] = dict(
            counts, evaluated_count=len(totals), non_push_count=len(non_push),
            strict_full_win_rate=_rate(counts['win'], len(non_push)))
    for metric in METRICS:
        promotion[metric] = _comparison([(hits[WCPP][metric], hits[HYBRID][metric]) for hits in pairs])
    strict = [(hits[WCPP]['asian_total'] == 'win', hits[HYBRID]['asian_total'] == 'win')
              for hits in non_push]
    promotion['asian_total'] = dict(_comparison(strict), paired=len(non_push))
    return dict(total_batch=len(batch), paired=len(pairs), tracks=tracks, promotion=promotion)


def review(root, results):
    root, results = Path(root), Path(results)
    entries = defaultdict(list)
    with results.open(encoding='utf-8-sig') as handle:
        for line in handle:
            if line.strip():
                entry = json.loads(line)
                entries[entry['match_id']].append(entry)
    batch, unsettled = [], []
    for folder in sorted(path for path in root.iterdir() if path.is_dir()):
        history = list(_chain(folder))
        if not history:
            continue
        row = history[0]  # Fixed first submission, never select a later revision by outcome.
        wcpp = load_wcpp((root / row['wcpp_freeze_path']).resolve(), row['wcpp_record_sha256'])
        expected = _fields(wcpp, row[ASTRA], row[HYBRID], row['recorded_at'])
        # Earlier research freezes could mark an untimestamped override eligible.
        # Downgrade it in memory only, without rewriting the verified chain.
        if row[HYBRID]['override_applied'] and not row[HYBRID]['evidence_timestamps']:
            row = dict(row, prematch_eligible=False)
        if any(row[k] != v for k, v in expected.items()):
            raise ValueError('derived fields differ from bound WCPP freeze')
        mid = row['match_id']
        hits = _settle(row, entries[mid], wcpp, results.parent)
        batch.append((row, hits))
        if hits is None:
            unsettled.append(mid)
    return {
        'total_batch': len(batch), 'unsettled': unsettled,
        'all': _summary(batch),
        'prematch_eligible': _summary([p for p in batch if p[0]['prematch_eligible']]),
        SELECTIVE_TIER_POOL: _summary([p for p in batch if p[0]['selective_score_tier'] == SELECTIVE_TIER_POOL]),
        'rating': {r: _summary([p for p in batch if p[0][HYBRID]['rating'] == r]) for r in RATINGS},
        'disagreement_type': {d: _summary([p for p in batch if p[0]['disagreement_type'] == d]) for d in 'ABCD'},
    }


def _percent(rate):
    return '—' if rate is None else f'{rate:.2%}'


def markdown(report):
    lines = ['# WCPP + Astra 三轨研究复盘', '',
             f"每场取首次研究冻结。全批 {report['total_batch']} 场，"
             f"已核验配对 {report['all']['paired']} 场，未结算 {len(report['unsettled'])} 场。",
             '全批含赛后记录，晋级参考仅看赛前合格组。净增按综合决策与 WCPP 的同场命中差计算。', '',
             '改单率按组内全部首次冻结计算。大小球只用原件盘线，走盘不计入有效配对，半赢和半输均不计全赢。', '',
             '| 分组 | 总场次 | 改单 | 改单率 | 指标 | 有效配对 | WCPP | Astra | 综合 | 改对 | 改错 | 均中 | 均错 | 净增 |',
             '|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    groups = [('全批', report['all']), ('赛前合格', report['prematch_eligible']),
              ('精选池', report[SELECTIVE_TIER_POOL])]
    groups.extend(('评级 ' + key, value) for key, value in report['rating'].items())
    groups.extend(('分歧 ' + key, value) for key, value in report['disagreement_type'].items())
    for label, group in groups:
        promo = group['promotion']
        for metric in (*METRICS, 'asian_total'):
            total = metric == 'asian_total'
            rate = 'strict_full_win_rate' if total else 'rate'
            cells = [label, group['total_batch'], promo['override_count'], _percent(promo['override_rate']),
                     '大小球严格全赢' if total else metric, promo[metric].get('paired', group['paired'])]
            cells.extend(_percent(group['tracks'][name][metric][rate]) for name in TRACKS)
            cells.extend(promo[metric][k] for k in ('gained', 'lost', 'both_hit', 'both_miss', 'net_gain'))
            lines.append('| ' + ' | '.join(map(str, cells)) + ' |')
    lines.extend(['', '## 大小球五档结算', '',
                  '| 分组 | 轨道 | 有盘结算 | 全赢 | 半赢 | 走盘 | 半输 | 全输 | 非走盘 | 严格全赢率 |',
                  '|---|---|---:|---:|---:|---:|---:|---:|---:|---:|'])
    for label, group in groups:
        for name, title in zip(TRACKS, ('WCPP', 'Astra', '综合')):
            stats = group['tracks'][name]['asian_total']
            cells = [label, title, stats['evaluated_count'], *(stats[key] for key in TOTAL_OUTCOMES),
                     stats['non_push_count'], _percent(stats['strict_full_win_rate'])]
            lines.append('| ' + ' | '.join(map(str, cells)) + ' |')
    return '\n'.join(lines) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    save = commands.add_parser('freeze')
    save.add_argument('--wcpp-freeze-path', type=Path, required=True)
    save.add_argument('--input', type=Path, required=True)
    audit = commands.add_parser('review')
    audit.add_argument('--results', type=Path, default=Path('normalized-results.jsonl'))
    audit.add_argument('--output-dir', type=Path, required=True)
    for command in (save, audit):
        command.add_argument('--root', type=Path, default=DEFAULT_ROOT)
    args = parser.parse_args(argv)
    if args.command == 'freeze':
        print(freeze(args.wcpp_freeze_path, read_json(args.input), args.root))
    else:
        report = review(args.root, args.results)
        folder = output_dir(args.output_dir)
        with (folder / 'review.json').open('x', encoding='utf-8') as handle:
            json.dump(report, handle, indent=2, ensure_ascii=False)
        with (folder / 'review.md').open('x', encoding='utf-8') as handle:
            handle.write(markdown(report))


if __name__ == '__main__':
    main()
