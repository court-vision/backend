"""The fantasy-provider boundary used by provider-agnostic services.

ESPN and Yahoo expose the same Court Vision capabilities with different call
signatures, data shapes and player-id spaces. Keeping those differences here
prevents every consumer from growing its own provider conditional: a feature
asks the adapter what the provider can do (`capabilities`) and what it
returned, never which provider it is.

An operation a provider does not have yet raises `ProviderCapabilityMissing`
(400 PROVIDER_NOT_SUPPORTED). Features that can answer with an empty state
check `capabilities()` first and never see it.

`league_now` is the league as our own copy has it (services/leagues/league_reader.py),
from a caller that has read it: a read given one answers from it and asks the
provider nothing. Only ESPN leagues have one.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Mapping, Optional, Protocol, Sequence, runtime_checkable

from cv_core.errors import NotFoundError
from cv_core.sports import get_sport
from cv_core.transformers import normalize_name

from schemas.common import FantasyProvider, LeagueInfo
from schemas.espn import PlayerResp, TeamDataResp, ValidateLeagueResp
from schemas.lineup_editor import LineupState
from schemas.matchup import MatchupResp
from services.leagues.providers.capabilities import (
    espn_capabilities,
    YAHOO_CAPABILITIES,
    ProviderCapabilities,
    ProviderCapabilityMissing,
)
from services.scoring.models import LeagueSettings
from services.scoring.resolver import ResolvedScoring
from services.sports import BASKETBALL, SportFacts

if TYPE_CHECKING:
    from services.leagues.espn_claims import Claims
    from services.leagues.league_reader import LeagueNow


async def _remember_espn_identity(team_id: int | None, before: tuple, league_info: LeagueInfo) -> None:
    """Store the ESPN team id and current name a read just resolved, when they moved.

    A team renamed on ESPN is still found (by id, or by the SWID that owns it);
    this makes the rename stick so the Account desk shows the new name and the
    pipelines that look the team up by name find it too. Never fails the read.
    """
    if team_id is None or before == (league_info.espn_team_id, league_info.team_name):
        return
    from cv_core.logging import get_logger
    from db.base import run_db
    from services.leagues.espn_team_match import persist_espn_identity

    try:
        if await run_db("teams.persist_espn_identity", persist_espn_identity,
                        team_id, league_info.espn_team_id, league_info.team_name):
            get_logger(__name__).info("espn_team_identity_learned", team_id=team_id,
                                      espn_team_id=league_info.espn_team_id)
    except Exception as exc:
        get_logger(__name__).warning("espn_team_identity_persist_failed", team_id=team_id, error=str(exc))


@runtime_checkable
class FantasyProviderAdapter(Protocol):
    """Operations shared by every supported fantasy provider."""

    provider: FantasyProvider
    # How the provider's players are keyed in our stored stats: by their
    # provider id ("espn_id") or by normalized name ("name"). `player_value_key`
    # returns that key for a player; `nba_ids` and the value lookups use it.
    uses_name_identity: bool
    identity_kind: str

    def capabilities(self, league_info: Optional[LeagueInfo] = None) -> ProviderCapabilities: ...

    async def validate_league(
        self, league_info: LeagueInfo, team_id: int | None = None
    ) -> ValidateLeagueResp: ...

    async def get_free_agents(
        self, league_info: LeagueInfo, count: int, *, team_id: int | None = None, league_now: LeagueNow | None = None
    ) -> TeamDataResp: ...

    async def get_matchup(
        self,
        league_info: LeagueInfo,
        avg_window: str,
        *,
        team_id: int | None = None,
        scoring: ResolvedScoring | None = None,
        ahead: int | None = None,
        league_now: LeagueNow | None = None,
    ) -> MatchupResp: ...

    async def fetch_league_settings(
        self, league_info: LeagueInfo, *, team_id: int | None = None, payload: dict | None = None
    ) -> LeagueSettings: ...

    async def read_lineup(
        self,
        team_id: int,
        league_info: LeagueInfo,
        *,
        fallback_slot_counts: Optional[Mapping[str, int]] = None,
        now: Optional[datetime] = None,
        scoring_period_id: Optional[int] = None,
        with_values: bool = True,
        league_now: LeagueNow | None = None,
    ) -> LineupState: ...

    async def add_lineup_values(
        self, team_id: int, league_info: LeagueInfo, state: LineupState
    ) -> LineupState: ...

    async def player_pool_entries(
        self, league_info: LeagueInfo, player_ids: Sequence[int], *, scoring_period_id: int | None = None
    ) -> dict[int, Any]: ...

    async def waiver_claims(
        self, league_info: LeagueInfo, state: LineupState, *, scoring_period_id: int | None = None
    ) -> Claims: ...

    def nba_ids(self, players: Sequence[Any], facts: SportFacts = BASKETBALL) -> dict[object, int]: ...

    def player_value_keys(self, players: Sequence[PlayerResp]) -> dict[str, object]: ...

    def player_value_key(self, player: PlayerResp) -> object: ...


class EspnAdapter:
    provider = FantasyProvider.ESPN
    uses_name_identity = False
    identity_kind = "espn_id"

    def capabilities(self, league_info: Optional[LeagueInfo] = None) -> ProviderCapabilities:
        return espn_capabilities(league_info.sport if league_info is not None else "nba")

    async def validate_league(self, league_info: LeagueInfo, team_id: int | None = None):
        from services.leagues.espn_service import EspnService

        return await EspnService.check_league(league_info)

    async def get_free_agents(
        self, league_info: LeagueInfo, count: int, *, team_id: int | None = None, league_now: LeagueNow | None = None
    ):
        from services.leagues.espn_service import EspnService

        return await EspnService.get_free_agents(league_info, count, league_now=league_now)

    async def get_matchup(
        self,
        league_info: LeagueInfo,
        avg_window: str,
        *,
        team_id: int | None = None,
        scoring: ResolvedScoring | None = None,
        ahead: int | None = None,
        league_now: LeagueNow | None = None,
    ):
        from services.leagues.espn_service import EspnService

        before = (league_info.espn_team_id, league_info.team_name)
        resp = await EspnService.get_matchup_data(league_info, avg_window, scoring=scoring, ahead=ahead,
                                                  league_now=league_now)
        await _remember_espn_identity(team_id, before, league_info)
        return resp

    async def fetch_league_settings(self, league_info, *, team_id=None, payload=None):
        from services.leagues.providers.http import provider_get
        from services.scoring.providers.espn_settings import parse_espn_settings
        from utils.constants import espn_league_url

        if payload is None:
            payload = await provider_get(
                "espn",
                espn_league_url(league_info),
                params={"view": "mSettings"},
                cookies={"espn_s2": league_info.espn_s2, "SWID": league_info.swid},
                expect_key="settings",
            )
        parsed = parse_espn_settings(payload, get_sport(league_info.sport))
        if not parsed.provider_league_id:
            parsed.provider_league_id = str(league_info.league_id)
        if not parsed.season:
            parsed.season = int(league_info.year)
        return parsed

    async def read_lineup(self, team_id, league_info, *, fallback_slot_counts=None, now=None, scoring_period_id=None,
                          with_values=True, league_now=None):
        from services.leagues.lineup_read_service import LineupReadService

        return await LineupReadService.read(
            team_id, league_info, fallback_slot_counts=fallback_slot_counts, now=now,
            scoring_period_id=scoring_period_id, with_values=with_values, league_now=league_now,
        )

    async def add_lineup_values(self, team_id, league_info, state):
        from services.leagues.lineup_read_service import LineupReadService

        return await LineupReadService.add_values(team_id, league_info, state)

    async def player_pool_entries(self, league_info, player_ids, *, scoring_period_id=None):
        from services.leagues.espn_service import EspnService

        return await EspnService.get_player_pool_entries(
            league_info, list(player_ids), scoring_period_id=scoring_period_id
        )

    async def waiver_claims(self, league_info, state, *, scoring_period_id=None):
        from services.leagues import espn_claims

        return await espn_claims.read(league_info, state.espn_team_id, scoring_period_id=scoring_period_id)

    def nba_ids(self, players: Sequence[Any], facts: SportFacts = BASKETBALL) -> dict[object, int]:
        return dict(facts.player_ids([player.player_id for player in players]))

    def player_value_keys(self, players: Sequence[PlayerResp]) -> dict[str, object]:
        return {"espn_ids": [player.player_id for player in players]}

    def player_value_key(self, player: PlayerResp) -> object:
        return player.player_id


class YahooAdapter:
    provider = FantasyProvider.YAHOO
    uses_name_identity = True
    identity_kind = "name"

    def capabilities(self, league_info: Optional[LeagueInfo] = None) -> ProviderCapabilities:
        return YAHOO_CAPABILITIES

    async def validate_league(self, league_info: LeagueInfo, team_id: int | None = None):
        from services.leagues.yahoo_service import YahooService

        return await YahooService.check_league(league_info, team_id)

    async def get_free_agents(
        self, league_info: LeagueInfo, count: int, *, team_id: int | None = None, league_now: LeagueNow | None = None
    ):
        from services.leagues.yahoo_service import YahooService

        return await YahooService.get_free_agents(league_info, count, team_id)

    async def get_matchup(
        self,
        league_info: LeagueInfo,
        avg_window: str,
        *,
        team_id: int | None = None,
        scoring: ResolvedScoring | None = None,
        ahead: int | None = None,
        league_now: LeagueNow | None = None,
    ):
        from services.leagues.yahoo_service import YahooService

        if ahead is not None:
            raise NotFoundError("UPCOMING_WEEKS_ESPN_ONLY", "Later weeks are read for ESPN teams only")
        return await YahooService.get_matchup_data(
            league_info, avg_window, team_id, scoring=scoring
        )

    async def fetch_league_settings(self, league_info, *, team_id=None, payload=None):
        from services.scoring.providers.yahoo_settings import fetch_yahoo_league_settings, parse_yahoo_settings
        from services.leagues.yahoo_service import YahooService

        token = await YahooService._ensure_valid_token(league_info, team_id)
        league_key = league_info.yahoo_team_key.rsplit(".t.", 1)[0]
        return parse_yahoo_settings(await fetch_yahoo_league_settings(token, league_key), season=int(league_info.year))

    async def read_lineup(self, team_id, league_info, *, fallback_slot_counts=None, now=None, scoring_period_id=None,
                          with_values=True, league_now=None):
        raise ProviderCapabilityMissing(self.provider, "lineup_editing")

    async def add_lineup_values(self, team_id, league_info, state):
        raise ProviderCapabilityMissing(self.provider, "lineup_editing")

    async def player_pool_entries(self, league_info, player_ids, *, scoring_period_id=None):
        raise ProviderCapabilityMissing(self.provider, "roster_changes")

    async def waiver_claims(self, league_info, state, *, scoring_period_id=None):
        raise ProviderCapabilityMissing(self.provider, "roster_changes")

    def nba_ids(self, players: Sequence[Any], facts: SportFacts = BASKETBALL) -> dict[object, int]:
        from services.leagues.providers.identity import nba_ids_by_name

        return nba_ids_by_name([self.player_value_key(player) for player in players])

    def player_value_keys(self, players: Sequence[PlayerResp]) -> dict[str, object]:
        return {"names": [(player.name, player.team) for player in players]}

    def player_value_key(self, player: PlayerResp) -> object:
        return normalize_name(player.name)


_ADAPTERS: dict[FantasyProvider, FantasyProviderAdapter] = {
    FantasyProvider.ESPN: EspnAdapter(),
    FantasyProvider.YAHOO: YahooAdapter(),
}


def get_provider_adapter(provider: FantasyProvider | str) -> FantasyProviderAdapter:
    """Return the adapter for a provider enum or serialized provider name."""
    return _ADAPTERS[FantasyProvider(provider)]
