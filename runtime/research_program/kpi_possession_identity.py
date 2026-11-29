"""Join native event matches to the Big Five domestic schedule using identity only."""

from collections import Counter, defaultdict
from datetime import date
import re
import unicodedata

SB_LEAGUES = {2: 'eng.1', 7: 'fra.1', 9: 'ger.1', 11: 'esp.1', 12: 'ita.1'}
# Long names and Football-Data/ESPN spellings are deliberately league-specific.
# General FC/City/United/Athletic tokens are never stripped.
SPELLINGS = {
    'eng.1': {
        'Bournemouth': ['AFC Bournemouth'], 'Brighton': ['Brighton & Hove Albion'],
        'Leicester': ['Leicester City'], 'Man City': ['Manchester City'],
        'Man United': ['Manchester United'], 'Newcastle': ['Newcastle United'],
        'Norwich': ['Norwich City'], 'Stoke': ['Stoke City'], 'Swansea': ['Swansea City'],
        'Tottenham': ['Tottenham Hotspur'], 'West Brom': ['West Bromwich Albion'],
        'West Ham': ['West Ham United'], 'Coventry': ['Coventry City'], 'Hull': ['Hull City'],
        'Ipswich': ['Ipswich Town'], 'Leeds': ['Leeds United'], "Nott'm Forest": ['Nottingham Forest'],
        'Wolves': ['Wolverhampton Wanderers'], 'Birmingham': ['Birmingham City'],
        'Blackburn': ['Blackburn Rovers'], 'Charlton': ['Charlton Athletic'], 'Bolton': ['Bolton Wanderers'],
    },
    'esp.1': {
        'Ath Bilbao': ['Athletic Club', 'Athletic Bilbao'], 'Ath Madrid': ['Atlético Madrid', 'Atlético de Madrid'],
        'Celta': ['Celta Vigo', 'Celta de Vigo'], 'Espanol': ['Espanyol', 'RCD Espanyol'],
        'Alaves': ['Deportivo Alavés'], 'La Coruna': ['RC Deportivo La Coruña', 'Deportivo A Coruña', 'Deportivo'],
        'Levante': ['Levante UD'], 'Vallecano': ['Rayo Vallecano'], 'Betis': ['Real Betis'],
        'Sociedad': ['Real Sociedad'], 'Sp Gijon': ['Sporting Gijón'], 'Santander': ['Racing Santander'],
        'Valladolid': ['Real Valladolid'], 'Zaragoza': ['Real Zaragoza'], 'Cordoba': ['Córdoba CF'],
    },
    'ita.1': {
        'Milan': ['AC Milan'], 'Roma': ['AS Roma'], 'Verona': ['Hellas Verona'],
        'Inter': ['Inter Milan', 'Internazionale'],
    },
    'fra.1': {
        'Monaco': ['AS Monaco'], 'Ajaccio GFCO': ['Gazélec Ajaccio'], 'Ajaccio': ['AC Ajaccio'],
        'Nice': ['OGC Nice'], 'Marseille': ['Olympique de Marseille'],
        'Paris SG': ['Paris Saint-Germain', 'Paris Saint Germain', 'PSG'],
        'St Etienne': ['Saint-Étienne'], 'Caen': ['Stade Malherbe Caen'], 'Reims': ['Stade de Reims'],
        'Brest': ['Stade Brestois'], 'Clermont': ['Clermont Foot'],
        'Le Havre': ['Le Havre AC'], 'Rennes': ['Stade Rennais'], 'Auxerre': ['AJ Auxerre'],
    },
    'ger.1': {
        'Leverkusen': ['Bayer Leverkusen', 'Bayer 04 Leverkusen'], 'Dortmund': ['Borussia Dortmund'],
        "M'gladbach": ['Borussia Mönchengladbach', 'Borussia Monchengladbach'],
        'Ein Frankfurt': ['Eintracht Frankfurt'], 'Darmstadt': ['Darmstadt 98'],
        'FC Koln': ['FC Köln', 'FC Cologne', '1. FC Köln'], 'Mainz': ['FSV Mainz 05', '1. FSV Mainz 05'],
        'Hamburg': ['Hamburger SV', 'Hamburg SV'], 'Hannover': ['Hannover 96'], 'Hertha': ['Hertha Berlin'],
        'Stuttgart': ['VfB Stuttgart'], 'Heidenheim': ['FC Heidenheim'], 'Augsburg': ['FC Augsburg'],
        'Elversberg': ['SV Elversberg'], 'Freiburg': ['SC Freiburg'], 'Hoffenheim': ['TSG Hoffenheim'],
        'Paderborn': ['SC Paderborn 07'], 'Union Berlin': ['1. FC Union Berlin'],
    },
}


def _fold(value):
    if not isinstance(value, str) or ':' in value:
        raise ValueError('club name required, not a fixture or provider ID')
    key = ''.join(c for c in unicodedata.normalize('NFKD', value.casefold()) if c.isalnum())
    if not key:
        raise ValueError('nonempty club name required')
    return key


ALIASES = {
    league: {_fold(name): _fold(club) for club, names in clubs.items() for name in [club, *names]}
    for league, clubs in SPELLINGS.items()
}


def club_key(cohort, name):
    """Normalize punctuation/diacritics and explicitly reviewed aliases for this competition."""
    key = _fold(name)
    return ALIASES.get(cohort, {}).get(key, key)


def season_start(value, day):
    value = str(value)
    long = re.fullmatch(r'((?:19|20)\d{2})[/-](\d{2}|(?:19|20)\d{2})', value)
    if long:
        first, end = int(long[1]), long[2]
        valid = int(end) == ((first + 1) % 100 if len(end) == 2 else first + 1)
    elif len(value) == 4 and value.isdigit():
        # A compact 7374 means 1973/74 for a 1974 fixture. Resolve its century
        # against the match date, never against the current calendar year.
        candidates = [year for year in (day.year - 1, day.year) if year % 100 == int(value[:2])]
        if len(candidates) != 1:
            raise ValueError('date outside compact season')
        first, = candidates
        valid = int(value[2:]) == (first + 1) % 100
    else:
        raise ValueError('two consecutive season years required')
    if not valid or day.year not in (first, first + 1):
        raise ValueError('invalid season or date outside season')
    return first


def _identity(row):
    native = isinstance(row.get('competition'), dict) and isinstance(row.get('season'), dict)
    if native:
        league = SB_LEAGUES[row['competition']['competition_id']]
        season, day = row['season']['season_name'], row['match_date']
        names = [row[s + '_team'][s + '_team_name'] for s in ('home', 'away')]
        if any(row[s + '_team'].get(s + '_team_gender') not in ('male', None) for s in ('home', 'away')):
            raise ValueError('wrong competition gender')
    else:
        league = row.get('cohort') or row['league']
        season, day = row['season'], row['game_date']
        names = [row.get(s + '_name') or row.get(s) for s in ('home', 'away')]
    if league not in SPELLINGS:
        raise ValueError('outside Big Five competition scope')
    day = date.fromisoformat(day)
    first = season_start(season, day)
    home, away = (club_key(league, value) for value in names)
    if home == away:
        raise ValueError('identical opponents')
    return league, first, day.isoformat(), home, away


def _id(row, *, source):
    value = row.get('source_match_id') if source else row.get('match_id')
    if value is None and source:
        value = row.get('match_id')
    if type(value) not in (int, str) or not str(value).strip():
        raise ValueError('missing match id')
    return str(value)


def _index(rows, *, source):
    by_key, by_id, rejected = defaultdict(list), Counter(), []
    count = 0
    for row in rows:
        count += 1
        if not isinstance(row, dict):
            rejected.append({'id': None, 'reason': 'match object required'})
            continue
        try:
            mid = _id(row, source=source)
            by_id[mid] += 1
            key = _identity(row)
            by_key[key].append((mid, row))
        except (KeyError, TypeError, ValueError) as exc:
            rejected.append({'id': row.get('match_id', row.get('source_match_id')), 'reason': str(exc)})
    return by_key, by_id, rejected, count


def bind_events(fixtures, events):
    """Bind unique oriented same-date matches; retain reasons for each unresolved source event.

    No score, nearest date, nickname similarity or odds participate in any join.
    Input records are left untouched. The returned values are original event records.
    """
    targets, fixture_ids, invalid_fixtures, nfixtures = _index(fixtures, source=False)
    sources, event_ids, invalid_events, nevents = _index(events, source=True)
    by_teams = defaultdict(list)
    for key in targets:
        league, season, day, home, away = key
        by_teams[league, season, home, away].append(day)
    result, unmatched, league_counts = {}, [], Counter()
    for key, candidates in sources.items():
        matches = targets.get(key, [])
        league, year, day, home, away = key
        if (len(candidates) == len(matches) == 1 and event_ids[candidates[0][0]] == 1
                and fixture_ids[matches[0][0]] == 1):
            result[matches[0][0]] = candidates[0][1]
            league_counts[league] += 1
            continue
        other_dates = sorted(by_teams.get((league, year, home, away), []))
        reason = 'ambiguous_identity' if matches or len(candidates) > 1 else (
            'date_discrepancy' if other_dates else 'no_oriented_schedule_identity')
        unmatched.extend({'event_id': mid, 'cohort': league, 'season_start': year,
                          'event_date': day, 'home_key': home, 'away_key': away,
                          'schedule_dates': other_dates, 'reason': reason} for mid, _ in candidates)
    return result, {
        'fixture_count': nfixtures, 'event_count': nevents,
        'matched': len(result), 'matched_by_league': dict(sorted(league_counts.items())),
        'duplicate_fixture_ids': sorted(k for k, n in fixture_ids.items() if n > 1),
        'duplicate_event_ids': sorted(k for k, n in event_ids.items() if n > 1),
        'invalid_fixtures': invalid_fixtures, 'invalid_events': invalid_events,
        'unmatched_events': unmatched,
    }
