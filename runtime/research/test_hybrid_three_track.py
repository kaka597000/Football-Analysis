"""Synthetic issued records, normalized ESPN receipts and paired research outcomes."""
import copy
import gzip
import zlib
import json
from pathlib import Path
import tempfile
import unittest

from runtime.research import astra_packet_export as export, hybrid_three_track as hybrid
from runtime.research.analysis_freeze import digest, verify
from runtime.research.test_candidate_elo import archive_entry, event, summary

KICKOFF = '2099-01-02T18:00:00Z'
EARLY = '2020-01-01T12:00:00Z'
BASE = dict(primary='1-0', top3=['1-0', '1-1', '2-0'], wdl='home', total_direction='under')
ALT = dict(primary='0-1', top3=['0-1', '1-1', '0-2'], wdl='away', total_direction='under')


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding='utf-8')


def result(mid, h, a):
    return dict(match_id=mid, home_goals=h, away_goals=a, score_basis='regulation_90',
                status='STATUS_FULL_TIME', source='ESPN')


class ThreeTrackTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.issued = self.data / 'forecasts/issued-analyses'
        self.root = self.data / 'forecasts/hybrid-experiments'
        self.results = self.data / 'normalized-results.jsonl'
        self.path, self.record, self.entry = self.make(1)

    def make(self, n, revision=1, *, line=None):
        mid = f'espn:{n}'
        scope = dict(match_id=mid, stage='prematch', track=export.DEFAULT_TRACK)
        folder = digest(scope)
        fixture = dict(match_id=mid, competition='eng.1', home='espn:11', away='espn:12',
                       kickoff_at=KICKOFF, quote_source_evidence={'odds': 'DO_NOT_EXPORT'})
        tier = export.SELECTIVE_TIER_POOL if n == 1 else 'STANDARD'
        alerts = dict(score_selectivity=dict(selective_score_tier=tier, btts_yes_prob=.4,
                                             matrix_shannon_entropy=2.9, total_goals_std=1.8),
                      high_scoring_alert={'level': 'high'}, upset_alert={'level': 'none'})
        matrix = [[(h * 5 + a + 1) / 325 for a in range(5)] for h in range(5)]
        cs = dict(status='AVAILABLE', source_provider='oddspapi', bookmaker_count=3)
        arms = {name: dict(primary='1-1', matrix=matrix) for name in export.ARMS}
        arms['F_top1_rerank']['evidence'] = {'markets': {'correct_score': cs}}
        p = dict(match_id=mid, status='AVAILABLE', matrix=matrix, match_alerts=alerts,
                 primary=BASE['primary'], top3=BASE['top3'], wdl=BASE['wdl'],
                 wdl_probabilities={'home': .6, 'away': .2, 'draw': .2}, implied_means=[1.2, 1],
                 market_movement={'status': 'STABLE'}, market_quality_tier='tier1',
                 full_win_total={'selected_direction': 'under'}, candidate_arms={'arms': arms})
        if line is not None:
            p['full_win_total']['line'] = line
        record = dict(scope, schema='WCPP-ISSUED-FREEZE-1', revision=revision, recorded_at=EARLY,
                      freeze_id=f'{folder[:16]}-v{revision:06d}', fixture=fixture, payload=p)
        record['record_sha256'] = digest(record)
        path = self.issued / folder / f'{revision:06d}.json'
        write(path, record)
        entry = dict(wcpp_record_sha256=record['record_sha256'],
                     astra_independent=dict(ALT, recorded_at=EARLY, blind_to_wcpp_odds=True,
                                            evidence_sources=['team news']),
                     hybrid_decision=dict(ALT, recorded_at=EARLY, rating='A', override_applied=True,
                                          override_reason='lineup', evidence_timestamps=[EARLY],
                                          already_priced_by_market_checked=True))
        return path, record, entry

    def test_blind_exact_keys_and_physical_separation(self):
        out = self.data / 'exports'
        export.main(['--freeze-path', str(self.path), '--output-dir', str(out),
                     '--format', 'both', '--stage', 'blind'])
        self.assertFalse((out / 'math_packet').exists())
        packet = export.read_json(next((out / 'blind_packet').glob('*.json')))
        self.assertEqual(packet, dict(match_id='espn:1', home='espn:11', away='espn:12',
                                      competition='eng.1', kickoff_at=KICKOFF,
                                      wcpp_freeze_id=self.record['freeze_id'],
                                      wcpp_record_sha256=self.record['record_sha256']))
        md = next((out / 'blind_packet').glob('*.md')).read_text(encoding='utf-8')
        self.assertEqual(json.loads(md.split('~~~json')[1].split('~~~')[0]), packet)
        self.record['fixture']['home'] = {'odds': 2}
        with self.assertRaises(ValueError):
            export.blind_packet(self.record)

    def test_math_precision_and_arm_evidence(self):
        packet = export.math_packet(self.record)
        self.assertEqual([cell['score'] for cell in packet['top10']],
                         ['4-4', '4-3', '4-2', '4-1', '4-0', '3-4', '3-3', '3-2', '3-1', '3-0'])
        for rank, cell in enumerate(packet['top10']):
            self.assertAlmostEqual(cell['probability'], (25-rank)/325, places=15)
        for k, mass in zip(['0', '1', '2', '3', '4', '5', '6', '7+'], [1, 8, 21, 40, 65, 64, 57, 69]):
            self.assertAlmostEqual(packet['total_goals'][k], mass/325, places=15)
        self.assertAlmostEqual(sum(packet['total_goals'].values()), 1)
        self.assertEqual(set(packet['candidate_arms']), set(export.ARMS))
        f = packet['candidate_arms']['F_top1_rerank']
        self.assertEqual(f['evidence']['markets']['correct_score']['source_provider'], 'oddspapi')
        self.assertNotIn('matrix', f)
        self.assertEqual(packet['match_alerts'], self.record['payload']['match_alerts'])
        self.record['payload']['matrix'][0][0] = 1
        with self.assertRaises(ValueError):
            export.math_packet(self.record)

    def test_elo_summary_keeps_counts_without_copying_history(self):
        elo = self.record['payload']['candidate_arms']['arms']['C_Elo']
        elo['evidence'] = {'home_rating': 1500, 'source': {'home_matches': 1, 'results': ['example']}}
        arm = export.math_packet(self.record)['candidate_arms']['C_Elo']
        self.assertEqual(arm['evidence'], {'home_rating': 1500, 'source': {'home_matches': 1}})
        self.assertEqual(elo['evidence']['source']['results'], ['example'])

    def test_directory_filter_revision_and_slate_hash(self):
        self.make(2)
        path, rec, _ = self.make(1, 2)
        out = self.data / 'out'
        export.main(['--freeze-dir', str(self.issued), '--output-dir', str(out), '--selective-only'])
        self.assertEqual([x.stem for x in (out / 'blind_packet').iterdir()], [self.record['freeze_id']])
        slate = self.data / 'forecasts/slates/test.json'
        item = {k: rec[k] for k in ('freeze_id', 'match_id', 'record_sha256')}
        item['freeze_path'] = path.relative_to(self.data).as_posix()
        write(slate, {'matches': [item]})
        args = ['--slate', str(slate), '--output-dir', str(out)]
        export.main(args)
        self.assertTrue((out / 'math_packet' / (rec['freeze_id'] + '.json')).is_file())
        item['record_sha256'] = '0' * 64
        write(slate, {'matches': [item]})
        with self.assertRaisesRegex(ValueError, 'checksum'):
            export.main(args)

    def test_refuse_wrong_hash_mutation_baseline_and_issued_output(self):
        for bad in [dict(self.entry, wcpp_record_sha256='f'*64), dict(self.entry, wcpp_baseline=ALT)]:
            with self.assertRaises(ValueError):
                hybrid.freeze(self.path, bad, self.root)
        with self.assertRaises(ValueError):
            hybrid.freeze(self.path, self.entry, self.issued / 'test')
        self.record['payload']['primary'] = '0-1'
        write(self.path, self.record)
        with self.assertRaisesRegex(ValueError, 'checksum'):
            hybrid.freeze(self.path, self.entry, self.root)
        self.assertFalse(self.root.exists())

    def test_freeze_cli_and_review_reject_rehashed_baseline(self):
        decision = self.data / 'decision.json'
        write(decision, self.entry)
        hybrid.main(['freeze', '--root', str(self.root), '--wcpp-freeze-path', str(self.path),
                     '--input', str(decision)])
        path = next(self.root.glob('*/000001.json'))
        row = export.read_json(path)
        row['wcpp_baseline'] = ALT
        del row['record_sha256']
        row['record_sha256'] = digest(row)
        write(path, row)
        self.results.touch()
        with self.assertRaisesRegex(ValueError, 'derived fields'):
            hybrid.review(self.root, self.results)

    def test_append_chain_and_recheck_upstream(self):
        original = self.path.read_bytes()
        one = hybrid.freeze(self.path, self.entry, self.root)
        first = one.read_bytes()
        row = verify(export.read_json(one))
        self.assertTrue(row['prematch_eligible'])
        self.assertEqual(row['wcpp_baseline'], BASE)
        two = hybrid.freeze(self.path, self.entry, self.root)
        self.assertEqual((one.name, two.name), ('000001.json', '000002.json'))
        self.assertEqual(verify(export.read_json(two))['previous_sha256'], row['record_sha256'])
        self.assertEqual(one.read_bytes(), first)
        self.assertEqual(self.path.read_bytes(), original)
        self.results.touch()
        write(self.path, dict(self.record, recorded_at=KICKOFF))
        with self.assertRaisesRegex(ValueError, 'checksum'):
            hybrid.review(self.root, self.results)
        write(two, dict(export.read_json(two), prematch_eligible=False))
        with self.assertRaisesRegex(ValueError, 'checksum'):
            hybrid.freeze(self.path, self.entry, self.root)

    def test_timing_and_flags(self):
        for track, field, val in [(hybrid.ASTRA, 'recorded_at', KICKOFF),
                                  (hybrid.HYBRID, 'recorded_at', '2099-01-03T02:01:00+08:00'),
                                  (hybrid.ASTRA, 'blind_to_wcpp_odds', False),
                                  (hybrid.HYBRID, 'evidence_timestamps', [KICKOFF])]:
            entry = copy.deepcopy(self.entry)
            entry[track][field] = val
            path = hybrid.freeze(self.path, entry, self.root)
            self.assertFalse(export.read_json(path)['prematch_eligible'])
        for key, val in [('rating', 'C'), ('override_applied', False), ('override_applied', 1),
                         ('recorded_at', '2020-01-01T12:00'), ('top3', ['0-1'] * 3)]:
            entry = copy.deepcopy(self.entry)
            entry[hybrid.HYBRID][key] = val
            with self.assertRaises(ValueError):
                hybrid.freeze(self.path, entry, self.root)

    def test_missing_override_evidence_downgrades_only_changed_picks(self):
        decision = self.entry[hybrid.HYBRID]
        decision['evidence_timestamps'] = []
        first = hybrid.freeze(self.path, self.entry, self.root)
        self.assertFalse(export.read_json(first)['prematch_eligible'])
        decision.update(BASE, override_applied=False, override_reason='')
        second = hybrid.freeze(self.path, self.entry, self.root)
        self.assertTrue(export.read_json(second)['prematch_eligible'])
        write(self.results, result('espn:1', 1, 0))
        report = hybrid.review(self.root, self.results)
        self.assertEqual(report['all']['paired'], 1)
        self.assertEqual(report['prematch_eligible']['total_batch'], 0)

    def test_legacy_empty_evidence_is_excluded_without_rewriting_freeze(self):
        self.entry[hybrid.HYBRID]['evidence_timestamps'] = []
        path = hybrid.freeze(self.path, self.entry, self.root)
        legacy = dict(export.read_json(path), prematch_eligible=True)
        del legacy['record_sha256']
        legacy['record_sha256'] = digest(legacy)
        write(path, legacy)
        write(self.results, result('espn:1', 1, 1))
        report = hybrid.review(self.root, self.results)
        self.assertEqual(report['all']['paired'], 1)
        self.assertEqual(report['prematch_eligible']['paired'], 0)
        self.assertEqual(verify(export.read_json(path)), legacy)

    def test_disagreement(self):
        for letter, picks in [('A', dict(BASE, top3=['1-0', '1-1', '3-1'])),
                              ('B', dict(BASE, primary='2-0')), ('C', dict(ALT, wdl='home')), ('D', ALT)]:
            self.entry[hybrid.ASTRA].update(picks)
            path = hybrid.freeze(self.path, self.entry, self.root)
            self.assertEqual(export.read_json(path)['disagreement_type'], letter)

    def test_review_first_only_paired_rates_and_net_gain(self):
        rows = []
        for n, (h, a) in enumerate([(0, 1), (0, 1), (1, 0), (1, 0), (1, 1)], 1):
            path, rec, entry = self.make(n)
            if n == 4:
                entry[hybrid.HYBRID].update(BASE, rating='S', override_applied=False, override_reason='')
            if n == 5:
                entry[hybrid.HYBRID].update(recorded_at=KICKOFF, rating='D')
            hybrid.freeze(path, entry, self.root)
            rows.append(result(rec['match_id'], h, a))
        self.entry[hybrid.HYBRID].update(BASE, rating='B', override_applied=False)
        hybrid.freeze(self.path, self.entry, self.root)
        self.results.write_text('\n'.join(map(json.dumps, rows)), encoding='utf-8')
        out = self.data / 'report'
        hybrid.main(['review', '--root', str(self.root), '--results', str(self.results), '--output-dir', str(out)])
        report = export.read_json(out / 'review.json')
        self.assertIn('净增', (out / 'review.md').read_text(encoding='utf-8'))
        self.assertEqual(report['total_batch'], 5)
        self.assertEqual(report['prematch_eligible']['paired'], 4)
        self.assertEqual(report[export.SELECTIVE_TIER_POOL]['paired'], 1)
        self.assertEqual(report['rating']['S']['paired'], 1)
        self.assertEqual(report['rating']['B']['paired'], 0)
        self.assertEqual(report['disagreement_type']['D']['paired'], 5)
        all_rows = report['all']
        promo = all_rows['promotion']
        self.assertEqual((promo['override_count'], promo['override_rate']), (4, .8))
        self.assertEqual(promo['top1'], dict(gained=2, lost=1, both_hit=1, both_miss=1, net_gain=1))
        for name, expected in zip(hybrid.TRACKS, [(2, 3, 2), (2, 3, 2), (3, 4, 3)]):
            for metric, count in zip(hybrid.METRICS, expected):
                self.assertEqual(all_rows['tracks'][name][metric], {'hits': count, 'rate': count / 5})
                self.assertEqual(promo[metric]['net_gain'], 1)

    def test_asian_total_actual_lines_five_buckets_and_non_push_gain(self):
        rows = []
        # Same score throughout. Only the bound line and each track's side change.
        for n, line in enumerate([1.5, 1.5, 2.5, 2.5, 2.25, 1.75, 2], 1):
            path, record, entry = self.make(n, line=line)
            if n != 1:
                entry[hybrid.ASTRA]['total_direction'] = 'over'
            if n != 4:
                entry[hybrid.HYBRID]['total_direction'] = 'over'
            hybrid.freeze(path, entry, self.root)
            rows.append(result(record['match_id'], 1, 1))
        self.results.write_text('\n'.join(map(json.dumps, rows)), encoding='utf-8')
        out = self.data / 'totals'
        hybrid.main(['review', '--root', str(self.root), '--results', str(self.results), '--output-dir', str(out)])
        report = export.read_json(out / 'review.json')
        group = report['all']
        self.assertEqual(group['paired'], 7)
        for name, wins in zip(hybrid.TRACKS, (2, 1, 3)):
            self.assertEqual(group['tracks'][name]['asian_total'], dict(
                win=wins, half_win=1, push=1, half_loss=1, loss=4-wins, evaluated_count=7,
                non_push_count=6, strict_full_win_rate=wins/6))
        self.assertEqual(group['promotion']['asian_total'], dict(
            paired=6, gained=2, lost=1, both_hit=1, both_miss=2, net_gain=1))
        self.assertEqual(report[export.SELECTIVE_TIER_POOL]['promotion']['asian_total']['gained'], 1)
        md = (out / 'review.md').read_text(encoding='utf-8')
        self.assertIn('大小球严格全赢 | 6 | 33.33% | 16.67% | 50.00% | 2 | 1 | 1 | 2 | 1 |', md)
        self.assertIn('| 全批 | 综合 | 7 | 3 | 1 | 1 | 1 | 1 | 6 | 50.00% |', md)

    def test_no_default_line_or_push_in_strict_denominator(self):
        rows = []
        for n, line in enumerate([None, 2.1, True, '2.5', 2], 1):
            path, record, entry = self.make(n, line=line)
            hybrid.freeze(path, entry, self.root)
            rows.append(result(record['match_id'], 1, 1))
        self.results.write_text('\n'.join(map(json.dumps, rows)), encoding='utf-8')
        group = hybrid.review(self.root, self.results)['all']
        self.assertEqual(group['paired'], 5)
        self.assertEqual(group['tracks'][hybrid.WCPP]['top3']['hits'], 5)
        for name in hybrid.TRACKS:
            totals = group['tracks'][name]['asian_total']
            self.assertEqual((totals['evaluated_count'], totals['push'], totals['non_push_count']), (1, 1, 0))
            self.assertIsNone(totals['strict_full_win_rate'])
        self.assertEqual(group['promotion']['asian_total'], dict(
            paired=0, gained=0, lost=0, both_hit=0, both_miss=0, net_gain=0))

    def test_override_rate_includes_unsettled_first_records_in_every_group(self):
        hybrid.freeze(self.path, self.entry, self.root)
        self.entry[hybrid.HYBRID].update(BASE, override_applied=False)
        hybrid.freeze(self.path, self.entry, self.root)
        path, _, entry = self.make(2)
        entry[hybrid.HYBRID].update(BASE, override_applied=False)
        hybrid.freeze(path, entry, self.root)
        write(self.results, result('espn:2', 1, 0))
        report = hybrid.review(self.root, self.results)
        for group in (report['all'], report['prematch_eligible'], report['rating']['A'],
                      report['disagreement_type']['D']):
            self.assertEqual((group['total_batch'], group['paired']), (2, 1))
            self.assertEqual(group['promotion']['override_count'], 1)
            self.assertEqual(group['promotion']['override_rate'], .5)
            self.assertEqual(group['tracks'][hybrid.HYBRID]['top1']['rate'], 1)
            self.assertEqual(group['promotion']['top1']['both_hit'], 1)
        pool = report[export.SELECTIVE_TIER_POOL]
        self.assertEqual((pool['total_batch'], pool['paired']), (1, 0))
        self.assertEqual(pool['promotion']['override_rate'], 1)
        self.assertIsNone(pool['tracks'][hybrid.WCPP]['top1']['rate'])
        self.assertIn('| 精选池 | 1 | 1 | 100.00% | top1 | 0 |', hybrid.markdown(report))

    def test_corrupt_deflate_stream_isolated_to_one_fixture(self):
        (self.data / 'raw').mkdir()
        capture = summary(event(1, KICKOFF, 11, 12, (1, 0)), '2099-01-02T21:00:00Z')
        ref = archive_entry(self.data, capture)['raw']
        path = self.data / ref['path']
        # Valid gzip header followed by an invalid DEFLATE block type.
        path.write_bytes(path.read_bytes()[:10] + b'\x07' + bytes(8))
        with self.assertRaises(zlib.error):
            gzip.decompress(path.read_bytes())
        broken = dict(match_id='espn:1', home='espn:11', away='espn:12', competition='eng.1',
                      kickoff_at=KICKOFF, source_url=ref['source_url'], raw_reference=ref,
                      home_goals=1, away_goals=0, score_basis='regulation_90')
        hybrid.freeze(self.path, self.entry, self.root)
        other, _, entry = self.make(2, line=1.5)
        hybrid.freeze(other, entry, self.root)
        self.results.write_text(json.dumps(broken) + '\n' + json.dumps(result('espn:2', 1, 0)), encoding='utf-8')
        report = hybrid.review(self.root, self.results)
        self.assertEqual(report['unsettled'], ['espn:1'])
        self.assertEqual(report['all']['paired'], 1)
        self.assertEqual(report['all']['tracks'][hybrid.WCPP]['asian_total']['win'], 1)

    def test_unsettled_excluded_not_counted_as_misses(self):
        hybrid.freeze(self.path, self.entry, self.root)
        good = result('espn:1', 1, 0)
        for rows in [[], [dict(good, score_basis='extra_time_120')], [dict(good, home='espn:13')],
                     [good, dict(good, home_goals=3)], [dict(good, status='POSTPONED')]]:
            self.results.write_text('\n'.join(map(json.dumps, rows)), encoding='utf-8')
            report = hybrid.review(self.root, self.results)
            self.assertEqual(report['unsettled'], ['espn:1'])
            self.assertEqual(report['all']['paired'], 0)
            self.assertEqual(report['all']['promotion']['override_rate'], 1)
            self.assertIsNone(report['rating']['S']['promotion']['override_rate'])

    def test_collector_receipt_reverified_and_no_backdating(self):
        (self.data / 'raw').mkdir()
        kickoff = '2021-01-01T00:00:00Z'
        self.record['fixture']['kickoff_at'] = kickoff
        del self.record['record_sha256']
        self.entry['wcpp_record_sha256'] = self.record['record_sha256'] = digest(self.record)
        write(self.path, self.record)
        row = export.read_json(hybrid.freeze(self.path, self.entry, self.root))
        self.assertFalse(row['prematch_eligible'])
        capture = summary(event(1, kickoff, 11, 12, (1, 0), lines=[[0, 1], [0, 0]]), '2021-01-01T03:00:00Z')
        ref = archive_entry(self.data, capture)['raw']
        normalized = dict(match_id='espn:1', home='espn:11', away='espn:12', competition='eng.1',
                          kickoff_at=kickoff, source_url=ref['source_url'], raw_reference=ref,
                          home_goals=1, away_goals=0, score_basis='regulation_90')
        write(self.results, normalized)
        self.assertEqual(hybrid.review(self.root, self.results)['all']['paired'], 1)
        write(self.results, dict(normalized, home_goals=2))
        self.assertEqual(hybrid.review(self.root, self.results)['all']['paired'], 0)
        write(self.results, normalized)
        archive_entry(self.data, capture, checksum_valid=False)
        self.assertEqual(hybrid.review(self.root, self.results)['all']['paired'], 0)


if __name__ == '__main__':
    unittest.main()
