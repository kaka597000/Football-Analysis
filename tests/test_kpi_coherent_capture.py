"""Synthetic regression coverage for clock-safe paired market inputs."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
from research_program.kpi_coherent_capture import coherent_inputs


URL = 'https://api.infersports.dev/v1/events/evt_TEST/odds'
CAPTURE = '2026-11-29T13:30:00Z'
QUOTED = '2026-11-29T13:20:00Z'


def fixture():
    rows = []
    for book in ('crown', 'sbobet'):
        base = dict(match_id='espn:1', provider_match_id='evt_TEST', bookmaker=book,
                    period='regulation_90', query_time=CAPTURE, source_sha256='a' * 64,
                    source_url=URL, quoted_at=QUOTED)
        rows.extend([dict(base, market='1x2', line=None, decimal_odds={'home': 1.9, 'draw': 3.5, 'away': 4}),
                     dict(base, market='totals', line=2.75, decimal_odds={'over': 1.9, 'under': 2.0})])
    quote = dict(rows[1], verified=True, market='asian_total', over_odds=1.9, under_odds=2.0)
    return dict(match_id='espn:1', score_basis='regulation_90', cutoff_at='2026-11-29T13:45:00Z',
                kickoff_at='2026-11-29T14:00:00Z', total_quote=quote, market_snapshots=rows)


def retained(f, root, *, batch=False):
    url = 'https://api.infersports.dev/v1/odds/batch' if batch else URL
    rows = [dict(bookmaker=r['bookmaker'], market_type=r['market'], period='full_time', format='decimal',
                 status='open', as_of=r['quoted_at'], line=r['line'], prices=r['decimal_odds'])
            for r in f['market_snapshots']]
    event = {'event_id': 'evt_TEST', 'stale': False, 'odds': rows}
    body = json.dumps({'data': [{'event_id': 'evt_TEST', 'odds': event}]} if batch else event).encode()
    (root / 'odds.json').write_bytes(body)
    sha = hashlib.sha256(body).hexdigest()
    for row in [*f['market_snapshots'], f['total_quote']]:
        row.update(source_sha256=sha, source_url=url)
    f['market_evidence'] = {'odds': dict(file='odds.json', url=url, sha256=sha, captured_at=CAPTURE)}


class CoherentCaptureTests(unittest.TestCase):
    def test_uses_same_books_in_both_markets_and_keeps_both_row_clocks(self):
        f = fixture()
        f['market_snapshots'][2]['quoted_at'] = '2026-11-29T13:22:00Z'
        output = coherent_inputs(f)
        self.assertEqual(output['status'], 'AVAILABLE')
        self.assertEqual(output['primary_book'], 'crown')
        self.assertEqual(output['line'], 2.75)
        self.assertEqual(output['model_row']['wdl_prices'], output['h2h_by_book']['crown'])
        self.assertEqual(output['model_row']['total_prices'], output['total_by_book']['crown'])
        self.assertEqual(set(output['h2h_by_book']), {'crown', 'sbobet'})
        self.assertEqual(set(output['total_by_book']), {'crown', 'sbobet'})
        self.assertNotEqual(output['book_provenance']['sbobet']['1x2']['quoted_at'],
                            output['book_provenance']['sbobet']['totals']['quoted_at'])

    def test_secondary_must_have_two_markets_matching_locked_event_capture_and_period(self):
        for change in [dict(provider_match_id='evt_OTHER'), dict(source_sha256='b' * 64),
                       dict(query_time='2026-11-29T13:31:00Z'), dict(source_url=URL + '?different=1'),
                       dict(match_id='espn:2'), dict(period=None), dict(line=2.5),
                       dict(quoted_at='2026-11-29T12:44:59Z'), dict(quoted_at='2026-11-29T13:31:00Z'),
                       dict(quoted_at='2026-11-29T13:00:00')]:
            with self.subTest(change=change):
                f = fixture()
                f['market_snapshots'][-1].update(change)
                output = coherent_inputs(f)
                self.assertEqual(output['status'], 'AVAILABLE')
                self.assertEqual(set(output['h2h_by_book']), {'crown'})
                self.assertEqual(set(output['total_by_book']), {'crown'})

    def test_ambiguity_excludes_entire_book_and_exact_duplicates_do_not_add_weight(self):
        f = fixture()
        f['market_snapshots'].append(deepcopy(f['market_snapshots'][-1]))
        self.assertEqual(set(coherent_inputs(f)['h2h_by_book']), {'crown', 'sbobet'})
        f['market_snapshots'][-1]['decimal_odds']['over'] = 1.91
        self.assertEqual(set(coherent_inputs(f)['h2h_by_book']), {'crown'})

    def test_primary_stale_split_scope_mismatch_and_postkickoff_cutoff_abstain(self):
        changes = [{'quoted_at': '2026-11-29T12:44:59Z'}, {'period': None},
                   {'source_sha256': 'b' * 64}, {'source_url': URL + '?different=1'},
                   {'decimal_odds': {'over': 2.1, 'under': 2.0}}]
        for change in changes:
            with self.subTest(change=change):
                f = fixture()
                f['market_snapshots'][1].update(change)
                self.assertEqual(coherent_inputs(f)['status'], 'ABSTAIN')
        for change in [dict(cutoff_at='2026-11-29T14:00:00Z'), dict(score_basis=None), dict(actual='1-1')]:
            self.assertEqual(coherent_inputs(fixture() | change)['status'], 'ABSTAIN')

    def test_raw_body_event_and_batch_checked_and_tampering_fails(self):
        for batch in (False, True):
            with self.subTest(batch=batch), TemporaryDirectory() as folder:
                root = Path(folder)
                f = fixture()
                retained(f, root, batch=batch)
                output = coherent_inputs(f, evidence_root=root)
                self.assertEqual(output['status'], 'AVAILABLE')
                self.assertTrue(output['raw_capture_verified'])
                self.assertEqual(set(output['total_by_book']), {'crown', 'sbobet'})
                f['market_snapshots'][2]['decimal_odds']['draw'] = 4.25
                self.assertNotIn('sbobet', coherent_inputs(f, evidence_root=root)['h2h_by_book'])
                f['market_snapshots'][0]['decimal_odds']['draw'] = 4.25
                self.assertEqual(coherent_inputs(f, evidence_root=root)['status'], 'ABSTAIN')
                (root / 'odds.json').write_bytes(b'{}')
                self.assertEqual(coherent_inputs(f, evidence_root=root)['reasons'], ['INVALID_RAW_CAPTURE_EVIDENCE'])


if __name__ == '__main__':
    unittest.main()
