"""Tests for read-only extra market evidence with synthetic native response shapes."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from runtime.research.candidate_market_features import market_features
except ModuleNotFoundError:
    from research.candidate_market_features import market_features


HOME = 'Example Town'
AWAY = 'Example Albion'
EVENT_ID = '00000000000000000000000000000001'
CUTOFF = '2026-12-07T12:00:00Z'
CAPTURED = '2026-12-07T11:50:00Z'
QUOTED = '2026-12-07T11:49:00Z'
LEAGUE_URL = 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds'
EVENT_URL = f'https://api.the-odds-api.com/v4/sports/soccer_epl/events/{EVENT_ID}/odds'


def _fixture():
    return {'match_id': 'espn:1', 'home': HOME, 'away': AWAY, 'competition': 'eng.1',
            'stage': 'regular', 'score_basis': 'regulation_90', 'cutoff_at': CUTOFF,
            'kickoff_at': '2026-12-07T13:00:00Z'}


def _team_outcomes(name, line=.5):
    return [{'name': side, 'point': line, 'price': price, 'description': name}
            for side, price in (('Over', 2.0), ('Under', 1.5))]


def _spread_outcomes(line):
    return [{'name': name, 'point': point, 'price': price}
            for name, point, price in ((HOME, line, 1.8), (AWAY, -line, 2.2))]


def _book(*markets, key='examplebook'):
    return {'key': key, 'markets': list(markets)}


def _market(key='team_totals', outcomes=None, *, stamp=QUOTED):
    return {'key': key, 'last_update': stamp,
            'outcomes': _team_outcomes(HOME) + _team_outcomes(AWAY, 1.5) if outcomes is None else outcomes}


def _event(*books):
    return {'id': EVENT_ID, 'sport_key': 'soccer_epl', 'home_team': HOME, 'away_team': AWAY,
            'commence_time': _fixture()['kickoff_at'], 'bookmakers': list(books)}


def _capture(event, *, stamp=CAPTURED, url=EVENT_URL, **fields):
    payload = json.dumps(event, ensure_ascii=False)
    return {'payload': payload, 'sha256': hashlib.sha256(payload.encode()).hexdigest(),
            'url': url, 'captured_at': stamp, **fields}


def _with_captures(*captures):
    return dict(_fixture(), candidate_market_captures=list(captures))


def _reference(capture, **kwargs):
    return dict(match_id='espn:1', provider_match_id=EVENT_ID, market='1x2', period='regulation_90',
                quoted_at=QUOTED, query_time=CAPTURED,
                source_sha256=capture['sha256'], source_url=capture['url'], **kwargs)


class NativeMarketFeaturesTests(unittest.TestCase):
    def test_returns_native_bilateral_team_totals_and_nonredundant_and_redundant_spreads(self):
        lines = [-2.0, -1.5, -1.0, -.75, -.5, -.25, 0, .25, .5, .75, 1.5, 2.0]
        alternate = _market('alternate_spreads', [outcome for line in lines for outcome in _spread_outcomes(line)])
        fixture = _with_captures(_capture(_event(_book(_market(), alternate)),
                                          url=EVENT_URL + '?markets=team_totals,alternate_spreads&oddsFormat=decimal'))
        before = deepcopy(fixture)
        got = market_features(fixture)
        self.assertEqual(fixture, before)
        self.assertEqual(set(got), {'team_totals', 'spreads', 'redundant_spreads'})
        self.assertEqual({section['status'] for section in got.values()}, {'AVAILABLE'})
        pairs = got['team_totals']['quotes']
        self.assertEqual({(q['team'], q['line']) for q in pairs}, {('home', .5), ('away', 1.5)})
        self.assertAlmostEqual(pairs[0]['over_share'], 1.5 / (2 + 1.5))
        self.assertEqual(pairs[0]['decimal_odds'], {'over': 2.0, 'under': 1.5})
        self.assertEqual(pairs[0]['source_sha256'], fixture['candidate_market_captures'][0]['sha256'])
        self.assertEqual(pairs[0]['provider_match_id'], EVENT_ID)
        self.assertEqual(pairs[0]['period'], 'regulation_90')
        self.assertEqual(pairs[0]['captured_at'], '2026-12-07T11:50:00+00:00')
        self.assertEqual(pairs[0]['quoted_at'], '2026-12-07T11:49:00+00:00')
        for section, want in (('spreads', {x for x in lines if abs(x) > .5}),
                              ('redundant_spreads', {-.5, -.25, 0, .25, .5})):
            self.assertEqual({q['home_line'] for q in got[section]['quotes']}, want)
            self.assertAlmostEqual(got[section]['quotes'][0]['home_share'], 2.2 / (1.8 + 2.2))

    def test_loads_a_file_and_archive_field_aliases(self):
        archive = _capture(_event(_book(_market())))
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'native.json'
            path.write_bytes(archive['payload'].encode())
            receipt = {'source_url': archive['url'], 'source_sha256': archive['sha256'], 'file': str(path),
                       'requested_at': '2026-12-07T11:49:59.500Z', 'captured_at': CAPTURED,
                       'status': 'OK', 'http_status': 200, 'provider_match_id': EVENT_ID,
                       'match_id': 'espn:1'}
            self.assertEqual(market_features(_with_captures(receipt))['team_totals']['status'], 'AVAILABLE')
            path.write_text('{}', encoding='utf-8')
            self.assertEqual(market_features(_with_captures(receipt))['team_totals']['status'], 'UNAVAILABLE')

    def test_cache_of_retained_bytes_and_independent_receipts(self):
        raw = _event(_book(_market('spreads', _spread_outcomes(-1.0))))
        proof = _capture([raw], url=LEAGUE_URL + '?markets=h2h,spreads')
        sha = proof['sha256']
        fixture = dict(_fixture(), market_snapshots=[_reference(proof)], quote_source_evidence={sha: proof})
        self.assertEqual(market_features(fixture)['spreads']['status'], 'AVAILABLE')

        fixture['quote_source_evidence'][sha] = {'payload': proof['payload']}
        self.assertEqual(market_features(fixture)['spreads']['status'], 'UNAVAILABLE')
        row = fixture['market_snapshots'][0]
        row['capture_receipt'] = {key: proof[key] for key in ('sha256', 'url', 'captured_at')}
        self.assertEqual(market_features(fixture)['spreads']['status'], 'AVAILABLE')
        row['capture_receipt']['payload'] = '{}'
        self.assertEqual(market_features(fixture)['spreads']['status'], 'UNAVAILABLE')

    def test_a_separate_file_cannot_borrow_an_unbound_clock_or_hide_bad_bytes(self):
        raw = _event(_book(_market('spreads', _spread_outcomes(-1.0))))
        proof = _capture([raw], url=LEAGUE_URL)
        sha = proof['sha256']
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'original.json'
            path.write_text(proof['payload'], encoding='utf-8')
            fixture = dict(_fixture(), market_snapshots=[_reference(proof)],
                           quote_source_evidence={sha: {'file': str(path)}})
            row = fixture['market_snapshots'][0]
            row['source_evidence'] = {'captured_at': CAPTURED, 'url': LEAGUE_URL}
            self.assertEqual(market_features(fixture)['spreads']['status'], 'UNAVAILABLE')
            row['source_evidence']['sha256'] = sha
            self.assertEqual(market_features(fixture)['spreads']['status'], 'AVAILABLE')
            row['source_evidence']['file'] = str(path.with_name('missing.json'))
            self.assertEqual(market_features(fixture)['spreads']['status'], 'UNAVAILABLE')

    def test_later_byte_cache_clock_needs_a_separate_original_receipt(self):
        raw = _event(_book(_market('spreads', _spread_outcomes(-1.0))))
        proof = _capture([raw], url=LEAGUE_URL, stamp='2026-12-07T12:10:00Z')
        sha = proof['sha256']
        fixture = dict(_fixture(), total_quote=_reference(proof), quote_source_evidence={sha: proof})
        self.assertEqual(market_features(fixture)['spreads']['status'], 'UNAVAILABLE')
        fixture['total_quote']['capture_receipt'] = {'url': proof['url'], 'sha256': sha, 'captured_at': CAPTURED}
        self.assertEqual(market_features(fixture)['spreads']['status'], 'AVAILABLE')
        proof['payload'] = '{}'
        self.assertEqual(market_features(fixture)['spreads']['status'], 'UNAVAILABLE')

    def test_normalized_reference_origin_must_be_available_at_the_fixture_cutoff(self):
        raw = _event(_book(_market('spreads', _spread_outcomes(-1.0))))
        proof = _capture([raw], url=LEAGUE_URL)
        row = _reference(proof, origin_cutoff_at='2026-12-07T11:51:00Z',
                         origin_created_at='2026-12-07T11:52:00Z', origin_channel_created_at=CUTOFF)
        fixture = dict(_fixture(), market_snapshots=[row], quote_source_evidence={proof['sha256']: proof})
        self.assertEqual(market_features(fixture)['spreads']['status'], 'AVAILABLE')
        row['origin_channel_created_at'] = '2026-12-07T12:00:01Z'
        self.assertEqual(market_features(fixture)['spreads']['status'], 'UNAVAILABLE')

    def test_source_and_event_identity_must_agree(self):
        cases = {
            'provider_id': lambda event, capture: capture.update(provider_match_id='different'),
            'fixture_id': lambda event, capture: capture.update(match_id='espn:2'),
            'raw_id': lambda event, capture: event.update(id='different'),
            'league': lambda event, capture: event.update(sport_key='soccer_efl_champ'),
            'wrong_kickoff': lambda event, capture: event.update(commence_time='2026-12-07T14:00:00Z'),
            'kickoff_earlier_than_cutoff': lambda event, capture: event.update(commence_time='2026-12-07T11:59:00Z'),
            'home_away_swapped': lambda event, capture: event.update(home_team=AWAY, away_team=HOME),
            'wrong_away': lambda event, capture: event.update(away_team='Somewhere Else'),
            'hostname': lambda event, capture: capture.update(url=EVENT_URL.replace('api.the-odds-api.com', 'example.test')),
            'wrong_route': lambda event, capture: capture.update(url=EVENT_URL.replace('/odds', '/markets')),
            'wrong_port': lambda event, capture: capture.update(url=EVENT_URL.replace('.com/', '.com:8080/')),
            'extra_time': lambda event, capture: event.update(period='extra_time'),
        }
        for name, change in cases.items():
            with self.subTest(name=name):
                event, fields = _event(_book(_market())), {}
                change(event, fields)
                self.assertEqual(market_features(_with_captures(_capture(event, **fields)))['team_totals']['status'],
                                 'UNAVAILABLE')
        event = _event(_book(_market()))
        ambiguous = _capture([event, deepcopy(event)], url=LEAGUE_URL, provider_match_id=EVENT_ID)
        self.assertEqual(market_features(_with_captures(ambiguous))['team_totals']['status'], 'UNAVAILABLE')

    def test_ambiguous_provider_ids_cannot_mix(self):
        first = _event(_book(_market()))
        second = dict(first, id='renamed')
        captures = [_capture(first), _capture(second, url=EVENT_URL.replace(EVENT_ID, 'renamed'))]
        self.assertEqual(market_features(_with_captures(*captures))['team_totals']['reason'],
                         'CONFLICTING_PROVIDER_EVENT_IDS')

    def test_invalid_raw_sources_and_cache_entries_do_not_veto_an_independent_valid_capture(self):
        event = _event(_book(_market()))
        duplicate = _capture([event, event], url=LEAGUE_URL, provider_match_id=EVENT_ID)
        valid = _capture(event)
        f = _with_captures(duplicate, dict(valid, file=None), valid)
        f['quote_source_evidence'] = {'bad': {'url': EVENT_URL, 'sha256': valid['sha256'], 'file': None},
                                     valid['sha256']: ['unusable'], 'other': {'url': 'https://[bad'}}
        result = market_features(f)['team_totals']
        self.assertEqual(result['status'], 'AVAILABLE')
        self.assertEqual(result['evidence']['verified_capture_count'], 1)

    def test_espn_side_ids_can_be_resolved_by_an_independent_as_of_board(self):
        f = _with_captures(_capture(_event(_book(_market()))))
        f.update(home='espn:76', away='espn:89')
        sides = [{'homeAway': side, 'team': {'id': team_id, 'displayName': name}}
                 for side, team_id, name in (('home', '76', HOME), ('away', '89', AWAY))]
        board = {'events': [{'id': '1', 'date': f['kickoff_at'], 'competitions': [{'competitors': sides}]}]}
        url = 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard'
        proof = _capture(board, url=url)
        f['candidate_market_captures'][0]['identity_evidence'] = proof
        self.assertEqual(market_features(f)['team_totals']['status'], 'AVAILABLE')
        proof['captured_at'] = '2026-12-07T12:00:01Z'
        self.assertEqual(market_features(f)['team_totals']['status'], 'UNAVAILABLE')

        proof['captured_at'] = CAPTURED
        original = {'url': url, 'sha256': proof['sha256'], 'captured_at': CAPTURED, 'status': 'OK'}
        for fields, expected in (({}, 'AVAILABLE'), ({'suspended': True}, 'UNAVAILABLE'),
                                 ({'http_status': 500}, 'UNAVAILABLE'),
                                 ({'tls_verification_disabled': True}, 'UNAVAILABLE'),
                                 ({'source_sha256': 'f' * 64}, 'UNAVAILABLE')):
            with self.subTest(fields=fields):
                proof['capture_receipt'] = dict(original, **fields)
                self.assertEqual(market_features(f)['team_totals']['status'], expected)

    def test_requires_valid_own_pre_cutoff_clocks(self):
        event = _event(_book(_market()))
        for time in ('2026-12-07T12:00:00.001Z', '2026-12-07T11:50:00', None):
            with self.subTest(capture=time):
                self.assertEqual(market_features(_with_captures(_capture(event, stamp=time)))['team_totals']['status'],
                                 'UNAVAILABLE')
        for time in (CAPTURED, '2026-12-07T11:50:00.001Z', '2026-12-07T11:49:00', None):
            with self.subTest(quote=time):
                changed = _event(_book(_market(stamp=time)))
                self.assertEqual(market_features(_with_captures(_capture(changed)))['team_totals']['status'],
                                 'UNAVAILABLE')
        for fields in ({'query_time': '2026-12-07T11:51:00Z'}, {'requested_at': '2026-12-07T11:51:00Z'},
                       {'quote_time_basis': 'capture_time_proxy'}, {'tls_verification_disabled': True}):
            with self.subTest(fields=fields):
                self.assertEqual(market_features(_with_captures(_capture(event, **fields)))['team_totals']['status'],
                                 'UNAVAILABLE')
        capture = _capture(event, stamp=CUTOFF, query_time='2026-12-07T20:00:00+08:00')
        self.assertEqual(market_features(_with_captures(capture))['team_totals']['status'], 'AVAILABLE')

    def test_market_and_outcome_capture_clocks_must_match_the_verified_capture(self):
        valid = '2026-12-07T19:50:00+08:00'
        for field in ('captured_at', 'query_time'):
            for stamp in (valid, QUOTED, '2026-12-07T12:00:01Z', '2026-12-07T11:50:00'):
                for scope in ('market', 'outcome'):
                    with self.subTest(field=field, stamp=stamp, scope=scope):
                        totals = _market()
                        target = totals if scope == 'market' else totals['outcomes'][0]
                        target[field] = stamp
                        spread = _market('spreads', _spread_outcomes(-1.0))
                        fixture = _with_captures(_capture(_event(_book(totals, spread))))
                        features = market_features(fixture)
                        self.assertEqual(features['team_totals']['status'], 'AVAILABLE' if stamp == valid else 'UNAVAILABLE')
                        self.assertEqual(features['spreads']['status'], 'AVAILABLE')

    def test_max_age_uses_fixture_cutoff_with_separate_archival_inventory(self):
        odds = _event(_book(_market(stamp='2026-12-07T10:59:59.999Z')))
        f = _with_captures(_capture(odds))
        got = market_features(f)['team_totals']
        self.assertEqual((got['status'], got['reason']), ('UNAVAILABLE', 'STALE_AT_CUTOFF'))
        self.assertEqual(got['evidence']['rejections']['STALE_AT_CUTOFF'], 2)
        self.assertEqual(market_features(f, max_age=None)['team_totals']['status'], 'AVAILABLE')
        at_boundary = _event(_book(_market(stamp='2026-12-07T11:00:00Z')))
        self.assertEqual(market_features(_with_captures(_capture(at_boundary)))['team_totals']['status'], 'AVAILABLE')
        only_home = _event(_book(_market(outcomes=_team_outcomes(HOME), stamp='2026-12-07T10:59:59Z')))
        self.assertEqual(market_features(_with_captures(_capture(only_home)))['team_totals']['reason'],
                         'NO_BILATERAL_TEAM_TOTALS')

    def test_team_total_quotes_cannot_mix_books_captures_markets_teams_or_lines(self):
        home, away = _team_outcomes(HOME), _team_outcomes(AWAY)
        events = (
            [_event(_book(_market(outcomes=home)), _book(_market(outcomes=away), key='other'))],
            [_event(_book(_market(outcomes=home))), _event(_book(_market(outcomes=away)))],
            [_event(_book(_market(outcomes=home), _market('alternate_team_totals', away)))],
            [_event(_book(_market(outcomes=home + [away[0], dict(away[1], point=1.0)])))],
            [_event(_book(_market(outcomes=home + away + _team_outcomes('Unknown'))))],
            [_event(_book(_market(outcomes=home + [away[0], dict(away[1], event_id='different')])))],
        )
        for index, raw in enumerate(events):
            with self.subTest(index=index):
                f = _with_captures(*(_capture(event, stamp=f'2026-12-07T11:5{i}:00Z') for i, event in enumerate(raw)))
                self.assertEqual(market_features(f)['team_totals']['status'], 'UNAVAILABLE')

    def test_spreads_require_opposite_lines_correct_sides_and_decimal_prices(self):
        home, away = _spread_outcomes(-1.0)
        for bad_away in (dict(away, point=-1.0), dict(away, point=1.5), dict(away, name='Draw'),
                         dict(away, price=True), dict(away, price=1.0), dict(away, period='first_half'),
                         dict(away, quoted_at='2026-12-07T11:48:00Z')):
            with self.subTest(away=bad_away):
                f = _with_captures(_capture(_event(_book(_market('spreads', [home, bad_away])))))
                self.assertEqual(market_features(f)['spreads']['status'], 'UNAVAILABLE')
        f = _with_captures(_capture(_event(_book(_market('spreads_h1', [home, away])))))
        self.assertEqual(market_features(f)['spreads']['status'], 'UNAVAILABLE')

    def test_offsetting_quarter_lines_preserve_signed_home_handicap_and_side_prices(self):
        for home_line in (-1.25, -.75, .75, 1.25):
            with self.subTest(home_line=home_line):
                outcomes = list(reversed(_spread_outcomes(home_line)))
                fixture = _with_captures(_capture(_event(_book(_market('spreads', outcomes)))))
                result = market_features(fixture)
                self.assertEqual(result['redundant_spreads']['quotes'], [])
                quote, = result['spreads']['quotes']
                self.assertEqual(quote['home_line'], home_line)
                self.assertEqual(quote['decimal_odds'], {'home': 1.8, 'away': 2.2})

    def test_conflicts_at_the_same_provider_time_fail_without_input_order_dependence(self):
        left = _capture(_event(_book(_market('spreads', _spread_outcomes(-1.0)))))
        prices = _spread_outcomes(-1.0)
        prices[0]['price'] = 1.6
        right = _capture(_event(_book(_market('alternate_spreads', prices, stamp='2026-12-07T19:49:00+08:00'))),
                         stamp='2026-12-07T11:52:00Z')
        for sources in ([left, right], [right, left]):
            result = market_features(_with_captures(*sources))['spreads']
            self.assertEqual(result['reason'], 'CONFLICTING_SAME_TIME_QUOTES')
            self.assertEqual(result['quotes'], [])
        repeated = market_features(_with_captures(left, deepcopy(left)))['spreads']
        self.assertEqual(len(repeated['quotes']), 1)

    def test_conflicting_last_update_at_same_capture_time_is_not_selected(self):
        first = _capture(_event(_book(_market('spreads', _spread_outcomes(-1.5)))))
        second = _capture(_event(_book(_market('spreads', _spread_outcomes(-1.5), stamp='2026-12-07T11:48:00Z'))))
        self.assertEqual(market_features(_with_captures(first, second))['spreads']['reason'],
                         'CONFLICTING_SAME_TIME_QUOTES')

    def test_conflicting_extra_side_cannot_be_hidden_by_an_otherwise_complete_market(self):
        home, away = _spread_outcomes(-1.0)
        good = _market('spreads', [home, away])
        partial = _market('alternate_spreads', [dict(home, price=1.7)])
        other = _market('alternate_spreads', [*_spread_outcomes(-1.5)])
        fixture = _with_captures(_capture(_event(_book(good, partial, other))))
        self.assertEqual({q['home_line'] for q in market_features(fixture)['spreads']['quotes']}, {-1.5})

    def test_ignores_unverified_and_malformed_optional_market_fields(self):
        fixture = dict(_fixture(), team_totals=_market(), spreads=_market('spreads', _spread_outcomes(1.5)),
                       quote_source_evidence={'rubbish': 2}, market_snapshots='invalid',
                       candidate_market_captures=[None, {}, {'url': 'https://['}])
        features = market_features(fixture)
        self.assertEqual({s['status'] for s in features.values()}, {'UNAVAILABLE'})
        self.assertEqual({s['reason'] for s in market_features(None).values()}, {'INVALID_FIXTURE_OR_CUTOFF'})

    def test_ambiguous_json_objects_and_parsed_objects_do_not_prove_raw_bytes(self):
        native = _event(_book(_market()))
        proof = _capture(native)
        duplicate = proof['payload'].replace('"sport_key":', '"sport_key":"soccer_efl_champ","sport_key":')
        self.assertEqual(market_features(_with_captures(dict(proof, payload=duplicate,
                                                            sha256=hashlib.sha256(duplicate.encode()).hexdigest())))
                         ['team_totals']['status'], 'UNAVAILABLE')
        self.assertEqual(market_features(_with_captures(dict(proof, payload=native)))['team_totals']['status'],
                         'UNAVAILABLE')


if __name__ == '__main__':
    unittest.main()
