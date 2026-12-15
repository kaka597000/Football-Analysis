"""Bounded competition market collection with retained identity/time evidence.

This is a data channel, not an active-model or staking change. Exact names or
reviewed provider/team-ID aliases require the same sides, competition and kickoff.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import Request, build_opener

try:
    from runtime.automation.collection_status import classify_failure
    from runtime.automation.extra_market_snapshot import (
        build_extra_query,
        collect_extra_markets,
        normalize_extra_markets,
    )
    from runtime.automation.market_identity import (
        CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT,
        cross_competition_alias_sides_conflict,
        scheduled_competition,
        team_match,
        team_match_with_club_reuse,
    )
    from runtime.data_sources.clients import NoRedirect
    from runtime.quote_contract import (
        ESPN_PROXY_HOSTS,
        PROXY_QUOTE_TIME_MARKERS,
        _normalize_trusted_alias_rule,
        aware,
        capture_receipt_fields,
        has_proxy_time_metadata,
        is_certified_quote_host,
        is_espn_host,
        public_url as validate_public_url,
        snapshot,
        validate,
    )
except ModuleNotFoundError:
    from automation.collection_status import classify_failure
    from automation.extra_market_snapshot import (
        build_extra_query,
        collect_extra_markets,
        normalize_extra_markets,
    )
    from automation.market_identity import (
        CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT,
        cross_competition_alias_sides_conflict,
        scheduled_competition,
        team_match,
        team_match_with_club_reuse,
    )
    from data_sources.clients import NoRedirect
    from quote_contract import (
        ESPN_PROXY_HOSTS,
        PROXY_QUOTE_TIME_MARKERS,
        _normalize_trusted_alias_rule,
        aware,
        capture_receipt_fields,
        has_proxy_time_metadata,
        is_certified_quote_host,
        is_espn_host,
        public_url as validate_public_url,
        snapshot,
        validate,
    )

ODDS = 'https://api.the-odds-api.com/v4/sports/soccer_uefa_nations_league/odds/'
ESPN = 'https://site.api.espn.com/apis/site/v2/sports/soccer/uefa.nations/scoreboard'
MAX_AGE_SECONDS = 60
COLLECT_MAX_AGE_SECONDS = 3600
DEFAULT_REGIONS = 'eu,uk'
SHARP_BOOKMAKER_KEYS = (
    'pinnacle',
    'betfair_ex_eu',
    'betfair_ex_uk',
    'betfair_exchange',
    'betfair_sb_uk',
    'betfair',
    'bet365',
)
SCOPES = {
    'uefa.nations': ('soccer_uefa_nations_league', 'league-phase', 'league-phase'),
    'uefa.champions': ('soccer_uefa_champs_league', 'league-phase', 'league_phase'),
    'uefa.europa': ('soccer_uefa_europa_league', 'league-phase', 'league_phase'),
    'uefa.europa.conf': ('soccer_uefa_europa_conference_league', 'league-phase', 'league_phase'),
    'eng.1': ('soccer_epl', 'regular-season', 'regular'),
    'esp.1': ('soccer_spain_la_liga', 'regular-season', 'regular'),
    'ger.1': ('soccer_germany_bundesliga', 'regular-season', 'regular'),
    'ita.1': ('soccer_italy_serie_a', 'regular-season', 'regular'),
    'fra.1': ('soccer_france_ligue_one', 'regular-season', 'regular'),
    'ned.1': ('soccer_netherlands_eredivisie', 'regular-season', 'regular'),
    'por.1': ('soccer_portugal_primeira_liga', 'regular-season', 'regular'),
    'nor.1': ('soccer_norway_eliteserien', 'regular-season', 'regular'),
    'swe.1': ('soccer_sweden_allsvenskan', 'regular-season', 'regular'),
    'jpn.1': ('soccer_japan_j_league', 'regular-season', 'regular'),
    'bra.1': ('soccer_brazil_campeonato', 'brasileiro-serie-a', 'regular'),
    'aus.1': ('soccer_australia_aleague', 'regular-season', 'regular'),
}
UEFA_CLUB_COMPETITIONS = frozenset({'uefa.champions', 'uefa.europa', 'uefa.europa.conf'})
UEFA_CLUB_DISALLOWED_PATTERN = re.compile(
    r'(?<![a-z0-9])(?:'
    r'qualif(?:ying|iers?|ication)|'
    r'preliminar(?:y|ies)|'
    r'friendl(?:y|ies)|'
    r'super[-_\s]*cup(?:pa)?|'
    r'relegat(?:ion|ed|ing)?|'
    r'promot(?:ion|ed|ing)?|'
    r'after[-_\s]*extra[-_\s]*time|'
    r'extra[-_\s]*time|'
    r'penalt(?:y|ies)|'
    r'shoot[-_\s]*out|'
    r'aet|pso'
    r')(?![a-z0-9])',
    re.IGNORECASE,
)
UEFA_CLUB_LEAGUE_PHASE_SLUG_PATTERN = re.compile(r'^(?:\d{4}(?:-\d{2})?-)?league[-_]phase$')
UEFA_CLUB_KNOCKOUT_SLUG_PATTERN = re.compile(
    r'^(?:\d{4}(?:-\d{2})?-)?(?:'
    r'knockout(?:[-_](?:phase|round))?(?:[-_]playoffs)?|'
    r'round[-_]of[-_]16|'
    r'quarter[-_]?finals|'
    r'semi[-_]?finals|'
    r'final'
    r')$'
)
NON_REGULAR_SLUG_TOKENS = frozenset({
    'playoff', 'playoffs', 'relegation', 'knockout', 'cup', 'copa', 'pokal',
    'coupe', 'coppa', 'supercup', 'supercoppa', 'taca', 'spareggio', 'barrage',
    'barrages', 'promocion', 'relegacao', 'final', 'finals', 'semifinal',
    'semifinals', 'quarterfinal', 'quarterfinals', 'qualifying', 'qualifier',
    'preliminary', 'friendly', 'promotion',
})
NON_REGULAR_TEXT_PATTERN = re.compile(
    r'(?<![a-z0-9])(?:'
    r'play[-_\s]*offs?|'
    r'knock[-_\s]*outs?|'
    r'semi[-_\s]*finals?|'
    r'quarter[-_\s]*finals?|'
    r'super[-_\s]*cup(?:pa)?|'
    r'relegat(?:ion|ed|ing)?|'
    r'promot(?:ion|ed|ing)?|'
    r'qualif(?:ying|iers?|ication)|'
    r'preliminar(?:y|ies)|'
    r'friendl(?:y|ies)|'
    r'taca|taça|spareggio|barrages?|promocion|promoción|relegacao|relegação|'
    r'cup|copa|pokal|coupe|coppa|finals?'
    r')(?![a-z0-9])',
    re.IGNORECASE,
)
REGULAR_SEASON_SLUG_PATTERNS = {
    'eng.1': re.compile(r'^(?:regular-season|\d{4}-\d{2}-(?:english-)?premier-league)$'),
    'esp.1': re.compile(r'^(?:regular-season|\d{4}-\d{2}-(?:spanish-)?la-?liga)$'),
    'ger.1': re.compile(r'^(?:regular-season|\d{4}-\d{2}-(?:german-)?bundesliga)$'),
    'ita.1': re.compile(r'^(?:regular-season|\d{4}-\d{2}-(?:italian-)?serie-a)$'),
    'fra.1': re.compile(r'^(?:regular-season|\d{4}-\d{2}-(?:french-)?ligue-1)$'),
    'por.1': re.compile(r'^(?:regular-season|\d{4}-\d{2}-(?:portuguese-)?primeira-liga)$'),
    'ned.1': re.compile(r'^(?:regular-season|\d{4}-\d{2}-(?:dutch-)?eredivisie)$'),
    'nor.1': re.compile(r'^(?:regular-season|\d{4}(?:-\d{2})?-(?:norwegian-)?eliteserien)$'),
    'swe.1': re.compile(r'^(?:regular-season|\d{4}(?:-\d{2})?-(?:swedish-)?allsvenskan)$'),
    'jpn.1': re.compile(r'^(?:regular-season|\d{4}(?:-\d{2})?-(?:japanese-)?j1?-?league)$'),
    'aus.1': re.compile(r'^(?:regular-season|\d{4}(?:-\d{2})?-(?:australian-)?a-?league(?:-men)?)$'),
}

# Reviewed from retained raw responses, not transliteration/fuzzy matching. IDs
# are national-team ESPN identities; no fixture ID is baked into future matching.
ALIAS_REVIEW = {
    'version': 'nations-national-teams-20261112-1',
    'reviewed_at': '2026-11-12T13:43:21.438909+00:00',
    'provider': 'the-odds-api', 'sport_key': 'soccer_uefa_nations_league',
    'cohort': 'uefa.nations', 'phase': 'league-phase',
    'raw_odds_sha256': '182c812ca39cb293058f4a6cf6904c16c76a2633127f2cea213ec45ef86a0224',
    'identity_sha256': '27276f59f9abaa583098f4becad5bfc74b89b75b60f3525361c9927ff51e336e',
    'archive': {
        'repository': 'kaka597000/kaka597000-Football-Analysis-Data',
        'commit': 'f7448c65ad358c8240dc3111850531d1abcb5ce3',
        'file': 'workspace-updates/20261112-nations-prematch/nations-prematch-evidence.tar.gz',
        'sha256': '0deb5a50e677e6f9bb05ffc9028217ba02d3fbb4909701045817cf334c298c76',
        'review_file': 'WCPP/reports/nations-prematch-20261112-2135/data/odds-identity-crosswalk.json',
    },
    'teams': [
        {'espn_id': '465', 'espn_name': 'Türkiye', 'provider_name': 'Turkey'},
        {'espn_id': '450', 'espn_name': 'Czechia', 'provider_name': 'Czech Republic'},
    ],
}
ADDITIONAL_ALIAS_REVIEW = {
    'version': 'nations-bosnia-20261116-1', 'reviewed_at': '2026-11-16T09:30:46+00:00',
    'provider': 'the-odds-api', 'sport_key': 'soccer_uefa_nations_league',
    'cohort': 'uefa.nations', 'phase': 'league-phase',
    'raw_odds_sha256': 'ea1b3bbaa14d2444b1eeb987e9f6b0d1bdd38da136f901a75ad8c1611b24f38e',
    'identity_sha256': '23cc80dddf22b193ae9643cc2e6e556a4f6701e9d35bac74227788c79f88331a',
    'review_event': {'espn_id':'401861196','provider_id':'3eb1d15a190bb1be8c32a020365dc7c2',
                     'home_id':'452','away_id':'473','kickoff_at':'2026-11-17T19:45:00Z'},
    'teams': [{'espn_id':'452','espn_name':'Bosnia-Herzegovina','provider_name':'Bosnia & Herzegovina'}],
}
ALIAS_REVIEWS = (ALIAS_REVIEW, ADDITIONAL_ALIAS_REVIEW)
ALIAS_REGISTRY = {'version':'nations-alias-registry-20261116-1','reviews':list(ALIAS_REVIEWS)}
ALIAS_REVIEW_SHA256 = hashlib.sha256(json.dumps(
    ALIAS_REGISTRY, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


ADDITIONAL_ALIAS_REVIEWS = json.loads((Path(__file__).resolve().parents[2]
    / 'configs' / 'market-team-alias-reviews.json').read_text(encoding='utf-8'))


def _review_matches_provider(review, provider):
    """Return True iff review explicitly applies to the given provider (default the-odds-api)."""
    if not isinstance(review, dict):
        return False
    raw = review.get('provider', 'the-odds-api')
    if isinstance(raw, str):
        providers = {raw.strip().casefold()}
    elif isinstance(raw, (list, tuple, set, frozenset)):
        providers = {str(p).strip().casefold() for p in raw if isinstance(p, str) and p.strip()}
    else:
        providers = set()
    return provider.strip().casefold() in providers


def alias_registry(competition):
    # Keep PR39's Nations registry and evidence hashes unchanged.
    if competition == 'uefa.nations':
        return ALIAS_REGISTRY
    return {'version': 'brazil-alias-registry-20261118-1' if competition == 'bra.1' else 'competition-alias-registry-20261117-1',
            'reviews': [r for r in ADDITIONAL_ALIAS_REVIEWS
                        if r['cohort'] == competition and _review_matches_provider(r, 'the-odds-api')]}


def review_sha(review):
    return hashlib.sha256(json.dumps(review, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode()).hexdigest()


def _normalized_club_alias_rules():
    """Normalize ADDITIONAL_ALIAS_REVIEWS into trusted alias rules for cross-competition lookup."""
    rules = []
    for review in ADDITIONAL_ALIAS_REVIEWS:
        if not isinstance(review, dict):
            continue
        for team in review.get('teams') or ():
            norm = _normalize_trusted_alias_rule({
                'version': review.get('version'),
                'provider': review.get('provider') or 'the-odds-api',
                'cohort': review.get('cohort'),
                'reviewed_at': review.get('reviewed_at'),
                'espn_id': team.get('espn_id'),
                'espn_name': team.get('espn_name'),
                'provider_name': team.get('provider_name'),
            })
            if norm is not None:
                rules.append(norm)
    return tuple(rules)


def team_identity_with_meta(team, provider_name, cutoff, competition='uefa.nations'):
    """Return ``(rule_or_empty_or_none, cross_meta_or_none)`` using the shared alias rules."""
    entries = ((rule, review['reviewed_at']) for review in alias_registry(competition)['reviews']
               for rule in review['teams'])
    if competition == 'uefa.nations':
        return team_match(team, provider_name, cutoff, entries), None
    return team_match_with_club_reuse(
        team,
        provider_name,
        cutoff,
        entries,
        competition=competition,
        provider='the-odds-api',
        club_rules=_normalized_club_alias_rules(),
    )


def team_identity(team, provider_name, cutoff, competition='uefa.nations'):
    """Return match evidence, or None. A reviewed name never admits another ID."""
    match, _ = team_identity_with_meta(team, provider_name, cutoff, competition)
    return match


def write(path, value):
    with Path(path).open('x', encoding='utf-8') as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)


def check_evidence(root, metadata):
    path = (Path(root) / metadata['file']).resolve()
    if not path.is_relative_to(Path(root).resolve()):
        raise ValueError('evidence outside retained root')
    if hashlib.sha256(path.read_bytes()).hexdigest() != metadata['sha256']:
        raise ValueError('source evidence checksum mismatch')
    return json.loads(path.read_text())


DASH_TRANSLATION = str.maketrans({ch: '-' for ch in '\u2010\u2011\u2012\u2013\u2014\u2015\u2212'})


def _season_text(value):
    return value.strip().casefold().translate(DASH_TRANSLATION) if isinstance(value, str) else ''


def _has_non_regular_marker(text):
    """Return True if text indicates playoffs (incl. play-off/play-offs), relegation, cup, or knockout."""
    norm = _season_text(text)
    if not norm:
        return False
    tokens = set(re.split(r'[^a-z0-9]+', norm))
    if tokens & NON_REGULAR_SLUG_TOKENS:
        return True
    return bool(NON_REGULAR_TEXT_PATTERN.search(norm))


_PHASE_TEXT_FIELDS = ('name', 'abbreviation', 'slug', 'displayName')


def _phase_code(value):
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]*', value.strip()):
        return int(value)
    return None


def _is_explicit_regular_season_phase_dict(value):
    """True iff an ESPN season.type dict explicitly names Regular Season with a non-postseason code."""
    if not isinstance(value, dict):
        return False
    if any(_has_non_regular_marker(value.get(k)) for k in _PHASE_TEXT_FIELDS):
        return False
    name = value.get('name')
    if not (isinstance(name, str) and name.strip().casefold() == 'regular season'):
        return False
    code = _phase_code(value.get('type'))
    return code is not None and code not in (2, 3, 4)


def _phase_type(value, *, allow_named_regular_id=False):
    if isinstance(value, dict):
        raw_id = value.get('id')
        code = _phase_code(value.get('type'))
        named_regular = allow_named_regular_id and _is_explicit_regular_season_phase_dict(value)
        is_regular = _phase_code(raw_id) == 1 or named_regular
        veto = (
            (raw_id is not None and not is_regular)
            or any(_has_non_regular_marker(value.get(k)) for k in _PHASE_TEXT_FIELDS)
        )
        return code, is_regular, veto or code in (2, 3, 4)
    code = _phase_code(value)
    return code, code == 1, _has_non_regular_marker(value) or code in (2, 3, 4)


def _has_uefa_disallowed_marker(text):
    norm = _season_text(text)
    return bool(norm and UEFA_CLUB_DISALLOWED_PATTERN.search(norm))


def _uefa_type_codes_and_veto(value):
    """Extract numeric phase codes and check disallowed markers on a UEFA season.type entry."""
    if isinstance(value, dict):
        veto = any(_has_uefa_disallowed_marker(value.get(k)) for k in _PHASE_TEXT_FIELDS)
        codes = {c for c in (_phase_code(value.get('type')), _phase_code(value.get('id'))) if c is not None}
        return codes, veto
    code = _phase_code(value)
    return ({code} if code is not None else set()), _has_uefa_disallowed_marker(value)


def _uefa_club_event_stage(board, event, competition):
    """Verify UEFA club competition league_phase / knockout regulation-90 events; fail closed."""
    if competition not in UEFA_CLUB_COMPETITIONS or not isinstance(event, dict):
        return None
    for container in (event, *(c for c in (event.get('competitions') or ()) if isinstance(c, dict))):
        basis = container.get('score_basis')
        if basis is not None and (not isinstance(basis, str) or basis.strip().casefold() != 'regulation_90'):
            return None
        for key in ('name', 'shortName', 'description', 'detail', 'shortDetail'):
            if _has_uefa_disallowed_marker(container.get(key)):
                return None
        comp_type = container.get('type')
        if isinstance(comp_type, dict):
            if any(_has_uefa_disallowed_marker(comp_type.get(k)) for k in (*_PHASE_TEXT_FIELDS, 'text')):
                return None
        status_type = (container.get('status') or {}).get('type') if isinstance(container.get('status'), dict) else None
        if isinstance(status_type, dict):
            if any(_has_uefa_disallowed_marker(status_type.get(k)) for k in ('name', 'description', 'detail', 'shortDetail')):
                return None
        for note in container.get('notes') or ():
            if isinstance(note, dict) and _has_uefa_disallowed_marker(note.get('headline')):
                return None

    season = event.get('season')
    if not isinstance(season, dict) or any(_has_uefa_disallowed_marker(season.get(k)) for k in _PHASE_TEXT_FIELDS):
        return None
    norm_slug = _season_text(season.get('slug'))
    if not norm_slug or _has_uefa_disallowed_marker(norm_slug):
        return None
    if UEFA_CLUB_LEAGUE_PHASE_SLUG_PATTERN.fullmatch(norm_slug):
        candidate_stage = 'league_phase'
    elif UEFA_CLUB_KNOCKOUT_SLUG_PATTERN.fullmatch(norm_slug):
        candidate_stage = 'knockout'
    else:
        return None

    ev_codes, ev_veto = _uefa_type_codes_and_veto(season.get('type'))
    if ev_veto or not ev_codes:
        return None

    declared_codes = set()
    matched_league_phase = False
    for league in board.get('leagues', []):
        if not isinstance(league, dict) or league.get('slug') != competition:
            continue
        lg_season = league.get('season')
        if not isinstance(lg_season, dict):
            continue
        if any(_has_uefa_disallowed_marker(lg_season.get(k)) for k in _PHASE_TEXT_FIELDS):
            return None
        lg_type = lg_season.get('type')
        if lg_type is not None:
            codes, veto = _uefa_type_codes_and_veto(lg_type)
            if veto and (codes & ev_codes or not codes):
                return None
            if not veto:
                declared_codes.update(codes)
                if codes & ev_codes:
                    matched_league_phase = True
        for phase in lg_season.get('types') or ():
            codes, veto = _uefa_type_codes_and_veto(phase)
            if codes & ev_codes:
                if veto:
                    return None
                matched_league_phase = True
            if not veto:
                declared_codes.update(codes)

    if declared_codes and not matched_league_phase:
        return None
    return candidate_stage


def _resolve_event_stage(board, event, competition):
    """Return canonical stage if the scoreboard event is eligible, else None."""
    if competition in UEFA_CLUB_COMPETITIONS:
        return _uefa_club_event_stage(board, event, competition)
    if _is_regular_season_event(board, event, competition):
        return SCOPES[competition][2]
    return None


def _is_regular_season_event(board, event, competition):
    """Require an explicit regular type or an event type mapped to a regular league type."""
    if competition in UEFA_CLUB_COMPETITIONS:
        return _uefa_club_event_stage(board, event, competition) is not None
    _, source_phase, _ = SCOPES[competition]
    season = event.get('season') or {}
    if not isinstance(season, dict) or any(_has_non_regular_marker(season.get(k)) for k in _PHASE_TEXT_FIELDS):
        return False
    norm_slug = _season_text(season.get('slug'))
    # ESPN's 2026-27 J1 League transition season assigns season.type.id='4' while
    # explicitly marking name='Regular Season' and event season.slug='regular-season'.
    allow_jpn1_named_regular = competition == 'jpn.1' and norm_slug == 'regular-season'
    ev_code, event_regular, veto = _phase_type(
        season.get('type'), allow_named_regular_id=allow_jpn1_named_regular,
    )
    if not norm_slug or veto:
        return False

    league_mapping = False
    for league in board.get('leagues', []):
        if not isinstance(league, dict) or league.get('slug') != competition:
            continue
        lg_season = league.get('season') or {}
        if not isinstance(lg_season, dict):
            continue
        if any(_has_non_regular_marker(lg_season.get(k)) for k in _PHASE_TEXT_FIELDS):
            return False
        lg_code, regular, veto = _phase_type(
            lg_season.get('type'), allow_named_regular_id=allow_jpn1_named_regular,
        )
        if veto or (ev_code is not None and lg_code is not None and ev_code != lg_code):
            return False
        if regular and ev_code is not None and ev_code == lg_code:
            league_mapping = True
        for phase in lg_season.get('types') or []:
            code, regular, veto = _phase_type(
                phase, allow_named_regular_id=allow_jpn1_named_regular,
            )
            if ev_code is not None and (code == ev_code or isinstance(phase, dict) and _phase_code(phase.get('id')) == ev_code):
                if veto:
                    return False
                league_mapping |= regular

    if not (event_regular or league_mapping):
        return False
    if competition == 'uefa.nations':
        return norm_slug == source_phase
    if competition == 'bra.1':
        year = season.get('year')
        return (
            year == aware(event['date']).year
            and norm_slug == f'{year}-{source_phase}'
        )
    pattern = REGULAR_SEASON_SLUG_PATTERNS.get(competition)
    return league_mapping or (pattern is not None and bool(pattern.fullmatch(norm_slug)))


def scheduled_targets(board, competition, now):
    """All identified future events in scope, including those with no provider quote."""
    eligible, excluded = [], Counter()
    event_ids = Counter(str(e.get('id')) for e in board.get('events', []) if isinstance(e, dict))
    for event in board.get('events', []):
        try:
            status = event.get('status', {}).get('type', {})
            if status.get('state') != 'pre' or status.get('completed') is not False:
                continue
            if not _is_regular_season_event(board, event, competition) or aware(event['date']) <= now:
                continue
            if event_ids[event['id']] != 1:
                raise ValueError('unique event required')
            _, sides = scheduled_competition(event)
            eligible.append((event, sides))
        except (AttributeError, KeyError, TypeError, ValueError):
            excluded['unverified_target_identity_or_status'] += 1
    return eligible, excluded


def build(root, odds_meta, identity_meta, *, cutoff, now=None,
          competition='uefa.nations', market_max_age_seconds=MAX_AGE_SECONDS):
    now = now or datetime.now(timezone.utc)
    sport_key, _, stage = SCOPES[competition]
    if type(market_max_age_seconds) is not int or not 0 < market_max_age_seconds <= 3600:
        raise ValueError('market age must be within the locked one-hour limit')
    if is_espn_host(str(odds_meta.get('url', ''))):
        raise ValueError('ESPN capture-time proxy URL cannot supply formal bookmaker quote timestamps')
    odds, board = (check_evidence(root, m) for m in (odds_meta, identity_meta))
    if not isinstance(odds, list) or not isinstance(board, dict):
        raise ValueError('provider event list and independent scoreboard required')
    if aware(cutoff) > now:
        raise ValueError('future cutoff')
    if not any(x.get('slug') == competition for x in board.get('leagues', [])):
        raise ValueError('requested competition source identity required')
    if max(aware(m['captured_at']) for m in (odds_meta, identity_meta)) > aware(cutoff):
        raise ValueError('identity and quote capture must precede cutoff')
    eligible, excluded = scheduled_targets(board, competition, now)
    snapshots, mappings = [], []
    provider_ids = Counter(str(e.get('id')) for e in odds if isinstance(e, dict))
    for event, sides in eligible:
        matched = []
        for source in odds:
            try:
                if (not isinstance(source.get('id'), str) or not source['id'].strip()
                        or provider_ids[source['id']] != 1 or source.get('sport_key') != sport_key
                        or aware(source['commence_time']) != aware(event['date'])):
                    continue
                identities = {}
                cross_metas = {}
                for side in ('home', 'away'):
                    val, meta = team_identity_with_meta(sides[side], source.get(side + '_team'), cutoff, competition)
                    identities[side] = val
                    if meta is not None:
                        cross_metas[side] = meta
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
            if (all(value is not None for value in identities.values())
                    and not cross_competition_alias_sides_conflict(
                        cross_metas.get('home'), cross_metas.get('away'),
                        source.get('home_team'), source.get('away_team'),
                    )):
                matched.append((source, {side: value for side, value in identities.items() if value}, cross_metas))
        if len(matched) != 1:
            excluded['missing_or_ambiguous_identity'] += 1
            continue
        source, aliases, cross_metas = matched[0]
        registry = alias_registry(competition)
        same_cohort_aliases = {side: rule for side, rule in aliases.items() if side not in cross_metas}
        used_reviews = [r for r in registry['reviews'] if aware(r['reviewed_at']) <= aware(cutoff)
                        and any(rule in r['teams'] for rule in same_cohort_aliases.values())]
        if cross_metas:
            seen_rev_keys = {(r.get('version'), r.get('cohort'), r.get('reviewed_at')) for r in used_reviews}
            for meta in cross_metas.values():
                for rev in ADDITIONAL_ALIAS_REVIEWS:
                    rkey = (rev.get('version'), rev.get('cohort'), rev.get('reviewed_at'))
                    if (rkey == (meta['version'], meta['cohort'], meta['reviewed_at'])
                            and rkey not in seen_rev_keys):
                        seen_rev_keys.add(rkey)
                        used_reviews.append(rev)
        alias_evidence = ({'review_version': registry['version'],
                           'review_sha256': review_sha(registry),
                           'reviewed_at': max((r['reviewed_at'] for r in used_reviews), key=aware),
                           'used_reviews': used_reviews, 'teams': aliases,
                           'provider_source_names': {side: source[side + '_team'] for side in ('home', 'away')},
                           'identity_source_names': {side: sides[side]['displayName'] for side in ('home', 'away')}}
                          if aliases else None)
        if alias_evidence is not None and cross_metas:
            matched_rules = []
            for side, rule in aliases.items():
                if side in cross_metas:
                    meta = cross_metas[side]
                    matched_rules.append({
                        'side': side,
                        'version': meta['version'],
                        'cohort': meta['cohort'],
                        'reviewed_at': meta['reviewed_at'],
                        'espn_id': meta['espn_id'],
                        'espn_name': meta['espn_name'],
                        'provider_name': meta['provider_name'],
                        'cross_competition_reused': True,
                    })
                else:
                    src_rev = next(
                        (r for r in registry['reviews'] if aware(r['reviewed_at']) <= aware(cutoff) and rule in r['teams']),
                        None,
                    )
                    if src_rev is not None:
                        matched_rules.append({
                            'side': side,
                            'version': src_rev['version'],
                            'cohort': src_rev['cohort'],
                            'reviewed_at': src_rev['reviewed_at'],
                            'espn_id': rule['espn_id'],
                            'espn_name': rule['espn_name'],
                            'provider_name': rule['provider_name'],
                            'cross_competition_reused': False,
                        })
            alias_evidence['cross_competition_reused'] = True
            alias_evidence['cross_competition_effective_at'] = CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT
            alias_evidence['matched_rules'] = matched_rules
        cohort = competition
        if competition == 'uefa.nations':
            group = event['competitions'][0].get('group', {}).get('name', '')
            grade = re.fullmatch(r'Group ([ABCD])[1-4]', group, re.IGNORECASE)
            if not grade:
                excluded['missing_verified_nations_grade'] += 1
                continue
            cohort += ':' + grade[1].upper() + ':league-phase'
        event_stage = _resolve_event_stage(board, event, competition) or stage
        target = {'cohort': cohort, 'competition': competition, 'stage': event_stage,
                  'match_id': 'espn:' + event['id'],
                  'home_id': 'espn:' + sides['home']['id'], 'away_id': 'espn:' + sides['away']['id'],
                  'kickoff_at': event['date'], 'cutoff_at': cutoff}
        rows = []
        raw_books = source.get('bookmakers', [])
        bookmakers_ordered = sorted(
            enumerate(raw_books),
            key=lambda pair: (
                SHARP_BOOKMAKER_KEYS.index(str(pair[1].get('key', '')).strip().casefold())
                if isinstance(pair[1], dict) and str(pair[1].get('key', '')).strip().casefold() in SHARP_BOOKMAKER_KEYS
                else len(SHARP_BOOKMAKER_KEYS),
                pair[0],
            ),
        )
        for _, bookmaker in bookmakers_ordered:
            for market in bookmaker.get('markets', []):
                key = market.get('key')
                if key not in {'h2h', 'totals'}:
                    excluded['unsupported_market'] += 1
                    continue
                names = ({source['home_team']: 'home', source['away_team']: 'away', 'Draw': 'draw'}
                         if key == 'h2h' else {'Over': 'over', 'Under': 'under'})
                outcomes = market.get('outcomes', [])
                if len(outcomes) != len(names) or {x.get('name') for x in outcomes} != set(names):
                    excluded['incomplete_market'] += 1
                    continue
                if has_proxy_time_metadata(market) or has_proxy_time_metadata(bookmaker):
                    excluded['proxy_or_inferred_quote_time'] += 1
                    continue
                value = {'bookmaker': bookmaker.get('key'), 'market': key,
                         'quoted_at': market.get('last_update'),
                         'odds': {names[x['name']]: x.get('price') for x in outcomes}}
                if is_certified_quote_host(str(odds_meta.get('url', ''))):
                    value['quote_time_basis'] = 'provider_last_update'
                if key == 'totals':
                    lines = {x.get('point') for x in outcomes}
                    if len(lines) != 1:
                        excluded['different_lines'] += 1
                        continue
                    value['line'] = lines.pop()
                row = {'provider': 'the-odds-api', 'cohort': target['cohort'],
                       'match_id': target['match_id'], 'entity_id': target['home_id'],
                       'field': 'market_quote', 'period': 'regulation_90',
                       'event_kickoff_at': target['kickoff_at'], 'observed_at': odds_meta['captured_at'],
                       'value': value, 'provider_match_id': source['id'],
                       'identity_evidence': identity_meta,
                       'evidence': {'file': odds_meta['file'], 'sha256': odds_meta['sha256'],
                                    'url': odds_meta['url'], 'query_time': odds_meta['captured_at'],
                                    'request_started_at': odds_meta.get('requested_at'),
                                    'identity_verified': True}}
                if key == 'h2h':
                    row['evidence']['capture_receipt'] = capture_receipt_fields(odds_meta)
                if alias_evidence:
                    row['identity_alias_review'] = alias_evidence
                try:
                    validate(row, root, now=now)
                except (ValueError, KeyError, TypeError):
                    excluded['invalid_quote_or_timestamp'] += 1
                    continue
                rows.append(row)
        # All rows in this response share one capture time. Keep exact repeats
        # once; conflicting versions of a book/market/line remain untrusted.
        groups = defaultdict(dict)
        for row in rows:
            value = row['value']
            group = groups[(value['bookmaker'], value['market'], value.get('line'))]
            signature = json.dumps(value, sort_keys=True, allow_nan=False)
            if signature in group:
                excluded['duplicate_quote'] += 1
            group[signature] = row
        rows = []
        for group in groups.values():
            if len(group) > 1:
                excluded['conflicting_market_group'] += 1
            else:
                rows.extend(group.values())
        snap = snapshot(rows, target, root, provider='the-odds-api',
                        market_max_age_seconds=market_max_age_seconds, now=now)
        snapshots.append(snap)
        mapping = {'match_id': target['match_id'], 'provider_match_id': source['id'],
                   'home_id': target['home_id'], 'away_id': target['away_id'],
                   'kickoff_at': target['kickoff_at'], 'identity_evidence_sha256': identity_meta['sha256']}
        if alias_evidence:
            mapping['identity_alias_review'] = alias_evidence
            mapping['odds_evidence_sha256'] = odds_meta['sha256']
        mappings.append(mapping)
    count = sum(len(s['observations']) for s in snapshots)
    covered = sum(bool(s['observations']) for s in snapshots)
    sharp_present = sorted({
        str(row['value']['bookmaker']).strip().casefold()
        for s in snapshots
        for row in s['observations']
        if row.get('field') == 'market_quote'
        and str(row['value'].get('bookmaker', '')).strip().casefold() in SHARP_BOOKMAKER_KEYS
    })
    return {'schema': 'WCPP-MARKET-CHANNEL-1', 'created_at': now.isoformat(),
            'market_model_ready': count > 0, 'verified_quote_count': count,
            'eligible_fixture_count': len(eligible), 'covered_fixture_count': covered,
            'coverage': covered / len(eligible) if eligible else None,
            'coverage_scope': f'ESPN {competition} {stage} future fixtures on requested UTC day',
            'source_odds_events': len(odds), 'market_max_age_seconds': market_max_age_seconds,
            'sharp_books_present': sharp_present,
            'excluded': dict(excluded), 'identity_mappings': mappings, 'snapshots': snapshots,
            'identity_alias_review': dict(alias_registry(competition), sha256=review_sha(alias_registry(competition))),
            'tls_verification_disabled': False, 'active_model_changed': False,
            'quote_time_inferred_from_capture': False}


def validate_response_credentials(value, secrets):
    """Inspect decoded raw JSON without treating provider business keys as auth.

    TheOdds uses ``key`` for bookmaker and market identities. Normalized-row
    credential guards must not remove or reject these raw provider fields.
    """
    credential_fields = {'api_key', 'apikey', 'api-key', 'token', 'access_token',
                         'password', 'authorization', 'secret', 'x-auth-token',
                         'x-apisports-key', 'x-rapidapi-key', 'x-therundown-key'}
    if isinstance(value, dict):
        for name, item in value.items():
            if name.lower() in credential_fields:
                raise ValueError('credential fields prohibited')
            validate_response_credentials(name, secrets)
            validate_response_credentials(item, secrets)
    elif isinstance(value, list):
        for item in value:
            validate_response_credentials(item, secrets)
    elif isinstance(value, str) and any(secret in value for secret in secrets):
        raise ValueError('credential echoed by provider')


def fetch(url, public_url, path):
    """Bounded approved endpoints; never retain echoed query credentials."""
    validate_public_url(public_url)
    public, requested_url = urlsplit(public_url), urlsplit(url)
    endpoint = public.scheme + '://' + public.netloc + public.path
    odds_endpoints = {ODDS.replace('soccer_uefa_nations_league', scope[0]) for scope in SCOPES.values()}
    board_endpoints = {ESPN.replace('/uefa.nations/', '/' + scope + '/') for scope in SCOPES}
    if (endpoint not in odds_endpoints | board_endpoints
            or requested_url._replace(query='') != public._replace(query='')):
        raise ValueError('unapproved collection endpoint')
    query = parse_qsl(requested_url.query, keep_blank_values=True)
    secrets = [value for name, value in query if name == 'apiKey']
    if ([item for item in query if item[0] != 'apiKey'] != parse_qsl(public.query, keep_blank_values=True)
            or (endpoint in odds_endpoints and (len(secrets) != 1 or not secrets[0]))
            or (endpoint in board_endpoints and secrets)):
        raise ValueError('unexpected collection query or credential')
    requested = datetime.now(timezone.utc).isoformat()
    with build_opener(NoRedirect()).open(Request(url, headers={'Accept': 'application/json'}), timeout=15) as response:
        body = response.read(20_000_001)
    if len(body) > 20_000_000:
        raise ValueError('response too large')
    data = json.loads(body)
    validate_response_credentials(data, secrets)
    if any(secret.encode() in body for secret in secrets):
        raise ValueError('credential echoed by provider')
    if not isinstance(data, list if endpoint in odds_endpoints else dict):
        raise ValueError('unexpected provider response shape')
    captured = datetime.now(timezone.utc).isoformat()
    with Path(path).open('xb') as handle:
        handle.write(body)
    return {'file': Path(path).name, 'sha256': hashlib.sha256(body).hexdigest(),
            'url': public_url, 'requested_at': requested, 'captured_at': captured}


def collect(out, *, competition='uefa.nations', date=None,
            market_max_age_seconds=COLLECT_MAX_AGE_SECONDS,
            regions=DEFAULT_REGIONS, bookmakers=None,
            extra_markets=None, extra_bookmakers=None, extra_regions=None):
    sport_key = SCOPES[competition][0]
    day = date or datetime.now(timezone.utc).strftime('%Y%m%d')
    datetime.strptime(day, '%Y%m%d')
    resolved_extra_markets = normalize_extra_markets(extra_markets)
    if resolved_extra_markets:
        build_extra_query(resolved_extra_markets, bookmakers=extra_bookmakers, regions=extra_regions)
    elif extra_bookmakers is not None or extra_regions is not None:
        raise ValueError('extra_bookmakers and extra_regions require extra_markets')
    out = Path(out); out.mkdir(parents=True, exist_ok=False)
    key = (os.environ.get('THE_ODDS') or os.environ.get('WCPP_ODDS_API_KEY')
           or os.environ.get('WCPP_THE_ODDS_API_KEY'))
    if not key:
        result = {'market_model_ready': False, 'verified_quote_count': 0,
                  'status': 'MISSING_CREDENTIAL', 'required_secret': 'WCPP_ODDS_API_KEY',
                  'requests': 0}
    else:
        try:
            board_url = ESPN.replace('/uefa.nations/', '/' + competition + '/')
            identity = fetch(board_url + '?dates=' + day + '&limit=1000',
                             board_url + '?dates=' + day + '&limit=1000', out / 'identity.json')
            params = {'regions': regions, 'markets': 'h2h,totals', 'oddsFormat': 'decimal'}
            if bookmakers:
                params['bookmakers'] = ','.join(bookmakers) if not isinstance(bookmakers, str) else bookmakers
            public = ODDS.replace('soccer_uefa_nations_league', sport_key) + '?' + urlencode(params)
            odds = fetch(public + '&' + urlencode({'apiKey': key}), public, out / 'odds.json')
            metadata = {'odds': odds, 'identity': identity}
            write(out / 'source-metadata.json', metadata)
            now = datetime.now(timezone.utc)
            result = build(out, odds, identity, cutoff=now.isoformat(), now=now,
                           competition=competition, market_max_age_seconds=market_max_age_seconds)
            result['status'] = 'VALIDATED' if result['market_model_ready'] else 'NO_VALID_QUOTES'
            if resolved_extra_markets:
                extra_receipts, extra_summary = collect_extra_markets(
                    out,
                    sport_key=sport_key,
                    identity_mappings=result.get('identity_mappings') or (),
                    api_key=key,
                    markets=resolved_extra_markets,
                    bookmakers=extra_bookmakers,
                    regions=extra_regions,
                )
                metadata['extra_odds'] = extra_receipts
                (out / 'source-metadata.json').write_text(
                    json.dumps(metadata, indent=2, allow_nan=False),
                    encoding='utf-8',
                )
                result['extra_markets'] = extra_summary
        except Exception as exc:
            result = {'status': 'COLLECTION_FAILED', 'market_model_ready': False,
                      'verified_quote_count': 0, 'failure': classify_failure(exc)}
    write(out / 'market-channel.json', result)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True)
    parser.add_argument('--competition', choices=SCOPES, default='uefa.nations')
    parser.add_argument('--date', help='UTC scoreboard day in YYYYMMDD format')
    parser.add_argument('--regions', default=DEFAULT_REGIONS,
                        help='Comma-separated Odds API regions (default covers eu,uk sharp books)')
    parser.add_argument('--bookmakers', default=None,
                        help='Optional comma-separated bookmaker keys filter')
    parser.add_argument('--market-max-age-seconds', type=int, default=COLLECT_MAX_AGE_SECONDS)
    parser.add_argument('--extra-markets', default=None,
                        help='Optional opt-in per-event extra markets (e.g. btts,alternate_totals)')
    parser.add_argument('--extra-bookmakers', default=None,
                        help='Optional eco bookmaker whitelist (<=10 books) for --extra-markets')
    parser.add_argument('--extra-regions', default=None,
                        help='Optional explicit Odds API regions for --extra-markets')
    args = parser.parse_args()
    result = collect(args.out, competition=args.competition, date=args.date,
                     market_max_age_seconds=args.market_max_age_seconds,
                     regions=args.regions, bookmakers=args.bookmakers,
                     extra_markets=args.extra_markets,
                     extra_bookmakers=args.extra_bookmakers,
                     extra_regions=args.extra_regions)
    print(json.dumps({k: v for k, v in result.items() if k not in {'snapshots', 'identity_mappings'}}))
