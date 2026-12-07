"""Tests for single-model freeze readback, TOP3 selection verification, and bucketed review."""
import copy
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
from quote_contract import COMPETITION_TO_ODDS_SPORT_KEY, check_quote_row_event_binding, quote_time_authenticity
from quote_contract import snapshot as build_quote_snapshot
from research.analysis_freeze import DEFAULT_TRACK, LEGACY_ARCHIVE_TAG, digest, load_verified, save
from research.freeze_archive_review import DEFAULT_ISSUED_SUBDIR, archive_freezes
from research.freeze_archive_review import main as archive_review_main
from single_model_review import main as review_main, review_batch, review_top3_selections


def _ft_result(match_id, hg, ag, **extra):
    res = {
        'match_id': match_id,
        'home_goals': hg,
        'away_goals': ag,
        'score_basis': 'regulation_90',
        'status': 'STATUS_FULL_TIME',
        'source': 'https://site.api.espn.com/apis/site/v2/sports/soccer/test/scoreboard',
    }
    res.update(extra)
    return res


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
    raw_home=None,
    raw_away=None,
    raw_sport_key=None,
    raw_commence_time=None,
    kickoff_at=None,
    cohort=None,
):
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(minutes=2)).isoformat()
    quoted = (now - timedelta(minutes=10)).isoformat()
    kickoff = kickoff_at or (now + timedelta(hours=3)).isoformat()
    ev_home = raw_home if raw_home is not None else home
    ev_away = raw_away if raw_away is not None else away
    ev_commence = raw_commence_time if raw_commence_time is not None else kickoff
    ev_sport_key = raw_sport_key if raw_sport_key is not None else COMPETITION_TO_ODDS_SPORT_KEY.get(competition, 'soccer_epl')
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
    evidence_map = {}
    if 'infersports.dev' in source_url:
        raw = {
            'event_id': event_id,
            'stale': False,
            'odds': [
                {'bookmaker': s['bookmaker'], 'market_type': s['market'], 'line': s['line'],
                 'prices': s['decimal_odds'], 'as_of': s['quoted_at'],
                 'period': 'full_time', 'format': 'decimal', 'status': 'open'} for s in snaps
            ],
        }
        events_payload = json.dumps({
            'data': [{
                'id': event_id,
                'sport': 'football',
                'league': {'id': 'lg_BEJAVP29', 'name': 'UEFANLA'},
                'home_team': {'id': 'tm_H', 'name': ev_home},
                'away_team': {'id': 'tm_A', 'name': ev_away},
                'scheduled_at': ev_commence,
                'status': 'scheduled',
            }],
        })
        ev_sha = hashlib.sha256(events_payload.encode()).hexdigest()
        evidence_map[ev_sha] = {'payload': events_payload, 'sha256': ev_sha,
                                'url': 'https://api.infersports.dev/v1/events', 'captured_at': cutoff}
    else:
        raw_books = {}
        for s in snaps:
            sides = {'home': ev_home, 'away': ev_away, 'draw': 'Draw'} if s['market'] == '1x2' else {
                'over': 'Over', 'under': 'Under',
            }
            outcomes = [{'name': sides[side], 'price': price} for side, price in s['decimal_odds'].items()]
            if s['market'] == 'totals':
                for outcome in outcomes:
                    outcome['point'] = s['line']
            markets = raw_books.setdefault(s['bookmaker'], [])
            markets.append({'key': 'h2h' if s['market'] == '1x2' else 'totals',
                            'last_update': s['quoted_at'], 'outcomes': outcomes})
        raw = [{
            'id': event_id,
            'sport_key': ev_sport_key,
            'commence_time': ev_commence,
            'home_team': ev_home,
            'away_team': ev_away,
            'bookmakers': [{'key': book, 'markets': markets} for book, markets in raw_books.items()],
        }]
    payload = json.dumps(raw)
    sha = hashlib.sha256(payload.encode()).hexdigest()
    evidence_map[sha] = {'payload': payload}
    for quote in [tq, *snaps]:
        quote['source_sha256'] = sha
    return {
        'match_id': match_id,
        'competition': competition,
        'cohort': cohort or competition,
        'stage': 'regular',
        'home': home,
        'away': away,
        'score_basis': 'regulation_90',
        'kickoff_at': kickoff,
        'cutoff_at': cutoff,
        'total_quote': tq,
        'market_snapshots': snaps,
        'quote_source_evidence': evidence_map,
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
                _ft_result('espn:9001', 2, 1),
                _ft_result('espn:9002', h2, a2),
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
            # Because comprehensive displayed ONLY primary (no two-backup display evidence),
            # top3 must NOT be fabricated from underlying model, while WDL & totals remain evaluated!
            dh, da = map(int, displayed.split('-'))
            rep_hit = review_top3_selections(
                freeze_root,
                [_ft_result('espn:9101', dh, da)],
            )
            self.assertEqual(rep_hit['overall']['top1_hits'], 1)
            self.assertEqual(rep_hit['matches'][0]['predicted_primary'], displayed)
            self.assertEqual(rep_hit['matches'][0]['underlying_model_primary'], underlying)
            self.assertEqual(rep_hit['matches'][0]['predicted_top3'], [])
            self.assertIsNone(rep_hit['matches'][0]['top3_hit'])
            self.assertEqual(rep_hit['matches'][0]['wdl_hit'], True)
            self.assertIsNotNone(rep_hit['matches'][0]['asian_total_outcome'])

            # When actual FT matches UNDERLYING model pick (not displayed) -> MUST NOT score Top1 HIT!
            uh, ua = map(int, underlying.split('-'))
            rep_miss = review_top3_selections(
                freeze_root,
                [_ft_result('espn:9101', uh, ua)],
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
                _ft_result(f1['match_id'], dh, da),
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

            # The latest revision view lists the remaining match and the revoked match ID.
            latest_report = review_top3_selections(freeze_root, [], revision_policy='latest')
            self.assertEqual(latest_report['overall']['total_batch_count'], 1)
            self.assertEqual([m['match_id'] for m in latest_report['matches']], ['espn:9201'])
            self.assertEqual(latest_report['revoked_match_ids'], ['espn:9202'])
            self.assertEqual(latest_report['formal_kpis']['model']['overall']['total_batch_count'], 2)

            first_report = review_top3_selections(freeze_root, [], revision_policy='first')
            self.assertEqual(first_report['overall']['total_batch_count'], 2)
            self.assertEqual(first_report['formal_kpis'], latest_report['formal_kpis'])

            fetched_urls = []
            by_competition = {fixture['competition']: (fixture, prediction)
                              for fixture, prediction in ((f1, out1), (f2, out2))}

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
                competition = req.full_url.split('/soccer/')[1].split('/')[0]
                fixture, prediction = by_competition[competition]
                home, away = prediction['primary'].split('-')
                return _FakeResp({
                    'events': [{
                        'id': fixture['match_id'].split(':')[1],
                        'competitions': [{
                            'status': {'type': {'name': 'STATUS_FULL_TIME'}},
                            'competitors': [
                                {'homeAway': 'home', 'score': home},
                                {'homeAway': 'away', 'score': away},
                            ],
                        }],
                    }],
                })

            out_json = Path(tmp) / 'top3-review.json'
            for main, arguments in ((review_main, []), (archive_review_main, ['review'])):
                with self.subTest(entry=main.__module__):
                    fetched_urls.clear()
                    with patch('urllib.request.urlopen', side_effect=fake_urlopen), patch('builtins.print'):
                        rc = main([
                            *arguments, '--freeze-root', str(freeze_root), '--mode', 'top3',
                            '--revision-policy', 'latest', '--fetch-espn', '--out', str(out_json),
                        ])
                    self.assertEqual(rc, 0)
                    self.assertEqual({url.split('/soccer/')[1].split('/')[0] for url in fetched_urls}, {'esp.1', 'ita.1'})
                    saved = json.loads(out_json.read_text(encoding='utf-8'))
                    self.assertEqual(saved['overall']['settled_batch_count'], 1)
                    self.assertEqual(saved['overall']['top1_hits'], 1)
                    self.assertEqual(saved['revoked_match_ids'], ['espn:9202'])
                    formal = saved['formal_kpis']['model']['overall']
                    self.assertEqual((formal['top1_hits'], formal['top1_evaluated_count']), (2, 2))
                    primary = saved['selected_three_summary']['metrics']['primary']
                    self.assertEqual((primary['hits'], primary['evaluated_slots']), (2, 2))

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
        # Certified InferSports host + positive credential + Nations League event identity passes
        infer_fix = _make_live_fixture(
            'espn:9400', 'uefa.nations', 'Italy', 'France', books=books,
            cohort='uefa.nations:A:league-phase',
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

    def test_fixture_identity_checks_all_names_ids_and_auxiliary_provenance(self):
        books = [('Pinnacle', {'home': 2.05, 'draw': 3.55, 'away': 3.90}, {'over': 1.92, 'under': 1.96})]
        fixture = _make_live_fixture('espn:9410', 'eng.1', 'Arsenal', 'Brentford', books=books)
        positive = run_prediction(fixture)
        self.assertTrue(positive['formal_kpi_eligible'])
        named_ids = dict(fixture, home='espn:10', home_id='10', home_name='Arsenal',
                         away='espn:20', away_team_id=20, away_name='Brentford')
        self.assertTrue(run_prediction(named_ids)['formal_kpi_eligible'])

        with tempfile.TemporaryDirectory() as tmp:
            for index, changes in enumerate(({'home': 'Unrelated City', 'home_name': 'Arsenal'},
                                             {'home': 'Unrelated City', 'home_team': 'Arsenal'},
                                             {'home_id': 'espn:10', 'home_team_id': 'espn:99'})):
                other = dict(fixture, **changes)
                binding = check_quote_row_event_binding(other, other['total_quote'])
                self.assertEqual(binding['status'], 'MISMATCH')
                self.assertIn('FIXTURE_TEAM_IDENTITY_CONFLICT', binding['mismatch_reasons'])
                predicted = run_prediction(other)
                self.assertEqual(predicted['status'], 'ABSTAIN')
                self.assertFalse(predicted['formal_kpi_eligible'])
                root = Path(tmp) / str(index)
                save(positive, other, stage='prematch', track=DEFAULT_TRACK, root=root)
                reviewed = review_batch(root, [_ft_result(fixture['match_id'], 1, 1)])
                self.assertEqual(reviewed['overall']['eligible_count'], 0)

        ids_only = dict(fixture, home='espn:10', away='espn:20')
        board = {'leagues': [{'slug': 'eng.1'}], 'events': [{
            'id': '9410', 'date': fixture['kickoff_at'], 'competitions': [{'competitors': [
                {'homeAway': 'home', 'team': {'id': '10', 'displayName': 'Arsenal'}},
                {'homeAway': 'away', 'team': {'id': '20', 'displayName': 'Brentford'}},
            ]}],
        }]}
        raw = json.dumps(board)
        sha = hashlib.sha256(raw.encode()).hexdigest()
        proof = {'payload': raw, 'sha256': sha, 'captured_at': fixture['cutoff_at'],
                 'url': 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard'}
        for malformed in ({'payload': raw}, dict(proof, sha256='0' * 64), dict(proof, url='https://example.org/scoreboard'),
                          dict(proof, captured_at=fixture['kickoff_at']), {k: v for k, v in proof.items() if k != 'captured_at'}):
            asserted = dict(ids_only, identity_evidence=malformed)
            self.assertEqual(check_quote_row_event_binding(asserted, asserted['total_quote'])['status'], 'INCOMPLETE')
            self.assertFalse(run_prediction(asserted)['formal_kpi_eligible'])
        verified = dict(ids_only, identity_evidence=proof)
        self.assertEqual(check_quote_row_event_binding(verified, verified['total_quote'])['status'], 'CONFIRMED')
        self.assertTrue(run_prediction(verified)['formal_kpi_eligible'])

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
                    ph, pa = map(int, output['primary'].split('-'))
                    report = review_batch(root / variant, [_ft_result(fixture['match_id'], ph, pa)])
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
            report = review_top3_selections(root, [_ft_result(fixture['match_id'], 5, 5)])
            self.assertEqual(report['overall']['quarantined_count'], 1)
            self.assertEqual(report['overall']['top3_hits'], 0)
            self.assertIn('at most three', report['quarantined_records'][0]['error'])

    def test_selection_checks_inherited_primary_and_isolates_legacy_invalid_pick(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            books = [('Pinnacle', {'home': 2.05, 'draw': 3.55, 'away': 3.90}, {'over': 1.92, 'under': 1.96})]
            issued = []
            truth = []
            for rank, (mid, home, away) in enumerate((('espn:9741', 'Inter', 'Roma'), ('espn:9742', 'Lazio', 'Milan')), 1):
                fixture = _make_live_fixture(mid, 'ita.1', home, away, books=books)
                pred = run_prediction(fixture)
                ref = save(pred, fixture, stage='prematch', track=DEFAULT_TRACK, root=root)
                issued.append({'match_id': mid, 'rank': rank, 'single_model_reference': ref, 'top3': pred['top3']})
                truth.append(_ft_result(mid, *map(int, pred['primary'].split('-'))))
            batch = {'match_id': 'slate:legacy-scalar',
                     'kickoff_at': (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
                     'cutoff_at': datetime.now(timezone.utc).isoformat()}
            with self.assertRaisesRegex(ValueError, 'must include primary score'):
                save({'top3': [dict(issued[0], top3=['9-7', '9-8', '9-9']), issued[1]]},
                     batch, stage='prematch', track='top3-selection', root=root)
            receipt = save({'top3': issued}, batch, stage='prematch', track='top3-selection', root=root)

            path = Path(receipt['path'])
            legacy = json.loads(path.read_bytes())
            invalid = legacy['payload']['top3'][0]
            invalid.pop('top3')
            invalid['displayed_top3'] = '1-1'
            legacy.pop('record_sha256')
            legacy['record_sha256'] = digest(legacy)
            path.write_text(json.dumps(legacy), encoding='utf-8')
            results = root / 'results.json'
            results.write_text(json.dumps(truth), encoding='utf-8')
            out = root / 'review.json'
            for entrypoint in ([RUNTIME / 'single_model_review.py'], [ROOT / 'scripts/archive_and_review.py', 'review']):
                run = subprocess.run([sys.executable, *map(str, entrypoint), '--freeze-root', str(root), '--mode',
                                      'top3', '--results', str(results), '--out', str(out)], capture_output=True, text=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                report = json.loads(out.read_bytes())
                self.assertEqual(report['overall']['total_batch_count'], 2)
                self.assertEqual(report['overall']['eligible_settled_count'], 2)
                self.assertEqual(report['overall']['top1_hits'], 2)
                self.assertEqual(report['overall']['top3_evaluated_count'], 1)
                self.assertEqual(report['overall']['wdl_evaluated_count'], 2)
                self.assertEqual(report['overall']['quarantined_count'], 1)
                self.assertEqual(report['quarantined_records'][0]['match_id'], issued[0]['match_id'])
                self.assertIn('must be a list of scores', report['quarantined_records'][0]['error'])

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
            res = [_ft_result('espn:9501', h, a)]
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
                [_ft_result('espn:9601', 0, 1)],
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

    def test_unified_top3_authoritative_reading_prevents_stale_displayed_top3_shadowing_and_enforces_invariants(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'freezes'
            books = [
                ('Pinnacle', {'home': 2.25, 'draw': 3.30, 'away': 3.45}, {'over': 1.90, 'under': 1.98}),
                ('Betfair Exchange', {'home': 2.28, 'draw': 3.35, 'away': 3.50}, {'over': 1.92, 'under': 1.96}),
            ]
            f1 = _make_live_fixture(
                'espn:9801', 'ita.1', 'Milan', 'Lazio',
                books=books, over_odds=1.90, under_odds=1.98,
            )
            out1 = run_prediction(f1)
            # Simulate a legacy model freeze that ALSO carried a stale `displayed_top3` matching model top3
            stale_model_top3 = list(out1['top3'])
            out1_with_stale = dict(out1, displayed_top3=list(stale_model_top3))
            ref1 = save(out1_with_stale, f1, stage='prematch', track=DEFAULT_TRACK, root=root)

            # Choose a new displayed primary & top3 that DISAGREE with stale_model_top3
            new_primary = '3-2' if '3-2' not in stale_model_top3 else '4-1'
            new_top3 = [new_primary, '3-1', '2-2']
            if any(s in stale_model_top3 for s in new_top3):
                new_top3 = [new_primary, '4-2', '3-3']
            stale_only_score = next(s for s in stale_model_top3 if s not in new_top3)

            # Comprehensive record uses legacy `displayed_top3` alias (no `top3` key)
            comp_fix = dict(f1, cutoff_at=datetime.now(timezone.utc).isoformat())
            comp_payload = {
                'primary': new_primary,
                'displayed_top3': list(new_top3),
                'wdl': '主胜',
                'total_line': 2.5,
                'total_direction': '大',
                'single_model_reference': ref1,
                'selection_evidence': {
                    'compared_scores': [new_primary, out1['primary'], '3-1'],
                    'three_plus_path': 'open match',
                    'total_reason': 'tempo',
                },
            }
            comp_ref = save(comp_payload, comp_fix, stage='prematch', track='comprehensive', root=root)
            batch_fix = {'match_id': 'slate:top3-auth', 'cutoff_at': datetime.now(timezone.utc).isoformat(), 'kickoff_at': f1['kickoff_at']}
            save({
                'top3': [{
                    'rank': 1,
                    'match_id': 'espn:9801',
                    'primary': new_primary,
                    'wdl': '主胜',
                    'total_line': 2.5,
                    'total_direction': '大',
                    'comprehensive_reference': comp_ref,
                }],
            }, batch_fix, stage='prematch', track='top3-selection', root=root)

            # Case A: Actual == new_primary -> BOTH Top1 AND Top3 MUST hit (no stale model displayed_top3 shadowing!)
            nh, na = map(int, new_primary.split('-'))
            rep_new = review_top3_selections(root, [_ft_result('espn:9801', nh, na)])
            m_new = rep_new['matches'][0]
            self.assertEqual(m_new['predicted_primary'], new_primary)
            self.assertEqual(m_new['predicted_top3'], new_top3)
            self.assertTrue(m_new['exact_primary_hit'])
            self.assertTrue(m_new['top3_hit'])

            # Case B (reverse): Actual == stale_only_score -> Top3 MUST MISS (no stale legacy false hit!)
            sh, sa = map(int, stale_only_score.split('-'))
            rep_stale = review_top3_selections(root, [_ft_result('espn:9801', sh, sa)])
            self.assertFalse(rep_stale['matches'][0]['exact_primary_hit'])
            self.assertFalse(rep_stale['matches'][0]['top3_hit'])

            # Case C: Explicit null / abstain on top3 clears top3 while preserving primary, WDL, and totals
            root_abstain = Path(tmp) / 'freezes-abstain'
            ref_a = save(out1_with_stale, f1, stage='prematch', track=DEFAULT_TRACK, root=root_abstain)
            comp_fix_a = dict(f1, cutoff_at=datetime.now(timezone.utc).isoformat())
            comp_a = save(dict(comp_payload, displayed_top3='观望', single_model_reference=ref_a),
                          comp_fix_a, stage='prematch', track='comprehensive', root=root_abstain)
            batch_fix_a = {'match_id': 'slate:top3-auth-abstain', 'cutoff_at': datetime.now(timezone.utc).isoformat(), 'kickoff_at': f1['kickoff_at']}
            save({
                'top3': [{
                    'rank': 1, 'match_id': 'espn:9801', 'primary': new_primary,
                    'wdl': '主胜', 'total_line': 2.5, 'total_direction': '大',
                    'comprehensive_reference': comp_a,
                }],
            }, batch_fix_a, stage='prematch', track='top3-selection', root=root_abstain)
            rep_abs = review_top3_selections(root_abstain, [_ft_result('espn:9801', nh, na)])
            ma = rep_abs['matches'][0]
            self.assertEqual(ma['predicted_top3'], [])
            self.assertIsNone(ma['top3_hit'])
            self.assertTrue(ma['exact_primary_hit'])
            self.assertTrue(ma['wdl_hit'])
            self.assertEqual(ma['asian_total_outcome'], 'win')

            # Case D: Freeze & review parity — save() rejects all malformed displayed top3
            # (including string displayed_top3 and 2-score displayed_output.top3), while
            # legacy malformed records in review_batch() are quarantined without crashing the batch!
            f_valid = _make_live_fixture(
                'espn:9802', 'ita.1', 'Inter', 'Roma',
                over_odds=1.90, under_odds=1.98, books=books,
            )
            out_valid = run_prediction(f_valid)
            vh, va = map(int, out_valid['primary'].split('-'))
            for bad_label, bad_patch in (
                ('string_displayed_top3', {'displayed_top3': '1-0'}),
                ('nested_two_score_displayed_output', {'displayed_output': {'primary': new_primary, 'top3': [new_primary, '3-1']}}),
                ('duplicate_scores', {'top3': [new_primary, new_primary, '3-1'], 'displayed_top3': [new_primary, new_primary, '3-1']}),
                ('missing_primary', {'top3': ['1-0', '1-1', '0-0'], 'displayed_top3': ['1-0', '1-1', '0-0']}),
                ('two_scores_only', {'top3': [new_primary, '3-1'], 'displayed_top3': [new_primary, '3-1']}),
                ('conflicting_aliases', {'top3': new_top3, 'displayed_top3': stale_model_top3}),
            ):
                with self.subTest(bad=bad_label):
                    bad_root = Path(tmp) / f'bad-{bad_label}'
                    bad_payload = copy.deepcopy(out1)
                    bad_payload['primary'] = new_primary
                    bad_payload.update(bad_patch)
                    # Freeze save MUST reject immediately (same rules as review!)
                    with self.assertRaises(ValueError):
                        save(bad_payload, f1, stage='prematch', track=DEFAULT_TRACK, root=bad_root)

                    # Even if a legacy tampered freeze sits beside a valid freeze, batch review must NOT crash:
                    # valid freeze settles normally while legacy malformed freeze is explicitly quarantined.
                    save(out_valid, f_valid, stage='prematch', track=DEFAULT_TRACK, root=bad_root)
                    rec_ref = save(out1, f1, stage='prematch', track=DEFAULT_TRACK, root=bad_root)
                    p = Path(rec_ref['path'])
                    tampered = json.loads(p.read_bytes())
                    tampered['payload']['primary'] = new_primary
                    tampered['payload'].update(bad_patch)
                    tampered.pop('record_sha256')
                    tampered['record_sha256'] = digest(tampered)
                    p.write_text(json.dumps(tampered), encoding='utf-8')
                    rep_q = review_batch(bad_root, [_ft_result('espn:9801', nh, na), _ft_result('espn:9802', vh, va)])
                    self.assertEqual(rep_q['overall']['total_batch_count'], 2)
                    self.assertEqual(rep_q['overall']['quarantined_count'], 1)
                    self.assertEqual(rep_q['overall']['eligible_settled_count'], 2)
                    self.assertEqual(rep_q['overall']['top1_hits'], 2)
                    self.assertEqual(rep_q['overall']['top3_evaluated_count'], 1)
                    self.assertEqual(len(rep_q['quarantined_records']), 1)
                    self.assertEqual(rep_q['quarantined_records'][0]['match_id'], 'espn:9801')
                    by_mid = {m['match_id']: m for m in rep_q['matches']}
                    self.assertEqual(by_mid['espn:9801']['kpi_bucket'], 'formal_kpi')
                    self.assertTrue(by_mid['espn:9801']['formal_kpi_eligible'])
                    self.assertIsNone(by_mid['espn:9801']['top3_hit'])
                    self.assertTrue(by_mid['espn:9801']['exact_primary_hit'])
                    self.assertIsNotNone(by_mid['espn:9801']['wdl_hit'])
                    self.assertIsNotNone(by_mid['espn:9801']['asian_total_outcome'])
                    self.assertTrue(by_mid['espn:9802']['exact_primary_hit'])

    def test_primary_only_top3_selection_never_backfills_model_top3_regardless_of_primary_equality(self):
        books = [
            ('Pinnacle', {'home': 2.05, 'draw': 3.40, 'away': 3.70}, {'over': 1.92, 'under': 1.96}),
            ('Betfair Exchange', {'home': 2.08, 'draw': 3.45, 'away': 3.65}, {'over': 1.93, 'under': 1.95}),
        ]
        f_same = _make_live_fixture('espn:9851', 'eng.1', 'Arsenal', 'Brentford', books=books)
        out_same = run_prediction(f_same)
        model_primary = out_same['primary']
        model_top3 = list(out_same['top3'])
        self.assertEqual(len(model_top3), 3)
        backup_score = next(s for s in model_top3 if s != model_primary)
        bh, ba = map(int, backup_score.split('-'))

        # Contrast Group A: primary-only selection where displayed primary == model primary
        # Actual score hits model's backup score -> MUST NOT fabricate Top3 hit!
        with tempfile.TemporaryDirectory() as tmp:
            root_same = Path(tmp) / 'same-primary'
            ref_same = save(out_same, f_same, stage='prematch', track=DEFAULT_TRACK, root=root_same)
            batch_fix = {
                'match_id': 'slate:primary-only-same',
                'cutoff_at': datetime.now(timezone.utc).isoformat(),
                'kickoff_at': f_same['kickoff_at'],
            }
            save({
                'top3': [{
                    'rank': 1,
                    'match_id': 'espn:9851',
                    'primary': model_primary,
                    'wdl': out_same['wdl'],
                    'total_line': out_same['full_win_total']['line'],
                    'total_direction': out_same['full_win_total']['strict_full_win_direction'],
                    'single_model_reference': ref_same,
                }],
            }, batch_fix, stage='prematch', track='top3-selection', root=root_same)
            rep_same = review_top3_selections(root_same, [_ft_result('espn:9851', bh, ba)])
            ov = rep_same['overall']
            m = rep_same['matches'][0]
            self.assertTrue(m['formal_kpi_eligible'])
            self.assertEqual(m['predicted_primary'], model_primary)
            self.assertEqual(m['predicted_top3'], [])
            self.assertFalse(m['exact_primary_hit'])
            self.assertIsNone(m['top3_hit'])
            self.assertEqual(ov['top1_evaluated_count'], 1)
            self.assertEqual(ov['top1_hits'], 0)
            self.assertEqual(ov['top3_evaluated_count'], 0)
            self.assertEqual(ov['top3_hits'], 0)
            self.assertEqual(ov['wdl_evaluated_count'], 1)
            self.assertEqual(ov['asian_total']['evaluated_count'], 1)

            # Contrast Group B: primary-only selection where displayed primary != model primary (via comprehensive)
            root_diff = Path(tmp) / 'diff-primary'
            ref_diff = save(out_same, f_same, stage='prematch', track=DEFAULT_TRACK, root=root_diff)
            alt_primary = next(s for s in ('3-2', '2-2', '0-1', '1-2') if s not in model_top3)
            comp_fix = dict(f_same, cutoff_at=datetime.now(timezone.utc).isoformat())
            comp_ref = save({
                'primary': alt_primary,
                'wdl': 'home',
                'total_line': 2.5,
                'total_direction': 'over',
                'single_model_reference': ref_diff,
                'selection_evidence': {
                    'compared_scores': [alt_primary, model_primary, backup_score],
                    'zero_vs_one': {'away': {'reason': 'attack', 'counterevidence': 'compact'}},
                    'three_plus_path': 'transition',
                    'total_reason': 'tempo',
                },
            }, comp_fix, stage='prematch', track='comprehensive', root=root_diff)
            save({
                'top3': [{
                    'rank': 1,
                    'match_id': 'espn:9851',
                    'primary': alt_primary,
                    'wdl': 'home',
                    'total_line': 2.5,
                    'total_direction': 'over',
                    'comprehensive_reference': comp_ref,
                }],
            }, dict(batch_fix, match_id='slate:primary-only-diff', cutoff_at=datetime.now(timezone.utc).isoformat()),
                stage='prematch', track='top3-selection', root=root_diff)
            rep_diff = review_top3_selections(root_diff, [_ft_result('espn:9851', bh, ba)])
            self.assertEqual(rep_diff['matches'][0]['predicted_top3'], [])
            self.assertIsNone(rep_diff['matches'][0]['top3_hit'])
            self.assertEqual(rep_diff['overall']['top3_evaluated_count'], 0)
            self.assertEqual(rep_diff['overall']['wdl_evaluated_count'], 1)
            self.assertEqual(rep_diff['overall']['asian_total']['evaluated_count'], 1)

            # Positive control: explicit displayed top3 on pick scores Top3 normally!
            root_exp = Path(tmp) / 'explicit-top3'
            ref_exp = save(out_same, f_same, stage='prematch', track=DEFAULT_TRACK, root=root_exp)
            save({
                'top3': [{
                    'rank': 1,
                    'match_id': 'espn:9851',
                    'primary': model_primary,
                    'top3': model_top3,
                    'wdl': out_same['wdl'],
                    'total_line': out_same['full_win_total']['line'],
                    'total_direction': out_same['full_win_total']['strict_full_win_direction'],
                    'single_model_reference': ref_exp,
                }],
            }, dict(batch_fix, match_id='slate:explicit-top3', cutoff_at=datetime.now(timezone.utc).isoformat()),
                stage='prematch', track='top3-selection', root=root_exp)
            rep_exp = review_top3_selections(root_exp, [_ft_result('espn:9851', bh, ba)])
            self.assertEqual(rep_exp['overall']['top3_evaluated_count'], 1)
            self.assertEqual(rep_exp['overall']['top3_hits'], 1)
            self.assertTrue(rep_exp['matches'][0]['top3_hit'])

    def test_untrusted_inline_alias_and_duplicate_raw_event_id_cannot_bypass_binding(self):
        books = [
            ('Pinnacle', {'home': 2.05, 'draw': 3.55, 'away': 3.90}, {'over': 1.92, 'under': 1.96}),
            ('Betfair Exchange', {'home': 2.08, 'draw': 3.60, 'away': 3.85}, {'over': 1.93, 'under': 1.95}),
        ]
        # 1. Untrusted inline identity_alias_review (missing date, past date, or future date) MUST NOT bypass mismatch!
        base_fx = _make_live_fixture(
            'espn:9951', 'eng.2', 'Coventry City', 'Ipswich Town',
            books=books,
            raw_home='Coventry City',
            raw_away='Ipswich Town',
            raw_sport_key='soccer_efl_champ',
        )
        ok_out = run_prediction(base_fx)
        self.assertEqual(ok_out['status'], 'AVAILABLE')
        self.assertTrue(ok_out['formal_kpi_eligible'])

        mismatched = copy.deepcopy(base_fx)
        mismatched['home'] = 'Unrelated City FC'
        self.assertEqual(run_prediction(mismatched)['status'], 'ABSTAIN')

        for label, inline_review in (
            ('missing_reviewed_at', {'espn_name': 'Unrelated City FC', 'provider_name': 'Coventry City'}),
            ('forged_past_reviewed_at', {
                'version': 'forged-inline-1',
                'cohort': 'eng.2',
                'reviewed_at': '2020-01-01T00:00:00Z',
                'espn_id': '99999',
                'espn_name': 'Unrelated City FC',
                'provider_name': 'Coventry City',
            }),
            ('future_reviewed_at', {
                'reviewed_at': '2099-01-01T00:00:00Z',
                'espn_name': 'Unrelated City FC',
                'provider_name': 'Coventry City',
            }),
        ):
            with self.subTest(inline_alias=label):
                attack_fx = copy.deepcopy(mismatched)
                attack_fx['identity_alias_review'] = inline_review
                out = run_prediction(attack_fx)
                self.assertEqual(out['status'], 'ABSTAIN')
                self.assertFalse(out['formal_kpi_eligible'])
                self.assertIn('RAW_EVENT_TEAM_MISMATCH', out['reasons'])
                auth = quote_time_authenticity(attack_fx, attack_fx['total_quote'])
                self.assertFalse(auth['authentic'])
                self.assertIn('RAW_EVENT_TEAM_MISMATCH', auth['hard_mismatch_reasons'])

        # 2. Duplicate objects with same raw_event_id splitting identity (object 1) and prices (object 2) MUST be rejected!
        dup_fx = copy.deepcopy(base_fx)
        old_sha = dup_fx['total_quote']['source_sha256']
        orig_event = json.loads(dup_fx['quote_source_evidence'][old_sha]['payload'])[0]
        event_id_only = copy.deepcopy(orig_event)
        event_id_only['bookmakers'] = []
        event_prices_wrong_team = copy.deepcopy(orig_event)
        event_prices_wrong_team['home_team'] = 'Totally Different FC'
        for bk in event_prices_wrong_team['bookmakers']:
            for mkt in bk['markets']:
                if mkt['key'] == 'h2h':
                    for oc in mkt['outcomes']:
                        if oc['name'] == 'Coventry City':
                            oc['name'] = 'Totally Different FC'
        dup_raw = json.dumps([event_id_only, event_prices_wrong_team])
        dup_sha = hashlib.sha256(dup_raw.encode('utf-8')).hexdigest()
        dup_fx['quote_source_evidence'] = {dup_sha: {'payload': dup_raw}}
        for item in [dup_fx['total_quote'], *dup_fx['market_snapshots']]:
            item['source_sha256'] = dup_sha

        dup_out = run_prediction(dup_fx)
        self.assertEqual(dup_out['status'], 'ABSTAIN')
        self.assertFalse(dup_out['formal_kpi_eligible'])
        self.assertIn('DUPLICATE_CONFLICTING_RAW_EVENT_ID', dup_out['reasons'])
        dup_auth = quote_time_authenticity(dup_fx, dup_fx['total_quote'])
        self.assertFalse(dup_auth['authentic'])
        self.assertIn('DUPLICATE_CONFLICTING_RAW_EVENT_ID', dup_auth['hard_mismatch_reasons'])

    def test_raw_quote_event_strong_binding_across_predict_review_and_adapters(self):
        books = [
            ('Pinnacle', {'home': 2.05, 'draw': 3.55, 'away': 3.90}, {'over': 1.92, 'under': 1.96}),
            ('Betfair Exchange', {'home': 2.08, 'draw': 3.60, 'away': 3.85}, {'over': 1.93, 'under': 1.95}),
        ]
        # 1. Valid reviewed alias (Türkiye <-> Turkey) + timezone conversion (+08:00 vs Z within tolerance) PASSES!
        base_ko = datetime.now(timezone.utc) + timedelta(hours=3)
        ko_shanghai = base_ko.astimezone(timezone(timedelta(hours=8))).isoformat()
        ko_utc_plus_2m = (base_ko + timedelta(minutes=2)).strftime('%Y-%m-%dT%H:%M:%SZ')
        alias_fx = _make_live_fixture(
            'espn:9900', 'uefa.nations', 'Türkiye', 'Czechia',
            cohort='uefa.nations:A:league-phase',
            books=books,
            kickoff_at=ko_shanghai,
            raw_home='Turkey',
            raw_away='Czech Republic',
            raw_sport_key='soccer_uefa_nations_league',
            raw_commence_time=ko_utc_plus_2m,
        )
        alias_fx.update(home_name='Turkey', away_team='Czech Republic')
        alias_out = run_prediction(alias_fx)
        self.assertEqual(alias_out['status'], 'AVAILABLE')
        self.assertTrue(alias_out['formal_kpi_eligible'])
        id_and_alias = dict(alias_fx, home='Turkey', home_name='Türkiye', home_id='espn:465')
        self.assertTrue(run_prediction(id_and_alias)['formal_kpi_eligible'])
        with tempfile.TemporaryDirectory() as tmp:
            save(alias_out, alias_fx, stage='prematch', track=DEFAULT_TRACK, root=Path(tmp))
            ph, pa = map(int, alias_out['primary'].split('-'))
            rep_ok = review_batch(Path(tmp), [_ft_result('espn:9900', ph, pa)])
            self.assertEqual(rep_ok['overall']['eligible_settled_count'], 1)

        # 2. Hard mismatches (swapped home/away, cross-match reuse, competition conflict, abnormal kickoff conflict):
        #    Direct predict MUST refuse to use the quote (ABSTAIN) AND review MUST reject formal KPI!
        bad_ko = (base_ko + timedelta(hours=6)).strftime('%Y-%m-%dT%H:%M:%SZ')
        hard_cases = (
            ('swapped_home_away', {'raw_home': 'Brentford', 'raw_away': 'Arsenal'}, 'RAW_EVENT_TEAMS_SWAPPED'),
            ('cross_match_reuse', {'raw_home': 'Chelsea', 'raw_away': 'Fulham'}, 'RAW_EVENT_TEAM_MISMATCH'),
            ('competition_conflict', {'raw_sport_key': 'soccer_spain_la_liga'}, 'RAW_EVENT_COMPETITION_MISMATCH'),
            ('kickoff_conflict', {'raw_commence_time': bad_ko}, 'RAW_EVENT_KICKOFF_MISMATCH'),
        )
        for label, kwargs, expected_reason in hard_cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                fx = _make_live_fixture('espn:9901', 'eng.1', 'Arsenal', 'Brentford', books=books, **kwargs)
                out = run_prediction(fx)
                self.assertEqual(out['status'], 'ABSTAIN')
                self.assertFalse(out['formal_kpi_eligible'])
                self.assertIn('QUOTE_EVENT_IDENTITY_MISMATCH', out['reasons'])
                self.assertIn(expected_reason, out['reasons'])
                # Even if a tampered AVAILABLE freeze claims formal_kpi_eligible=True, review MUST reject formal KPI!
                clean_fx = _make_live_fixture('espn:9901', 'eng.1', 'Arsenal', 'Brentford', books=books)
                clean_out = run_prediction(clean_fx)
                save(dict(clean_out, formal_kpi_eligible=True), fx, stage='prematch', track=DEFAULT_TRACK, root=Path(tmp))
                rep = review_batch(Path(tmp), [_ft_result('espn:9901', 2, 1)])
                self.assertEqual(rep['overall']['eligible_settled_count'], 0)
                self.assertIn(expected_reason, rep['matches'][0]['formal_kpi_ineligible_reasons'])

        # 3. Missing positive identity evidence (omits raw teams/sport_key/commence_time even with verified=True):
        #    Cannot auto-certify formal_kpi_eligible=True in direct predict OR review!
        incomplete_fx = _make_live_fixture('espn:9902', 'eng.1', 'Arsenal', 'Brentford', books=books)
        old_sha = incomplete_fx['total_quote']['source_sha256']
        raw_obj = json.loads(incomplete_fx['quote_source_evidence'][old_sha]['payload'])
        raw_obj[0].pop('sport_key')
        raw_obj[0].pop('commence_time')
        new_raw = json.dumps(raw_obj)
        new_sha = hashlib.sha256(new_raw.encode()).hexdigest()
        incomplete_fx['quote_source_evidence'] = {new_sha: {'payload': new_raw}}
        for item in [incomplete_fx['total_quote'], *incomplete_fx['market_snapshots']]:
            item['source_sha256'] = new_sha
        inc_out = run_prediction(incomplete_fx)
        self.assertEqual(inc_out['status'], 'AVAILABLE')
        self.assertFalse(inc_out['formal_kpi_eligible'])
        self.assertIn('MISSING_RAW_EVENT_COMPETITION', inc_out['formal_kpi_ineligible_reasons'])
        self.assertIn('MISSING_RAW_EVENT_KICKOFF', inc_out['formal_kpi_ineligible_reasons'])

        # 4. Collection adapter parity: quote_contract.snapshot() rejects swapped/mismatched raw event even with identity_verified=True!
        with tempfile.TemporaryDirectory() as tmp:
            ev_dir = Path(tmp)
            now = datetime.now(timezone.utc)
            cutoff = (now - timedelta(seconds=5)).isoformat()
            ko = (now + timedelta(hours=3)).isoformat()
            q_at = (now - timedelta(seconds=30)).isoformat()
            swapped_odds = json.dumps([{
                'id': 'evt-swap-1',
                'sport_key': 'soccer_epl',
                'commence_time': ko,
                'home_team': 'Brentford',
                'away_team': 'Arsenal',
                'bookmakers': [{'key': 'pinnacle', 'markets': [
                    {'key': 'totals', 'last_update': q_at, 'outcomes': [
                        {'name': 'Over', 'point': 2.5, 'price': 1.92},
                        {'name': 'Under', 'point': 2.5, 'price': 1.96},
                    ]},
                ]}],
            }])
            (ev_dir / 'odds.json').write_text(swapped_odds, encoding='utf-8')
            odds_sha = hashlib.sha256(swapped_odds.encode()).hexdigest()
            row = {
                'provider': 'the-odds-api',
                'cohort': 'eng.1',
                'match_id': 'espn:9903',
                'provider_match_id': 'evt-swap-1',
                'entity_id': 'Arsenal',
                'field': 'market_quote',
                'period': 'regulation_90',
                'event_kickoff_at': ko,
                'observed_at': cutoff,
                'value': {'bookmaker': 'pinnacle', 'market': 'totals', 'line': 2.5, 'quoted_at': q_at, 'odds': {'over': 1.92, 'under': 1.96}},
                'evidence': {
                    'file': 'odds.json', 'sha256': odds_sha,
                    'url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
                    'query_time': cutoff, 'identity_verified': True,
                },
            }
            target = {
                'match_id': 'espn:9903', 'cohort': 'eng.1', 'competition': 'eng.1', 'stage': 'regular',
                'home_id': 'Arsenal', 'away_id': 'Brentford', 'kickoff_at': ko, 'cutoff_at': cutoff,
            }
            snap = build_quote_snapshot([row], target, ev_dir, provider='the-odds-api', now=now)
            self.assertEqual(snap['observations'], [])
            self.assertEqual(snap['excluded']['raw_event_identity_mismatch'], 1)


if __name__ == '__main__':
    unittest.main()
