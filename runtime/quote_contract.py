"""Standalone source-backed quote/evidence contract and pre-match quote audit.

Provides cutoff-safe timestamp parsing, canonical SHA-256 hashing, credential-free
HTTPS URL validation, snapshot validation, and pre-match total quote auditing
without any legacy model dependencies.
"""
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
from urllib.parse import parse_qsl, urlparse

FIELDS = {
    'xg', 'xga', 'npxg', 'shots', 'shots_on_target',
    'player_minutes', 'player_availability', 'market_quote',
}
SENSITIVE = {
    'key', 'api_key', 'apikey', 'api-key', 'token', 'access_token',
    'password', 'authorization',
}
PROXY_QUOTE_TIME_MARKERS = (
    'proxy',
    'capture_time',
    'capture',
    'inferred',
    'omits_quoted_at',
    'omit',
    'replay',
    'unverified',
    'fallback',
    'synthetic',
    'estimated',
)
ESPN_PROXY_HOSTS = frozenset({
    'site.api.espn.com',
    'sports.core.api.espn.com',
})
ESPN_FORBIDDEN_DOMAINS = (
    'espn.com',
    'espncdn.com',
)
API_FOOTBALL_HOST = 'v3.football.api-sports.io'
CERTIFIED_QUOTE_SOURCE_HOSTS = frozenset({
    'api.the-odds-api.com',
    'api.infersports.dev',
    API_FOOTBALL_HOST,
})
CERTIFIED_QUOTE_TIME_BASES = frozenset({
    'bookmaker_upstream',
    'provider_last_update',
    'provider_as_of',
    'verified_bookmaker_quoted_at',
    'upstream_bookmaker_timestamp',
})
BOOKMAKER_ALIASES = {
    'betfair_ex_eu': 'betfair exchange',
    'betfair_ex_uk': 'betfair exchange',
    'betfair_exchange': 'betfair exchange',
    'betfair_sb_uk': 'betfair',
}
KICKOFF_TIME_TOLERANCE = timedelta(minutes=15)
COMPETITION_TO_ODDS_SPORT_KEY = {
    'uefa.nations': 'soccer_uefa_nations_league',
    'eng.1': 'soccer_epl',
    'eng.2': 'soccer_efl_champ',
    'eng.fa': 'soccer_fa_cup',
    'eng.league_cup': 'soccer_england_efl_cup',
    'esp.1': 'soccer_spain_la_liga',
    'esp.2': 'soccer_spain_segunda_division',
    'esp.copa_del_rey': 'soccer_spain_copa_del_rey',
    'ger.1': 'soccer_germany_bundesliga',
    'ger.2': 'soccer_germany_bundesliga2',
    'ger.dfb_pokal': 'soccer_germany_dfb_pokal',
    'ita.1': 'soccer_italy_serie_a',
    'ita.2': 'soccer_italy_serie_b',
    'ita.coppa_italia': 'soccer_italy_coppa_italia',
    'fra.1': 'soccer_france_ligue_one',
    'fra.2': 'soccer_france_ligue_two',
    'fra.coupe_de_france': 'soccer_france_coupe_de_france',
    'ned.1': 'soccer_netherlands_eredivisie',
    'por.1': 'soccer_portugal_primeira_liga',
    'nor.1': 'soccer_norway_eliteserien',
    'fin.1': 'soccer_finland_veikkausliiga',
    'swe.1': 'soccer_sweden_allsvenskan',
    'jpn.1': 'soccer_japan_j_league',
    'bra.1': 'soccer_brazil_campeonato',
    'uefa.champions': 'soccer_uefa_champs_league',
    'uefa.europa': 'soccer_uefa_europa_league',
    'uefa.europa.conf': 'soccer_uefa_europa_conference_league',
    'tur.1': 'soccer_turkey_super_league',
    'sco.1': 'soccer_spl',
    'bel.1': 'soccer_belgium_first_div',
    'aut.1': 'soccer_austria_bundesliga',
    'sui.1': 'soccer_switzerland_superleague',
    'den.1': 'soccer_denmark_superliga',
    'gre.1': 'soccer_greece_super_league',
    'usa.1': 'soccer_usa_mls',
    'mex.1': 'soccer_mexico_ligamx',
    'arg.1': 'soccer_argentina_primera_division',
    'aus.1': 'soccer_australia_aleague',
    'kor.1': 'soccer_korea_kleague1',
    'fifa.world': 'soccer_fifa_world_cup',
    'conmebol.libertadores': 'soccer_conmebol_copa_libertadores',
    'ksa.1': 'soccer_saudi_arabia_pro_league',
}
# The Odds API /v4/sports/?all=true (2026-12-05) lists no key for
# afc.champions, afc.cup, ned.cup or kor.2. InferSports league IDs are separate.
ODDS_SPORT_KEY_TO_COMPETITION = {v: k for k, v in COMPETITION_TO_ODDS_SPORT_KEY.items()}
INFER_LEAGUE_MAP = {
    'lg_BEJAVP29': ('uefa.nations', 'UEFANLA', 'A'),
    'lg_4GXKQVPJ': ('uefa.nations', 'UEFANLB', 'B'),
    'lg_FDN4KCTA': ('uefa.nations', 'UEFANLC', 'C'),
    # Live-verified club competitions (/v1/events cross-checked against ESPN scoreboards, 2026-12-12).
    'lg_T9268DXK': ('eng.1', 'ENPL', None),
    'lg_PYBWSDEA': ('esp.1', 'SPA', None),
    'lg_PGYWSDEA': ('ger.1', 'GER', None),
    'lg_QXCSBRME': ('ita.1', 'ITA', None),
    'lg_CNSP3BPA': ('fra.1', 'FRA', None),
    'lg_EH3F3MDQ': ('ned.1', 'HOL', None),
    'lg_HB26EKC0': ('por.1', 'PorSL', None),
    'lg_NVRGJ4SZ': ('eng.2', 'EFLC', None),
    'lg_WG8R6XBG': ('ger.2', 'GER2', None),
    'lg_T99K68DX': ('ita.2', 'ITA B', None),
    'lg_WHR6XBGZ': ('esp.2', 'SPA2', None),
    'lg_YS9BW2MS': ('fra.2', 'Fr2', None),
    'lg_VWS270YX': ('jpn.1', 'Jap1', None),
    'lg_CGP3BPAW': ('aus.1', 'AUSLA', None),
    'lg_D98PZVKX': ('nor.1', 'NOR', None),
    'lg_V6NS270Y': ('usa.1', 'MLS', None),
    'lg_CNBP3BPA': ('uefa.champions', 'UCL', None),
    'lg_PVTBWSDE': ('uefa.europa.conf', 'UECL', None),
    'lg_E21F3MDQ': ('sco.1', 'SCO', None),
    'lg_VTRS270Y': ('tur.1', 'TSL', None),
    'lg_EZF3MDQY': ('aut.1', 'AUTB', None),
    'lg_84ZGM79R': ('gre.1', 'Greece1', None),
    'lg_EX4F3MDQ': ('ksa.1', 'SaudiPL', None),
    'lg_NTFNGJ4S': ('arg.1', 'ArgLP', None),
}
INFER_LEAGUE_NAME_MAP = {name: (comp, lid, grade) for lid, (comp, name, grade) in INFER_LEAGUE_MAP.items()}
# Live-verified API-Football v3 league IDs (/leagues?current=true, 2026-12-11).
COMPETITION_TO_API_FOOTBALL_LEAGUE_ID = {
    'uefa.champions': 2,
    'uefa.europa': 3,
    'uefa.nations': 5,
    'eng.1': 39,
    'eng.2': 40,
    'fra.1': 61,
    'bra.1': 71,
    'ger.1': 78,
    'ned.1': 88,
    'por.1': 94,
    'jpn.1': 98,
    'nor.1': 103,
    'swe.1': 113,
    'ita.1': 135,
    'esp.1': 140,
    'aus.1': 188,
    'usa.1': 253,
    'mex.1': 262,
    'kor.1': 292,
    'uefa.europa.conf': 848,
}
API_FOOTBALL_LEAGUE_ID_TO_COMPETITION = {
    lid: comp for comp, lid in COMPETITION_TO_API_FOOTBALL_LEAGUE_ID.items()
}
_API_FOOTBALL_TOTAL_LABEL = re.compile(r'^(Over|Under)\s+(\d+(?:\.(?:0|25|5|50|75))?)$')
_API_FOOTBALL_REGULAR_ROUND = re.compile(r'^regular\s+season(?:\s*[-\u2013]\s*\d+)?$', re.IGNORECASE)
_API_FOOTBALL_LEAGUE_STAGE_ROUND = re.compile(r'^league\s+(?:stage|phase)(?:\s*[-\u2013]\s*\d+)?$', re.IGNORECASE)
_API_FOOTBALL_NATIONS_ROUND = re.compile(r'^league\s+([abcd])\s*[-\u2013]\s*\d+$', re.IGNORECASE)
_BUILTIN_REVIEWED_ALIASES = (
    {
        'version': 'nations-national-teams-20261112-1',
        'provider': ('the-odds-api', 'infersports'),
        'cohort': 'uefa.nations',
        'reviewed_at': '2026-11-12T13:43:21.438909+00:00',
        'espn_id': '465',
        'espn_name': 'Türkiye',
        'provider_name': 'Turkey',
    },
    {
        'version': 'nations-national-teams-20261112-1',
        'provider': ('the-odds-api',),
        'cohort': 'uefa.nations',
        'reviewed_at': '2026-11-12T13:43:21.438909+00:00',
        'espn_id': '450',
        'espn_name': 'Czechia',
        'provider_name': 'Czech Republic',
    },
    {
        'version': 'nations-bosnia-20261116-1',
        'provider': ('the-odds-api',),
        'cohort': 'uefa.nations',
        'reviewed_at': '2026-11-16T09:30:46+00:00',
        'espn_id': '452',
        'espn_name': 'Bosnia-Herzegovina',
        'provider_name': 'Bosnia & Herzegovina',
    },
)
_NON_REGULAR_STAGE_TOKENS = frozenset({
    'playoff', 'playoffs', 'relegation', 'knockout', 'cup', 'copa', 'pokal',
    'coupe', 'coppa', 'supercup', 'supercoppa', 'friendly', 'promotion',
    'final', 'finals', 'semifinal', 'quarterfinal', 'qualifying',
})
# Forward-only gate for controlled cross-competition club alias reuse (exact espn_id + same provider).
# Never backdate: cutoffs earlier than this timestamp keep strict same-cohort alias matching.
CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT = '2026-12-08T14:34:00+08:00'
CLUB_CROSS_COMPETITION_ALLOWED_PROVIDERS = frozenset({'the-odds-api'})
NATIONAL_TEAM_COMPETITIONS = frozenset({
    'uefa.nations',
    'fifa.world',
    'fifa.worldq',
    'fifa.wwc',
    'fifa.friendly',
    'fifa.confederations',
    'fifa.olympics',
    'uefa.euro',
    'uefa.euroq',
    'conmebol.america',
    'afc.asian',
    'afc.asianq',
    'caf.nations',
    'caf.nationsq',
    'concacaf.gold',
    'concacaf.nations',
    'ofc.nations',
})
_NATIONAL_TEAM_COMPETITION_PREFIXES = (
    'uefa.nations',
    'fifa.',
    'uefa.euro.',
    'uefa.euroq',
    'conmebol.america',
    'afc.asian',
    'caf.nations',
    'concacaf.gold',
    'concacaf.nations',
    'ofc.nations',
)
_CONFIG_ALIAS_CACHE = None


def is_club_competition(competition):
    """Return True only for non-empty club competition codes, excluding national-team competitions."""
    if not isinstance(competition, str) or not competition.strip():
        return False
    base = competition.strip().split(':', 1)[0].casefold()
    if not base or base in NATIONAL_TEAM_COMPETITIONS:
        return False
    return not any(base.startswith(prefix) for prefix in _NATIONAL_TEAM_COMPETITION_PREFIXES)


def _normalize_trusted_alias_rule(rule, *, default_provider=None, default_cohort=None):
    """Validate a trusted repository alias-review rule; reject rules missing review metadata."""
    if not isinstance(rule, dict):
        return None
    version = rule.get('version')
    cohort = rule.get('cohort') or default_cohort
    reviewed_at = rule.get('reviewed_at')
    espn_id = str(rule.get('espn_id', '')).strip()
    espn_name = rule.get('espn_name')
    provider_name = rule.get('provider_name')
    if (not isinstance(version, str) or not version.strip()
            or not isinstance(cohort, str) or not cohort.strip()
            or not espn_id
            or not isinstance(espn_name, str) or not espn_name.strip()
            or not isinstance(provider_name, str) or not provider_name.strip()):
        return None
    try:
        aware(reviewed_at)
    except (TypeError, ValueError):
        return None
    raw_prov = rule.get('provider', default_provider)
    if isinstance(raw_prov, str) and raw_prov.strip():
        providers = (raw_prov.strip().casefold(),)
    elif isinstance(raw_prov, (list, tuple, set, frozenset)):
        providers = tuple(str(p).strip().casefold() for p in raw_prov if isinstance(p, str) and p.strip())
    else:
        providers = ()
    if not providers:
        return None
    return {
        'version': version.strip(),
        'provider': providers,
        'cohort': cohort.strip(),
        'reviewed_at': reviewed_at,
        'espn_id': espn_id,
        'espn_name': espn_name.strip(),
        'provider_name': provider_name.strip(),
        'trusted': True,
    }


def _load_config_aliases():
    """Load reviewed team aliases ONLY from trusted built-in and repository config registries."""
    global _CONFIG_ALIAS_CACHE
    if _CONFIG_ALIAS_CACHE is not None:
        return _CONFIG_ALIAS_CACHE
    entries = []
    for raw in _BUILTIN_REVIEWED_ALIASES:
        norm = _normalize_trusted_alias_rule(raw)
        if norm is not None:
            entries.append(norm)
    configs_dir = Path(__file__).resolve().parents[1] / 'configs'
    market_aliases_path = configs_dir / 'market-team-alias-reviews.json'
    if market_aliases_path.is_file():
        try:
            reviews = json.loads(market_aliases_path.read_text(encoding='utf-8'))
            for rev in reviews if isinstance(reviews, list) else []:
                if not isinstance(rev, dict):
                    continue
                for team in rev.get('teams') or []:
                    if not isinstance(team, dict):
                        continue
                    norm = _normalize_trusted_alias_rule({
                        'version': rev.get('version'),
                        'provider': rev.get('provider') or 'the-odds-api',
                        'cohort': rev.get('cohort'),
                        'reviewed_at': rev.get('reviewed_at'),
                        'espn_id': team.get('espn_id'),
                        'espn_name': team.get('espn_name'),
                        'provider_name': team.get('provider_name'),
                    })
                    if norm is not None:
                        entries.append(norm)
        except (OSError, ValueError, TypeError):
            pass
    infer_aliases_path = configs_dir / 'infer-nations-alias-reviews.json'
    if infer_aliases_path.is_file():
        try:
            reviews = json.loads(infer_aliases_path.read_text(encoding='utf-8'))
            for rev in reviews if isinstance(reviews, list) else []:
                if not isinstance(rev, dict):
                    continue
                norm = _normalize_trusted_alias_rule({
                    'version': rev.get('version'),
                    'provider': rev.get('provider') or 'infersports',
                    'cohort': rev.get('cohort') or 'uefa.nations',
                    'reviewed_at': rev.get('reviewed_at'),
                    'espn_id': rev.get('espn_id'),
                    'espn_name': rev.get('espn_name'),
                    'provider_name': rev.get('provider_name'),
                })
                if norm is not None:
                    entries.append(norm)
        except (OSError, ValueError, TypeError):
            pass
    _CONFIG_ALIAS_CACHE = tuple(entries)
    return _CONFIG_ALIAS_CACHE


def _inline_alias_review_timestamps(container):
    """Extract reviewed_at timestamps from attached audit metadata solely for cutoff-violation checks."""
    stamps = []
    if not isinstance(container, dict):
        return stamps
    raw_reviews = []
    if isinstance(container.get('identity_alias_review'), dict):
        raw_reviews.append(container['identity_alias_review'])
    if isinstance(container.get('identity_alias_reviews'), list):
        raw_reviews.extend(r for r in container['identity_alias_reviews'] if isinstance(r, dict))
    for rev in raw_reviews:
        if 'reviewed_at' in rev:
            stamps.append(rev.get('reviewed_at'))
        if isinstance(rev.get('used_reviews'), list):
            for sub in rev['used_reviews']:
                if isinstance(sub, dict) and 'reviewed_at' in sub:
                    stamps.append(sub.get('reviewed_at'))
    return stamps


def _is_espn_id_token(value):
    return isinstance(value, str) and value.strip().casefold().startswith('espn:')


def _strip_espn_prefix(value):
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if raw.casefold().startswith('espn:'):
        return raw.split(':', 1)[1].strip() or None
    return raw or None


def _base_competition_code(fixture):
    comp = fixture.get('competition') or fixture.get('cohort')
    if not isinstance(comp, str) or not comp.strip():
        return None
    return comp.strip().split(':', 1)[0].casefold()


def _extract_nations_grade(fixture):
    cohort = fixture.get('cohort')
    if isinstance(cohort, str) and cohort.casefold().startswith('uefa.nations:'):
        parts = cohort.split(':')
        if len(parts) >= 2 and parts[1].strip().upper() in ('A', 'B', 'C', 'D'):
            return parts[1].strip().upper()
    return None


def _resolve_espn_board_sides(board, fixture):
    match_id = fixture.get('match_id')
    if not isinstance(board, dict) or not isinstance(match_id, str):
        return {}
    ev_id = _strip_espn_prefix(match_id)
    if not ev_id:
        return {}
    events = [event for event in board.get('events') or []
              if isinstance(event, dict) and str(event.get('id', '')).strip() == ev_id]
    if len(events) != 1:
        return {}
    event = events[0]
    try:
        if abs(aware(event.get('date')) - aware(fixture.get('kickoff_at'))) > KICKOFF_TIME_TOLERANCE:
            return {}
    except (TypeError, ValueError):
        return {}
    comps = event.get('competitions') or []
    if not comps or not isinstance(comps[0], dict):
        return {}
    sides = {}
    for comp in comps[0].get('competitors') or []:
        if not isinstance(comp, dict):
            continue
        ha = comp.get('homeAway')
        team = comp.get('team') or {}
        if ha in ('home', 'away') and isinstance(team, dict):
            if ha in sides:
                return {}
            tid = str(team.get('id') or '').strip()
            tname = team.get('displayName') or team.get('name')
            if tid and isinstance(tname, str) and tname.strip():
                sides[ha] = {'id': tid, 'name': tname.strip()}
    return sides if set(sides) == {'home', 'away'} else {}


def _team_id(value, namespace, *, explicit=False):
    if type(value) is int and explicit:
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        return None
    label, sep, token = value.strip().partition(':')
    if sep and (explicit or label.casefold() in ('espn', namespace)):
        return (label.casefold(), token.strip()) if token.strip() else None
    if explicit:
        return namespace, label
    return None


def resolve_fixture_team_identities(fixture, *, identity_board=None, provider=None):
    """Check all directional name and same-namespace ID claims before selecting a display name."""
    board_sides = _resolve_espn_board_sides(identity_board, fixture)
    namespace = str(fixture.get('match_id') or '').partition(':')[0].casefold() or 'espn'
    competition, cutoff = _base_competition_code(fixture), fixture.get('cutoff_at')
    resolved = {}
    for side in ('home', 'away'):
        names = []
        ids = {}
        id_conflict = False
        for key in (side, f'{side}_name', f'{side}_team', f'{side}_id', f'{side}_team_id'):
            value = fixture.get(key)
            explicit = key.endswith('_id')
            identity = _team_id(value, namespace, explicit=explicit)
            if identity is not None:
                ns, claimed = identity
                id_conflict |= ids.setdefault(ns, claimed) != claimed
            elif not explicit and isinstance(value, str) and value.strip():
                names.append(value.strip())
        board_team = board_sides.get(side) or {}
        board_id = board_team.get('id')
        board_conflict = board_id is not None and ids.setdefault('espn', board_id) != board_id
        if board_team:
            names.append(board_team['name'])
        name = names[0] if names else None
        target = {'id': ids.get('espn'), 'name': name}
        alias_scope = {'competition': competition, 'provider': provider, 'cutoff': cutoff}
        name_conflict = any(
            not team_identity_matches(target, other, **alias_scope)
            for other in names[1:]
        )
        resolved[side] = dict(target, ids=ids, identity_conflict=id_conflict or name_conflict,
                              board_id_conflict=board_conflict)
    return resolved


def resolve_reviewed_team_alias(
    target_team,
    raw_name,
    *,
    competition=None,
    provider=None,
    cutoff=None,
    rules=None,
):
    """Resolve a trusted repository reviewed-alias match (same-cohort first, then controlled club reuse).

    Returns a copy of the matched trusted rule with ``cross_competition_reused`` bool
    (preserving the rule's original ``version``, ``cohort``, and ``reviewed_at``), or None.

    Controlled cross-competition club reuse is fail-closed and requires ALL of:
      1. ``cutoff >= max(rule.reviewed_at, CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT)``;
      2. Same provider in ``CLUB_CROSS_COMPETITION_ALLOWED_PROVIDERS`` (``the-odds-api`` only);
      3. Both source ``rule.cohort`` and target ``competition`` are club competitions;
      4. Target team carries a non-empty exact ``espn_id`` matching ``rule.espn_id``;
      5. If target team carries a display name, it equals ``rule.espn_name`` (case/strip-insensitive),
         and ``raw_name`` equals ``rule.provider_name`` or ``rule.espn_name`` (case/strip-insensitive);
      6. Zero conflicting mappings for that ``espn_id`` or ambiguous ``raw_name`` under the provider.
    """
    if not isinstance(raw_name, str) or not raw_name.strip() or not isinstance(target_team, dict):
        return None
    comp_norm = competition.strip().split(':', 1)[0].casefold() if isinstance(competition, str) and competition.strip() else None
    if not comp_norm or cutoff is None:
        return None
    try:
        cutoff_dt = aware(cutoff) if isinstance(cutoff, str) else cutoff
    except (TypeError, ValueError):
        return None
    if cutoff_dt is None or getattr(cutoff_dt, 'tzinfo', None) is None:
        return None

    raw_norm = raw_name.strip().casefold()
    raw_t_name = target_team.get('name')
    if not (isinstance(raw_t_name, str) and raw_t_name.strip()):
        raw_t_name = target_team.get('displayName')
    t_name = raw_t_name.strip() if isinstance(raw_t_name, str) and raw_t_name.strip() and not _is_espn_id_token(raw_t_name) else None
    t_id = _strip_espn_prefix(str(target_team.get('id'))) if target_team.get('id') is not None else None
    prov_norm_req = provider.strip().casefold() if isinstance(provider, str) and provider.strip() else None
    rule_pool = _load_config_aliases() if rules is None else rules

    # Pass 1: Strict same-cohort match (unchanged historical semantics).
    for rule in rule_pool:
        if not isinstance(rule, dict) or rule.get('trusted') is not True:
            continue
        r_espn_name = rule.get('espn_name')
        r_prov_name = rule.get('provider_name')
        r_cohort = rule.get('cohort')
        r_at = rule.get('reviewed_at')
        r_id = str(rule.get('espn_id', '')).strip()
        r_providers = rule.get('provider') or ()
        if not (isinstance(r_espn_name, str) and isinstance(r_prov_name, str)
                and isinstance(r_cohort, str) and r_cohort.strip() and r_id and r_at):
            continue
        if r_cohort.strip().split(':', 1)[0].casefold() != comp_norm:
            continue
        if prov_norm_req and prov_norm_req not in r_providers:
            continue
        try:
            if aware(r_at) > cutoff_dt:
                continue
        except (TypeError, ValueError):
            continue
        espn_norm = r_espn_name.strip().casefold()
        prov_norm = r_prov_name.strip().casefold()
        if t_id:
            if r_id != t_id:
                continue
            if t_name and t_name.casefold() not in (espn_norm, prov_norm):
                continue
            if raw_norm in (prov_norm, espn_norm):
                return dict(rule, cross_competition_reused=False)
        elif t_name:
            t_norm = t_name.casefold()
            if (t_norm == espn_norm and raw_norm == prov_norm) or (t_norm == prov_norm and raw_norm == espn_norm):
                return dict(rule, cross_competition_reused=False)

    # Pass 2: Controlled cross-competition club reuse (fail-closed on all 7 constraints).
    effective_at = aware(CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT)
    if cutoff_dt < effective_at:
        return None
    if prov_norm_req not in CLUB_CROSS_COMPETITION_ALLOWED_PROVIDERS:
        return None
    if not is_club_competition(comp_norm):
        return None
    if not t_id:
        return None

    effective_club_rules = []
    for rule in rule_pool:
        if not isinstance(rule, dict) or rule.get('trusted') is not True:
            continue
        r_espn_name = rule.get('espn_name')
        r_prov_name = rule.get('provider_name')
        r_cohort = rule.get('cohort')
        r_at = rule.get('reviewed_at')
        r_id = str(rule.get('espn_id', '')).strip()
        r_providers = rule.get('provider') or ()
        if not (isinstance(r_espn_name, str) and isinstance(r_prov_name, str)
                and isinstance(r_cohort, str) and r_cohort.strip() and r_id and r_at):
            continue
        if prov_norm_req not in r_providers:
            continue
        if not is_club_competition(r_cohort):
            continue
        try:
            r_at_dt = aware(r_at)
        except (TypeError, ValueError):
            continue
        if r_at_dt > cutoff_dt:
            continue
        effective_club_rules.append((r_at_dt, rule))

    id_rules = [(dt, r) for dt, r in effective_club_rules if str(r['espn_id']).strip() == t_id]
    if not id_rules:
        return None

    # Reject any conflicting provider_name or espn_name for the same espn_id under this provider.
    distinct_prov_names = {r['provider_name'].strip().casefold() for _, r in id_rules}
    distinct_espn_names = {r['espn_name'].strip().casefold() for _, r in id_rules}
    if len(distinct_prov_names) > 1 or len(distinct_espn_names) > 1:
        return None

    # Reject if another distinct club espn_id under the same provider also claims raw_name.
    claiming_ids = {
        str(r['espn_id']).strip()
        for _, r in effective_club_rules
        if raw_norm in (r['provider_name'].strip().casefold(), r['espn_name'].strip().casefold())
    }
    if len(claiming_ids) > 1:
        return None

    matched = []
    for r_at_dt, r in id_rules:
        espn_norm = r['espn_name'].strip().casefold()
        prov_norm = r['provider_name'].strip().casefold()
        if t_name is not None and t_name.casefold() != espn_norm:
            continue
        if raw_norm not in (prov_norm, espn_norm):
            continue
        matched.append((r_at_dt, r['cohort'].strip().casefold(), r['version'].strip(), r))
    if not matched:
        return None

    matched.sort(key=lambda item: (item[0], item[1], item[2]))
    chosen = matched[0][3]
    return dict(chosen, cross_competition_reused=True)


def cross_competition_alias_sides_conflict(home_rule, away_rule, raw_home, raw_away):
    """Reject a match when cross-competition alias reuse produces colliding team names on both sides."""
    h_cross = isinstance(home_rule, dict) and bool(home_rule.get('cross_competition_reused'))
    a_cross = isinstance(away_rule, dict) and bool(away_rule.get('cross_competition_reused'))
    if not (h_cross or a_cross):
        return False
    if isinstance(raw_home, str) and isinstance(raw_away, str):
        if raw_home.strip().casefold() == raw_away.strip().casefold():
            return True
    if h_cross and a_cross:
        h_prov = str(home_rule.get('provider_name') or '').strip().casefold()
        a_prov = str(away_rule.get('provider_name') or '').strip().casefold()
        if h_prov and h_prov == a_prov:
            return True
        if str(home_rule.get('espn_id') or '').strip() == str(away_rule.get('espn_id') or '').strip():
            return True
    return False


def _alias_audit_entry(side, rule):
    """Build a compact audit record preserving the matched rule's true version, cohort, and reviewed_at."""
    return {
        'side': side,
        'version': rule['version'],
        'cohort': rule['cohort'],
        'reviewed_at': rule['reviewed_at'],
        'espn_id': rule['espn_id'],
        'espn_name': rule['espn_name'],
        'provider_name': rule['provider_name'],
        'cross_competition_reused': bool(rule.get('cross_competition_reused')),
    }


def team_identity_matches(target_team, raw_name, *, competition=None, provider=None, cutoff=None):
    """Verify exact or trusted repository reviewed-alias team match (never fuzzy/untrusted inline).

    Reviewed aliases MUST come from the trusted repository registry (_load_config_aliases),
    carry valid review metadata (version, cohort, provider, espn_id, timezone-aware reviewed_at),
    match the fixture competition and provider (or pass controlled club cross-competition reuse),
    and have reviewed_at <= cutoff.
    """
    if not isinstance(raw_name, str) or not raw_name.strip() or not isinstance(target_team, dict):
        return False
    raw_norm = raw_name.strip().casefold()
    t_name = target_team.get('name')
    if isinstance(t_name, str) and t_name.strip() and not _is_espn_id_token(t_name):
        if t_name.strip().casefold() == raw_norm:
            return True
    return resolve_reviewed_team_alias(
        target_team, raw_name, competition=competition, provider=provider, cutoff=cutoff,
    ) is not None


def _stage_conflict(fixture_stage, raw_stage):
    if not isinstance(fixture_stage, str) or not isinstance(raw_stage, str):
        return False
    f_norm = fixture_stage.strip().casefold()
    r_norm = raw_stage.strip().casefold()
    if not f_norm or not r_norm or f_norm == r_norm:
        return False
    f_non_reg = any(tok in f_norm for tok in _NON_REGULAR_STAGE_TOKENS)
    r_non_reg = any(tok in r_norm for tok in _NON_REGULAR_STAGE_TOKENS)
    if f_non_reg != r_non_reg:
        return True
    f_canon = f_norm.replace('_', '-')
    r_canon = r_norm.replace('_', '-')
    if f_canon in ('regular', 'regular-season', 'league-phase') and r_canon in ('regular', 'regular-season', 'league-phase'):
        return False
    return f_canon != r_canon


def _group_conflict(expected, result):
    for key in ('group', 'group_id', 'competition_group'):
        left, right = expected.get(key), result.get(key)
        if left is not None and right is not None and str(left).strip().casefold() != str(right).strip().casefold():
            return True
    left, right = _extract_nations_grade(expected), _extract_nations_grade(result)
    return left is not None and right is not None and left != right


def check_result_fixture_identity(result_entry, expected_fixture, *, kickoff_tolerance=KICKOFF_TIME_TOLERANCE):
    """Verify a match result refers to the same fixture (match_id, directional teams, competition, stage, kickoff)."""
    reasons = []
    if not isinstance(expected_fixture, dict) or not isinstance(result_entry, dict):
        return reasons
    exp_mid = expected_fixture.get('match_id')
    res_mid = result_entry.get('match_id')
    if exp_mid and res_mid and exp_mid != res_mid:
        reasons.append('RESULT_MATCH_ID_MISMATCH')
    exp_comp = _base_competition_code(expected_fixture)
    res_comp = _base_competition_code(result_entry)
    if exp_comp and res_comp and exp_comp != res_comp:
        reasons.append('RESULT_COMPETITION_MISMATCH')
    if _stage_conflict(expected_fixture.get('stage'), result_entry.get('stage')):
        reasons.append('RESULT_STAGE_MISMATCH')
    if _group_conflict(expected_fixture, result_entry):
        reasons.append('RESULT_GROUP_MISMATCH')
    exp_ko = expected_fixture.get('kickoff_at')
    res_ko = result_entry.get('kickoff_at')
    if exp_ko and res_ko:
        try:
            if abs(aware(res_ko) - aware(exp_ko)) > kickoff_tolerance:
                reasons.append('RESULT_KICKOFF_MISMATCH')
        except (TypeError, ValueError):
            reasons.append('RESULT_KICKOFF_INVALID')
    exp_teams = resolve_fixture_team_identities(expected_fixture)
    res_teams = resolve_fixture_team_identities(result_entry)
    if any(team['identity_conflict'] for team in exp_teams.values()):
        reasons.append('RESULT_FIXTURE_TEAM_IDENTITY_CONFLICT')
    if any(team['identity_conflict'] for team in res_teams.values()):
        reasons.append('RESULT_INTERNAL_IDENTITY_CONFLICT')
    if any(exp_teams[side]['ids'][ns] != res_teams[side]['ids'][ns]
           for side in ('home', 'away') for ns in exp_teams[side]['ids'].keys() & res_teams[side]['ids'].keys()):
        reasons.append('RESULT_TEAM_ID_MISMATCH')
    compare = {'competition': exp_comp, 'cutoff': expected_fixture.get('cutoff_at')}
    mismatched = any(exp_teams[side]['name'] and res_teams[side]['name']
                     and not team_identity_matches(exp_teams[side], res_teams[side]['name'], **compare)
                     for side in ('home', 'away'))
    if mismatched:
        swapped = (team_identity_matches(exp_teams['home'], res_teams['away']['name'], **compare)
                   and team_identity_matches(exp_teams['away'], res_teams['home']['name'], **compare))
        reasons.append('RESULT_TEAMS_SWAPPED' if swapped else 'RESULT_TEAM_MISMATCH')
    return reasons


def aware(value):
    if not isinstance(value, str):
        raise ValueError('explicit timestamp required')
    d = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if d.tzinfo is None:
        raise ValueError('timezone required')
    return d


CAPTURE_CLOCK_FIELDS = ('captured_at', 'query_time', 'requested_at', 'request_started_at')


def capture_receipt_fields(metadata):
    """Keep the original source identity and clocks for a single fetch of these bytes."""
    return {key: metadata[key] for key in ('sha256', 'url', *CAPTURE_CLOCK_FIELDS) if key in metadata}


def retained_capture_time(evidence, *, cutoff, expected=None):
    """Read the response receipt's own clock and check it against the consuming observation."""
    if not isinstance(evidence, dict):
        raise ValueError('retained capture receipt required')
    clocks = {aware(evidence[key]) for key in ('captured_at', 'query_time') if key in evidence}
    if 'capture_receipt' in evidence:
        original = evidence['capture_receipt']
        checksum = evidence.get('sha256', evidence.get('source_sha256'))
        url = evidence.get('url', evidence.get('source_url'))
        if (not isinstance(original, dict) or 'capture_receipt' in original or not checksum or not url
                or original.get('sha256') != checksum or original.get('url') != url
                or has_proxy_time_metadata(original)):
            raise ValueError('capture receipt does not identify the retained source')
        clocks.add(retained_capture_time(original, cutoff=cutoff, expected=expected))
    if len(clocks) != 1:
        raise ValueError('missing or conflicting retained capture time')
    captured = clocks.pop()
    if captured > cutoff or (expected is not None and captured != expected):
        raise ValueError('retained capture time differs from the observation or exceeds its cutoff')
    for key in ('requested_at', 'request_started_at'):
        if evidence.get(key) is not None and aware(evidence[key]) > captured:
            raise ValueError('retained request starts after capture')
    return captured


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True,
            separators=(',', ':'), allow_nan=False,
        ).encode('utf-8')
    ).hexdigest()


def public_url(value):
    u = urlparse(value)
    if (u.scheme != 'https' or not u.hostname or u.username or u.password
            or u.fragment or any(k.lower() in SENSITIVE for k, _ in parse_qsl(u.query))):
        raise ValueError('public credential-free HTTPS source required')


def number(value, *, integer=False):
    if (type(value) not in (int, float) or not math.isfinite(value) or value < 0
            or (integer and type(value) is not int)):
        raise ValueError('finite nonnegative football value required')


def safe_content(value, *, allow_business_key=False):
    if isinstance(value, dict):
        sensitive = SENSITIVE - {'key'} if allow_business_key else SENSITIVE
        if any(k.lower() in sensitive for k in value):
            raise ValueError('credential fields prohibited')
        for item in value.values():
            safe_content(item, allow_business_key=allow_business_key)
    elif isinstance(value, list):
        for item in value:
            safe_content(item, allow_business_key=allow_business_key)
    elif isinstance(value, str) and any(
        s in value.lower() for s in ('bearer ', 'api_key=', 'apikey=', 'access_token=')
    ):
        raise ValueError('credential-bearing text prohibited')


def normalize_host(value):
    """Normalize a URL or hostname (lowercase, strip whitespace and FQDN trailing dots)."""
    if not isinstance(value, str) or not value.strip():
        return ''
    raw = value.strip()
    try:
        parsed = urlparse(raw)
        host = parsed.hostname if parsed.scheme else raw.split('/', 1)[0].split(':', 1)[0]
    except ValueError:
        return ''
    return (host or '').strip().rstrip('.').casefold()


def is_espn_host(value):
    """Return True if value resolves to espn.com, espncdn.com, or any subdomain variant."""
    host = normalize_host(value)
    if not host:
        return False
    return any(host == dom or host.endswith('.' + dom) for dom in ESPN_FORBIDDEN_DOMAINS)


def is_certified_quote_host(value):
    """Positive allowlist check for certified upstream bookmaker quote source hosts."""
    host = normalize_host(value)
    if not host or is_espn_host(host):
        return False
    return host in CERTIFIED_QUOTE_SOURCE_HOSTS


def canonical_bookmaker(name):
    if isinstance(name, str):
        return BOOKMAKER_ALIASES.get(name.strip().casefold(), name)
    return name


def _scan_time_metadata(obj, reasons, *, skip_keys=()):
    """Recursively detect any proxy/inferred time flags or non-certified *time_basis* fields."""
    if isinstance(obj, dict):
        for key, val in obj.items():
            low_key = str(key).strip().casefold()
            if low_key in skip_keys:
                continue
            if any(tok in low_key for tok in ('time_basis', 'timestamp_basis', 'quote_time_source', 'price_time_source')):
                if not isinstance(val, str) or val.strip().casefold() not in CERTIFIED_QUOTE_TIME_BASES:
                    reasons.append('PROXY_OR_UNVERIFIED_QUOTE_TIME_BASIS')
            if ('inferred' in low_key or 'proxy' in low_key) and (
                val is True or (isinstance(val, str) and any(m in val.casefold() for m in PROXY_QUOTE_TIME_MARKERS))
            ):
                reasons.append('QUOTE_TIME_INFERRED_FROM_CAPTURE')
            if low_key == 'quote_time_verified' and val is False:
                reasons.append('PROXY_OR_UNVERIFIED_QUOTE_TIME_BASIS')
            if isinstance(val, (dict, list)):
                _scan_time_metadata(val, reasons, skip_keys=skip_keys)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                _scan_time_metadata(item, reasons, skip_keys=skip_keys)


def has_proxy_time_metadata(obj):
    """Return True if obj contains any proxy/inferred/non-certified quote time metadata."""
    reasons = []
    _scan_time_metadata(obj, reasons, skip_keys=('quote_source_evidence', 'source_evidence', 'evidence'))
    return bool(reasons)


def _retained_quote_response(evidence, checksum):
    """Verify the original UTF-8 response bytes, or a canonical inline JSON object."""
    if not isinstance(evidence, dict):
        raise ValueError('missing retained quote source')
    if 'sha256' in evidence and evidence['sha256'] != checksum:
        raise ValueError('conflicting source checksums')
    if 'payload' in evidence:
        payload = evidence['payload']
        raw = (payload.encode('utf-8') if isinstance(payload, str) else json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False,
        ).encode('utf-8'))
    else:
        path = Path(evidence['file'])
        if not path.is_file():
            raise ValueError('quote evidence must be a retained file')
        raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != checksum:
        raise ValueError('raw quote source checksum mismatch')
    response = json.loads(raw)
    safe_content(response, allow_business_key=True)
    return response


def _infer_event_identity_key(cand):
    home = (_extract_team_name(cand.get('home_team')) or '').casefold()
    away = (_extract_team_name(cand.get('away_team')) or '').casefold()
    league = cand.get('league')
    lid = league.get('id') if isinstance(league, dict) else None
    lname = league.get('name') if isinstance(league, dict) else None
    ko_raw = cand.get('scheduled_at')
    try:
        ko_norm = aware(ko_raw).astimezone(timezone.utc).isoformat() if ko_raw is not None else ''
    except (TypeError, ValueError):
        ko_norm = repr(ko_raw)
    stage_raw = cand.get('stage') or cand.get('phase')
    stage_norm = stage_raw.strip().casefold() if isinstance(stage_raw, str) and stage_raw.strip() else ''
    return (home, away, lid, lname, ko_norm, stage_norm)


def _infer_quote_rows(response, event_id):
    if not isinstance(response, dict):
        return
    if isinstance(response.get('data'), list):
        matched = [
            entry for entry in response['data']
            if isinstance(entry, dict) and entry.get('event_id') == event_id
        ]
        if len(matched) > 1:
            id_keys = {
                _infer_event_identity_key(e)
                for e in matched
                if any(k in e for k in ('home_team', 'away_team', 'scheduled_at', 'league'))
            }
            if len(id_keys) > 1:
                return
        for entry in matched:
            yield from _infer_quote_rows(entry.get('odds'), event_id)
    elif response.get('event_id') == event_id and response.get('stale') is False:
        for row in response.get('odds', []):
            if (isinstance(row, dict) and row.get('period') == 'full_time'
                    and row.get('format') == 'decimal' and row.get('status') == 'open'):
                market = row.get('market_type')
                yield (row, row.get('bookmaker'), '1x2' if market == 'h2h' else market,
                       row.get('line'), row.get('prices'), row.get('as_of'))


def _odds_api_event_identity_key(event):
    home = (_extract_team_name(event.get('home_team')) or '').casefold()
    away = (_extract_team_name(event.get('away_team')) or '').casefold()
    sk_raw = event.get('sport_key')
    sk = sk_raw.strip().casefold() if isinstance(sk_raw, str) and sk_raw.strip() else ''
    ko_raw = event.get('commence_time')
    try:
        ko_norm = aware(ko_raw).astimezone(timezone.utc).isoformat() if ko_raw is not None else ''
    except (TypeError, ValueError):
        ko_norm = repr(ko_raw)
    stage_raw = event.get('stage') or event.get('phase')
    stage = stage_raw.strip().casefold() if isinstance(stage_raw, str) and stage_raw.strip() else ''
    return (home, away, sk, ko_norm, stage)


def _find_odds_api_events(response, event_id):
    events = response if isinstance(response, list) else ([response] if isinstance(response, dict) else [])
    return [e for e in events if isinstance(e, dict) and e.get('id') == event_id]


def _odds_api_event_quote_rows(event):
    if not isinstance(event, dict):
        return
    for book in event.get('bookmakers', []):
        for row in book.get('markets', []):
            market = row.get('key')
            sides = {
                'h2h': {event.get('home_team'): 'home', 'Draw': 'draw', event.get('away_team'): 'away'},
                'totals': {'Over': 'over', 'Under': 'under'},
                'spreads': {event.get('home_team'): 'home', event.get('away_team'): 'away'},
            }.get(market)
            outcomes = row.get('outcomes', [])
            if not sides or None in sides or len(outcomes) != len(sides) or {o.get('name') for o in outcomes} != set(sides):
                continue
            prices = {sides[o['name']]: o.get('price') for o in outcomes}
            market = {'h2h': '1x2', 'spreads': 'asian_handicap'}.get(market, market)
            points = {o.get('point') for o in outcomes}
            line = next(iter(points)) if market == 'totals' and len(points) == 1 else None
            if market == 'asian_handicap':
                by_side = {sides[o['name']]: o.get('point') for o in outcomes}
                if type(by_side['home']) in (int, float) and by_side['away'] == -by_side['home']:
                    line = by_side['home']
            yield row, book.get('key'), market, line, prices, row.get('last_update')


def _odds_api_quote_rows(response, event_id):
    matched = _find_odds_api_events(response, event_id)
    if not matched:
        return
    # Refuse duplicate objects with the same event ID; identity and prices must come from one unambiguous event.
    if len(matched) > 1:
        if len({_odds_api_event_identity_key(e) for e in matched}) > 1:
            return
        # Even if identities match, require a single unambiguous event object rather than splitting across copies.
        return
    yield from _odds_api_event_quote_rows(matched[0])


def _find_odds_api_event(response, event_id):
    matched = _find_odds_api_events(response, event_id)
    if len(matched) == 1:
        return matched[0]
    return None


def _api_football_event_id(raw_id):
    if isinstance(raw_id, bool):
        return None
    if isinstance(raw_id, int):
        return str(raw_id) if raw_id > 0 else None
    if isinstance(raw_id, str):
        text = raw_id.strip()
        if text and text.isdigit() and int(text) > 0:
            return str(int(text))
    return None


def _parse_positive_decimal_odd(raw_odd):
    if isinstance(raw_odd, bool):
        return None
    try:
        value = float(raw_odd)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 1.0:
        return None
    return value


def _api_football_has_errors(response):
    if not isinstance(response, dict):
        return True
    errors = response.get('errors')
    if errors in (None, [], {}):
        return False
    return True


def _normalize_api_football_round_stage(round_name):
    if not isinstance(round_name, str) or not round_name.strip():
        return None, None
    cleaned = round_name.strip()
    lowered = cleaned.casefold()
    if any(tok in lowered for tok in _NON_REGULAR_STAGE_TOKENS):
        return cleaned, None
    if _API_FOOTBALL_REGULAR_ROUND.fullmatch(cleaned):
        return 'regular-season', None
    if _API_FOOTBALL_LEAGUE_STAGE_ROUND.fullmatch(cleaned):
        return 'league-phase', None
    nations = _API_FOOTBALL_NATIONS_ROUND.fullmatch(cleaned)
    if nations:
        return 'league-phase', nations.group(1).upper()
    return cleaned, None


def _api_football_fixture_identity_key(entry):
    teams = entry.get('teams') if isinstance(entry.get('teams'), dict) else {}
    home = (_extract_team_name(teams.get('home')) or '').casefold()
    away = (_extract_team_name(teams.get('away')) or '').casefold()
    league = entry.get('league') if isinstance(entry.get('league'), dict) else {}
    lid = league.get('id') if type(league.get('id')) is int else None
    round_raw = league.get('round')
    round_norm = round_raw.strip().casefold() if isinstance(round_raw, str) and round_raw.strip() else ''
    fx = entry.get('fixture') if isinstance(entry.get('fixture'), dict) else {}
    ko_raw = fx.get('date')
    try:
        ko_norm = aware(ko_raw).astimezone(timezone.utc).isoformat() if ko_raw is not None else ''
    except (TypeError, ValueError):
        ko_norm = repr(ko_raw)
    return (home, away, lid, ko_norm, round_norm)


def _find_api_football_odds_entries(response, event_id):
    target_id = _api_football_event_id(event_id)
    if target_id is None or _api_football_has_errors(response):
        return []
    if response.get('get') not in (None, 'odds'):
        return []
    entries = response.get('response')
    if not isinstance(entries, list):
        return []
    matched = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get('fixture'), dict):
            continue
        if _api_football_event_id(entry['fixture'].get('id')) == target_id and isinstance(entry.get('bookmakers'), list):
            matched.append(entry)
    return matched


def _find_api_football_fixture_entries(extra_responses, event_id):
    target_id = _api_football_event_id(event_id)
    if target_id is None:
        return []
    matched = []
    for extra in extra_responses:
        if _api_football_has_errors(extra):
            continue
        if extra.get('get') not in (None, 'fixtures'):
            continue
        entries = extra.get('response')
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if (isinstance(entry, dict) and isinstance(entry.get('fixture'), dict)
                    and isinstance(entry.get('teams'), dict)
                    and _api_football_event_id(entry['fixture'].get('id')) == target_id):
                matched.append(entry)
    return matched


def _api_football_entry_quote_rows(entry):
    if not isinstance(entry, dict) or has_proxy_time_metadata(entry):
        return
    stamp = entry.get('update')
    if not isinstance(stamp, str) or not stamp.strip():
        return
    bookmakers = entry.get('bookmakers')
    if not isinstance(bookmakers, list):
        return
    book_counts = Counter()
    for book in bookmakers:
        if isinstance(book, dict) and isinstance(book.get('name'), str) and book['name'].strip():
            book_counts[canonical_bookmaker(book['name']).strip().casefold()] += 1
    for book in bookmakers:
        if not isinstance(book, dict) or has_proxy_time_metadata(book):
            continue
        book_name = book.get('name')
        if not isinstance(book_name, str) or not book_name.strip():
            continue
        if book_counts[canonical_bookmaker(book_name).strip().casefold()] != 1:
            continue
        bets = book.get('bets')
        if not isinstance(bets, list):
            continue
        h2h_bets = [
            b for b in bets
            if isinstance(b, dict) and b.get('id') == 1
            and isinstance(b.get('name'), str) and b['name'].strip().casefold() == 'match winner'
        ]
        if len(h2h_bets) == 1:
            bet = h2h_bets[0]
            values = bet.get('values')
            if isinstance(values, list) and len(values) == 3 and not has_proxy_time_metadata(bet):
                parsed = {}
                for item in values:
                    if not isinstance(item, dict):
                        parsed = {}
                        break
                    side = {'Home': 'home', 'Draw': 'draw', 'Away': 'away'}.get(item.get('value'))
                    odd = _parse_positive_decimal_odd(item.get('odd'))
                    if side is None or odd is None or side in parsed:
                        parsed = {}
                        break
                    parsed[side] = odd
                if set(parsed) == {'home', 'draw', 'away'}:
                    yield (bet, book_name, '1x2', None, parsed, stamp)

        totals_bets = [
            b for b in bets
            if isinstance(b, dict) and b.get('id') == 5
            and isinstance(b.get('name'), str) and b['name'].strip().casefold() == 'goals over/under'
        ]
        if len(totals_bets) == 1:
            bet = totals_bets[0]
            values = bet.get('values')
            if isinstance(values, list) and not has_proxy_time_metadata(bet):
                by_line = {}
                conflicted_lines = set()
                for item in values:
                    if not isinstance(item, dict) or not isinstance(item.get('value'), str):
                        continue
                    match = _API_FOOTBALL_TOTAL_LABEL.fullmatch(item['value'].strip())
                    if not match:
                        continue
                    side = match.group(1).lower()
                    line = float(match.group(2))
                    odd = _parse_positive_decimal_odd(item.get('odd'))
                    if odd is None:
                        conflicted_lines.add(line)
                        continue
                    slot = by_line.setdefault(line, {})
                    if side in slot:
                        conflicted_lines.add(line)
                        continue
                    slot[side] = odd
                for line in sorted(by_line):
                    if line in conflicted_lines:
                        continue
                    prices = by_line[line]
                    if set(prices) == {'over', 'under'}:
                        yield (bet, book_name, 'totals', line, prices, stamp)


def _api_football_quote_rows(response, event_id):
    matched = _find_api_football_odds_entries(response, event_id)
    if len(matched) != 1:
        return
    yield from _api_football_entry_quote_rows(matched[0])


def _find_infer_events(response, event_id, extra_responses=()):
    candidates = []
    if isinstance(response, dict):
        if isinstance(response.get('event'), dict) and response['event'].get('id', event_id) == event_id:
            candidates.append(response['event'])
        if response.get('id') == event_id or (response.get('event_id') == event_id and ('home_team' in response or 'away_team' in response)):
            candidates.append(response)
        if isinstance(response.get('data'), list):
            for entry in response['data']:
                if isinstance(entry, dict) and (entry.get('id') == event_id or entry.get('event_id') == event_id):
                    candidates.append(entry)
    for extra in extra_responses:
        if not isinstance(extra, dict):
            continue
        if isinstance(extra.get('data'), list):
            for entry in extra['data']:
                if isinstance(entry, dict) and (entry.get('id') == event_id or entry.get('event_id') == event_id):
                    candidates.append(entry)
        elif extra.get('id') == event_id or extra.get('event_id') == event_id:
            candidates.append(extra)
    return candidates


def _find_infer_event(response, event_id, extra_responses=()):
    candidates = _find_infer_events(response, event_id, extra_responses=extra_responses)
    identity_cands = [
        cand for cand in candidates
        if 'home_team' in cand or 'away_team' in cand or 'scheduled_at' in cand or 'league' in cand
    ]
    if identity_cands:
        if len({_infer_event_identity_key(c) for c in identity_cands}) > 1:
            return None
        return identity_cands[0]
    return candidates[0] if candidates else None


def _extract_team_name(raw_team):
    if isinstance(raw_team, str) and raw_team.strip():
        return raw_team.strip()
    if isinstance(raw_team, dict):
        for k in ('name', 'displayName', 'shortName'):
            if isinstance(raw_team.get(k), str) and raw_team[k].strip():
                return raw_team[k].strip()
    return None


def _collect_auxiliary_evidence(fixture, item, retained, *, evidence_root=None):
    """Load only checksum-bound and pre-cutoff identity captures from the collection endpoints."""
    identity_board = None
    extra_events = []
    seen_ids = set()
    try:
        cutoff = aware(fixture.get('cutoff_at'))
    except (TypeError, ValueError):
        return None, []

    candidate_sources = []
    for container in (item, fixture):
        if not isinstance(container, dict):
            continue
        for key in ('identity_evidence', 'provider_event_evidence', 'event_evidence'):
            val = container.get(key)
            if isinstance(val, dict):
                candidate_sources.append((val.get('sha256'), val))
    for sha, val in (retained or {}).items():
        if isinstance(val, dict):
            candidate_sources.append((sha, val))

    for sha, entry in candidate_sources:
        if not isinstance(sha, str) or not re.fullmatch(r'[0-9a-f]{64}', sha):
            continue
        marker = id(entry)
        if marker in seen_ids:
            continue
        seen_ids.add(marker)
        try:
            url = entry['url']
            public_url(url)
            endpoint = urlparse(url)
            host = normalize_host(url)
            capture = aware(entry.get('captured_at') or entry.get('query_time'))
            if capture > cutoff or ('query_time' in entry and aware(entry['query_time']) != capture):
                continue
            comp = _base_competition_code(fixture)
            is_board = (host == 'site.api.espn.com' and comp is not None
                        and endpoint.path.rstrip('/') == f'/apis/site/v2/sports/soccer/{comp}/scoreboard')
            is_infer_event = (host == 'api.infersports.dev'
                              and bool(re.fullmatch(r'/v1/events(?:/evt_[A-Za-z0-9]+)?/?', endpoint.path)))
            is_api_football_fixture = (host == API_FOOTBALL_HOST
                                       and endpoint.path.rstrip('/') == '/fixtures')
            if not (is_board or is_infer_event or is_api_football_fixture):
                continue
            proof = entry
            if 'payload' not in proof:
                if evidence_root is None:
                    continue
                root = Path(evidence_root).resolve()
                rel = Path(proof['file'])
                path = (root / rel).resolve()
                if rel.is_absolute() or not path.is_relative_to(root):
                    continue
                proof = dict(proof, file=str(path))
            parsed = _retained_quote_response(proof, sha)
        except (OSError, ValueError, TypeError, KeyError):
            continue
        if not isinstance(parsed, dict):
            continue
        if is_board and _resolve_espn_board_sides(parsed, fixture) and identity_board is None:
            identity_board = parsed
        if is_infer_event or is_api_football_fixture:
            extra_events.append(parsed)
    return identity_board, extra_events


def verify_raw_event_binding(
    fixture,
    item,
    response,
    host,
    *,
    identity_board=None,
    extra_events=(),
    kickoff_tolerance=KICKOFF_TIME_TOLERANCE,
):
    """Strongly bind a retained raw provider event to the target fixture.

    Distinguishes:
      - MISMATCH: raw event positively contradicts target fixture (swapped teams, wrong
        teams/match, wrong competition/stage, kickoff outside tolerance, wrong event_id,
        or non-regulation-90 scope). Quotes with MISMATCH must be rejected from BOTH
        prediction use and formal KPI eligibility.
      - INCOMPLETE: raw event lacks positive identity fields (teams, competition, kickoff)
        or target fixture lacks identity/crosswalk. Cannot auto-certify formal KPI even
        when verified=True / identity_verified=True.
      - CONFIRMED: all positive event identity checks pass.
    """
    mismatch = []
    incomplete = []
    if not isinstance(fixture, dict) or not isinstance(item, dict):
        return {
            'status': 'MISMATCH',
            'reasons': ['INVALID_FIXTURE_OR_QUOTE'],
            'mismatch_reasons': ['INVALID_FIXTURE_OR_QUOTE'],
            'incomplete_reasons': [],
        }

    # 1. Regulation-90 scope check
    if fixture.get('score_basis') not in (None, 'regulation_90') or item.get('period', 'regulation_90') != 'regulation_90':
        mismatch.append('NON_REGULATION_90_SCOPE')

    event_id = item.get('provider_match_id')
    if not isinstance(event_id, str) or not event_id.strip():
        mismatch.append('MISSING_PROVIDER_EVENT_ID')
        return {
            'status': 'MISMATCH',
            'reasons': mismatch,
            'mismatch_reasons': mismatch,
            'incomplete_reasons': incomplete,
        }

    is_infer = host == 'api.infersports.dev'
    is_api_football = host == API_FOOTBALL_HOST
    provider_name = 'infersports' if is_infer else ('api-football' if is_api_football else 'the-odds-api')
    raw_event = None
    api_football_odds_entry = None
    api_football_nations_grade = None
    if is_infer:
        # Check odds response event_id matches
        if isinstance(response, dict):
            if isinstance(response.get('data'), list):
                matched_odds = [
                    e for e in response['data']
                    if isinstance(e, dict) and e.get('event_id') == event_id
                ]
                if not matched_odds:
                    mismatch.append('RAW_EVENT_ID_NOT_FOUND')
                elif len(matched_odds) > 1:
                    id_keys = {
                        _infer_event_identity_key(e)
                        for e in matched_odds
                        if any(k in e for k in ('home_team', 'away_team', 'scheduled_at', 'league'))
                    }
                    if len(id_keys) > 1:
                        mismatch.append('DUPLICATE_CONFLICTING_RAW_EVENT_ID')
            elif response.get('event_id') != event_id:
                mismatch.append('RAW_EVENT_ID_NOT_FOUND')
        infer_cands = _find_infer_events(response, event_id, extra_responses=extra_events)
        infer_id_cands = [
            cand for cand in infer_cands
            if 'home_team' in cand or 'away_team' in cand or 'scheduled_at' in cand or 'league' in cand
        ]
        if len(infer_id_cands) > 1 and len({_infer_event_identity_key(c) for c in infer_id_cands}) > 1:
            mismatch.append('DUPLICATE_CONFLICTING_RAW_EVENT_ID')
        elif infer_id_cands:
            raw_event = infer_id_cands[0]
        elif infer_cands:
            raw_event = infer_cands[0]
    elif is_api_football:
        if _api_football_has_errors(response):
            mismatch.append('RAW_EVENT_ID_NOT_FOUND')
        else:
            matched_odds = _find_api_football_odds_entries(response, event_id)
            if not matched_odds:
                mismatch.append('RAW_EVENT_ID_NOT_FOUND')
            elif len(matched_odds) > 1:
                mismatch.append('DUPLICATE_CONFLICTING_RAW_EVENT_ID')
            else:
                api_football_odds_entry = matched_odds[0]
        af_fixtures = _find_api_football_fixture_entries(extra_events, event_id)
        if len(af_fixtures) > 1 and len({_api_football_fixture_identity_key(c) for c in af_fixtures}) > 1:
            mismatch.append('DUPLICATE_CONFLICTING_RAW_EVENT_ID')
        elif af_fixtures:
            raw_event = af_fixtures[0]
            if api_football_odds_entry is not None:
                o_lg = api_football_odds_entry.get('league')
                f_lg = raw_event.get('league')
                if (isinstance(o_lg, dict) and isinstance(f_lg, dict)
                        and o_lg.get('id') is not None and f_lg.get('id') is not None
                        and o_lg.get('id') != f_lg.get('id')):
                    mismatch.append('RAW_EVENT_COMPETITION_MISMATCH')
                o_fx = api_football_odds_entry.get('fixture')
                f_fx = raw_event.get('fixture')
                if (isinstance(o_fx, dict) and isinstance(f_fx, dict)
                        and o_fx.get('date') is not None and f_fx.get('date') is not None):
                    try:
                        if aware(o_fx['date']) != aware(f_fx['date']):
                            mismatch.append('RAW_EVENT_KICKOFF_MISMATCH')
                    except (TypeError, ValueError):
                        mismatch.append('RAW_EVENT_KICKOFF_INVALID')
            fx_status = (raw_event.get('fixture') or {}).get('status')
            short_raw = fx_status.get('short') if isinstance(fx_status, dict) else None
            short_code = short_raw.strip().upper() if isinstance(short_raw, str) else ''
            if short_code in ('AET', 'PEN'):
                mismatch.append('NON_REGULATION_90_SCOPE')
            elif short_code != 'NS':
                mismatch.append('RAW_EVENT_NOT_SCHEDULED')
    else:
        matched_events = _find_odds_api_events(response, event_id)
        if not matched_events:
            mismatch.append('RAW_EVENT_ID_NOT_FOUND')
        elif len(matched_events) > 1:
            mismatch.append('DUPLICATE_CONFLICTING_RAW_EVENT_ID')
        else:
            raw_event = matched_events[0]

    if raw_event is None:
        if not mismatch:
            incomplete.append('MISSING_POSITIVE_EVENT_IDENTITY_EVIDENCE')
        all_reasons = list(dict.fromkeys([*mismatch, *incomplete]))
        return {
            'status': 'MISMATCH' if mismatch else 'INCOMPLETE',
            'reasons': all_reasons,
            'mismatch_reasons': list(dict.fromkeys(mismatch)),
            'incomplete_reasons': list(dict.fromkeys(incomplete)),
            'raw_event': None,
        }

    # 2. Directional home/away team identity (exact or trusted repository reviewed alias ONLY)
    comp_code = _base_competition_code(fixture)
    cutoff = fixture.get('cutoff_at')
    # Inline alias metadata can NEVER expand the trusted alias set, but late reviewed_at still vetoes.
    if cutoff is not None:
        try:
            cutoff_dt = aware(cutoff) if isinstance(cutoff, str) else cutoff
        except (TypeError, ValueError):
            cutoff_dt = None
        if cutoff_dt is not None:
            for stamp in (*_inline_alias_review_timestamps(fixture), *_inline_alias_review_timestamps(item)):
                if stamp is None:
                    continue
                try:
                    if aware(stamp) > cutoff_dt:
                        mismatch.append('ALIAS_REVIEW_AFTER_CUTOFF')
                except (TypeError, ValueError):
                    mismatch.append('ALIAS_REVIEW_AFTER_CUTOFF')

    target_teams = resolve_fixture_team_identities(fixture, identity_board=identity_board, provider=provider_name)
    if target_teams['home'].get('board_id_conflict') or target_teams['away'].get('board_id_conflict'):
        mismatch.append('FIXTURE_IDENTITY_BOARD_CONFLICT')
    if any(team['identity_conflict'] for team in target_teams.values()):
        mismatch.append('FIXTURE_TEAM_IDENTITY_CONFLICT')

    if is_api_football:
        af_teams = raw_event.get('teams') if isinstance(raw_event.get('teams'), dict) else {}
        raw_home = _extract_team_name(af_teams.get('home'))
        raw_away = _extract_team_name(af_teams.get('away'))
    else:
        raw_home = _extract_team_name(raw_event.get('home_team'))
        raw_away = _extract_team_name(raw_event.get('away_team'))
    matched_alias_reviews = []
    has_target_names = bool(
        (target_teams['home'].get('name') or target_teams['home'].get('id'))
        and (target_teams['away'].get('name') or target_teams['away'].get('id'))
    )
    if raw_home and raw_away:
        if not has_target_names:
            incomplete.append('MISSING_TARGET_TEAM_IDENTITY')
        else:
            def _check_side(target_side, raw_side):
                t_name = target_side.get('name')
                if isinstance(t_name, str) and t_name.strip() and not _is_espn_id_token(t_name):
                    if t_name.strip().casefold() == raw_side.strip().casefold():
                        return True, None
                rule = resolve_reviewed_team_alias(
                    target_side, raw_side, competition=comp_code, provider=provider_name, cutoff=cutoff,
                )
                return (rule is not None), rule

            h_ok, h_rule = _check_side(target_teams['home'], raw_home)
            a_ok, a_rule = _check_side(target_teams['away'], raw_away)
            if h_ok and a_ok and cross_competition_alias_sides_conflict(h_rule, a_rule, raw_home, raw_away):
                h_ok, a_ok, h_rule, a_rule = False, False, None, None
            if h_ok and a_ok:
                if h_rule is not None:
                    matched_alias_reviews.append(_alias_audit_entry('home', h_rule))
                if a_rule is not None:
                    matched_alias_reviews.append(_alias_audit_entry('away', a_rule))
            else:
                h_swap = team_identity_matches(
                    target_teams['home'], raw_away, competition=comp_code, provider=provider_name, cutoff=cutoff,
                )
                a_swap = team_identity_matches(
                    target_teams['away'], raw_home, competition=comp_code, provider=provider_name, cutoff=cutoff,
                )
                if h_swap and a_swap:
                    mismatch.append('RAW_EVENT_TEAMS_SWAPPED')
                elif target_teams['home'].get('name') and target_teams['away'].get('name'):
                    mismatch.append('RAW_EVENT_TEAM_MISMATCH')
                else:
                    # Fixture only had bare espn:<id> without identity_board or trusted alias match
                    incomplete.append('MISSING_POSITIVE_TEAM_IDENTITY_EVIDENCE')
    else:
        incomplete.append('MISSING_RAW_EVENT_TEAMS')

    # 3. Competition and applicable stage check
    if is_infer:
        sport = raw_event.get('sport')
        if sport is not None and str(sport).strip().casefold() != 'football':
            mismatch.append('RAW_EVENT_SPORT_MISMATCH')
        status = raw_event.get('status')
        if status is not None and str(status).strip().casefold() != 'scheduled':
            mismatch.append('RAW_EVENT_NOT_SCHEDULED')
        league = raw_event.get('league')
        if isinstance(league, dict) and (league.get('id') or league.get('name')):
            lid = league.get('id')
            lname = league.get('name')
            mapped = INFER_LEAGUE_MAP.get(lid) if lid in INFER_LEAGUE_MAP else None
            expected_lid = lid if mapped is not None else None
            if mapped is None and lname in INFER_LEAGUE_NAME_MAP:
                c, expected_lid, g = INFER_LEAGUE_NAME_MAP[lname]
                mapped = (c, lname, g)
            if mapped is not None:
                raw_comp, expected_lname, raw_grade = mapped
                if lid and expected_lid and lid != expected_lid:
                    mismatch.append('RAW_EVENT_COMPETITION_MISMATCH')
                if lname and lname != expected_lname:
                    mismatch.append('RAW_EVENT_COMPETITION_MISMATCH')
                if comp_code and comp_code != raw_comp:
                    mismatch.append('RAW_EVENT_COMPETITION_MISMATCH')
                exp_grade = _extract_nations_grade(fixture)
                if exp_grade and exp_grade != raw_grade:
                    mismatch.append('RAW_EVENT_STAGE_MISMATCH')
            elif comp_code:
                incomplete.append('UNMAPPED_RAW_COMPETITION')
        else:
            incomplete.append('MISSING_RAW_EVENT_COMPETITION')
    elif is_api_football:
        league = raw_event.get('league')
        raw_lid = league.get('id') if isinstance(league, dict) else None
        if type(raw_lid) is int and raw_lid > 0:
            if comp_code:
                expected_lid = COMPETITION_TO_API_FOOTBALL_LEAGUE_ID.get(comp_code)
                mapped_comp = API_FOOTBALL_LEAGUE_ID_TO_COMPETITION.get(raw_lid)
                if expected_lid is not None and raw_lid != expected_lid:
                    mismatch.append('RAW_EVENT_COMPETITION_MISMATCH')
                elif mapped_comp is not None and mapped_comp != comp_code:
                    mismatch.append('RAW_EVENT_COMPETITION_MISMATCH')
                elif expected_lid is None and mapped_comp is None:
                    incomplete.append('UNMAPPED_RAW_COMPETITION')
            else:
                incomplete.append('MISSING_TARGET_COMPETITION')
        else:
            incomplete.append('MISSING_RAW_EVENT_COMPETITION')
    else:
        raw_sport_key = raw_event.get('sport_key')
        if isinstance(raw_sport_key, str) and raw_sport_key.strip():
            raw_sk = raw_sport_key.strip().casefold()
            if comp_code:
                expected_sk = COMPETITION_TO_ODDS_SPORT_KEY.get(comp_code)
                mapped_comp = ODDS_SPORT_KEY_TO_COMPETITION.get(raw_sk)
                if expected_sk is not None and raw_sk != expected_sk:
                    mismatch.append('RAW_EVENT_COMPETITION_MISMATCH')
                elif mapped_comp is not None and mapped_comp != comp_code:
                    mismatch.append('RAW_EVENT_COMPETITION_MISMATCH')
            else:
                incomplete.append('MISSING_TARGET_COMPETITION')
        else:
            incomplete.append('MISSING_RAW_EVENT_COMPETITION')

    if is_api_football:
        af_league = raw_event.get('league') if isinstance(raw_event.get('league'), dict) else {}
        raw_stage, api_football_nations_grade = _normalize_api_football_round_stage(af_league.get('round'))
        exp_grade = _extract_nations_grade(fixture)
        if exp_grade and api_football_nations_grade != exp_grade:
            mismatch.append('RAW_EVENT_STAGE_MISMATCH')
    else:
        raw_stage = raw_event.get('stage') or raw_event.get('phase')
    if _stage_conflict(fixture.get('stage'), raw_stage):
        mismatch.append('RAW_EVENT_STAGE_MISMATCH')

    # 4. Kickoff time check (timezone-normalized with predefined tolerance)
    if is_infer:
        raw_kickoff = raw_event.get('scheduled_at')
    elif is_api_football:
        raw_kickoff = (raw_event.get('fixture') or {}).get('date') if isinstance(raw_event.get('fixture'), dict) else None
    else:
        raw_kickoff = raw_event.get('commence_time')
    fix_kickoff = fixture.get('kickoff_at')
    if raw_kickoff is not None:
        if fix_kickoff is None:
            incomplete.append('MISSING_TARGET_KICKOFF')
        else:
            try:
                if abs(aware(raw_kickoff) - aware(fix_kickoff)) > kickoff_tolerance:
                    mismatch.append('RAW_EVENT_KICKOFF_MISMATCH')
            except (TypeError, ValueError):
                mismatch.append('RAW_EVENT_KICKOFF_INVALID')
    else:
        incomplete.append('MISSING_RAW_EVENT_KICKOFF')

    mismatch_dedup = list(dict.fromkeys(mismatch))
    incomplete_dedup = list(dict.fromkeys(incomplete))
    all_reasons = list(dict.fromkeys([*mismatch_dedup, *incomplete_dedup]))
    status = 'MISMATCH' if mismatch_dedup else ('INCOMPLETE' if incomplete_dedup else 'CONFIRMED')
    return {
        'status': status,
        'reasons': all_reasons,
        'mismatch_reasons': mismatch_dedup,
        'incomplete_reasons': incomplete_dedup,
        'raw_event': raw_event if not mismatch_dedup else None,
        'matched_alias_reviews': matched_alias_reviews if not mismatch_dedup else [],
    }


def check_quote_row_event_binding(fixture, item, *, evidence_root=None):
    """Check retained raw event binding for a single quote row; returns None if no raw evidence attached."""
    if not isinstance(fixture, dict) or not isinstance(item, dict):
        return None
    retained = fixture.get('quote_source_evidence')
    retained = retained if isinstance(retained, dict) else {}
    proof = item.get('source_evidence', item.get('evidence'))
    checksum = item.get('source_sha256')
    if checksum is None and isinstance(proof, dict):
        checksum = proof.get('sha256')
    if proof is None and isinstance(checksum, str):
        proof = retained.get(checksum)
    if not isinstance(proof, dict):
        return None
    if evidence_root and 'file' in proof and 'payload' not in proof:
        rel = Path(proof['file'])
        if not rel.is_absolute():
            proof = dict(proof, file=str((Path(evidence_root) / rel).resolve()))
    try:
        response = _retained_quote_response(proof, checksum)
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return {
            'status': 'INCOMPLETE',
            'reasons': ['INVALID_RETAINED_QUOTE_SOURCE'],
            'mismatch_reasons': [],
            'incomplete_reasons': ['INVALID_RETAINED_QUOTE_SOURCE'],
            'raw_event': None,
        }
    host = normalize_host(item.get('source_url') or proof.get('url') or '')
    identity_board, extra_events = _collect_auxiliary_evidence(
        fixture, item, retained, evidence_root=evidence_root,
    )
    return verify_raw_event_binding(
        fixture, item, response, host,
        identity_board=identity_board,
        extra_events=extra_events,
    )


def _source_confirms_quote(response, host, item, quoted, *, confirmed_event=None):
    event_id = item.get('provider_match_id')
    book = canonical_bookmaker(item.get('bookmaker'))
    if not isinstance(event_id, str) or not event_id or not isinstance(book, str) or not book.strip():
        return False
    market = item.get('market')
    market = {'h2h': '1x2', 'asian_total': 'totals', 'standard_total': 'totals'}.get(market, market)
    prices = item.get('decimal_odds')
    if prices is None and market == 'totals':
        prices = {'over': item.get('over_odds'), 'under': item.get('under_odds')}
    if host == 'api.infersports.dev':
        rows_iter = _infer_quote_rows(response, event_id)
    elif host == API_FOOTBALL_HOST:
        rows_iter = _api_football_quote_rows(response, event_id)
    elif confirmed_event is not None:
        # Enforce identity and prices come from the exact same confirmed raw event object.
        rows_iter = _odds_api_event_quote_rows(confirmed_event)
    else:
        rows_iter = _odds_api_quote_rows(response, event_id)
    for raw, source_book, source_market, line, source_prices, stamp in rows_iter:
        name = canonical_bookmaker(source_book)
        if (not isinstance(name, str) or name.strip().casefold() != book.strip().casefold() or source_market != market
                or line != item.get('line') or prices != source_prices or has_proxy_time_metadata(raw)):
            continue
        try:
            if aware(stamp) == quoted:
                return True
        except (TypeError, ValueError):
            continue
    return False


def quote_time_authenticity(fixture, quote=None, *, require_quote_evidence=True):
    """Verify positive certified quote host allowlist, genuine upstream quote_at, and strong event binding."""
    reasons = []
    hard_mismatches = []
    certified_hosts = set()
    matched_alias_reviews = []
    seen_alias_keys = set()
    if not isinstance(fixture, dict):
        return {
            'authentic': False,
            'reasons': ['INVALID_FIXTURE_OBJECT'],
            'hard_mismatch_reasons': ['INVALID_FIXTURE_OBJECT'],
            'certified_hosts': [],
        }

    ignored = ('quote_source_evidence', 'source_evidence', 'evidence')
    _scan_time_metadata(fixture, reasons, skip_keys=ignored)
    if isinstance(fixture.get('source_url'), str) and is_espn_host(fixture['source_url']):
        reasons.append('ESPN_CAPTURE_TIME_PROXY_PROHIBITED')
    q = quote if isinstance(quote, dict) else (fixture.get('total_quote') if isinstance(fixture.get('total_quote'), dict) else None)
    if q is not None:
        _scan_time_metadata(q, reasons, skip_keys=ignored)

    quote_items = []
    if q is not None:
        quote_items.append(q)
    snaps = fixture.get('market_snapshots')
    if isinstance(snaps, list):
        for row in snaps:
            if isinstance(row, dict):
                quote_items.append(row)

    if not quote_items:
        if require_quote_evidence:
            reasons.append('MISSING_CERTIFIED_QUOTE_EVIDENCE')
    else:
        retained = fixture.get('quote_source_evidence')
        retained = retained if isinstance(retained, dict) else {}
        responses = {}
        for item in quote_items:
            if item.get('match_id') != fixture.get('match_id'):
                reasons.append('QUOTE_FIXTURE_ID_MISMATCH')
                hard_mismatches.append('QUOTE_FIXTURE_ID_MISMATCH')
            url_val = item.get('source_url')
            host = None
            if not isinstance(url_val, str) or not url_val.strip():
                reasons.append('MISSING_QUOTE_SOURCE_URL')
            elif is_espn_host(url_val):
                reasons.append('ESPN_CAPTURE_TIME_PROXY_PROHIBITED')
            elif not is_certified_quote_host(url_val):
                reasons.append('UNCERTIFIED_QUOTE_SOURCE_HOST')
            else:
                try:
                    public_url(url_val)
                    host = normalize_host(url_val)
                    certified_hosts.add(host)
                except ValueError:
                    reasons.append('INVALID_CERTIFIED_QUOTE_SOURCE_URL')

            q_dt = None
            try:
                q_dt = aware(item.get('quoted_at'))
                c_dt = aware(item.get('query_time'))
                if q_dt > c_dt:
                    reasons.append('QUOTE_TIME_AFTER_CAPTURE_TIME')
                elif q_dt == c_dt:
                    reasons.append('QUOTE_TIME_EQUALS_CAPTURE_TIME')
                if c_dt > aware(fixture.get('cutoff_at')):
                    reasons.append('QUOTE_CAPTURE_AFTER_CUTOFF')
            except (TypeError, ValueError):
                reasons.append('MISSING_OR_INVALID_QUOTE_TIMESTAMP')

            item_basis = item.get('quote_time_basis')
            if not isinstance(item_basis, str) or not item_basis.strip():
                reasons.append('MISSING_POSITIVE_QUOTE_TIME_CREDENTIAL')
            elif item_basis.strip().casefold() not in CERTIFIED_QUOTE_TIME_BASES:
                reasons.append('PROXY_OR_UNVERIFIED_QUOTE_TIME_BASIS')

            if host is not None and q_dt is not None:
                proof = item.get('source_evidence', item.get('evidence'))
                checksum = item.get('source_sha256')
                if checksum is None and isinstance(proof, dict):
                    checksum = proof.get('sha256')
                if proof is None and isinstance(checksum, str):
                    proof = retained.get(checksum)
                if proof is None:
                    reasons.append('MISSING_RETAINED_QUOTE_SOURCE')
                    continue
                key = (checksum, id(proof))
                try:
                    _scan_time_metadata(proof, reasons, skip_keys=('payload',))
                    if 'url' in proof and proof['url'] != url_val:
                        raise ValueError('quote source URL disagrees with evidence')
                    if 'query_time' in proof and aware(proof['query_time']) != aware(item.get('query_time')):
                        raise ValueError('quote capture time disagrees with evidence')
                    if key not in responses:
                        responses[key] = _retained_quote_response(proof, checksum)
                    identity_board, extra_events = _collect_auxiliary_evidence(fixture, item, retained)
                    binding = verify_raw_event_binding(
                        fixture, item, responses[key], host,
                        identity_board=identity_board,
                        extra_events=extra_events,
                    )
                    if binding['reasons']:
                        reasons.extend(binding['reasons'])
                    if binding['mismatch_reasons']:
                        hard_mismatches.extend(binding['mismatch_reasons'])
                    for entry in binding.get('matched_alias_reviews') or ():
                        akey = (entry['side'], entry['version'], entry['cohort'], entry['reviewed_at'], entry['espn_id'])
                        if akey not in seen_alias_keys:
                            seen_alias_keys.add(akey)
                            matched_alias_reviews.append(entry)
                    confirmed_event = binding.get('raw_event')
                    if confirmed_event is None or not _source_confirms_quote(
                        responses[key], host, item, q_dt, confirmed_event=confirmed_event,
                    ):
                        reasons.append('QUOTE_TIME_NOT_IN_MATCHING_SOURCE_ROW')
                except (OSError, KeyError, TypeError, ValueError, AttributeError):
                    reasons.append('INVALID_RETAINED_QUOTE_SOURCE')

    dedup = list(dict.fromkeys(reasons))
    dedup_hard = list(dict.fromkeys(hard_mismatches))
    result = {
        'authentic': not dedup,
        'reasons': dedup,
        'hard_mismatch_reasons': dedup_hard,
        'certified_hosts': sorted(certified_hosts),
    }
    if matched_alias_reviews:
        result['alias_reviews'] = matched_alias_reviews
    return result


def quote_audit(fixture, max_age_seconds=3600):
    """Audit pre-match real two-sided total quote identity, line, prices, freshness, and event binding."""
    q = fixture.get('total_quote')
    reasons = []
    if not q:
        return {'eligible': False, 'reasons': ['NO_REAL_TOTAL_QUOTE']}
    try:
        line = q['line']
        if (q.get('verified') is not True or q.get('match_id') != fixture['match_id']
                or not q.get('bookmaker') or q.get('market') not in ('asian_total', 'standard_total')
                or q.get('period', 'regulation_90') != 'regulation_90'
                or fixture.get('score_basis') not in (None, 'regulation_90')
                or type(line) not in (int, float) or not math.isfinite(line) or not 0 <= line <= 20
                or not float(line * 4).is_integer()
                or any(
                    type(q[k]) not in (int, float) or not math.isfinite(q[k]) or q[k] <= 1
                    for k in ('over_odds', 'under_odds')
                )):
            reasons.append('UNVERIFIED_IDENTITY_BOOK_LINE_OR_TWO_SIDED_PRICE')
        public_url(q['source_url'])
        if not aware(q['quoted_at']) <= aware(q['query_time']) <= aware(fixture['cutoff_at']):
            reasons.append('QUOTE_CAPTURE_CUTOFF_CONFLICT')
        if not 0 <= (aware(fixture['cutoff_at']) - aware(q['quoted_at'])).total_seconds() <= max_age_seconds:
            reasons.append('QUOTE_TOO_OLD_FOR_LOCKED_3600_SECOND_WINDOW')
        binding = check_quote_row_event_binding(fixture, q)
        if binding is not None and binding['status'] == 'MISMATCH':
            reasons.append('QUOTE_EVENT_IDENTITY_MISMATCH')
            reasons.extend(binding['mismatch_reasons'])
    except (KeyError, TypeError, ValueError, AttributeError):
        reasons.append('MISSING_OR_INVALID_REAL_QUOTE_TIME')
        binding = None
    dedup = list(dict.fromkeys(reasons))
    out = {'eligible': not dedup, 'reasons': dedup, 'quote': q}
    if isinstance(binding, dict) and binding.get('matched_alias_reviews'):
        out['alias_reviews'] = binding['matched_alias_reviews']
    return out


def validate(row, evidence_root, *, now=None):
    now = now or datetime.now(timezone.utc)
    safe_content(row)
    for k in ('provider', 'cohort', 'match_id', 'entity_id', 'field'):
        if not isinstance(row.get(k), str) or not row[k].strip():
            raise ValueError('explicit provider/competition/match/entity/field required')
    field = row['field']
    if field not in FIELDS or row.get('period') != 'regulation_90':
        raise ValueError('supported field and 90-minute scope required')
    observed = aware(row['observed_at'])
    event = aware(row['event_kickoff_at'])
    if observed > now:
        raise ValueError('future capture')
    for k in ('first_known_at', 'source_published_at'):
        if row.get(k) is not None and aware(row[k]) > observed:
            raise ValueError('source time later than capture')
    evidence = row['evidence']
    public_url(evidence['url'])
    if aware(evidence['query_time']) != observed:
        raise ValueError('observation/capture time mismatch')
    if evidence.get('identity_verified') is not True:
        raise ValueError('match and team identity must be reviewed')
    base = Path(evidence_root).resolve()
    relative = Path(evidence['file'])
    path = (base / relative).resolve()
    if relative.is_absolute() or not path.is_relative_to(base) or not path.is_file():
        raise ValueError('evidence must be a retained file inside evidence root')
    if hashlib.sha256(path.read_bytes()).hexdigest() != evidence['sha256']:
        raise ValueError('evidence checksum mismatch')
    value = row['value']
    if field in {'xg', 'xga', 'npxg', 'shots', 'shots_on_target', 'player_minutes'}:
        number(value, integer=field in {'shots', 'shots_on_target'})
        if row.get('event_status') != 'FT' or observed < event + timedelta(minutes=90):
            raise ValueError('completed historical performance required')
    if field in {'xg', 'xga', 'npxg'} and row.get('entity_side') not in {'home', 'away'}:
        raise ValueError('explicit home/away entity identity required')
    if field == 'xga':
        derived = row.get('derived_from', {})
        opposite = 'away' if row['entity_side'] == 'home' else 'home'
        if (derived.get('provider') != row['provider'] or derived.get('match_id') != row['match_id']
                or derived.get('field') != 'xg' or derived.get('side') != opposite):
            raise ValueError('xGA requires opposite-side xG from same provider and match')
    if field in {'player_minutes', 'player_availability'} and not row.get('player_id'):
        raise ValueError('player identity required')
    if field == 'player_availability':
        if value.get('status') not in {'reported_out', 'doubtful', 'available', 'unknown', 'confirmed_out'}:
            raise ValueError('explicit availability classification required')
        if value['status'] == 'confirmed_out' and evidence.get('source_tier') != 'L1':
            raise ValueError('confirmed absence requires reviewed official evidence')
    if field == 'market_quote':
        quoted = aware(value['quoted_at'])
        if quoted > observed or quoted >= event:
            raise ValueError('pre-match source quote time required')
        market = value.get('market')
        odds = value.get('odds') or {}
        if not value.get('bookmaker') or market not in {'h2h', 'totals', 'asian_handicap'}:
            raise ValueError('explicit bookmaker and market required')
        sides = (
            {'home', 'draw', 'away'} if market == 'h2h'
            else {'over', 'under'} if market == 'totals'
            else {'home', 'away'}
        )
        if set(odds) != sides:
            raise ValueError('complete same-market prices required')
        for v in odds.values():
            number(v)
            if v <= 1:
                raise ValueError('decimal odds must exceed one')
        if market != 'h2h':
            line = value.get('line')
            if type(line) not in (int, float) or not math.isfinite(line) or line * 4 != round(line * 4):
                raise ValueError('explicit quarter-goal market line required')
            if market == 'totals' and line < 0:
                raise ValueError('negative total line')
    return observed


def snapshot(rows, target, evidence_root, *, provider, last_n=3, lookback_days=90,
             market_max_age_seconds=60, availability_max_age_seconds=21600, now=None):
    now = now or datetime.now(timezone.utc)
    cutoff, kickoff = aware(target['cutoff_at']), aware(target['kickoff_at'])
    if not cutoff <= now < kickoff or not target.get('cohort') or not target.get('match_id'):
        raise ValueError('actual future fixture and current/past cutoff required')
    entities = {target['home_id'], target['away_id']}
    if len(entities) != 2 or any(not isinstance(x, str) or not x for x in entities):
        raise ValueError('two distinct explicit team identities required')
    ages = (market_max_age_seconds, availability_max_age_seconds)
    if (not isinstance(provider, str) or not provider.strip()
            or type(last_n) is not int or last_n < 1 or type(lookback_days) is not int
            or lookback_days < 1 or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in ages)):
        raise ValueError('valid predeclared snapshot windows required')
    ids, latest, excluded = set(), {}, Counter()
    target_ids = {target['match_id'], *target.get('provider_match_ids', [])}
    for row in rows:
        observed = validate(row, evidence_root, now=now)
        rid = digest(row)
        if rid in ids:
            raise ValueError('duplicate observation; do not count duplicate feeds as evidence')
        ids.add(rid)
        if row['provider'] != provider or row['cohort'] != target['cohort']:
            excluded['provider_or_cohort_mismatch'] += 1
            continue
        if row['entity_id'] not in entities:
            excluded['other_entity'] += 1
            continue
        if observed > cutoff:
            excluded['captured_after_cutoff'] += 1
            continue
        event = aware(row['event_kickoff_at'])
        current = row['field'] in {'market_quote', 'player_availability'}
        if current:
            if row['match_id'] not in target_ids or event != kickoff:
                excluded['different_target_match'] += 1
                continue
            if row['field'] == 'market_quote' and row.get('provider_match_id'):
                ev_meta = row.get('evidence') or {}
                ev_file = (Path(evidence_root) / Path(ev_meta['file'])).resolve() if ev_meta.get('file') else None
                if ev_file is not None and ev_file.is_file():
                    try:
                        parsed_ev = json.loads(ev_file.read_bytes())
                    except (OSError, ValueError):
                        parsed_ev = None
                    looks_like_provider_payload = (
                        (isinstance(parsed_ev, list) and any(isinstance(e, dict) and 'id' in e for e in parsed_ev))
                        or (isinstance(parsed_ev, dict) and ('event_id' in parsed_ev or 'bookmakers' in parsed_ev))
                    )
                    if looks_like_provider_payload:
                        val = row['value']
                        item_view = {
                            'match_id': row['match_id'],
                            'provider_match_id': row['provider_match_id'],
                            'bookmaker': val.get('bookmaker'),
                            'market': val.get('market'),
                            'period': row.get('period', 'regulation_90'),
                            'line': val.get('line'),
                            'decimal_odds': val.get('odds'),
                            'quoted_at': val.get('quoted_at'),
                            'query_time': row.get('observed_at'),
                            'source_url': ev_meta.get('url'),
                            'source_sha256': ev_meta.get('sha256'),
                            'identity_evidence': row.get('identity_evidence'),
                            'provider_event_evidence': row.get('provider_event_evidence'),
                            'identity_alias_review': row.get('identity_alias_review'),
                            'identity_alias_reviews': row.get('identity_alias_reviews'),
                        }
                        target_fix = dict(target)
                        target_fix.setdefault('home', target.get('home_id'))
                        target_fix.setdefault('away', target.get('away_id'))
                        host = normalize_host(ev_meta.get('url') or '')
                        id_board, extra_ev = _collect_auxiliary_evidence(
                            target_fix, item_view, {}, evidence_root=evidence_root,
                        )
                        binding = verify_raw_event_binding(
                            target_fix, item_view, parsed_ev, host,
                            identity_board=id_board, extra_events=extra_ev,
                        )
                        if binding['status'] == 'MISMATCH':
                            excluded['raw_event_identity_mismatch'] += 1
                            continue
            age = (cutoff - (aware(row['value']['quoted_at']) if row['field'] == 'market_quote' else observed)).total_seconds()
            limit = market_max_age_seconds if row['field'] == 'market_quote' else availability_max_age_seconds
            if age > limit:
                excluded['stale_current_evidence'] += 1
                continue
        elif row['match_id'] in target_ids or not kickoff - timedelta(days=lookback_days) <= event < cutoff:
            excluded['not_prior_history_in_window'] += 1
            continue
        market_key = tuple(row['value'].get(k) for k in ('bookmaker', 'market', 'line')) if row['field'] == 'market_quote' else ()
        key = (row['match_id'], row['entity_id'], row['field'], row.get('player_id'), row['period'], market_key)
        prior = latest.get(key)
        if prior and observed == aware(prior['observed_at']) and rid != digest(prior):
            raise ValueError('conflicting same-time observations; preserve for review')
        if prior is None or observed > aware(prior['observed_at']):
            latest[key] = row
    features = {}
    retained = []
    for entity in sorted(entities):
        fields = {}
        for field in sorted(FIELDS):
            group = [r for r in latest.values() if r['entity_id'] == entity and r['field'] == field]
            group.sort(key=lambda r: (aware(r['event_kickoff_at']), r['match_id']), reverse=True)
            if field not in {'market_quote', 'player_availability', 'player_minutes'}:
                group = group[:last_n]
            if not group:
                continue
            fields[field] = {'n': len(group), 'observation_sha256': [digest(r) for r in group]}
            if field not in {'market_quote', 'player_availability', 'player_minutes'}:
                fields[field]['mean'] = sum(r['value'] for r in group) / len(group)
                fields[field]['requested_n'] = last_n
            retained.extend(group)
        features[entity] = fields
    result = {
        'schema': 'WCPP-V2-FEATURE-SNAPSHOT-1', 'target': target,
        'provider': provider, 'created_at': now.isoformat(), 'features': features,
        'observations': retained, 'excluded': dict(excluded),
        'policy': {
            'last_n': last_n, 'lookback_days': lookback_days,
            'market_max_age_seconds': market_max_age_seconds,
            'availability_max_age_seconds': availability_max_age_seconds,
        },
        'claims': {
            'source_first_known_time_inferred': False,
            'historical_asof_certified': False,
            'new_model_trained': False,
            'active_model_changed': False,
        },
        'notice': 'Capture/hash/identity checks use supplied evidence. No publication time inferred; '
                  'freshly downloaded history is available only after capture. Small windows, missing '
                  'players and provider differences remain explicit. No prediction or learned impact.',
    }
    result['snapshot_sha256'] = digest(result)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--observations', required=True)
    p.add_argument('--target', required=True)
    p.add_argument('--evidence-root', required=True)
    p.add_argument('--provider', required=True)
    p.add_argument('--out', required=True)
    a = p.parse_args()
    path = Path(a.out)
    if path.exists():
        raise FileExistsError(path)
    result = snapshot(
        json.loads(Path(a.observations).read_text(encoding='utf-8')),
        json.loads(Path(a.target).read_text(encoding='utf-8')),
        a.evidence_root,
        provider=a.provider,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=2, allow_nan=False)
    print(json.dumps({
        'snapshot_sha256': result['snapshot_sha256'],
        'observations': len(result['observations']),
        'excluded': result['excluded'],
    }))


if __name__ == '__main__':
    main()
