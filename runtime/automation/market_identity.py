"""ESPN fixture sides and time-qualified team aliases shared by the market feeds."""
try:
    from runtime.quote_contract import (
        CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT,
        aware,
        cross_competition_alias_sides_conflict,
        is_club_competition,
        resolve_reviewed_team_alias,
    )
except ModuleNotFoundError:
    from quote_contract import (
        CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT,
        aware,
        cross_competition_alias_sides_conflict,
        is_club_competition,
        resolve_reviewed_team_alias,
    )


def scheduled_competition(event):
    """Return the competition and ordered teams for a single scheduled event."""
    event_id = event['id']
    if not isinstance(event_id, str) or not event_id.strip() or len(event['competitions']) != 1:
        raise ValueError('one identifiable competition required')
    competition = event['competitions'][0]
    if ('id' in competition and str(competition['id']) != event_id
            or 'date' in competition and aware(competition['date']) != aware(event['date'])):
        raise ValueError('conflicting competition identity')
    status = competition.get('status', {}).get('type')
    if status is not None and (status.get('state') != 'pre' or status.get('completed') is not False):
        raise ValueError('conflicting competition status')
    competitors = competition['competitors']
    sides = {side['homeAway']: side['team'] for side in competitors}
    if (len(competitors) != 2 or set(sides) != {'home', 'away'}
            or any(not isinstance(team.get(key), str) or not team[key].strip()
                   for team in sides.values() for key in ('id', 'displayName'))
            or sides['home']['id'] == sides['away']['id']):
        raise ValueError('two distinct identified teams required')
    return competition, sides


def team_match(team, provider_name, cutoff, entries):
    """Return {} for an exact name, the approved alias for a variant, or None."""
    name = team.get('displayName')
    if not name or not provider_name:
        return None
    match = None
    for rule, reviewed_at in entries:
        names = (rule['provider_name'], rule['espn_name'])
        if name not in names and provider_name not in names:
            continue
        if team.get('id') != rule['espn_id'] or name != rule['espn_name']:
            return None
        if provider_name == rule['provider_name'] and aware(reviewed_at) <= aware(cutoff):
            match = dict(rule)
    return {} if provider_name == name else match


def team_match_with_club_reuse(
    team,
    provider_name,
    cutoff,
    same_cohort_entries,
    *,
    competition,
    provider='the-odds-api',
    club_rules=None,
):
    """Match exact name or same-cohort alias first, then controlled cross-competition club alias.

    Returns ``(rule_or_empty_or_none, matched_meta_or_none)`` where ``matched_meta`` is populated
    with the source rule's true ``version``, ``cohort``, ``reviewed_at``, and
    ``cross_competition_reused=True`` whenever cross-competition club reuse resolved the team.
    """
    direct = team_match(team, provider_name, cutoff, same_cohort_entries)
    if direct is not None:
        return direct, None
    if not is_club_competition(competition):
        return None, None
    resolved = resolve_reviewed_team_alias(
        {'id': team.get('id'), 'name': team.get('displayName')},
        provider_name,
        competition=competition,
        provider=provider,
        cutoff=cutoff,
        rules=club_rules,
    )
    if resolved is None or not resolved.get('cross_competition_reused'):
        return None, None
    rule = {
        'espn_id': resolved['espn_id'],
        'espn_name': resolved['espn_name'],
        'provider_name': resolved['provider_name'],
    }
    return rule, resolved
