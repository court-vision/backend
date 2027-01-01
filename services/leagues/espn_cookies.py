"""
Whether an ESPN cookie pair works, asked of ESPN.

Every pair somebody hands us is confirmed here before it is kept, wherever it comes in (connecting an account, adding or
editing a team): one row holds an account's pair for every team on it, and one that ESPN refuses must not take its place.
An account with only public leagues can't be confirmed, and its person must still be able to sign in again: there the new
pair is kept, as not verified.
"""

from __future__ import annotations

from typing import Literal

from cv_core.errors import BadRequestError, ProviderAuthError
from cv_core.sports import by_espn_game, get_sport
from services.leagues.espn_service import EspnService
from services.leagues.providers.http import LEAGUE_NOT_FOUND_CODE

# Leagues read, at most, to confirm a cookie pair (see check)
MAX_LEAGUE_PROBES = 3

CookieVerdict = Literal["accepted", "refused", "unconfirmed"]


def fan_entries(payload: dict) -> list[dict]:
    """The account's fantasy entries -- one per team, in the sports we have -- in a fan payload.

    Each preference of type "fantasy" is a team; `abbrev` is the game it is in, as
    the league endpoint names it ("FBA" basketball, "FFL" football), and its one
    group is the league. `lobby` marks ESPN's public draft-lobby leagues.
    """
    entries = []
    for preference in payload.get("preferences") or []:
        entry = ((preference.get("metaData") or {}).get("entry")) or {}
        sport = by_espn_game(str(entry.get("abbrev", "")).lower())
        if (preference.get("type") or {}).get("code") != "fantasy" or sport is None:
            continue
        meta = entry.get("entryMetadata") or {}
        group = (entry.get("groups") or [None])[0] or {}
        try:
            league_id, season, espn_team_id = int(group["groupId"]), int(entry["seasonId"]), int(entry["entryId"])
        except (KeyError, TypeError, ValueError):
            continue
        entries.append({
            "sport": sport.key,
            "league_id": league_id,
            "season": season,
            "espn_team_id": espn_team_id,
            "team_name": meta.get("teamName") or "",
            "team_abbrev": meta.get("teamAbbrev"),
            "league_name": group.get("groupName"),
            "league_size": group.get("groupSize"),
            "scoring_type": meta.get("scoringTypeName"),
            "lobby": meta.get("leagueSubTypeName") == "DRAFT_LOBBY",
        })
    return entries


def probe_leagues(payload: dict) -> list[tuple[str, int, int]]:
    """(sport, season, league_id) of the leagues to read when confirming cookies: one per league,
    the account's own leagues before public draft lobbies, newest season first."""
    seen: set[tuple[str, int, int]] = set()
    order: list[tuple[str, int, int]] = []
    for entry in sorted(fan_entries(payload), key=lambda e: (e["lobby"], -e["season"])):
        key = (entry["sport"], entry["season"], entry["league_id"])
        if key not in seen:
            seen.add(key)
            order.append(key)
    return order[:MAX_LEAGUE_PROBES]


async def check(espn_s2: str, swid: str) -> tuple[CookieVerdict, dict]:
    """Whether ESPN accepts a cookie pair, and the account's fan payload.

    The fan API answers 200 for any SWID it knows whatever the cookies, so it
    proves the account exists, not that the cookies work -- beyond flagging a
    read it treated as logged out (`anon: true`), which is a refusal. The proof
    is a private league: ESPN refuses to show one (401/403) unless the cookies
    are good. The fan payload names the account's leagues, and the first
    private one settles it; an account with only public leagues leaves the pair
    unconfirmed.

    Raises BadRequestError ESPN_ACCOUNT_NOT_FOUND for a SWID ESPN does not know,
    and the usual provider errors for an outage, which prove nothing.
    """
    try:
        fan = await EspnService.fetch_fan(espn_s2, swid)
    except ProviderAuthError:
        return "refused", {}
    if fan.get("anon") is True:
        return "refused", fan

    for sport, season, league_id in probe_leagues(fan):
        try:
            settings = await EspnService.fetch_league_settings(espn_s2, swid, season, league_id, get_sport(sport))
        except ProviderAuthError:
            return "refused", fan
        except BadRequestError as exc:
            if exc.error_code != LEAGUE_NOT_FOUND_CODE:
                raise
            continue
        if settings.get("isPublic") is False:
            return "accepted", fan
    return "unconfirmed", fan


async def confirm(espn_s2: str, swid: str) -> tuple[Literal["accepted", "unconfirmed"], dict]:
    """`check`, for a pair that is about to be kept: one ESPN refuses raises instead of being an answer."""
    verdict, fan = await check(espn_s2, swid)
    if verdict == "refused":
        # Not the league-read wording ("check ... the season"): no league was named
        raise ProviderAuthError(
            "espn", "ESPN rejected these cookies — copy espn_s2 and SWID again while logged in to ESPN"
        )
    return verdict, fan
