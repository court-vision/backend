"""Keeping a stored ESPN team's identity up to date.

`cv_core.espn_vocab.find_espn_team` finds the user's team in a league payload by
ESPN's team id, the stored name, or the one team the SWID owns. Once found, the
caller records the id and the current name here, so the next lookup is by id.
"""

import json
from typing import Optional


def team_identifier(sport: Optional[str], league_id: object, team_name: Optional[str]) -> str:
    """How adding the same team again is recognised: its league and its name.

    ESPN numbers each sport's leagues on their own, so another sport's say which it is; basketball's
    stay as they were saved before there was one.
    """
    league = f"{league_id}{team_name or ''}"
    return league if sport in (None, "", "nba") else f"{sport}:{league}"


def persist_espn_identity(team_id: int, espn_team_id: Optional[int], team_name: Optional[str]) -> bool:
    """Record ESPN's team id and current name on the STORED json (never the hydrated copy).

    The name also keys `team_identifier`, which is how adding the same team
    again is recognised, so it moves with the name. Returns whether anything
    changed.
    """
    from cv_core.db.models.teams import Team

    team = Team.get_or_none(Team.team_id == team_id)
    if team is None:
        return False
    stored = json.loads(team.league_info)
    before = dict(stored)
    fields = [Team.league_info]
    if espn_team_id is not None:
        stored["espn_team_id"] = espn_team_id
    name = (team_name or "").strip()
    if name and stored.get("team_name") != name:
        stored["team_name"] = name
        team.team_identifier = team_identifier(stored.get("sport"), stored.get("league_id", ""), name)
        fields.append(Team.team_identifier)
    if stored == before:
        return False
    team.league_info = json.dumps(stored)
    team.save(only=fields)
    return True
