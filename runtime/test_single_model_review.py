"""Tests for single-model freeze readback, TOP3 selection verification, and bucketed review."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

RUNTIME = Path(__file__).resolve().parent
ROOT = RUNTIME.parent
for _p in (str(ROOT), str(RUNTIME)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from unittest.mock import patch

from prediction_service import run as run_prediction
from research.analysis_freeze import DEFAULT_TRACK, LEGACY_ARCHIVE_TAG, digest, load_verified, save
from research.freeze_archive_review import DEFAULT_ISSUED_SUBDIR, archive_freezes
from single_model_review import main as review_main, review_batch, review_top3_selections


def _make_live_fixture(
    match_id,
    competition,
    home,
    away,
    *,
    books,
    line=2.5,
    primary_book='Pinnacle',
    over_odds=1.92,
    under_odds=1.96,
    source_url='https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
    quote_time_basis='provider_last_update',
):
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(minutes=2)).isoformat()
    quoted = (now - timedelta(minutes=10)).isoformat()
    kickoff = (now + timedelta(hours=3)).isoformat()
    snaps = []
    for bk, h2h_odds, tot_odds in books:
        h2h_snap = {
            'match_id': match_id,
            'provider_match_id': f'evt-{match_id}',
            'bookmaker': bk,
            'market': '1x2',
            'period': 'regulation_90',
            'line': None,
            'decimal_odds': h2h_odds,
            'quoted_at': quoted,
            'query_time': cutoff,
            'source_url': source_url,
        }
        if quote_time_basis is not None:
            h2h_snap['quote_time_basis'] = quote_time_basis
        snaps.append(h2h_snap)
        if tot_odds is not None:
            tot_snap = {
                'match_id': match_id,
                'provider_match_id': f'evt-{match_id}',
                'bookmaker': bk,
                'market': 'totals',
                'period': 'regulation_90',
                'line': line,
                'decimal_odds': tot_odds,
                'quoted_at': quoted,
                'query_time': cutoff,
                'source_url': source_url,
            }
            if quote_time_basis is not None:
                tot_snap['quote_time_basis'] = quote_time_basis
            snaps.append(tot_snap)
    tq = {
        'verified': True,
        'match_id': match_id,
        'provider_match_id': f'evt-{match_id}',
        'bookmaker': primary_book,
        'market': 'asian_total',
        'line': line,
        'over_odds': over_odds,
        'under_odds': under_odds,
        'quoted_at': quoted,
        'query_time': cutoff,
        'source_url': source_url,
    }
    if quote_time_basis is not None:
        tq['quote_time_basis'] = quote_time_basis
    event_id = tq['provider_match_id']
    if 'infersports.dev' in source_url:
        raw = {'event_id': event_id, 'stale': False, 'odds': [
            {'bookmaker': s['bookmaker'], 'market_type': s['market'], 'line': s['line'],
             'prices': s['decimal_odds'], 'as_of': s['quoted_at'],
             'period': 'full_time', 'format': 'decimal', 'status': 'open'} for s in snaps
        ]}
    else:
        raw_books = {}
        for s in snaps:
            sides = {'home': home, 'away': away, 'draw': 'Draw'} if s['market'] == '1x2' else {
                'over': 'Over', 'under': 'Under',
            }
            outcomes = [{'name': sides[side], 'price': price} for side, price in s['decimal_odds'].items()]
            if s['market'] == 'totals':
                for outcome in outcomes:
                    outcome['point'] = s['line']
            markets = raw_books.setdefault(s['bookmaker'], [])
            markets.append({'key': 'h2h' if s['market'] == '1x2' else 'totals',
                            'last_update': s['quoted_at'], 'outcomes': outcomes})
        raw = [{'id': event_id, 'home_team': home, 'away_team': away,
                'bookmakers': [{'key': book, 'markets': markets} for book, markets in raw_books.items()]}]
    payload = json.dumps(raw)
    sha = hashlib.sha256(payload.encode()).hexdigest()
    for quote in [tq, *snaps]:
        quote['source_sha256'] = sha
    return {
        'match_id': match_id,
        'competition': competition,
        'cohort': competition,
        'stage': 'regular',
        'home': home,
        'away': away,
        'score_basis': 'regulation_90',
        'kickoff_at': kickoff,
        'cutoff_at': cutoff,
        'total_quote': tq,
        'market_snapshots': snaps,
        'quote_source_evidence': {sha: {'payload': payload}},
    }


class SingleModelReviewTests(unittest.TestCase):
    def test_end_to_end_single_model_freeze_top3_and_bucketed_review_with_push_denominator(self):
        with tempfile.TemporaryDirectory() as tmp:
            freeze_root = Path(tmp) / 'freezes'
            # Match 1: Big-5 primary scope + Tier 1 sharp consensus (Pinnacle + Betfair Exchange) on line 3.0
            f1 = _make_live_fixture(
                'espn:9001', 'eng.1', 'Arsenal', 'Brentford',
                line=3.0, primary_book='Pinnacle', over_odds=2.05, under_odds=1.85,
                books=[
                    ('Pinnacle', {'home': 1.55, 'draw': 4.30, 'away': 6.40}, {'over': 2.05, 'under': 1.85}),
                    ('Betfair Exchange', {'home': 1.57, 'draw': 4.35, 'away': 6.50}, {'over': 2.06, 'under': 1.84}),
                ],
            )
            out1 = run_prediction(f1)
            self.assertEqual(out1['market_quality_tier'], 'tier1_sharp_consensus')
            self.assertTrue(out1['in_primary_scope'])
            self.assertEqual(out1['calibration_domain'], 'in_domain_big5')
            ref1 = save(out1, f1, stage='prematch', track=DEFAULT_TRACK, root=freeze_root)

            # Match 2: Open-scope OOD transfer + Tier 2 standard (single DraftKings book) on line 2.5
            f2 = _make_live_fixture(
                'espn:9002', 'por.1', 'Benfica', 'Famalicao',
                line=2.5, primary_book='DraftKings', over_odds=1.85, under_odds=1.95,
                books=[
                    ('DraftKings', {'home': 1.30, 'draw': 5.20, 'away': 9.50}, {'over': 1.85, 'under': 1.95}),
                ],
            )
            out2 = run_prediction(f2)
            self.assertEqual(out2['market_quality_tier'], 'tier2_standard')
            self.assertFalse(out2['in_primary_scope'])
            self.assertEqual(out2['calibration_domain'], 'ood_transfer')
            ref2 = save(out2, f2, stage='prematch', track=DEFAULT_TRACK, root=freeze_root)

            # Verify readback via analysis_freeze.load_verified without active-model.json
            loaded = load_verified(freeze_root, stage='prematch', track=DEFAULT_TRACK)
            self.assertEqual(len(loaded), 2)

            # Freeze a single-model TOP3 selection referencing sharp-consensus-kernel directly
            batch_fixture = {
                'match_id': 'slate:2026-11-30',
                'cutoff_at': datetime.now(timezone.utc).isoformat(),
                'kickoff_at': f1['kickoff_at'],
            }
            top3_payload = {
                'top3': [{
                    'rank': 1,
                    'match_id': 'espn:9001',
                    'primary': out1['primary'],
                    'wdl': out1['wdl'],
                    'total_line': out1['full_win_total']['line'],
                    'total_direction': out1['full_win_total']['strict_full_win_direction'],
                    'single_model_reference': ref1,
                }],
            }
            top3_receipt = save(top3_payload, batch_fixture, stage='prematch', track='top3-selection', root=freeze_root)
            top3_saved = json.loads(Path(top3_receipt['path']).read_text(encoding='utf-8'))
            self.assertEqual(top3_saved['selection_audit']['model_mode'], 'single_model')
            self.assertEqual(top3_saved['selection_audit']['reference_track'], DEFAULT_TRACK)

            # Match 1 result: exact 3 total goals on line 3.0 -> PUSH!
            # Match 2 result: matches out2['primary'] exactly (or 3-0 -> over win on 2.5)
            h2, a2 = map(int, out2['primary'].split('-'))
            # Pick a 3-0 result for f1 (push on line 3.0) and an exact primary hit for f2
            results = [
                {'match_id': 'espn:9001', 'home_goals': 2, 'away_goals': 1, 'score_basis': 'regulation_90'},
                {'match_id': 'espn:9002', 'home_goals': h2, 'away_goals': a2, 'score_basis': 'regulation_90'},
            ]
            report = review_batch(freeze_root, results)
            ov = report['overall']
            self.assertEqual(ov['issued_count'], 2)
            self.assertEqual(ov['settled_count'], 2)
            self.assertEqual(ov['asian_total']['evaluated_count'], 2)
            self.assertEqual(ov['asian_total']['push'], 1)
            self.assertEqual(ov['asian_total']['non_push_count'], 1)
            # strict_full_win_rate must divide by (total - push) = 1, not 2!
            expected_win = ov['asian_total']['win']
            self.assertAlmostEqual(ov['asian_total']['strict_full_win_rate'], expected_win / 1.0)
            self.assertAlmostEqual(ov['asian_total']['strict_full_win_rate_all'], expected_win / 2.0)

            # Check non-diluted bucket separations
            self.assertEqual(report['buckets']['in_primary_scope']['primary_scope']['issued_count'], 1)
            self.assertEqual(report['buckets']['in_primary_scope']['open_scope_other']['issued_count'], 1)
            self.assertEqual(report['buckets']['calibration_domain']['in_domain_big5']['issued_count'], 1)
            self.assertEqual(report['buckets']['calibration_domain']['ood_transfer']['issued_count'], 1)
            self.assertEqual(report['buckets']['market_quality_tier']['tier1_sharp_consensus']['issued_count'], 1)
            self.assertEqual(report['buckets']['market_quality_tier']['tier2_standard']['issued_count'], 1)
            self.assertIn('high_scoring_alert', report['buckets'])
            self.assertIn('upset_alert', report['buckets'])

            # Review TOP3 selection track directly
            top3_report = review_top3_selections(freeze_root, results)
            self.assertEqual(top3_report['mode'], 'top3')
            self.assertEqual(top3_report['overall']['issued_count'], 1)
            self.assertEqual(top3_report['matches'][0]['match_id'], 'espn:9001')

    def test_legacy_dual_model_freeze_rejected_with_archive_tag_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'legacy'
            now = datetime.now(timezone.utc)
            fixture = {
                'match_id': 'espn:legacy-1',
                'kickoff_at': (now + timedelta(hours=2)).isoformat(),
                'cutoff_at': (now - timedelta(minutes=1)).isoformat(),
            }
            save(
                {'current_model': {'primary': '1-0'}, 'test_model': {'primary': '2-1'}},
                fixture,
                stage='prematch',
                track='current-test-pair',
                root=root,
            )
            with self.assertRaisesRegex(ValueError, LEGACY_ARCHIVE_TAG):
                review_batch(root, [], track='current-test-pair')
            with self.assertRaisesRegex(ValueError, LEGACY_ARCHIVE_TAG):
                review_batch(root, [], track=None)

    def test_cli_help_works_without_pythonpath(self):
        env = dict(os.environ)
        env.pop('PYTHONPATH', None)
        with tempfile.TemporaryDirectory() as d:
            proc = subprocess.run(
                [sys.executable, str(RUNTIME / 'single_model_review.py'), '--help'],
                cwd=d,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn('WCPP-SHARP-KERNEL-1', proc.stdout)

    def test_top3_scores_displayed_pick_not_underlying_model_primary(self):
        with tempfile.TemporaryDirectory() as tmp:
            freeze_root = Path(tmp) / 'freezes'
            f1 = _make_live_fixture(
                'espn:9101', 'ita.1', 'Milan', 'Lazio',
                line=2.5, primary_book='Pinnacle', over_odds=1.90, under_odds=1.98,
                books=[
                    ('Pinnacle', {'home': 2.25, 'draw': 3.30, 'away': 3.45}, {'over': 1.90, 'under': 1.98}),
                    ('Betfair Exchange', {'home': 2.28, 'draw': 3.35, 'away': 3.50}, {'over': 1.92, 'under': 1.96}),
                ],
            )
            out1 = run_prediction(f1)
            underlying = out1['primary']
            displayed = '2-1' if underlying != '2-1' else '1-0'
            ref1 = save(out1, f1, stage='prematch', track=DEFAULT_TRACK, root=freeze_root)

            # Comprehensive freeze displays a different primary than underlying kernel
            comp_fixture = dict(f1, cutoff_at=datetime.now(timezone.utc).isoformat())
            comp_payload = {
                'primary': displayed,
                'wdl': '主胜',
                'total_line': 2.5,
                'total_direction': '大',
                'single_model_reference': ref1,
                'selection_evidence': {
                    'compared_scores': [displayed, underlying, '3-1'],
                    'zero_vs_one': {'away': {'reason': 'solid defense', 'counterevidence': 'away pace'}},
                    'three_plus_path': 'open second half',
                    'total_reason': 'tempo supports over 2.5',
                },
            }
            comp_ref = save(comp_payload, comp_fixture, stage='prematch', track='comprehensive', root=freeze_root)
            batch_fixture = {
                'match_id': 'slate:displayed-test',
                'cutoff_at': datetime.now(timezone.utc).isoformat(),
                'kickoff_at': f1['kickoff_at'],
            }
            top3_payload = {
                'top3': [{
                    'rank': 1,
                    'match_id': 'espn:9101',
                    'primary': displayed,
                    'wdl': '主胜',
                    'total_line': 2.5,
                    'total_direction': '大',
                    'comprehensive_reference': comp_ref,
                }],
            }
            selection_ref = save(top3_payload, batch_fixture, stage='prematch', track='top3-selection', root=freeze_root)

            # When actual FT matches DISPLAYED pick -> MUST score Top1 HIT!
            dh, da = map(int, displayed.split('-'))
            rep_hit = review_top3_selections(
                freeze_root,
                [{'match_id': 'espn:9101', 'home_goals': dh, 'away_goals': da, 'score_basis': 'regulation_90'}],
            )
            self.assertEqual(rep_hit['overall']['top1_hits'], 1)
            self.assertEqual(rep_hit['matches'][0]['predicted_primary'], displayed)
            self.assertEqual(rep_hit['matches'][0]['underlying_model_primary'], underlying)

            # When actual FT matches UNDERLYING model pick (not displayed) -> MUST NOT score Top1 HIT!
            uh, ua = map(int, underlying.split('-'))
            rep_miss = review_top3_selections(
                freeze_root,
                [{'match_id': 'espn:9101', 'home_goals': uh, 'away_goals': ua, 'score_basis': 'regulation_90'}],
            )
            self.assertEqual(rep_miss['overall']['top1_hits'], 0)

            data_repo = Path(tmp) / 'data-repo'
            data_repo.mkdir()
            scope = Path(selection_ref['path']).parent
            selection_only = Path(tmp) / 'selection-only'
            shutil.copytree(scope, selection_only / scope.name)
            with self.assertRaisesRegex(ValueError, 'issued reference missing from archive'):
                archive_freezes(selection_only, data_repo)
            receipt = archive_freezes(freeze_root, data_repo)
            self.assertEqual(receipt['verified_count'], 3)
            freeze_root.rename(Path(tmp) / 'retired-machine')
            self.assertEqual(archive_freezes(selection_only, data_repo)['skipped_existing_count'], 1)
            portable = review_top3_selections(data_repo / DEFAULT_ISSUED_SUBDIR, [
                {'match_id': f1['match_id'], 'score': displayed, 'score_basis': 'regulation_90'},
            ])
            self.assertEqual(portable['overall']['top1_hits'], 1)
            self.assertEqual(portable['matches'][0]['underlying_model_primary'], underlying)

    def test_top3_fetch_espn_actually_fetches_underlying_matches_and_respects_latest_revocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            freeze_root = Path(tmp) / 'freezes'
            f1 = _make_live_fixture(
                'espn:9201', 'esp.1', 'Espanyol', 'Getafe',
                line=2.5, primary_book='Pinnacle', over_odds=2.05, under_odds=1.84,
                books=[
                    ('Pinnacle', {'home': 2.10, 'draw': 3.25, 'away': 3.90}, {'over': 2.05, 'under': 1.84}),
                    ('Bet365', {'home': 2.12, 'draw': 3.20, 'away': 3.85}, {'over': 2.04, 'under': 1.85}),
                ],
            )
            f2 = _make_live_fixture(
                'espn:9202', 'ita.1', 'Cagliari', 'Milan',
                line=2.5, primary_book='Pinnacle', over_odds=1.95, under_odds=1.93,
                books=[
                    ('Pinnacle', {'home': 4.40, 'draw': 3.60, 'away': 1.85}, {'over': 1.95, 'under': 1.93}),
                    ('Bet365', {'home': 4.35, 'draw': 3.55, 'away': 1.86}, {'over': 1.94, 'under': 1.94}),
                ],
            )
            out1 = run_prediction(f1)
            out2 = run_prediction(f2)
            ref1 = save(out1, f1, stage='prematch', track=DEFAULT_TRACK, root=freeze_root)
            ref2 = save(out2, f2, stage='prematch', track=DEFAULT_TRACK, root=freeze_root)

            slate_fix = {
                'match_id': 'slate:revocation-test',
                'cutoff_at': datetime.now(timezone.utc).isoformat(),
                'kickoff_at': f1['kickoff_at'],
            }
            # Rev 1 has BOTH espn:9201 and espn:9202
            rev1_payload = {
                'top3': [
                    {
                        'rank': 1, 'match_id': 'espn:9201', 'primary': out1['primary'],
                        'wdl': out1['wdl'], 'total_line': out1['full_win_total']['line'],
                        'total_direction': out1['full_win_total']['strict_full_win_direction'],
                        'single_model_reference': ref1,
                    },
                    {
                        'rank': 2, 'match_id': 'espn:9202', 'primary': out2['primary'],
                        'wdl': out2['wdl'], 'total_line': out2['full_win_total']['line'],
                        'total_direction': out2['full_win_total']['strict_full_win_direction'],
                        'single_model_reference': ref2,
                    },
                ],
            }
            save(rev1_payload, slate_fix, stage='prematch', track='top3-selection', root=freeze_root)
            # Rev 2 revokes espn:9202 -> keeps ONLY espn:9201
            slate_fix2 = dict(slate_fix, cutoff_at=datetime.now(timezone.utc).isoformat())
            rev2_payload = {'top3': [rev1_payload['top3'][0]]}
            save(rev2_payload, slate_fix2, stage='prematch', track='top3-selection', root=freeze_root)

            # Under revision_policy='latest', espn:9202 must NOT enter denominator
            latest_report = review_top3_selections(freeze_root, [], revision_policy='latest')
            self.assertEqual(latest_report['overall']['total_batch_count'], 1)
            self.assertEqual([m['match_id'] for m in latest_report['matches']], ['espn:9201'])
            self.assertEqual(latest_report['revoked_match_ids'], ['espn:9202'])

            # Under revision_policy='first', Rev 1's both matches remain evaluated
            first_report = review_top3_selections(freeze_root, [], revision_policy='first')
            self.assertEqual(first_report['overall']['total_batch_count'], 2)

            # CLI `--mode top3 --fetch-espn --revision-policy latest` must trigger real ESPN fetch for espn:9201!
            fetched_urls = []
            h1, a1 = map(int, out1['primary'].split('-'))

            class _FakeResp:
                def __init__(self, payload):
                    self._body = json.dumps(payload).encode('utf-8')
                def read(self):
                    return self._body
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False

            def fake_urlopen(req, timeout=15):
                fetched_urls.append(req.full_url)
                return _FakeResp({
                    'events': [{
                        'id': '9201',
                        'competitions': [{
                            'status': {'type': {'name': 'STATUS_FULL_TIME'}},
                            'competitors': [
                                {'homeAway': 'home', 'score': str(h1)},
                                {'homeAway': 'away', 'score': str(a1)},
                            ],
                        }],
                    }],
                })

            out_json = Path(tmp) / 'top3-review.json'
            with patch('urllib.request.urlopen', side_effect=fake_urlopen), patch('builtins.print'):
                rc = review_main([
                    '--freeze-root', str(freeze_root),
                    '--mode', 'top3',
                    '--revision-policy', 'latest',
                    '--fetch-espn',
                    '--out', str(out_json),
                ])
            self.assertEqual(rc, 0)
            self.assertGreater(len(fetched_urls), 0)
            self.assertTrue(all('/esp.1/scoreboard' in u for u in fetched_urls))
            saved_rep = json.loads(out_json.read_text(encoding='utf-8'))
            self.assertEqual(saved_rep['overall']['settled_batch_count'], 1)
            self.assertEqual(saved_rep['overall']['top1_hits'], 1)

    def test_espn_proxy_fixture_marks_formal_kpi_eligible_false_without_changing_kernel_numbers(self):
        real_fix = _make_live_fixture(
            'espn:9301', 'por.1', 'Benfica', 'Famalicao',
            line=3.5, primary_book='DraftKings', over_odds=2.00, under_odds=1.74,
            books=[('DraftKings', {'home': 1.15, 'draw': 8.50, 'away': 15.00}, {'over': 2.00, 'under': 1.74})],
        )
        proxy_fix = json.loads(json.dumps(real_fix))
        proxy_fix['quote_time_basis'] = 'capture_time_proxy_espn_omits_quoted_at'
        proxy_fix['total_quote']['source_url'] = 'https://site.api.espn.com/apis/site/v2/sports/soccer/por.1/summary?event=9301'
        for s in proxy_fix['market_snapshots']:
            s['source_url'] = 'https://site.api.espn.com/apis/site/v2/sports/soccer/por.1/summary?event=9301'

        out_real = run_prediction(real_fix)
        out_proxy = run_prediction(proxy_fix)
        self.assertTrue(out_real['formal_kpi_eligible'])
        self.assertFalse(out_proxy['formal_kpi_eligible'])
        self.assertIn('ESPN_CAPTURE_TIME_PROXY_PROHIBITED', out_proxy['formal_kpi_ineligible_reasons'])
        # Core Sharp numerical predictions remain bit-for-bit identical!
        self.assertEqual(out_real['primary'], out_proxy['primary'])
        self.assertEqual(out_real['top3'], out_proxy['top3'])
        self.assertEqual(out_real['wdl'], out_proxy['wdl'])
        self.assertEqual(out_real['matrix_hash'], out_proxy['matrix_hash'])

    def test_positive_host_allowlist_and_quote_time_credentials_block_bypasses(self):
        books = [('Pinnacle', {'home': 2.05, 'draw': 3.55, 'away': 3.90}, {'over': 1.92, 'under': 1.96})]
        # Certified InferSports host + positive credential passes
        infer_fix = _make_live_fixture(
            'espn:9400', 'ita.1', 'Inter', 'Roma', books=books,
            source_url='https://api.infersports.dev/v1/events/evt_1/odds',
            quote_time_basis='provider_as_of',
        )
        self.assertTrue(run_prediction(infer_fix)['formal_kpi_eligible'])

        # 1. ESPN equivalent hosts (trailing dot, uppercase, subdomain, espncdn) blocked even with positive basis
        for bad_url in (
            'https://site.api.espn.com./apis/site/v2/sports/soccer/ita.1/scoreboard',
            'https://SITE.API.ESPN.COM/apis/site/v2/sports/soccer/ita.1/scoreboard',
            'https://web.espn.com/odds',
            'https://a.espncdn.com/soccer/odds',
        ):
            with self.subTest(bad_url=bad_url):
                fix = _make_live_fixture('espn:9401', 'ita.1', 'Inter', 'Roma', books=books, source_url=bad_url)
                out = run_prediction(fix)
                self.assertFalse(out['formal_kpi_eligible'])
                self.assertIn('ESPN_CAPTURE_TIME_PROXY_PROHIBITED', out['formal_kpi_ineligible_reasons'])

        # 2. Non-allowlisted host blocked by positive host allowlist
        unlisted_fix = _make_live_fixture(
            'espn:9402', 'ita.1', 'Inter', 'Roma', books=books,
            source_url='https://unofficial-odds-mirror.example/v4/odds',
        )
        out_unlisted = run_prediction(unlisted_fix)
        self.assertFalse(out_unlisted['formal_kpi_eligible'])
        self.assertIn('UNCERTIFIED_QUOTE_SOURCE_HOST', out_unlisted['formal_kpi_ineligible_reasons'])

        # 3. Variant *time_basis* field (price_time_basis) blocked
        variant_fix = _make_live_fixture('espn:9403', 'ita.1', 'Inter', 'Roma', books=books)
        variant_fix['total_quote']['price_time_basis'] = 'capture_time_proxy'
        out_variant = run_prediction(variant_fix)
        self.assertFalse(out_variant['formal_kpi_eligible'])
        self.assertIn('PROXY_OR_UNVERIFIED_QUOTE_TIME_BASIS', out_variant['formal_kpi_ineligible_reasons'])

        # 4. Completely unmarked quote (missing positive quote_time_basis) blocked even on certified host!
        unmarked_fix = _make_live_fixture(
            'espn:9404', 'ita.1', 'Inter', 'Roma', books=books,
            quote_time_basis=None,
        )
        out_unmarked = run_prediction(unmarked_fix)
        self.assertFalse(out_unmarked['formal_kpi_eligible'])
        self.assertIn('MISSING_POSITIVE_QUOTE_TIME_CREDENTIAL', out_unmarked['formal_kpi_ineligible_reasons'])

    def test_formal_quote_requires_independent_matching_raw_quote_row(self):
        books = [('Pinnacle', {'home': 2.05, 'draw': 3.55, 'away': 3.90}, {'over': 1.92, 'under': 1.96})]
        original = _make_live_fixture('espn:9440', 'ita.1', 'Inter', 'Roma', books=books)
        q = original['total_quote']
        checksum = q['source_sha256']
        retained = original['quote_source_evidence'][checksum]['payload']
        self.assertTrue(run_prediction(original)['formal_kpi_eligible'])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            file = root / 'original-odds.json'
            file.write_bytes(retained.encode())
            local = dict(original, quote_source_evidence={checksum: {'sha256': checksum, 'file': str(file)}})
            self.assertTrue(run_prediction(local)['formal_kpi_eligible'])
            file.write_bytes(retained.encode() + b'\n')
            self.assertIn('INVALID_RETAINED_QUOTE_SOURCE', run_prediction(local)['formal_kpi_ineligible_reasons'])

            for variant, reason in (
                ('fixture_marker_only', 'MISSING_POSITIVE_QUOTE_TIME_CREDENTIAL'),
                ('retained_capture_fill', 'QUOTE_TIME_EQUALS_CAPTURE_TIME'),
                ('same_time_confirmed_in_raw', 'QUOTE_TIME_EQUALS_CAPTURE_TIME'),
                ('timestamp_on_unrelated_row', 'QUOTE_TIME_NOT_IN_MATCHING_SOURCE_ROW'),
                ('no_original', 'MISSING_RETAINED_QUOTE_SOURCE'),
            ):
                with self.subTest(variant=variant):
                    fixture = json.loads(json.dumps(original))
                    items = [fixture['total_quote'], *fixture['market_snapshots']]
                    if variant == 'fixture_marker_only':
                        for item in items:
                            fixture['quote_time_basis'] = item.pop('quote_time_basis')
                    if variant in ('retained_capture_fill', 'same_time_confirmed_in_raw'):
                        for item in items:
                            item['quoted_at'] = item['query_time']
                    if variant == 'same_time_confirmed_in_raw':
                        raw = json.loads(retained)
                        for market in raw[0]['bookmakers'][0]['markets']:
                            market['last_update'] = q['query_time']
                        text = json.dumps(raw)
                        new_sha = hashlib.sha256(text.encode()).hexdigest()
                        fixture['quote_source_evidence'] = {new_sha: {'payload': text}}
                        for item in items:
                            item['source_sha256'] = new_sha
                    if variant == 'timestamp_on_unrelated_row':
                        # Put the proposed timestamp only on a different bookmaker in the same response.
                        raw = json.loads(retained)
                        borrowed_at = (datetime.fromisoformat(q['query_time']) - timedelta(seconds=1)).isoformat()
                        raw[0]['bookmakers'].append({'key': 'other', 'markets': [
                            dict(row, last_update=borrowed_at) for row in raw[0]['bookmakers'][0]['markets']
                        ]})
                        text = json.dumps(raw)
                        new_sha = hashlib.sha256(text.encode()).hexdigest()
                        fixture['quote_source_evidence'] = {new_sha: {'payload': text}}
                        for item in items:
                            item.update(quoted_at=borrowed_at, source_sha256=new_sha)
                    if variant == 'no_original':
                        fixture.pop('quote_source_evidence')
                    output = run_prediction(fixture)
                    self.assertEqual(output['status'], 'AVAILABLE')
                    self.assertIn(reason, output['formal_kpi_ineligible_reasons'])
                    self.assertFalse(output['formal_kpi_eligible'])
                    if variant == 'same_time_confirmed_in_raw':
                        self.assertEqual(output['formal_kpi_ineligible_reasons'], ['QUOTE_TIME_EQUALS_CAPTURE_TIME'])
                    save(dict(output, formal_kpi_eligible=True), fixture, stage='prematch', track=DEFAULT_TRACK, root=root / variant)
                    report = review_batch(root / variant, [{'match_id': fixture['match_id'], 'score': output['primary']}])
                    self.assertEqual(report['overall']['eligible_settled_count'], 0)
                    self.assertEqual(report['informal_research']['settled_count'], 1)

    def test_five_displayed_scores_rejected_at_freeze_and_when_replaying_legacy_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            books = [('Pinnacle', {'home': 2.05, 'draw': 3.55, 'away': 3.90}, {'over': 1.92, 'under': 1.96})]
            fixture = _make_live_fixture('espn:9441', 'ita.1', 'Inter', 'Roma', books=books)
            output = run_prediction(fixture)
            wide = [*output['top3'], '5-5', '6-6']
            for name in ('top3', 'displayed_top3'):
                with self.assertRaisesRegex(ValueError, 'at most three'):
                    save(dict(output, **{name: wide}), fixture, stage='prematch', track=DEFAULT_TRACK, root=root)
            ref = save(output, fixture, stage='prematch', track=DEFAULT_TRACK, root=root)
            batch = {'match_id': 'slate:five', 'kickoff_at': fixture['kickoff_at'],
                     'cutoff_at': datetime.now(timezone.utc).isoformat()}
            pick = {'match_id': fixture['match_id'], 'rank': 1, 'single_model_reference': ref}
            for name in ('top3', 'displayed_top3'):
                with self.assertRaisesRegex(ValueError, 'at most three'):
                    save({'top3': [dict(pick, **{name: wide})]}, batch, stage='prematch', track='top3-selection', root=root)
            receipt = save({'top3': [pick]}, batch, stage='prematch', track='top3-selection', root=root)
            path = Path(receipt['path'])
            legacy = json.loads(path.read_bytes())
            legacy['payload']['top3'][0]['displayed_top3'] = wide
            legacy.pop('record_sha256')
            legacy['record_sha256'] = digest(legacy)
            path.write_text(json.dumps(legacy), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'at most three'):
                review_top3_selections(root, [{'match_id': fixture['match_id'], 'score': '5-5'}])

    def test_batch_and_selection_formal_kpi_false_cascades_to_all_children(self):
        with tempfile.TemporaryDirectory() as tmp:
            freeze_root = Path(tmp) / 'freezes'
            f1 = _make_live_fixture(
                'espn:9501', 'eng.1', 'Arsenal', 'Everton',
                over_odds=1.92, under_odds=1.98,
                books=[
                    ('Pinnacle', {'home': 1.60, 'draw': 4.10, 'away': 5.80}, {'over': 1.92, 'under': 1.98}),
                    ('Betfair Exchange', {'home': 1.62, 'draw': 4.15, 'away': 5.90}, {'over': 1.93, 'under': 1.97}),
                ],
            )
            out1 = run_prediction(f1)
            self.assertTrue(out1['formal_kpi_eligible'])
            ref1 = save(out1, f1, stage='prematch', track=DEFAULT_TRACK, root=freeze_root)

            # Top3-selection payload explicitly marks formal_kpi_eligible=False -> MUST cascade and veto child!
            batch_fixture = {
                'match_id': 'slate:veto-test',
                'cutoff_at': datetime.now(timezone.utc).isoformat(),
                'kickoff_at': f1['kickoff_at'],
            }
            top3_payload = {
                'formal_kpi_eligible': False,
                'top3': [{
                    'rank': 1,
                    'match_id': 'espn:9501',
                    'primary': out1['primary'],
                    'wdl': out1['wdl'],
                    'total_line': out1['full_win_total']['line'],
                    'total_direction': out1['full_win_total']['strict_full_win_direction'],
                    'single_model_reference': ref1,
                }],
            }
            save(top3_payload, batch_fixture, stage='prematch', track='top3-selection', root=freeze_root)

            h, a = map(int, out1['primary'].split('-'))
            res = [{'match_id': 'espn:9501', 'home_goals': h, 'away_goals': a, 'score_basis': 'regulation_90'}]
            rep_t3 = review_top3_selections(freeze_root, res)
            self.assertEqual(rep_t3['overall']['eligible_count'], 0)
            self.assertEqual(rep_t3['overall']['top1_hits'], 0)
            self.assertEqual(rep_t3['overall']['top3_hits'], 0)
            self.assertEqual(rep_t3['overall']['wdl_hits'], 0)
            self.assertEqual(rep_t3['overall']['asian_total']['win'], 0)
            self.assertEqual(rep_t3['informal_research']['top1_hits'], 1)

            # Batch-level formal_kpi_eligible=False in review_batch also vetoes all children!
            rep_batch_veto = review_batch(freeze_root, res, batch_formal_kpi_eligible=False)
            self.assertEqual(rep_batch_veto['overall']['eligible_count'], 0)
            self.assertEqual(rep_batch_veto['overall']['top1_hits'], 0)
            self.assertEqual(rep_batch_veto['informal_research']['top1_hits'], 1)

    def test_observe_or_abstain_field_never_inherits_underlying_model_direction(self):
        with tempfile.TemporaryDirectory() as tmp:
            freeze_root = Path(tmp) / 'freezes'
            # Underlying model favors UNDER 3.0 strongly (low over odds vs under odds)
            f1 = _make_live_fixture(
                'espn:9601', 'ita.1', 'Lecce', 'Atalanta',
                line=3.0, primary_book='Pinnacle', over_odds=2.35, under_odds=1.62,
                books=[
                    ('Pinnacle', {'home': 4.80, 'draw': 3.70, 'away': 1.75}, {'over': 2.35, 'under': 1.62}),
                    ('Betfair Exchange', {'home': 4.90, 'draw': 3.75, 'away': 1.77}, {'over': 2.36, 'under': 1.61}),
                ],
            )
            out1 = run_prediction(f1)
            self.assertEqual(out1['full_win_total']['strict_full_win_direction'], 'under')
            ref1 = save(out1, f1, stage='prematch', track=DEFAULT_TRACK, root=freeze_root)

            # Comprehensive & TOP3 explicitly mark total_direction='观望' and wdl='abstain'!
            comp_fixture = dict(f1, cutoff_at=datetime.now(timezone.utc).isoformat())
            comp_payload = {
                'primary': out1['primary'],
                'wdl': 'abstain',
                'total_line': 3.0,
                'total_direction': '观望',
                'single_model_reference': ref1,
                'selection_evidence': {
                    'compared_scores': [out1['primary'], '1-2', '0-1'],
                    'zero_vs_one': {'home': {'reason': 'compact', 'counterevidence': 'counters'}},
                    'three_plus_path': 'open transition',
                },
            }
            comp_ref = save(comp_payload, comp_fixture, stage='prematch', track='comprehensive', root=freeze_root)
            batch_fixture = {
                'match_id': 'slate:observe-test',
                'cutoff_at': datetime.now(timezone.utc).isoformat(),
                'kickoff_at': f1['kickoff_at'],
            }
            top3_payload = {
                'top3': [{
                    'rank': 1,
                    'match_id': 'espn:9601',
                    'primary': out1['primary'],
                    'wdl': 'abstain',
                    'total_line': 3.0,
                    'total_direction': '观望',
                    'comprehensive_reference': comp_ref,
                }],
            }
            save(top3_payload, batch_fixture, stage='prematch', track='top3-selection', root=freeze_root)

            # FT = 0-1 (total 1 goal -> WOULD have won under 3.0 and away WDL if erroneously inherited!)
            rep = review_top3_selections(
                freeze_root,
                [{'match_id': 'espn:9601', 'home_goals': 0, 'away_goals': 1, 'score_basis': 'regulation_90'}],
            )
            m = rep['matches'][0]
            self.assertIsNone(m['predicted_total_direction'])
            self.assertIsNone(m['asian_total_outcome'])
            self.assertIsNone(m['predicted_wdl'])
            self.assertIsNone(m['wdl_hit'])
            ov = rep['overall']
            # Counted in full-batch denominator (1), NOT in total/WDL effective denominators (0), ZERO hits/wins!
            self.assertEqual(ov['settled_batch_count'], 1)
            self.assertEqual(ov['asian_total']['evaluated_count'], 0)
            self.assertEqual(ov['asian_total']['win'], 0)
            self.assertEqual(ov['wdl_evaluated_count'], 0)
            self.assertEqual(ov['wdl_hits'], 0)
            self.assertEqual(ov['top1_evaluated_count'], 1)

    def test_ambiguous_dual_references_rejected_by_both_freeze_and_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            freeze_root = Path(tmp) / 'freezes'
            f1 = _make_live_fixture(
                'espn:9701', 'esp.1', 'Espanyol', 'Getafe',
                over_odds=2.05, under_odds=1.85,
                books=[
                    ('Pinnacle', {'home': 2.15, 'draw': 3.25, 'away': 3.70}, {'over': 2.05, 'under': 1.85}),
                    ('Bet365', {'home': 2.15, 'draw': 3.20, 'away': 3.75}, {'over': 2.04, 'under': 1.86}),
                ],
            )
            out1 = run_prediction(f1)
            ref1 = save(out1, f1, stage='prematch', track=DEFAULT_TRACK, root=freeze_root)
            comp_fixture = dict(f1, cutoff_at=datetime.now(timezone.utc).isoformat())
            comp_payload = {
                'primary': '2-1',
                'wdl': '主胜',
                'total_line': 2.5,
                'total_direction': '大',
                'single_model_reference': ref1,
                'selection_evidence': {
                    'compared_scores': ['2-1', out1['primary'], '1-0'],
                    'three_plus_path': 'open wings',
                    'total_reason': 'tempo',
                },
            }
            comp_ref = save(comp_payload, comp_fixture, stage='prematch', track='comprehensive', root=freeze_root)

            # Ambiguous TOP3 item supplying BOTH comprehensive_reference AND single_model_reference MUST fail at freeze!
            batch_fixture = {
                'match_id': 'slate:dual-ref',
                'cutoff_at': datetime.now(timezone.utc).isoformat(),
                'kickoff_at': f1['kickoff_at'],
            }
            ambiguous_item = {
                'rank': 1,
                'match_id': 'espn:9701',
                'primary': '2-1',
                'wdl': '主胜',
                'total_line': 2.5,
                'total_direction': '大',
                'comprehensive_reference': comp_ref,
                'single_model_reference': ref1,
            }
            with self.assertRaisesRegex(ValueError, 'ambiguous dual references'):
                save({'top3': [ambiguous_item]}, batch_fixture, stage='prematch', track='top3-selection', root=freeze_root)

            # Even if invoked directly through the shared resolver during review, it MUST raise the exact same error!
            from research.analysis_freeze import verify as verify_rec
            from research.score_distribution_audit import resolve_top3_item_references
            with self.assertRaisesRegex(ValueError, 'ambiguous dual references'):
                resolve_top3_item_references(ambiguous_item, verify_record=verify_rec)


if __name__ == '__main__':
    unittest.main()
