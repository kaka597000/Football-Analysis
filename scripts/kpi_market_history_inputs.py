"""Rebuild the registered five-league closing proxies from the retained data archives."""

import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime
import gzip
from hashlib import sha256
from io import BytesIO
import json
from math import isfinite
from pathlib import Path
import tarfile
from tempfile import NamedTemporaryFile


DATA_COMMIT = '3caa070223458009459b6e65f20d7d228b6bc23f'
SOURCE_ARCHIVE = Path('workspace-updates/20261123-kpi-optimization/source-assets.tar.gz')
PATHS_ARCHIVE = Path('workspace-updates/20261123-kpi-ranking/round2-market-sources.tar.gz')
FIELD_NOTES = Path('workspace-updates/20261123-score-gap-repair/sources/blind-football-data-notes.txt')
SOURCE_SHA = '7c106ee66a816da84dbbfbf254633b55b7c25e610e7d0f31bf168d68f61d9659'
PATHS_SHA = '4b6af80b5927a5b76f16ed0310e28b08d0b9ed2e141b15cb4f7aa32f388c6d65'
NOTES_SHA = '02b5e76154adabd534a302f7a09d4e61d1bae62d24c1bd2bb6ec4c9c2185425b'
BASE_MEMBER = 'normalized/closing-proxy-with-xg.jsonl.gz'
BASE_SHA = 'dcde0eeb455938222ffba6c18899c74d224963c0656a8fa8ac531230d341c63d'
PATHS_MEMBER = 'modern-market-paths.jsonl'
PATHS_MEMBER_SHA = 'cc463e3e93e42a4e7796bc069dbdda263325f2b65c5d3a04dcf8c87fb98e6da5'

LEAGUES = {'E0': 'eng.1', 'D1': 'ger.1', 'F1': 'fra.1', 'I1': 'ita.1', 'SP1': 'esp.1'}
PARTITIONS = {
    'train_1920_through_2324': (('1920', '2021', '2122', '2223', '2324'), 8955),
    'tune_2425': (('2425',), 1752),
    'secondary_2526_previously_examined': (('2526',), 1752),
    'holdout_2627_pre_nov21': (('2627',), 500),
}
SEASONS = {season: split for split, (seasons, _) in PARTITIONS.items() for season in seasons}
RAW_FILES = {f'{season}_{league}.csv' for season in SEASONS for league in LEAGUES}
WDL = ('home', 'draw', 'away')
TOTAL = ('over', 'under')
TOTAL_LINE = 2.5

# VC and BV are the archived labels for BetVictor. Betfair's sportsbook and
# exchange have separate columns. SKB follows the raw code used in the prior
# study, since the retained data dictionary spells the Skybet prefix SK.
WDL_BOOKS = {
    'B365': 'Bet365', 'PS': 'Pinnacle', 'BFE': 'Betfair Exchange',
    '1XB': '1XBet', 'BF': 'Betfair Sportsbook', 'BFD': 'Betfred',
    'BMGM': 'BetMGM', 'BV': 'BetVictor', 'BW': 'Bet&Win', 'CL': 'Coral',
    'IW': 'Interwetten', 'LB': 'Ladbrokes', 'PP': 'Paddy Power',
    'SKB': 'SKB', 'VC': 'BetVictor', 'WH': 'William Hill',
}
WDL_COLUMNS = {prefix: tuple(f'{prefix}C{side}' for side in 'HDA') for prefix in WDL_BOOKS}
# The insertion order retains the original paired single-book comparator.
TOTAL_COLUMNS = {
    'Bet365': ('B365C>2.5', 'B365C<2.5'),
    'Pinnacle': ('PC>2.5', 'PC<2.5'),
    'Betfair Exchange': ('BFEC>2.5', 'BFEC<2.5'),
}


def checked(data, checksum, name):
    if sha256(data).hexdigest() != checksum:
        raise ValueError(f'Archived checksum differs for {name}')
    return data


def read_members(data, required):
    with tarfile.open(fileobj=BytesIO(data)) as archive:
        members = {}
        for member in archive:
            if member.name in required:
                if member.name in members or not member.isfile():
                    raise ValueError(f'Unexpected archive member {member.name}')
                with archive.extractfile(member) as handle:
                    members[member.name] = handle.read()
    if members.keys() != required:
        raise ValueError(f'Missing archive members {sorted(required - members.keys())}')
    return members


def decimal_prices(row, columns, sides):
    try:
        values = [float(row[column]) for column in columns]
    except (KeyError, TypeError, ValueError):
        return None
    if not all(isfinite(value) and value > 1.0 for value in values):
        return None
    return dict(zip(sides, values, strict=True))


def closing_books(raw):
    wdl, total = {}, {}
    for prefix, book in WDL_BOOKS.items():
        prices = decimal_prices(raw, WDL_COLUMNS[prefix], WDL)
        if prices is not None:
            if book in wdl and wdl[book] != prices:
                raise ValueError(f'Conflicting raw closing prices for {book}')
            wdl[book] = prices
    for book, columns in TOTAL_COLUMNS.items():
        prices = decimal_prices(raw, columns, TOTAL)
        if prices is not None:
            total[book] = prices
    return wdl, total


def paired_baseline(wdl, total):
    for book in TOTAL_COLUMNS:
        if book in wdl and book in total:
            return {'bookmaker': book, 'h2h': wdl[book], 'total': {'line': TOTAL_LINE, **total[book]}}
    return None


def raw_fixture(raw, league):
    if raw.get('Div') != league:
        raise ValueError(f'CSV division differs from archive filename ({league})')
    day = datetime.strptime(raw['Date'], '%d/%m/%Y').date().isoformat()
    home, away = (raw[key].strip() for key in ('HomeTeam', 'AwayTeam'))
    hg, ag = (int(raw[key]) for key in ('FTHG', 'FTAG'))
    result = 'H' if hg > ag else 'A' if hg < ag else 'D'
    if not home or not away or home == away or min(hg, ag) < 0 or raw['FTR'] != result:
        raise ValueError(f'Invalid regulation result in {league} for {home} vs {away} on {day}')
    return day, home, away, hg, ag


def normalise_row(base, path_row, raw, source):
    if any(key not in path_row or path_row[key] != value for key, value in base.items()):
        raise ValueError(f'Normalized archive and round-two data differ for {base["match_id"]}')
    season, league = Path(base['source_file']).stem.split('_')
    day, home, away, hg, ag = raw_fixture(raw, league)
    cohort = LEAGUES[league]
    identity = '|'.join((cohort, day, home, away))
    match_id = 'football-data:' + sha256(identity.encode()).hexdigest()[:24]
    if (
        [cohort, day, home, away, hg, ag, season, match_id] !=
        [base[key] for key in ('cohort', 'game_date', 'home', 'away', 'home_goals', 'away_goals', 'season', 'match_id')]
        or base['partition'] != SEASONS[season]
        or base['stage'] != 'regular' or base['score_basis'] != 'regulation_90'
        or base['source_url'] != source['url'] or base['source_sha256'] != source['sha256']
        or base['historical_proxy'] is not True or base['timestamp_certified'] is not False
        or day[:4] not in (f'20{season[:2]}', f'20{season[2:]}')
    ):
        raise ValueError(f'Invalid source identity or time basis for {base["match_id"]}')

    wdl, total = closing_books(raw)
    baseline = paired_baseline(wdl, total)
    if baseline != base['market']:
        raise ValueError(f'Raw paired baseline differs for {match_id}')
    for book in TOTAL_COLUMNS:
        retained = path_row['market_paths'].get(book, {}).get('close', {})
        actual_total = {'line': TOTAL_LINE, **total[book]} if book in total else None
        if retained.get('h2h') != wdl.get(book) or retained.get('total') != actual_total:
            raise ValueError(f'Raw closing path differs for {match_id}: {book}')

    row = {key: base[key] for key in (
        'match_id', 'cohort', 'game_date', 'season', 'partition', 'stage', 'home', 'away',
        'home_goals', 'away_goals', 'score_basis', 'source_file', 'source_line', 'source_url',
        'source_sha256', 'historical_proxy', 'timestamp_certified', 'xg_understat', 'xg',
    )}
    row.update(
        home_id=f'football-data-team:{cohort}:{home}', away_id=f'football-data-team:{cohort}:{away}',
        line=TOTAL_LINE if total else None, bookmaker=baseline['bookmaker'] if baseline else None,
        wdl_prices=baseline['h2h'] if baseline else None,
        total_prices=total[baseline['bookmaker']] if baseline else None, books_wdl=wdl, books_total=total,
        evidence_type='historical_closing_proxy', quoted_at=None, first_known_at=None,
    )
    return row


def summarise(rows):
    wdl_books = [set(row['books_wdl']) for row in rows]
    total_books = [set(row['books_total']) for row in rows]
    common = [wdl & total for wdl, total in zip(wdl_books, total_books, strict=True)]
    baseline = Counter(row['bookmaker'] for row in rows if row['bookmaker'] is not None)
    sharp_core = set(TOTAL_COLUMNS)
    return {
        'matches': len(rows), 'date_start': min(row['game_date'] for row in rows),
        'date_end': max(row['game_date'] for row in rows),
        'seasons': dict(Counter(row['season'] for row in rows)),
        'leagues': dict(Counter(row['cohort'] for row in rows)),
        'b0_by_book': dict(baseline), 'b0_missing': len(rows) - sum(baseline.values()),
        'regulation_labels_missing': sum(row['home_goals'] is None or row['away_goals'] is None for row in rows),
        'actual_source_line_missing': sum(row['line'] is None for row in rows),
        'quote_clock_certified': sum(row['timestamp_certified'] for row in rows),
        'understat_postmatch_labels': sum(bool(row['xg_understat']) for row in rows),
        'archival_xg_postmatch_labels': sum(bool(row['xg']) for row in rows),
        'per_book': {
            book: {'wdl': sum(book in values for values in wdl_books),
                   'total': sum(book in values for values in total_books),
                   'both': sum(book in values for values in common)}
            for book in sorted(set(WDL_BOOKS.values()))
        },
        'at_least_two_wdl_books': sum(len(values) >= 2 for values in wdl_books),
        'at_least_two_total_books': sum(len(values) >= 2 for values in total_books),
        'at_least_two_books_complete_both': sum(len(values) >= 2 for values in common),
        'all_three_sharp_books_wdl': sum(sharp_core <= values for values in wdl_books),
        'all_three_sharp_books_total': sum(sharp_core <= values for values in total_books),
        'all_three_sharp_books_complete_both': sum(sharp_core <= values for values in common),
        'additional_named_wdl_book': sum(bool(values - sharp_core) for values in wdl_books),
        'additional_named_total_book': sum(bool(values - sharp_core) for values in total_books),
    }


def load_history(data_root):
    archives = {name: checked((data_root / name).read_bytes(), checksum, name)
                for name, checksum in ((SOURCE_ARCHIVE, SOURCE_SHA), (PATHS_ARCHIVE, PATHS_SHA))}
    checked((data_root / FIELD_NOTES).read_bytes(), NOTES_SHA, FIELD_NOTES)
    members = read_members(archives[SOURCE_ARCHIVE], {BASE_MEMBER, 'ASSET-MANIFEST.json'} | {
        f'raw/close/{filename}' for filename in RAW_FILES
    })
    paths = read_members(archives[PATHS_ARCHIVE], {PATHS_MEMBER, 'market-paths-manifest.json'})
    base_data = checked(gzip.decompress(members[BASE_MEMBER]), BASE_SHA, BASE_MEMBER)
    path_data = checked(paths[PATHS_MEMBER], PATHS_MEMBER_SHA, PATHS_MEMBER)
    path_manifest = json.loads(paths['market-paths-manifest.json'])
    if (path_manifest['previous_joined_input_sha256'] != BASE_SHA
            or path_manifest['assets'][PATHS_MEMBER]['sha256'] != PATHS_MEMBER_SHA):
        raise ValueError('Round-two lineage does not reference both locked inputs')
    raw_sources = json.loads(members['ASSET-MANIFEST.json'])['closing_book_raw_csv']
    csv_rows = {}
    for filename in sorted(RAW_FILES):
        member = f'raw/close/{filename}'
        raw = checked(members[member], raw_sources[filename]['sha256'], member)
        csv_rows[filename] = dict(enumerate(csv.DictReader(raw.decode('utf-8-sig').splitlines()), 2))

    rows = []
    grouped = defaultdict(list)
    for base_line, paths_line in zip(base_data.splitlines(), path_data.splitlines(), strict=True):
        base, path_row = json.loads(base_line), json.loads(paths_line)
        filename, line = base['source_file'], base['source_line']
        raw = csv_rows[filename].pop(line)
        row = normalise_row(base, path_row, raw, raw_sources[filename])
        rows.append(row)
        grouped[row['partition']].append(row)
    if any(csv_rows.values()) or len({row['match_id'] for row in rows}) != len(rows):
        raise ValueError('Raw historical denominators differ or match IDs repeat')

    partitions = {}
    previous_end = None
    for split, (_, expected) in PARTITIONS.items():
        group = grouped[split]
        if len(group) != expected:
            raise ValueError(f'Unexpected denominator in {split}: {len(group)}')
        summary = summarise(group)
        if previous_end is not None and previous_end >= summary['date_start']:
            raise ValueError(f'Chronological partitions overlap at {split}')
        previous_end = summary['date_end']
        partitions[split] = summary

    manifest = {
        'data_commit': DATA_COMMIT,
        'evidence_type': 'historical_closing_proxy',
        'game_date_basis': 'Football-Data UK CSV Date, retained for match identity and chronological splits',
        'labels': 'Completed top-flight regular-league regulation full time; xG is a postmatch label for lagged features',
        'quote_time_basis': 'Archived closing categories without bookmaker quote time or first-known time',
        'source_archives': {
            SOURCE_ARCHIVE.as_posix(): {
                'sha256': SOURCE_SHA, 'normalized_member': BASE_MEMBER,
                'normalized_gzip_sha256': sha256(members[BASE_MEMBER]).hexdigest(),
                'normalized_uncompressed_sha256': BASE_SHA,
                'asset_manifest_sha256': sha256(members['ASSET-MANIFEST.json']).hexdigest(),
                'raw_csv_members': {f'raw/close/{name}': raw_sources[name]['sha256'] for name in sorted(RAW_FILES)},
            },
            PATHS_ARCHIVE.as_posix(): {
                'sha256': PATHS_SHA, 'market_member': PATHS_MEMBER, 'market_member_sha256': PATHS_MEMBER_SHA,
                'market_manifest_sha256': sha256(paths['market-paths-manifest.json']).hexdigest(),
            },
        },
        'field_notes': {'path': FIELD_NOTES.as_posix(), 'sha256': NOTES_SHA},
        'wdl_columns': {prefix: {'bookmaker': book, 'columns': WDL_COLUMNS[prefix]}
                        for prefix, book in WDL_BOOKS.items()},
        'total_columns': TOTAL_COLUMNS, 'total_line': TOTAL_LINE,
        'paired_b0_priority': list(TOTAL_COLUMNS),
        'excluded_market_aggregates': ['Avg', 'Max', 'BbAv', 'BbMx', 'Quoted market average'],
        'all': summarise(rows), 'partitions': partitions,
    }
    return sorted(rows, key=lambda row: (row['game_date'], row['cohort'], row['match_id'])), manifest


def write_output(path, records):
    checksum = sha256()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f'.{path.name}.', delete=False) as handle:
            temporary = Path(handle.name)
            for record in records:
                handle.write(record)
                checksum.update(record)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return checksum.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    rows, manifest = load_history(args.data_root)
    checksum = write_output(args.output, (
        json.dumps(row, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode() + b'\n'
        for row in rows
    ))
    manifest['output'] = {'file': args.output.name, 'sha256': checksum, 'rows': len(rows)}
    path = args.output.with_stem(f'{args.output.stem}-manifest').with_suffix('.json')
    write_output(path, [json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False).encode() + b'\n'])
    print(json.dumps(manifest['output']))


if __name__ == '__main__':
    main()
