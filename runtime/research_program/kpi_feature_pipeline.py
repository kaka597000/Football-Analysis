"""Build source-backed market and strictly prior-day context for Phase 1 research.

The six requested legacy files and the original M1 223-feature implementation were
not recovered. This implementation uses the registered Football-Data CSV fields
and earlier Understat and result observations with an explicit date-proxy clock.
"""

import argparse
from collections import Counter, defaultdict
import csv
from datetime import date, timedelta, timezone
from functools import lru_cache
import gzip
from hashlib import sha256
from io import StringIO
from itertools import groupby
import json
from math import isfinite, log
from pathlib import Path
from statistics import mean, pstdev
import sys
import tarfile
from zoneinfo import ZoneInfo

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
for location in (ROOT, ROOT / 'runtime'):
    if str(location) not in sys.path:
        sys.path.insert(0, str(location))

from publication import deliver
from research_program.market_baseline import quote_only_matrices
from research_program.sharp_consensus_kernel import power_devig
from scripts.kpi_market_history_inputs import (
    LEAGUES, TOTAL, TOTAL_LINE, WDL, WDL_BOOKS,
    closing_books, decimal_prices, paired_baseline, raw_fixture,
)
from v2_test.data_contract import aware


HISTORICAL = 'HISTORICAL_DATE_PROXY'
CERTIFIED = 'TIMESTAMP_CERTIFIED'
BEIJING = ZoneInfo('Asia/Shanghai')
BIG_FIVE = frozenset(LEAGUES.values())
SIDES = ('home', 'away')
DEVELOPMENT = {
    'fit': ('fit', ('1920', '2021', '2122', '2223', '2324'), 'train_1920_through_2324', 8955),
    'select': ('selection', ('2425',), 'tune_2425', 1752),
}
BOOK_TOTAL_PREFIX = {'Bet365': 'B365', 'Pinnacle': 'P', 'Betfair Exchange': 'BFE'}
AGGREGATE_PREFIX = {'market_average': 'Avg', 'market_maximum': 'Max'}
PHASES = ('open_proxy', 'close_proxy')
QUOTE_MARKETS = ('wdl', 'total', 'ah')
CLOSING_WDL_COLUMNS = {
    name: tuple(f'{prefix}C{side}' for side in 'HDA')
    for name, prefix in (*AGGREGATE_PREFIX.items(), ('Pinnacle', 'PS'))
}
HISTORY_FIELDS = ('xg_luck_diff', 'attack_diff', 'shot_efficiency_diff', 'attack_volatility', 'team_stability')
FIELDS = (*HISTORY_FIELDS, 'books_disagreement', 'market_agreement',
          'ah_line', 'ah_probs', 'wdl_steam', 'total_steam', 'ah_steam', 'ah_line_move')
WINDOW, MINIMUM = 8, 3

__all__ = [
    'BIG_FIVE', 'CERTIFIED', 'DEVELOPMENT', 'FIELDS', 'HISTORICAL', 'MINIMUM', 'WINDOW',
    'TeamMemory', 'build_contexts', 'feature_schema', 'load_development_market_paths',
    'load_market_paths', 'load_market_paths_from_csvs', 'main', 'market_reference_coverage',
    'write_development_contexts',
]


def _season_files(rows, seasons):
    allowed = frozenset(seasons)
    if not allowed or any(not isinstance(season, str) or len(season) != 4 or not season.isascii()
                          or not season.isdigit() for season in allowed):
        raise ValueError('An explicit football-data season allowlist is required')
    filenames = {f'{season}_{division}.csv': (season, division)
                 for season in allowed for division in LEAGUES}
    grouped = defaultdict(list)
    seen = set()
    for row in rows:
        filename = row.get('source_file')
        if filename not in filenames or row.get('season') != filenames[filename][0]:
            raise ValueError(f'Fixture outside the permitted raw CSV seasons: {row.get("match_id")}')
        if row['match_id'] in seen:
            raise ValueError(f'Duplicate match ID: {row["match_id"]}')
        seen.add(row['match_id'])
        grouped[filename].append(row)
    return grouped, filenames


def load_market_paths(rows, archive_path, *, seasons):
    """Extract only explicitly allowed source CSV members referenced by the supplied fixtures."""
    grouped, filenames = _season_files(rows, seasons)
    pending = {f'raw/close/{name}': name for name in grouped}
    result = {}
    if not pending:
        return result
    with tarfile.open(archive_path, mode='r|*') as archive:
        for member in archive:
            filename = pending.pop(member.name, None)
            if filename is None:
                continue
            if not member.isfile():
                raise ValueError(f'Not an archived regular file: {member.name}')
            with archive.extractfile(member) as handle:
                result.update(_verify_csv(filename, filenames[filename], grouped[filename], handle.read()))
            if not pending:
                break
    if pending:
        raise ValueError(f'Missing source CSVs: {sorted(pending)}')
    return result


def load_development_market_paths(rows, archive_path):
    seasons = tuple(season for _, allowed, _, _ in DEVELOPMENT.values() for season in allowed)
    return load_market_paths(rows, archive_path, seasons=seasons)


def load_market_paths_from_csvs(rows, csvs, *, seasons):
    """Verify registered fixtures against standalone CSV bytes or paths keyed by source filename."""
    grouped, filenames = _season_files(rows, seasons)
    result = {}
    for filename, records in grouped.items():
        source = csvs[filename]
        data = source if isinstance(source, bytes) else Path(source).read_bytes()
        result.update(_verify_csv(filename, filenames[filename], records, data))
    return result


def _verify_csv(filename, file_identity, rows, data):
    season, division = file_identity
    source_sha = sha256(data).hexdigest()
    source_url = f'https://www.football-data.co.uk/mmz4281/{season}/{division}.csv'
    reader = csv.DictReader(StringIO(data.decode('utf-8-sig'), newline=''))
    raw_rows = {reader.line_num: raw for raw in reader}
    seen_lines = set()
    output = {}
    for row in rows:
        match_id = row['match_id']
        line = row.get('source_line')
        if (type(line) is not int or line in seen_lines or line not in raw_rows
                or row.get('source_sha256') != source_sha or row.get('source_url') != source_url
                or row.get('score_basis') != 'regulation_90' or row.get('stage') != 'regular'):
            raise ValueError(f'Source line, checksum, URL or result scope mismatch: {match_id}')
        raw = raw_rows[line]
        day, home, away, home_goals, away_goals = raw_fixture(raw, division)
        cohort = LEAGUES[division]
        identity = '|'.join((cohort, day, home, away))
        expected_id = 'football-data:' + sha256(identity.encode()).hexdigest()[:24]
        if ([expected_id, cohort, day, home, away, home_goals, away_goals] != [row[key] for key in (
                'match_id', 'cohort', 'game_date', *SIDES, 'home_goals', 'away_goals')]
                or any(row.get(f'{side}_id') != f'football-data-team:{cohort}:{row[side]}' for side in SIDES)
                or day[:4] not in (f'20{season[:2]}', f'20{season[2:]}')
                or row.get('historical_proxy') is not True or row.get('timestamp_certified') is not False):
            raise ValueError(f'Raw fixture identity, date, or result mismatch: {match_id}')
        wdl, total = closing_books(raw)
        baseline = paired_baseline(wdl, total)
        expected = {'bookmaker': None, 'h2h': None, 'total': None} if baseline is None else baseline
        expected_total = total.get(expected['bookmaker'])
        if (row.get('books_wdl') != wdl or row.get('books_total') != total
                or row.get('bookmaker') != expected['bookmaker'] or row.get('wdl_prices') != expected['h2h']
                or row.get('total_prices') != expected_total or row.get('line') != (TOTAL_LINE if total else None)):
            raise ValueError(f'Registered closing quotes differ from the raw source: {match_id}')
        seen_lines.add(line)
        output[match_id] = _raw_market_path(row, raw, wdl)
    return output


def _number(value, *, integer=False):
    if type(value) not in (int, float) or not isfinite(value) or value < 0:
        return None
    return value if not integer or type(value) is int else None


def _shots(value):
    try:
        return _number(int(value), integer=True)
    except (ValueError, TypeError):
        return None


def _quarter_line(value):
    if type(value) not in (int, float) or not isfinite(value) or not float(4 * value).is_integer():
        return None
    return float(value) if value else 0.0


def _opening_wdl_books(raw):
    quotes = {}
    for prefix, book in WDL_BOOKS.items():
        prices = decimal_prices(raw, tuple(f'{prefix}{side}' for side in 'HDA'), WDL)
        if prices is None:
            continue
        if book in quotes and quotes[book] != prices:
            raise ValueError(f'Conflicting raw pre-closing prices for {book}')
        quotes[book] = prices
    return quotes


def _line_from_csv(raw_value):
    try:
        return _quarter_line(float(raw_value))
    except (ValueError, TypeError):
        return None


def _quote_path(raw, wdl_by_phase, prefix, handicap_by_phase):
    quotes = {}
    for phase, suffix, wdl, handicap in zip(PHASES, ('', 'C'), wdl_by_phase, handicap_by_phase, strict=True):
        total, ah = None, None
        if prefix is not None:
            stem = f'{prefix}{suffix}'
            total = decimal_prices(raw, (f'{stem}>2.5', f'{stem}<2.5'), TOTAL)
            if handicap is not None:
                ah = decimal_prices(raw, (f'{stem}AHH', f'{stem}AHA'), SIDES)
        quotes[phase] = {'wdl': wdl, 'total': total, 'total_line': TOTAL_LINE if total is not None else None,
                         'ah': ah, 'ah_line': handicap if ah is not None else None}
        quotes[phase]['masks'] = {market: quotes[phase][market] is not None for market in QUOTE_MARKETS}
    opening, closing = (quotes[phase] for phase in PHASES)
    quotes['comparable'] = {
        market: opening['masks'][market] and closing['masks'][market]
        and (market == 'wdl' or opening[f'{market}_line'] == closing[f'{market}_line'])
        for market in QUOTE_MARKETS
    }
    return quotes


def _raw_market_path(row, raw, closing_wdl):
    # The source applies one reported home-side handicap per phase to its AH columns.
    handicap_by_phase = tuple(_line_from_csv(raw.get(column)) for column in ('AHh', 'AHCh'))
    opening_wdl = _opening_wdl_books(raw)
    bookmakers = {}
    for book in sorted(set(opening_wdl) | set(closing_wdl) | set(BOOK_TOTAL_PREFIX)):
        bookmakers[book] = _quote_path(raw, (opening_wdl.get(book), closing_wdl.get(book)),
                                      BOOK_TOTAL_PREFIX.get(book), handicap_by_phase)
    aggregates = {}
    for name, prefix in AGGREGATE_PREFIX.items():
        wdl = tuple(decimal_prices(raw, tuple(f'{prefix}{suffix}{side}' for side in 'HDA'), WDL)
                    for suffix in ('', 'C'))
        aggregates[name] = _quote_path(raw, wdl, prefix, handicap_by_phase)
    raw_closing_wdl = {}
    for columns in CLOSING_WDL_COLUMNS.values():
        for column in columns:
            price = decimal_prices(raw, (column,), (column,))
            raw_closing_wdl[column] = price[column] if price is not None else None

    book = row['bookmaker']
    selected = bookmakers.get(book, {})
    return {
        'match_id': row['match_id'], 'bookmaker': book,
        'source': {key: row[key] for key in ('source_file', 'source_line', 'source_sha256', 'source_url')},
        **{phase: selected.get(phase, {}) for phase in PHASES},
        'result_shots': {'home': _shots(raw.get('HS')), 'away': _shots(raw.get('AS'))},
        'market_references': {
            'clock_mode': HISTORICAL, 'bookmakers': bookmakers, **aggregates,
            'raw_closing_wdl': raw_closing_wdl,
            'raw_closing_wdl_masks': {column: value is not None for column, value in raw_closing_wdl.items()},
        },
    }


def _game_clock(row):
    certified = (row.get('timestamp_certified') is True
                 or (row.get('timestamp_certified') is not False
                     and str(row.get('evidence_type', '')).startswith('AS_OF_RAW_MARKET_')))
    if not certified:
        logical_day = row.get('game_date')
        if not isinstance(logical_day, str) or date.fromisoformat(logical_day).isoformat() != logical_day:
            raise ValueError('An ISO calendar date is required')
        return logical_day, HISTORICAL
    if row.get('historical_proxy') is True:
        raise ValueError('Conflicting source clock markers')
    kickoff, cutoff = aware(row.get('kickoff_at')), aware(row.get('cutoff_at'))
    utc_day, beijing_day = (kickoff.astimezone(zone).date().isoformat() for zone in (timezone.utc, BEIJING))
    if cutoff >= kickoff or row.get('game_date') not in (utc_day, beijing_day):
        raise ValueError('Timestamp-certified fixture clock or date conflicts with the cutoff')
    return beijing_day, CERTIFIED


def _probabilities(prices, keys):
    if (not isinstance(prices, dict) or set(prices) != set(keys)
            or any(_number(value) is None or value <= 1 for value in prices.values())):
        return None
    return power_devig(prices, keys)


def _book_disagreement(book_prices):
    vectors = [value for prices in book_prices.values() if (value := _probabilities(prices, WDL)) is not None]
    if len(vectors) < 2:
        return None
    probs = np.stack(vectors)
    return float(np.mean(np.sum(np.abs(probs - probs.mean(axis=0)), axis=1) / 2))


def _steam(opening, closing, first, last):
    if opening is None or closing is None:
        return None
    return log(closing[first] / closing[last]) - log(opening[first] / opening[last])


@lru_cache(maxsize=2048)
def _implied_ah_share(wdl, total, total_line, ah_line):
    # Reuse the same WDL/total score projection and preserve the Power-de-vigged targets.
    wdl_odds = {side: 1 / float(probability) for side, probability in zip(WDL, wdl, strict=True)}
    total_odds = {side: 1 / float(probability) for side, probability in zip(TOTAL, total, strict=True)}
    try:
        _, matrix = quote_only_matrices(wdl_odds, dict(total_odds, line=total_line))
    except (ValueError, RuntimeError):
        return None
    margins = np.subtract.outer(np.arange(matrix.shape[0]), np.arange(matrix.shape[1]))
    legs = (ah_line,) if (ah_line * 2).is_integer() else (ah_line - 0.25, ah_line + 0.25)
    units = sum(np.sign(margins + leg) for leg in legs) / len(legs)
    stakes = float(np.sum(matrix * np.abs(units)))
    return float(np.sum(matrix * np.maximum(units, 0))) / stakes if stakes else None


def _market_context(row, path):
    opening, close = (path.get(point, {}) for point in ('open_proxy', 'close_proxy'))
    open_wdl, close_wdl = (_probabilities(point.get('wdl'), WDL) for point in (opening, close))
    open_total, close_total = (_probabilities(point.get('total'), TOTAL) for point in (opening, close))
    open_ah, close_ah = (_probabilities(point.get('ah'), SIDES) for point in (opening, close))
    open_line, close_line = (_quarter_line(point.get('ah_line')) for point in (opening, close))
    total_open, total_close = (_quarter_line(point.get('total_line')) for point in (opening, close))
    has_ah = close_line is not None and close_ah is not None
    has_ah_pair = has_ah and open_line is not None and open_ah is not None
    agreement = None
    if has_ah and close_wdl is not None and close_total is not None and total_close is not None:
        implied = _implied_ah_share(tuple(close_wdl), tuple(close_total), total_close, close_line)
        if implied is not None:
            agreement = 1.0 - abs(implied - float(close_ah[0]))
    return {
        'market_bookmaker': path.get('bookmaker') or row.get('bookmaker'),
        'market_source': path.get('source'),
        'books_disagreement': _book_disagreement(row.get('books_wdl') or {}),
        'market_agreement': agreement,
        'has_ah': has_ah, 'ah_line': close_line if has_ah else None,
        'ah_probs': dict(zip(SIDES, map(float, close_ah), strict=True)) if has_ah else None,
        'wdl_steam': _steam(open_wdl, close_wdl, 0, 2),
        'total_steam': _steam(open_total, close_total, 0, 1) if total_open is not None and total_open == total_close else None,
        'ah_steam': _steam(open_ah, close_ah, 0, 1) if has_ah_pair and open_line == close_line else None,
        'ah_line_move': close_line - open_line if has_ah_pair else None,
    }


def _team_id(row, side):
    return row.get(f'{side}_id') or row.get(side)


def _form(history):
    xg = [entry for entry in history if entry[2] is not None]
    shots = [entry for entry in history if entry[3] is not None]
    shot_count = sum(entry[3] for entry in shots)
    return {
        'games': len(history), 'xg_games': len(xg), 'shot_games': len(shots),
        'xg_luck': mean(entry[0] - entry[2] for entry in xg) if len(xg) >= MINIMUM else None,
        'attack': mean(entry[2] for entry in xg) if len(xg) >= MINIMUM else None,
        'attack_volatility': pstdev(entry[2] for entry in xg) if len(xg) >= MINIMUM else None,
        'shot_efficiency': sum(entry[0] for entry in shots) / shot_count
        if len(shots) >= MINIMUM and shot_count > 0 else None,
        'goal_margin_volatility': pstdev(entry[0] - entry[1] for entry in history) if len(history) >= MINIMUM else None,
    }


def _pair(form, field, combine):
    home, away = (side[field] for side in form)
    return combine(home, away) if home is not None and away is not None else None


class TeamMemory:
    """Issue every context for a calendar day before committing that day's verified results."""

    def __init__(self):
        self._history = defaultdict(list)
        self._last_day = None
        self._seen = set()

    def _check_day(self, day):
        if self._last_day is not None and day <= self._last_day:
            raise ValueError('A committed day cannot be predicted, updated, or reordered again')

    def context(self, row, market_path=None, *, include_market_references=False):
        day, clock = _game_clock(row)
        self._check_day(day)
        match_id, cohort = row['match_id'], row['cohort']
        path = market_path or {}
        if path and (path.get('match_id') != match_id or clock != HISTORICAL):
            raise ValueError('Market path source clock or identity differs from the fixture')
        form = []
        cutoff = aware(row['cutoff_at']) if clock == CERTIFIED else None
        for side in SIDES:
            relevant = self._history.get((clock, cohort, _team_id(row, side)), ()) if cohort in BIG_FIVE else ()
            if cutoff is not None:
                relevant = [entry for entry in relevant if entry[4] <= cutoff]
            form.append(_form(relevant[-WINDOW:]))
        result = {
            'match_id': match_id, 'game_date': day, 'cohort': cohort, 'league': cohort, 'clock_mode': clock,
            'has_history': all(side['games'] >= MINIMUM for side in form),
            'history_counts': {side: {key: stats[key] for key in ('games', 'xg_games', 'shot_games')}
                               for side, stats in zip(SIDES, form, strict=True)},
            'xg_luck_diff': _pair(form, 'xg_luck', lambda h, a: h - a),
            'attack_diff': _pair(form, 'attack', lambda h, a: h - a),
            'shot_efficiency_diff': _pair(form, 'shot_efficiency', lambda h, a: h - a),
            'attack_volatility': _pair(form, 'attack_volatility', lambda h, a: (h + a) / 2),
            'team_stability': _pair(form, 'goal_margin_volatility', lambda h, a: 1 / (1 + (h + a) / 2)),
            **_market_context(row, path),
        }
        if clock == CERTIFIED:
            result['kickoff_at'] = row['kickoff_at']
        if include_market_references:
            result['market_references'] = path.get('market_references')
        result['masks'] = {field: result[field] is not None for field in FIELDS}
        return result

    def update_day(self, rows, market_paths=None):
        """Append one full day after prediction, leaving state intact on conflicting rows."""
        days, ids, entries = set(), set(), []
        market_paths = market_paths or {}
        for row in rows:
            day, clock = _game_clock(row)
            days.add(day)
            match_id, cohort = row['match_id'], row['cohort']
            if match_id in ids or match_id in self._seen:
                raise ValueError(f'Duplicate fixture in team history: {match_id}')
            ids.add(match_id)
            if cohort not in BIG_FIVE:
                continue
            goals = {side: _number(row.get(f'{side}_goals'), integer=True) for side in SIDES}
            if row.get('score_basis') != 'regulation_90' or any(value is None for value in goals.values()):
                continue
            team_ids = {side: _team_id(row, side) for side in SIDES}
            if any(not isinstance(team, str) or not team.strip() for team in team_ids.values()) or len(set(team_ids.values())) != 2:
                raise ValueError(f'Two distinct verified team identities are required: {match_id}')
            observed = None
            xg, shots = {}, {}
            if clock == HISTORICAL:
                candidate = row.get('xg_understat') or {}
                if candidate.get('provider') == 'Understat':
                    xg = candidate
                path = market_paths.get(match_id, {})
                if path and path.get('match_id') != match_id:
                    raise ValueError(f'Shot source fixture identity differs: {match_id}')
                shots = path.get('result_shots', {})
            else:
                if row.get('observed_at') is None:
                    continue
                observed = aware(row['observed_at'])
                actual = aware(row.get('actual_kickoff_at') or row['kickoff_at'])
                if observed < actual + timedelta(minutes=90):
                    raise ValueError(f'Result observed before regulation could end: {match_id}')
            for side, other in (SIDES, SIDES[::-1]):
                entries.append(((clock, cohort, team_ids[side]), match_id,
                                (goals[side], goals[other], _number(xg.get(side)),
                                 _number(shots.get(side), integer=True), observed)))
        if not days:
            return
        if len(days) != 1:
            raise ValueError('A team-history update must contain one whole calendar day')
        day, = days
        self._check_day(day)
        for key, _, entry in sorted(entries, key=lambda item: item[1]):
            self._history[key].append(entry)
        self._seen.update(ids)
        self._last_day = day


def build_contexts(rows, *, market_paths=None, memory=None, include_market_references=False):
    """Return contexts in input order using prior-day results only; optionally attach source quotes."""
    rows = list(rows)
    memory = TeamMemory() if memory is None else memory
    paths = market_paths or {}
    days = [_game_clock(row)[0] for row in rows]
    result = [None] * len(rows)
    for _, indices in groupby(sorted(range(len(rows)), key=days.__getitem__), key=days.__getitem__):
        indices = list(indices)
        for index in indices:
            row = rows[index]
            result[index] = memory.context(row, paths.get(row['match_id']),
                                           include_market_references=include_market_references)
        memory.update_day((rows[index] for index in indices), market_paths=paths)
    return result


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()


def _coverage(rows):
    return {'matches': len(rows), 'date_range': [min(row['game_date'] for row in rows), max(row['game_date'] for row in rows)],
            'leagues': dict(Counter(row['cohort'] for row in rows)),
            'clock_modes': dict(Counter(row['clock_mode'] for row in rows)),
            'has_history': sum(row['has_history'] for row in rows), 'has_ah': sum(row['has_ah'] for row in rows),
            'observed': {field: sum(row['masks'][field] for row in rows) for field in FIELDS},
            'zeros': {field: sum(row[field] == 0 for row in rows) for field in FIELDS},
            'non_big_five_history': sum(row['cohort'] not in BIG_FIVE and row['has_history'] for row in rows)}


def _quote_coverage(quote_paths):
    coverage = {}
    for phase in PHASES:
        counts = Counter(market for path in quote_paths for market, available in path.get(phase, {}).get('masks', {}).items()
                         if available)
        coverage[phase] = {market: counts[market] for market in QUOTE_MARKETS}
    counts = Counter(market for path in quote_paths for market, comparable in path.get('comparable', {}).items()
                     if comparable)
    coverage['comparable'] = {market: counts[market] for market in QUOTE_MARKETS}
    return coverage


def market_reference_coverage(rows, market_paths):
    """Summarize raw columns, book-specific quotes, and Pinnacle gaps on a registered panel."""
    rows = list(rows)
    references = [market_paths[row['match_id']]['market_references'] for row in rows]
    books = sorted({book for ref in references for book in ref['bookmakers']})
    by_book = {book: _quote_coverage([ref['bookmakers'].get(book, {}) for ref in references]) for book in books}
    column_counts = {
        column: sum(ref['raw_closing_wdl_masks'][column] for ref in references)
        for columns in CLOSING_WDL_COLUMNS.values() for column in columns
    }
    gaps = [(row, ref) for row, ref in zip(rows, references, strict=True)
            if not ref['bookmakers']['Pinnacle']['close_proxy']['masks']['wdl']]
    return {
        'matches': len(rows), 'bookmakers': by_book,
        'aggregates': {name: _quote_coverage([ref[name] for ref in references]) for name in AGGREGATE_PREFIX},
        'raw_closing_wdl': {
            column: {'available': count, 'missing': len(rows) - count}
            for column, count in column_counts.items()
        },
        'missing_pinnacle_closing_wdl': {
            'matches': len(gaps),
            'by_league': dict(Counter(row['cohort'] for row, _ in gaps)),
            'by_season': dict(Counter(row['season'] for row, _ in gaps)),
            'with_avg_reference': sum(ref['market_average']['close_proxy']['masks']['wdl'] for _, ref in gaps),
            'with_max_reference': sum(ref['market_maximum']['close_proxy']['masks']['wdl'] for _, ref in gaps),
        },
    }


def write_development_contexts(splits, archive, output_dir):
    """Run the registered 2019/20–2024/25 development seasons, excluding all other splits."""
    memory = TeamMemory()
    output_dir.mkdir(parents=True, exist_ok=True)
    report, market_report = {}, {}
    for name, (split_name, seasons, partition, expected) in DEVELOPMENT.items():
        path = splits / f'{split_name}.jsonl.gz'
        raw = path.read_bytes()
        rows = list(map(json.loads, gzip.decompress(raw).splitlines()))
        if len(rows) != expected or any(row.get('partition') != partition for row in rows):
            raise ValueError(f'Unexpected registered development partition: {split_name}')
        market_paths = load_market_paths(rows, archive, seasons=seasons)
        contexts = build_contexts(rows, market_paths=market_paths, memory=memory)
        output = gzip.compress(b'\n'.join(map(_json, contexts)) + b'\n', mtime=0)
        filename = f'{name}-contexts.jsonl.gz'
        deliver(output_dir / filename, output)
        report[name] = dict(_coverage(contexts), input_sha256=sha256(raw).hexdigest(),
                            output_sha256=sha256(output).hexdigest(), output=filename,
                            verified_source_files={row['source_file']: row['source_sha256'] for row in rows})
        market_report[name] = dict(market_reference_coverage(rows, market_paths),
                                   input_sha256=report[name]['input_sha256'])
    evidence = {'schema': 'WCPP-PHASE1-CONTEXT-1', 'history_window': WINDOW, 'history_minimum': MINIMUM,
                'open_proxy_definition': 'Football-Data pre-closing price, time unavailable', 'splits': report}
    deliver(output_dir / 'context-coverage.json', _json(evidence) + b'\n')
    market_audit = {'schema': 'WCPP-PHASE1-MARKET-REFERENCES-1', 'clock_mode': HISTORICAL,
                    'quote_phases': list(PHASES), 'splits': market_report}
    deliver(output_dir / 'market-reference-coverage.json', _json(market_audit) + b'\n')
    return dict(evidence, market_reference_coverage=market_audit)


def feature_schema():
    return {
        'schema': 'WCPP-PHASE1-CONTEXT-1',
        'registered_fixture_fields': [
            'match_id', 'cohort', 'game_date', 'season', 'partition', 'stage', 'home', 'away', 'home_id', 'away_id',
            'score_basis', 'home_goals', 'away_goals', 'source_file', 'source_line', 'source_sha256', 'source_url',
            'historical_proxy', 'timestamp_certified', 'bookmaker', 'line', 'wdl_prices', 'total_prices',
            'books_wdl', 'books_total',
        ],
        'prior_match_features': {'expected_goals': 'Understat home/away xg', 'goals': ['FTHG', 'FTAG'],
                                 'shots': ['HS', 'AS']},
        'prediction_fields': list(FIELDS),
        'clock_modes': [HISTORICAL, CERTIFIED],
        'history_window': WINDOW,
        'history_minimum': MINIMUM,
        'market_references': {
            'types': ['bookmakers', *AGGREGATE_PREFIX],
            'phases': list(PHASES),
            'quote_markets': list(QUOTE_MARKETS),
            'markets': {'wdl': list(WDL), 'total': list(TOTAL), 'ah': list(SIDES)},
            'raw_closing_wdl_columns': CLOSING_WDL_COLUMNS,
            'masks': 'True means the complete raw market is present in that phase with its observed line',
            'raw_closing_wdl_masks': 'True means the individual raw column contains valid decimal odds',
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--splits', type=Path)
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--out-dir', type=Path)
    parser.add_argument('--print-schema', action='store_true', help='Print the feature and source quote structure')
    parser.add_argument('--print-coverage', action='store_true', help='Print the complete development coverage audit')
    args = parser.parse_args(argv)
    paths = (args.splits, args.archive, args.out_dir)
    if args.print_schema and not any(paths) and not args.print_coverage:
        print(json.dumps(feature_schema(), sort_keys=True, indent=2))
        return
    if not all(paths):
        parser.error('--splits, --archive and --out-dir are needed for the development audit')
    report = write_development_contexts(args.splits, args.archive, args.out_dir)
    if args.print_schema:
        report = {**report, 'feature_schema': feature_schema()}
    if not (args.print_coverage or args.print_schema):
        report = {name: values['matches'] for name, values in report['splits'].items()}
    print(json.dumps(report, sort_keys=True, indent=2 if args.print_coverage or args.print_schema else None))


if __name__ == '__main__':
    main()
