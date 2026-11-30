"""Read the five Football-Data CSVs only after a verified model lock."""

import csv
from datetime import date
from io import StringIO
from pathlib import Path
from urllib.request import Request, urlopen

from research_program.phase1_lock import now_beijing, sha, verify_lock
from research_program.kpi_possession_identity import club_key
from scripts.kpi_market_history_inputs import LEAGUES, closing_books, paired_baseline, raw_fixture


def _division(raw):
    first = next(csv.DictReader(StringIO(raw.decode('utf-8-sig', errors='replace'))), None)
    return first.get('Div') if first else None


def obtain_files(directory, allow_download=False):
    paths = {}
    for path in sorted(Path(directory).glob('*.csv')):
        division = _division(path.read_bytes())
        if division in LEAGUES:
            if division in paths:
                raise ValueError('multiple refreshed files for ' + division)
            paths[division] = path
    missing = sorted(set(LEAGUES) - paths.keys())
    if missing and allow_download:
        directory.mkdir(parents=True, exist_ok=True)
        for div in missing:
            url = f'https://www.football-data.co.uk/mmz4281/2627/{div}.csv'
            req = Request(url, headers={'User-Agent': 'WCPP historical market research'})
            with urlopen(req, timeout=45) as response:
                content = response.read()
            if _division(content) != div:
                raise ValueError('invalid CSV response for ' + div)
            path = directory / f'fd_{div}.csv'
            with path.open('xb') as handle:
                handle.write(content)
            paths[div] = path
    if set(paths) != set(LEAGUES):
        raise FileNotFoundError('missing 2026/27 refreshed CSV divisions: ' + ', '.join(missing))
    return paths


def load_extension(lock, directory, final_rows, *, allow_download=False):
    verify_lock(lock)
    files = obtain_files(directory, allow_download)
    through = date(2026, 11, 23).isoformat()
    previous = {r['match_id']: r for r in final_rows}
    population, raw_files, sources = {}, {}, []
    observed = now_beijing()
    for div, path in sorted(files.items()):
        content = path.read_bytes()
        filename = '2627_' + div + '.csv'
        raw_files[filename] = content
        url = f'https://www.football-data.co.uk/mmz4281/2627/{div}.csv'
        source_sha = sha(content)
        sources.append({'division': div, 'sha256': source_sha, 'filename': path.name, 'source_url': url,
                        'verified_at_beijing': observed})
        try:
            decoded = content.decode('utf-8-sig')
        except UnicodeDecodeError:
            decoded = content.decode('cp1252')
        reader = csv.DictReader(StringIO(decoded))
        for raw in reader:
            if not raw.get('Date') or not raw.get('FTHG') or not raw.get('FTAG'):
                continue
            day, h, a, hg, ag = raw_fixture(raw, div)
            if day > through:
                continue
            cohort = LEAGUES[div]
            key = 'football-data:' + sha(f'{cohort}|{day}|{h}|{a}'.encode())[:24]
            if key in population:
                raise ValueError('duplicate refreshed match ' + key)
            books, totals = closing_books(raw)
            chosen = paired_baseline(books, totals)
            if chosen is None:
                raise ValueError('refreshed match has no registered same-book market: ' + key)
            book = chosen['bookmaker']
            population[key] = {
                'match_id': key, 'cohort': cohort, 'game_date': day, 'season': '2627',
                'stage': 'regular', 'score_basis': 'regulation_90', 'home': h, 'away': a,
                'home_id': f'football-data-team:{cohort}:{h}', 'away_id': f'football-data-team:{cohort}:{a}',
                'home_goals': hg, 'away_goals': ag, 'bookmaker': book, 'books_wdl': books, 'books_total': totals,
                'wdl_prices': books[book], 'line': chosen['total']['line'], 'total_prices': totals[book],
                'source_file': filename, 'source_sha256': source_sha, 'source_line': reader.line_num,
                'source_url': url, 'timestamp_certified': False, 'historical_proxy': True,
                'source_observed_at': observed, 'evidence_type': 'historical_closing_proxy',
            }
    if len(previous) != 500 or not previous.keys() <= population.keys():
        raise ValueError('refresh does not contain all 500 registered final identities')
    for key, old in previous.items():
        if any(old[s] != population[key][s] for s in ('home_goals', 'away_goals', 'game_date')):
            raise ValueError('earlier result revision in refresh: ' + key)
    unique = sorted((r for k, r in population.items() if k not in previous), key=lambda r: (r['game_date'], r['match_id']))
    if len(population) != 548 or len(unique) != 48 or any(r['game_date'] <= '2026-11-08' for r in unique):
        raise ValueError(f'expected 548 cumulative and 48 new through {through}, got {len(population)} and {len(unique)}')
    return unique, raw_files, {'refreshed': len(population), 'matched_final': len(previous),
                               'new': len(unique), 'through': through, 'sources': sources}


def certified_overlap(extension, certified):
    def pair(row):
        league = row['cohort']
        return (league, *(club_key(league, row.get(side + '_name') or row[side]) for side in ('home', 'away')))
    from collections import defaultdict
    candidates = defaultdict(list)
    for row in extension:
        candidates[pair(row)].append(row)
    matches = []
    for row in certified:
        day = date.fromisoformat(row['game_date'])
        for other in candidates[pair(row)]:
            if abs((date.fromisoformat(other['game_date']) - day).days) <= 1:
                matches.append({'incremental': other['match_id'], 'certified': row['match_id']})
    return matches
