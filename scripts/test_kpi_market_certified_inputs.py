import unittest

from scripts import kpi_market_certified_inputs as certified


QUOTED_AT = '2026-11-22T14:04:00Z'
QUERY = certified.aware('2026-11-22T14:05:00Z')
CUTOFF = certified.aware('2026-11-22T14:15:00Z')


def market(key, outcomes, quoted_at=QUOTED_AT):
    return {'key': key, 'outcomes': outcomes, 'last_update': quoted_at}


def book(key, title, *markets):
    return {'title': title, 'key': key, 'last_update': QUOTED_AT, 'markets': list(markets)}


def event(*books):
    return {'home_team': 'Club A', 'away_team': 'Club B', 'commence_time': '2026-11-22T15:00:00Z',
            'bookmakers': list(books)}


class CertifiedMarketInputsTests(unittest.TestCase):
    def test_same_capture_exchange_h2h_and_exact_line_total_keep_separate_pools(self):
        home_draw_away = [{'name': side, 'price': price}
                          for side, price in [('Club A', 2.05), ('Draw', 3.75), ('Club B', 3.6)]]
        total = [{'name': side, 'point': 2.75, 'price': price}
                 for side, price in [('Over', 2.06), ('Under', 1.88)]]
        wrong_line = [{**outcome, 'point': 2.5} for outcome in total]
        source = event(
            book('pinnacle', 'Pinnacle', market('h2h', home_draw_away), market('totals', total)),
            book('betfair_ex_eu', 'Betfair', market('h2h', home_draw_away), market('totals', wrong_line)),
        )
        accepted, rejected = certified.raw_market_books(source, line=2.75, query=QUERY, cutoff=CUTOFF)
        self.assertEqual(set(accepted['h2h']), {'pinnacle', 'betfair exchange'})
        self.assertEqual(set(accepted['totals']), {'pinnacle'})
        self.assertEqual(accepted['h2h']['betfair exchange']['book_key'], 'betfair_ex_eu')
        self.assertEqual(accepted['totals']['pinnacle']['prices'], {'over': 2.06, 'under': 1.88})
        self.assertEqual(rejected, {'different_total_line': 1})

    def test_missing_market_clock_late_stale_and_conflicting_rows_never_supply_prices(self):
        odds = [{'name': side, 'price': price}
                for side, price in [('Club A', 2.05), ('Draw', 3.75), ('Club B', 3.6)]]
        standard = market('h2h', odds)
        conflicting = market('h2h', [{**outcome, 'price': outcome['price'] + 0.1} for outcome in odds])
        source = event(
            book('duplicate', 'Duplicate', standard, standard),
            book('conflict', 'Conflict', standard, conflicting),
            book('ungrounded', 'Ungrounded', market('h2h', odds, quoted_at=None)),
            book('late', 'Late', market('h2h', odds, quoted_at='2026-11-22T14:06:00Z')),
            book('stale', 'Stale', market('h2h', odds, quoted_at='2026-11-22T13:00:00Z')),
        )
        accepted, rejected = certified.raw_market_books(source, line=2.75, query=QUERY, cutoff=CUTOFF)
        self.assertEqual(set(accepted['h2h']), {'duplicate'})
        self.assertEqual(rejected, {'conflicting_book_market': 1, 'missing_or_invalid_market_clock': 1,
                                    'late_or_stale_market_clock': 2})


if __name__ == '__main__':
    unittest.main()
