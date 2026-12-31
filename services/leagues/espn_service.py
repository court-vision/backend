from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Any, Mapping, Optional, Sequence

from cv_core.nba_calendar import EASTERN
from cv_core.errors import BadRequestError
from cv_core.logging import get_logger
from cv_core.sports import NBA, Sport, get_sport
from db.base import run_db
from services.leagues import espn_trim
from cv_core.espn_vocab import find_espn_team
from services.leagues.matchup_days import comparison_to_schema
from services.leagues.providers.http import provider_get
from services.leagues.providers.vocab import espn_injury_status
from services.scoring.player_value_service import PlayerValueService
from services.scoring.limits import least_of, matchup_limit, matchup_minimum, most_of, so_far, used_today
from services.scoring.models import CategoryTeamScoreData, Counts
from services.scoring.providers.espn_settings import parse_espn_category_score
from services.scoring.resolver import ResolvedScoring, resolve_scoring
from services.sports import facts_for
from schemas.matchup import CategoryTeamScore
import json
from schemas.espn import ValidateLeagueResp, PlayerResp, LeagueInfo, TeamDataResp
from schemas.matchup import MatchupResp, MatchupData, MatchupTeamResp, MatchupPlayerResp
from utils.constants import espn_league_url
from cv_core.espn_vocab import first_values
from schemas.common import ApiStatus

if TYPE_CHECKING:
    from services.leagues.league_reader import LeagueNow

# The days behind a category league's average lines, by the window asked for; "season" is all of it
WINDOW_DAYS = {"last_7": 7, "last_14": 14, "last_30": 30}

# ESPN's pool-entry `status` -> the acquisition status we expose. ONTEAM (or a
# missing status) maps to nothing: the player is not in the free-agent pool.
ACQUISITION_STATUS = {"FREEAGENT": "free_agent", "WAIVERS": "waivers"}

# ESPN's account ("fan") API: one ESPN account, looked up by its SWID, with its
# fantasy entries. It answers 200 for any SWID it knows whatever the cookies, so
# it proves the account exists but not that the cookies work -- see
# connection_service._check_espn_cookies. Its server answers an unencoded `{`
# with 400; httpx percent-encodes the braces.
ESPN_FAN_ENDPOINT = "https://fan.api.espn.com/apis/v2/fans/{}"
ESPN_ACCOUNT_NOT_FOUND = "ESPN_ACCOUNT_NOT_FOUND"


def _pool_entry(data: dict) -> dict:
    """The playerPoolEntry level of an ESPN entry: a free-agent listing IS the pool
    entry; a roster entry wraps one under `playerPoolEntry`."""
    return data.get('playerPoolEntry') or data if 'playerPoolEntry' in data else data


def waiver_date(ms: Optional[int]) -> Optional[date]:
    """ESPN's `waiverProcessDate` (ms epoch) as the ET fantasy day the claim window closes."""
    if not ms:
        return None
    try:
        return datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc).astimezone(EASTERN).date()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


@dataclass(frozen=True)
class PoolEntry:
    """A player as ESPN's pool sees him right now — the answer `get_player_pool_entries`
    gives a roster transaction before it is sent."""
    player_id: int
    status: Optional[str]            # FREEAGENT | WAIVERS | ONTEAM (None when ESPN omits it)
    on_team_id: int                  # 0 when unrostered
    roster_locked: bool
    name: str
    pro_team: str
    waivers_until: Optional[date] = None


# The keys Player finds by search (json_parsing's first match), all read in one walk
_PLAYER_KEYS = ('fullName', 'id', 'defaultPositionId', 'eligibleSlots', 'proTeamId')


class Player(object):
    '''Player are part of team'''
    def __init__(self, data, sport: Sport = NBA):
        found = first_values(data, _PLAYER_KEYS)

        def first(key):
            return found.get(key, [])   # what json_parsing answers when nothing matches

        self.name = first('fullName')
        self.playerId = first('id')
        self.defaultPositionId = first('defaultPositionId')
        self.eligibleSlots = [sport.slot_names.get(slot, str(slot)) for slot in first('eligibleSlots')]
        self.proTeam = sport.pro_teams[first('proTeamId')]
        player = data['playerPoolEntry']['player'] if 'playerPoolEntry' in data else data['player']
        self.injuryStatus = espn_injury_status(player, data)
        self.injured = player.get('injured', False)

        # Pool-entry level (probed 2026-09-09): status FREEAGENT | WAIVERS | ONTEAM, onTeamId (0 =
        # unrostered), rosterLocked, and waiverProcessDate (ms epoch) while on waivers.
        pool = _pool_entry(data)
        self.poolStatus = pool.get('status') if isinstance(pool.get('status'), str) else None
        self.waiverProcessDate = waiver_date(pool.get('waiverProcessDate'))

    def __repr__(self):
        return f'Player({self.name})'


class EspnService:
    
    @staticmethod
    async def check_league(league_info: LeagueInfo) -> ValidateLeagueResp:
        # Team names + league settings are all validation (and league sync) need.
        params = {
            'view': ['mTeam', 'mSettings']
        }

        # Clean the input just in case it is what is making mobile requests fail
        league_info.year = int(league_info.year)
        league_info.league_id = int(league_info.league_id)
        league_info.team_name = league_info.team_name.strip(" \t\n\r")
        league_info.espn_s2 = (league_info.espn_s2 or "").strip(" \t\n\r")
        league_info.swid = (league_info.swid or "").strip(" \t\n\r")

        endpoint = espn_league_url(league_info)

        # Rejected cookies (403 PROVIDER_AUTH_EXPIRED), an unknown league (400 LEAGUE_NOT_FOUND) and an
        # ESPN outage (502/504) raise from provider_get; only "this team isn't in the league" is valid=False.
        data = await provider_get("espn", endpoint, params=params, cookies=EspnService._cookies(league_info), expect_key="teams")
        if EspnService.resolve_team(league_info, data['teams']) is not None:
            # league_payload is excluded from serialization; LeagueService reuses it for settings sync
            return ValidateLeagueResp(status=ApiStatus.SUCCESS, valid=True, message="Team found", league_payload=data)
        teams = [team['name'] for team in data['teams']]
        return ValidateLeagueResp(
            status=ApiStatus.SUCCESS, valid=False, error_code="TEAM_NAME_NOT_IN_LEAGUE",
            message=f"Team '{league_info.team_name}' not found in league {league_info.league_id}; teams: {', '.join(teams)}",
        )

    @staticmethod
    def resolve_team(league_info: LeagueInfo, teams: list[dict]) -> Optional[dict]:
        """The user's team in `teams` (see find_espn_team), or None.

        Brings `league_info` up to date with what ESPN calls the team now, so a
        caller that persists it (add, update, the adapter's heal) stores the
        id and the current name instead of a name the user has since changed.
        """
        team = find_espn_team(
            teams,
            team_name=league_info.team_name,
            espn_team_id=league_info.espn_team_id,
            swid=league_info.swid,
        )
        if team is not None:
            if team.get('id') is not None:
                league_info.espn_team_id = int(team['id'])
            if (team.get('name') or '').strip():
                league_info.team_name = team['name'].strip()
        return team

    @staticmethod
    def _cookies(league_info: LeagueInfo) -> dict:
        return {'espn_s2': league_info.espn_s2, 'SWID': league_info.swid}

    @staticmethod
    async def fetch_league(
        league_info: LeagueInfo, views: list[str], *, expect_key: str = "teams",
        scoring_period_id: Optional[int] = None,
        roster_for: Optional[Sequence[int]] = None, headers: Optional[Mapping[str, str]] = None,
    ) -> dict:
        """One authenticated read of the league endpoint with the given ESPN views.

        `scoring_period_id` reads that ESPN day instead of the current one (rosters
        come back as set for that day). ESPN echoes it as the top-level
        `scoringPeriodId` and answers 200 for any number, even past the season's
        `status.finalScoringPeriod`; `status.latestScoringPeriod` stays today's.

        `roster_for` limits mRoster to those ESPN team ids (`services.leagues.espn_trim`):
        the other teams come back without `roster`, and so does every team when an
        id is not in the league, which the caller checks with `rosters_included`.
        `headers` carries a filter of the schedule (`services.leagues.espn_trim`).
        """
        params: dict = {'view': list(views)}
        if scoring_period_id:
            params['scoringPeriodId'] = int(scoring_period_id)
        if roster_for:
            params.update(espn_trim.roster_params(roster_for))
        return await provider_get(
            "espn",
            espn_league_url(league_info),
            params=params,
            cookies=EspnService._cookies(league_info),
            expect_key=expect_key,
            **({"headers": dict(headers)} if headers else {}),
        )

    @staticmethod
    async def fetch_fan(espn_s2: str, swid: str) -> dict:
        """The ESPN account behind a SWID, read with that account's cookies.

        ESPN answers 200 for any SWID it knows, whatever the cookies: `anon:
        true` in the body marks a read it treated as logged out, and
        `preferences` lists the account's fantasy entries. A 404 -- no account
        with that SWID -- raises BadRequestError ESPN_ACCOUNT_NOT_FOUND; an
        outage raises from provider_get as for any ESPN read.
        """
        return await provider_get(
            "espn",
            ESPN_FAN_ENDPOINT.format(swid),
            cookies={"espn_s2": espn_s2, "SWID": swid},
            not_found=BadRequestError(
                ESPN_ACCOUNT_NOT_FOUND,
                "ESPN doesn't recognize that SWID — copy both cookies from ESPN again",
            ),
        )

    @staticmethod
    async def fetch_league_settings(espn_s2: str, swid: str, season: int, league_id: int, sport: Sport = NBA) -> dict:
        """One league's settings (mSettings), read with these cookies.

        Its `isPublic` says whether the read proved anything about them: ESPN
        shows a public league to anyone, and refuses a private one (401/403 ->
        ProviderAuthError) unless the cookies are good.
        """
        data = await provider_get(
            "espn",
            sport.espn_league_url(season, league_id),
            params={"view": ["mSettings"]},
            cookies={"espn_s2": espn_s2, "SWID": swid},
            expect_key="settings",
        )
        return data["settings"]

    @staticmethod
    def _scoring_for(league_info: LeagueInfo) -> ResolvedScoring:
        """The league's resolved scoring (honouring the team's scoring_preview); the
        default points scoring if the lookup fails, so ESPN data is still served."""
        try:
            return PlayerValueService.scoring_for(league_info)
        except Exception as exc:
            get_logger().warning("espn_scoring_resolve_failed", league_id=league_info.league_id, error=str(exc))
            return resolve_scoring(None, getattr(league_info, "scoring_preview", None))

    @staticmethod
    async def _prices(league_info: LeagueInfo, espn_ids: list[int], *, caller: str, days=(),
                      scoring: Optional[ResolvedScoring] = None):
        """Players' prices off the pricing engine by ESPN id (`services.numbers.stream_rank.roster_prices`):
        the per-game figure every read here shows (Rust plan step 7e). None when the features
        service can't answer: the read goes on without figures, never fails on them."""
        from services.numbers import stream_rank

        try:
            return await stream_rank.roster_prices(league_info, espn_ids, days=days, resolved=scoring,
                                                   context={"caller": caller})
        except Exception as exc:
            get_logger().warning("espn_prices_failed", caller=caller, error=f"{type(exc).__name__}: {exc}")
            return None

    @staticmethod
    def _to_player_resps(players: list["Player"], prices, value_kind: str, sport: Sport = NBA) -> list[PlayerResp]:
        """PlayerResps with `avg_points` the pricing engine's per-game price, the same for every
        provider: fantasy points under the league's weights, or the category value in an H2H
        category league (`value_kind`; `prices`: a `stream_rank.RosterPrices`, None when it couldn't
        answer). A player it doesn't price has none: no stored average stands in (step 7e).
        """
        out: list[PlayerResp] = []
        for player in players:
            per_game = prices.per_game(player.playerId) if prices is not None else None
            avg_points, source = (per_game, "engine") if per_game is not None else (0.0, None)
            out.append(PlayerResp(
                player_id=player.playerId,
                name=player.name,
                avg_points=avg_points,
                team=player.proTeam,
                valid_positions=facts_for(sport).seats(player.eligibleSlots),
                injured=player.injured,
                injury_status=player.injuryStatus if player.injuryStatus and player.injuryStatus != "ACTIVE" else None,
                value_kind=value_kind,
                value_source=source,
                acquisition_status=ACQUISITION_STATUS.get(player.poolStatus or ""),
                waivers_until=player.waiverProcessDate,
                default_position_id=player.defaultPositionId,
            ))
        return out

    @staticmethod
    async def get_free_agents(league_info: LeagueInfo, fa_count: int, *,
                              league_now: Optional["LeagueNow"] = None) -> TeamDataResp:
        """The `fa_count` most-owned free agents and waiver claims: the market's read. With `league_now`
        (services/leagues/league_reader.py) they are its own, and ESPN isn't read unless it keeps fewer than that."""
        kept = league_now.most_owned(fa_count) if league_now is not None else None
        if kept is not None:
            return TeamDataResp(status=ApiStatus.SUCCESS, message="Free agents fetched successfully",
                                data=await EspnService._priced(league_info, kept))
        filters = {"players":{"filterStatus":{"value":["FREEAGENT","WAIVERS"]},"filterSlotIds":{"value":[]},"limit":fa_count,"sortPercOwned":{"sortPriority":1,"sortAsc":False},"sortDraftRanks":{"sortPriority":100,"sortAsc":True,"value":"STANDARD"}}}
        return TeamDataResp(
            status=ApiStatus.SUCCESS,
            message="Free agents fetched successfully",
            data=await EspnService._free_agents(league_info, filters),
        )

    @staticmethod
    async def get_free_agents_by_ids(league_info: LeagueInfo, player_ids: list[int]) -> TeamDataResp:
        """The free agents and waiver claims among specific ESPN ids, built as `get_free_agents`
        builds its players; a rostered or unknown id is simply absent. For a player named
        outside the market's read, which is ESPN's most-owned `fa_count`. The same `filterIds`
        read as `get_player_pool_entries` (a sort, since ESPN refuses `limit` without one),
        with the pool status checked here rather than asked of the filter."""
        ids = sorted({int(i) for i in player_ids})
        if not ids:
            return TeamDataResp(status=ApiStatus.SUCCESS, message="No players asked for", data=[])
        filters = {"players": {"filterIds": {"value": ids}, "limit": len(ids),
                               "sortPercOwned": {"sortPriority": 1, "sortAsc": False}}}
        players = await EspnService._free_agents(league_info, filters)
        return TeamDataResp(
            status=ApiStatus.SUCCESS,
            message="Free agents fetched successfully",
            data=[p for p in players if p.acquisition_status in ("free_agent", "waivers")],
        )

    @staticmethod
    async def _free_agents(league_info: LeagueInfo, filters: dict) -> list[PlayerResp]:
        params = {
            'view': 'kona_player_info',
            'scoringPeriodId': 0,
        }
        # Only the season's totals ride along: with every split ESPN sends unasked, the payload
        # is three times the size (services.leagues.espn_trim). `Player` reads none of them.
        players_filter = {**filters["players"], **espn_trim.season_totals(league_info.year)}
        headers = {'x-fantasy-filter': json.dumps({**filters, "players": players_filter})}

        endpoint = espn_league_url(league_info)
        data = await provider_get("espn", endpoint, params=params, headers=headers,
                            cookies=EspnService._cookies(league_info), expect_key="players")
        return await EspnService._priced(league_info, data['players'])

    @staticmethod
    async def _priced(league_info: LeagueInfo, pool: Sequence[Mapping[str, Any]]) -> list[PlayerResp]:
        """ESPN's player pool entries as the players every read here answers with."""
        sport = get_sport(league_info.sport)
        players = [Player(player, sport) for player in pool]
        scoring = await run_db("espn.free_agent_scoring", EspnService._scoring_for, league_info)
        prices = await EspnService._prices(league_info, [p.playerId for p in players], caller="free_agents",
                                           scoring=scoring)
        return EspnService._to_player_resps(players, prices, PlayerValueService.value_kind_for(scoring), sport)

    @staticmethod
    async def get_player_pool_entries(
        league_info: LeagueInfo, player_ids: list[int], *, scoring_period_id: Optional[int] = None,
    ) -> dict[int, PoolEntry]:
        """The pool entries for specific ESPN player ids, keyed by id (ids ESPN does not
        know are simply absent).

        Same read as `get_free_agents` with a `filterIds` filter. Two things the
        2026-09-09 probe fixed: ESPN refuses `limit` without a sort
        (FILTER_LIMIT_MISSING_SORT), and with `scoringPeriodId=0` it reports every
        entry as rosterLocked/lineupLocked — so pass the board's real period (or
        none) whenever the locks matter.
        """
        ids = sorted({int(i) for i in player_ids})
        if not ids:
            return {}
        params: dict = {'view': 'kona_player_info'}
        if scoring_period_id:
            params['scoringPeriodId'] = int(scoring_period_id)
        filters = {"players": {"filterIds": {"value": ids}, "limit": len(ids),
                               "sortPercOwned": {"sortPriority": 1, "sortAsc": False}}}
        headers = {'x-fantasy-filter': json.dumps(filters)}

        endpoint = espn_league_url(league_info)
        data = await provider_get("espn", endpoint, params=params, headers=headers,
                                  cookies=EspnService._cookies(league_info), expect_key="players")

        sport = get_sport(league_info.sport)
        out: dict[int, PoolEntry] = {}
        for entry in data.get('players') or []:
            player = entry.get('player') or {}
            pid = int(entry.get('id') or player.get('id') or 0)
            if not pid:
                continue
            team = sport.pro_teams.get(player.get('proTeamId', 0), 'FA')
            out[pid] = PoolEntry(
                player_id=pid,
                status=entry.get('status') if isinstance(entry.get('status'), str) else None,
                on_team_id=int(entry.get('onTeamId') or 0),
                roster_locked=bool(entry.get('rosterLocked', False)),
                name=player.get('fullName') or str(pid),
                pro_team=team,
                waivers_until=waiver_date(entry.get('waiverProcessDate')),
            )
        return out

    @staticmethod
    async def get_matchup_data(
        league_info: LeagueInfo,
        avg_window: str = "season",
        scoring: ResolvedScoring | None = None,
        ahead: int | None = None,
        *,
        league_now: Optional["LeagueNow"] = None,
    ) -> MatchupResp:
        """
        A team's matchup, from ESPN's API: the one under way, or a later one of the season.

        Args:
            league_info: League credentials and team info
            avg_window: What a category league's projection averages (season, last_7, last_14, last_30)
            ahead: A matchup period after the one under way: that week's opponent and days, with
                both rosters as they are now. Its `projected_score` is no forecast: it lacks who is
                hurt now and the nights past the engine's reach. The features service projects a week
            league_now: The league as our copy has it (services/leagues/league_reader.py), and ESPN isn't read

        Returns:
            MatchupResp with the matchup's data including both teams and projections;
            SUCCESS with data=None when there is no matchup (bye week / offseason / a playoff
            round ESPN hasn't seeded).

        Raises:
            BadRequestError (TEAM_NAME_NOT_IN_LEAGUE) when the stored team name is not in the
            league, or (WEEK_NOT_AHEAD) when `ahead` has started or the league doesn't play it;
            ProviderAuthError / ProviderError / ProviderTimeout from provider_get.
        """
        scoring = scoring or resolve_scoring(None)
        sport = get_sport(league_info.sport)
        facts = facts_for(sport)
        cookies = {
            'espn_s2': league_info.espn_s2,
            'SWID': league_info.swid
        }
        endpoint = espn_league_url(league_info)

        async def ask(pair: Optional[espn_trim.MatchupPair]) -> dict:
            # With the matchup this team was last read in: only its two rosters and that
            # matchup's schedule entry (services.leagues.espn_trim), checked below; else the whole league.
            params: dict = {'view': ['mTeam', 'mRoster', 'mMatchup', 'mSettings', 'mSchedule']}
            headers = None
            if pair is not None:
                params.update(espn_trim.roster_params((pair.ours, pair.opponent)))
                headers = espn_trim.schedule_filter(pair.matchup_period_id, pair.ours)
            return await provider_get("espn", endpoint, params=params, headers=headers, cookies=cookies,
                                      expect_key="teams")

        async def read() -> dict:
            pair = espn_trim.recall_pair(league_info, ahead)
            answer = await ask(pair)
            if pair is not None and not espn_trim.pair_holds(answer, pair, ahead=ahead is not None):
                get_logger().info("espn_matchup_pair_moved", league_id=league_info.league_id,
                                  matchup_period=pair.matchup_period_id,
                                  current=(answer.get('status') or {}).get('currentMatchupPeriod'))
                answer = await ask(None)
            return answer

        data = league_now.payload if league_now is not None else await read()

        # The matchup period: ESPN's current one, or the later one asked for
        status = data.get('status', {})
        latest_scoring_period = status.get('latestScoringPeriod')
        current_period = status.get('currentMatchupPeriod', 1)
        matchup_period = current_period if ahead is None else ahead

        # Resolve matchup period dates via ESPN's scoring period map (handles playoffs).
        # During playoffs, one matchup period spans multiple scoring periods (e.g., [21, 22]).
        league_settings = data.get('settings', {})
        matchup_period_map = league_settings.get('scheduleSettings', {}).get('matchupPeriods', {})
        if ahead is not None:
            if ahead <= current_period or str(ahead) not in matchup_period_map:
                raise BadRequestError("WEEK_NOT_AHEAD", f"Week {ahead} isn't a later week of this league's season")
            matchup_dates = facts.matchup_dates(matchup_period_map, ahead, None)
        else:
            # matchupPeriods values are WEEK ids; status.latestScoringPeriod is a
            # DAY index. The resolver indexes the weekly ids into our calendar and
            # falls back to the calendar week containing the day if they disagree.
            matchup_dates = facts.matchup_dates(matchup_period_map, matchup_period, latest_scoring_period)
        matchup_start_date = matchup_dates[0] if matchup_dates else None
        matchup_end_date = matchup_dates[1] if matchup_dates else None

        # Find our team
        teams = data.get('teams', [])
        our_team = EspnService.resolve_team(league_info, teams)
        our_team_id = our_team.get('id') if our_team else None

        if not our_team:
            raise BadRequestError(
                "TEAM_NAME_NOT_IN_LEAGUE",
                f"Team '{league_info.team_name}' not found in league {league_info.league_id}",
            )

        # Find the period's matchup in the schedule
        schedule = data.get('schedule', [])
        current_matchup = None
        opponent_team_id = None

        for matchup in schedule:
            if matchup.get('matchupPeriodId') == matchup_period:
                home_team_id = matchup.get('home', {}).get('teamId')
                away_team_id = matchup.get('away', {}).get('teamId')

                if home_team_id == our_team_id:
                    current_matchup = matchup
                    opponent_team_id = away_team_id
                    break
                elif away_team_id == our_team_id:
                    current_matchup = matchup
                    opponent_team_id = home_team_id
                    break

        if not current_matchup:
            # An empty state, not a failure (bye week / offseason): 200 with data: null
            espn_trim.forget_pair(league_info, our_team_id, ahead)
            return MatchupResp(
                status=ApiStatus.SUCCESS,
                message="No current matchup found (possibly bye week)" if ahead is None
                else f"Week {ahead} has no opponent yet",
                data=None
            )

        # Find opponent team
        opponent_team = None
        for team in teams:
            if team.get('id') == opponent_team_id:
                opponent_team = team
                break

        if not opponent_team:
            espn_trim.forget_pair(league_info, our_team_id, ahead)
            return MatchupResp(
                status=ApiStatus.SUCCESS,
                message="Opponent team not found for this matchup period",
                data=None
            )
        espn_trim.remember_pair(league_info, matchup_period, our_team_id, opponent_team_id,
                                ahead=ahead is not None)

        # Extract current scores
        home_data = current_matchup.get('home', {})
        away_data = current_matchup.get('away', {})

        is_home = home_data.get('teamId') == our_team_id
        our_side, opponent_side = (home_data, away_data) if is_home else (away_data, home_data)
        our_settled = facts.settled(our_side, latest_scoring_period)
        opponent_settled = facts.settled(opponent_side, latest_scoring_period)
        our_score = our_side.get('totalPoints', 0) if our_settled is None else our_settled
        opponent_score = opponent_side.get('totalPoints', 0) if opponent_settled is None else opponent_settled

        your_cat = opp_cat = None
        if scoring.is_categories:
            your_cat = parse_espn_category_score(our_side, sport) or CategoryTeamScoreData(totals={})
            opp_cat = parse_espn_category_score(opponent_side, sport) or CategoryTeamScoreData(totals={})

        # Build roster responses
        def _entry_player(entry: dict) -> dict:
            return entry.get('playerPoolEntry', {}).get('player', {}) or entry.get('player', {})

        # Both rosters priced by the pricing engine in one call (Rust plan step 7e): each player's
        # per-game figure (the category value in a category league) and his expected points on each
        # day left in the matchup period (a playoff round can span two weeks), which the projection sums.
        today = facts.today()
        week = facts.week_of(today) if matchup_dates is None else None
        span = matchup_dates or ((week["start_date"], week["end_date"]) if week else None)
        days_left = [] if span is None else [day for day in facts.days(*span) if day >= today]
        espn_ids = [
            _entry_player(entry).get('id', 0)
            for team_data in (our_team, opponent_team)
            for entry in team_data.get('roster', {}).get('entries', [])
        ]
        prices = await EspnService._prices(league_info, espn_ids, caller="matchup", days=days_left, scoring=scoring)

        # Terminal panels navigate by NBA player ID; ESPN rosters carry ESPN's.
        nba_ids = prices.nba_ids if prices is not None else await run_db("espn.matchup_nba_ids", facts.player_ids, espn_ids)
        # A category league's projected comparison adds each player's average line for each of his games left
        averages = await run_db("espn.matchup_averages", facts.averages, list(nba_ids.values()),
                                WINDOW_DAYS.get(avg_window)) if scoring.is_categories else {}

        def build_roster(team_data: dict) -> tuple[list[MatchupPlayerResp], float, list]:
            """Build roster list and calculate projected score."""
            roster_entries = team_data.get('roster', {}).get('entries', [])
            players = []
            projected_total = 0.0
            proj_inputs = []

            for entry in roster_entries:
                player_data = _entry_player(entry)

                player_id = player_data.get('id', 0)
                name = player_data.get('fullName', 'Unknown')
                pro_team_id = player_data.get('proTeamId', 0)
                team_abbrev = sport.pro_teams.get(pro_team_id, 'FA')

                position = sport.position(player_data.get('defaultPositionId')) or ''
                lineup_slot_id = entry.get('lineupSlotId', 0)
                lineup_slot = sport.slot_names.get(lineup_slot_id, '')

                injured = player_data.get('injured', False)
                injury_status = player_data.get('injuryStatus')

                nba_id = nba_ids.get(player_id)
                avg_line = averages.get(nba_id) if nba_id is not None else None
                # His price off the pricing engine; one it doesn't price counts nothing
                priced = prices.priced.get(player_id) if prices is not None else None
                per_game = priced.per_game if priced is not None else None
                avg_points = per_game if per_game is not None else 0.0
                value_source = "engine" if per_game is not None else None
                left = prices.left(player_id) if prices is not None else 0.0

                # Calculate games remaining for this player using schedule service
                games_remaining = facts.games_left(team_abbrev, matchup_dates, under_way=ahead is None)

                # Only add to projection if not on IR and not injured: each game left at what
                # the engine expects him to score that night
                counts_toward_projection = lineup_slot not in ('IR', '') and not injured
                if sport.lineup_period == "week":       # a week's bench stays there; a day's plays the next
                    counts_toward_projection = lineup_slot_id in sport.active_slot_ids
                if counts_toward_projection:
                    projected_total += left
                if avg_line is not None:
                    # only what counts in his slot, where he has one that counts
                    line = Counts(sport.counted(avg_line, lineup_slot_id)) if isinstance(avg_line, Counts) else avg_line
                    proj_inputs.append((line, games_remaining, counts_toward_projection))

                player = MatchupPlayerResp(
                    player_id=player_id,
                    nba_player_id=nba_id,
                    name=name,
                    team=team_abbrev,
                    position=position,
                    lineup_slot=lineup_slot,
                    avg_points=avg_points,
                    projected_points=round(left, 2),
                    games_remaining=games_remaining,
                    injured=injured,
                    injury_status=injury_status
                )
                player._value_source, player._sent = value_source, facts.sent_by(player_data)
                players.append(player)

            return players, projected_total, proj_inputs

        our_roster, our_projected, our_inputs = build_roster(our_team)
        opponent_roster, opponent_projected, opp_inputs = build_roster(opponent_team)

        category_comparison = projected_category_comparison = None
        your_cat_schema = opp_cat_schema = None
        if scoring.is_categories and scoring.categories is not None:
            cats = scoring.categories
            current_cmp = cats.compare(your_cat.totals, opp_cat.totals)
            if (your_cat.wins + your_cat.losses + your_cat.ties) == 0:
                your_cat.wins, your_cat.losses, your_cat.ties = current_cmp.wins, current_cmp.losses, current_cmp.ties
                opp_cat.wins, opp_cat.losses, opp_cat.ties = current_cmp.losses, current_cmp.wins, current_cmp.ties
            proj_cmp = cats.compare(cats.project(your_cat, our_inputs), cats.project(opp_cat, opp_inputs))
            category_comparison = comparison_to_schema(current_cmp)
            projected_category_comparison = comparison_to_schema(proj_cmp)
            your_cat_schema = CategoryTeamScore(**your_cat.__dict__)
            opp_cat_schema = CategoryTeamScore(**opp_cat.__dict__)
            # Scalars keep the frontend contract: categories won now / projected
            our_score, opponent_score = float(your_cat.wins), float(your_cat.losses)
            our_final_projection, opponent_final_projection = float(proj_cmp.wins), float(proj_cmp.losses)
            projected_margin = float(proj_cmp.wins - proj_cmp.losses)
        else:
            # Add current scores to projections
            our_final_projection = our_score + our_projected
            opponent_final_projection = opponent_score + opponent_projected
            projected_margin = round(abs(our_final_projection - opponent_final_projection), 2)

        # Determine winner
        if our_final_projection > opponent_final_projection:
            projected_winner = our_team.get('name', 'Your Team')
        elif opponent_final_projection > our_final_projection:
            projected_winner = opponent_team.get('name', 'Opponent')
        else:
            projected_winner = "Tie"

        # Our calendar week containing the period start (what the optimizer indexes by)
        _week = facts.week_of(matchup_start_date) if matchup_start_date else None
        schedule_week = _week["matchup_number"] if _week else None

        # Build response
        matchup_data = MatchupData(
            sport=sport.key,
            matchup_period=matchup_period,
            schedule_week=schedule_week,
            matchup_period_start=matchup_start_date.isoformat() if matchup_start_date else "",
            matchup_period_end=matchup_end_date.isoformat() if matchup_end_date else "",
            your_team=MatchupTeamResp(
                team_name=our_team.get('name', 'Your Team'),
                team_id=our_team_id,
                current_score=round(our_score, 2),
                projected_score=round(our_final_projection, 2),
                roster=our_roster,
                categories=your_cat_schema,
            ),
            opponent_team=MatchupTeamResp(
                team_name=opponent_team.get('name', 'Opponent'),
                team_id=opponent_team_id,
                current_score=round(opponent_score, 2),
                projected_score=round(opponent_final_projection, 2),
                roster=opponent_roster,
                categories=opp_cat_schema,
            ),
            projected_winner=projected_winner,
            projected_margin=projected_margin,
            scoring_period_id=latest_scoring_period,
            scoring_period_source="provider" if latest_scoring_period else "unknown",
            scoring_format=scoring.format,
            settings_synced=scoring.settings_synced,
            category_comparison=category_comparison,
            projected_category_comparison=projected_category_comparison,
            # a category league projects on its players' averages; a points league on the engine's prices
            projection_available=prices is not None or scoring.is_categories,
        )

        most, least = most_of(league_settings, sport), least_of(league_settings, sport)
        if most is not None and span is not None:
            on = span[0] <= today <= span[1]        # today's starts are none of a later week's
            matchup_data.limit = matchup_limit(most, sport, len(facts.days(*span)), (our_side, opponent_side), [
                used_today(facts, side, today, most.stat) if on else 0.0 for side in (our_roster, opponent_roster)])
        if least is not None and scoring.is_categories:
            matchup_data.minimum = matchup_minimum(least, scoring, (so_far(your_cat, least.stat), so_far(opp_cat, least.stat)))
        matchup_data.your_team._settled = our_settled
        matchup_data.opponent_team._settled = opponent_settled
        return MatchupResp(
            status=ApiStatus.SUCCESS,
            message="Matchup data fetched successfully",
            data=matchup_data
        )
