"""Rendered-response caches for the public reads Scout and Week make.

The same mechanism as rankings (core/cache.py stores the bytes, core/http_cache.py
answers with an ETag, a 304 and `Cache-Control: public`), applied to the player
and team sheets, games and schedule weeks. Before this, only rankings sent cache
headers, so every reload or revisit of a Scout sheet re-paid each round trip
(about 100 ms per request from the US West Coast) for data that changes a few
times a day, and every player open re-ran the league-wide percentile aggregate.

TTL follows how often the data behind a route can change:

- **300 s** for player and team data. The pipelines rewrite it once a day after
  the post-game run (team schedules also move as games go final), so a replica
  lags a pipeline write by at most five minutes. A client is never told to hold
  its copy longer than the replica's own entry has left. Percentiles lag by up
  to ten: they are read off a league pool aggregated once per ten-minute
  window (services/nba/player_service.py), and their entries are keyed by that
  window and never held by a client past its end.
- **3600 s** for games two or more NBA nights old: final, and only a pipeline
  re-run or a correction would ever change them. Last night's slate stays on
  300 s: the post-game run that writes its final scores can still be retrying
  after the 6 AM ET date flip. One game's sheet follows the same split, and is
  kept only once the game is final with its period line (tonight's finals on
  300 s, as their game log has yet to land). A game's plays are kept from the
  second night on: until then the league may still correct one.
- **3600 s** for schedule weeks, keyed by the fantasy day and never held by a
  client past the 3 AM ET rollover that moves `current_week` and `season_day`.

Never cached: today's slate (its live scores and clocks are overlaid), a game
still in play, injury status, ownership, the live endpoints, and anything
resolved from the caller.

Memory: every cache is bounded by entries and by bytes. Bodies measured in
production on 2026-10-13: a full-season game log 13.6 KB (about 17 KB at 82
games), an 82-game team schedule 13.1 KB, a roster 4.1 KB, a slate 1.4-2.5 KB,
schedule weeks 2.2 KB, and 0.2-0.6 KB for profile, trends, projection and
percentiles. One game's sheet was about 12-15 KB (its lines about 8 KB, the
score history 3-5 KB once unchanged runs are trimmed; 2026-10-20's games,
rebuilt from the public reads). From 2026-11 the score snapshots are the live
box score's and move on every 30 s poll, not once in ten minutes, so a game's
history is up to about 300 points at 128 bytes each rather than 30: its sheet
is budgeted at 47 KB (an estimate from the point size, to be measured on the
first night of such games). The live rankings (2026-11) are sized from their
shapes, not yet measured: the board is one body of about 520 players at
roughly 0.4 KB each, some 200 KB, and a player's history about 0.1 KB a stored
day, so 17 KB by the end of a season. A game's plays are about 148 KB (620 of
them; 2026-12-20's WAS game through the schema). A team's lines grow with the season,
to about 145 KB after 82 games (some 860 lines at 165 bytes). The byte budgets below add up to
52.7 MB, the most this module can ever hold however a caller varies the keys.
"""

from __future__ import annotations

from core.cache import ResponseCache
from core.settings import settings

KB = 1024
MB = 1024 * KB

# Daily pipeline data: player and team sheets, recent and upcoming slates.
DAILY_TTL_SECONDS = 300.0
# Settled data: games two or more nights old, and the static fantasy calendar.
SETTLED_TTL_SECONDS = 3600.0


def _cache(name: str, ttl_seconds: float, max_entries: int, max_bytes: int) -> ResponseCache:
    # A TTL of 0 disables a ResponseCache; the routes then render uncached.
    ttl = ttl_seconds if settings.public_read_cache_enabled else 0.0
    return ResponseCache(f"public.{name}", ttl_seconds=ttl, max_entries=max_entries, max_bytes=max_bytes)


# Players. Stats are shared by /players/stats and /players/{id}/stats (same
# service, same key shape).
PLAYER_STATS = _cache("players.stats", DAILY_TTL_SECONDS, 1024, 8 * MB)
PLAYER_PROFILE = _cache("players.profile", DAILY_TTL_SECONDS, 2048, 2 * MB)
PLAYER_PROJECTION = _cache("players.projection", DAILY_TTL_SECONDS, 2048, 1 * MB)
PLAYER_PERCENTILES = _cache("players.percentiles", DAILY_TTL_SECONDS, 2048, 1 * MB)
PLAYER_TRENDS = _cache("players.trends", DAILY_TTL_SECONDS, 2048, 1 * MB)
# Everyone's season averages in one body: about 520 players at some 300 bytes, one entry per season.
PLAYERS_SEASON = _cache("players.season", DAILY_TTL_SECONDS, 4, 1 * MB)

# Teams: 30 of them, times the schedule's `upcoming`/`limit` variants.
TEAM_SCHEDULE = _cache("teams.schedule", DAILY_TTL_SECONDS, 256, 4 * MB)
TEAM_STATS = _cache("teams.stats", DAILY_TTL_SECONDS, 64, 256 * KB)
TEAM_ROSTER = _cache("teams.roster", DAILY_TTL_SECONDS, 64, 1 * MB)
# Every line of a team's players this season: all 30 teams fit until its last weeks.
TEAM_LINES = _cache("teams.lines", DAILY_TTL_SECONDS, 64, 4 * MB)
# All 30 teams' stats in one body: about 15 KB, one entry per season.
TEAMS = _cache("teams.all", DAILY_TTL_SECONDS, 4, 128 * KB)

# Games by date: last night and the days ahead, and the settled past (the table
# goes back to 2012-13, so that key space is the larger one).
GAMES = _cache("games.recent", DAILY_TTL_SECONDS, 256, 1 * MB)
GAMES_SETTLED = _cache("games.settled", SETTLED_TTL_SECONDS, 1024, 3 * MB)
# One game's sheet (/games/{date}/{game_id}), on the same split. A night is up
# to 15 games, so the recent cache holds two nights' worth. The bytes are the
# entries at 47 KB a sheet (see the module docstring).
GAME_DETAIL = _cache("games.detail.recent", DAILY_TTL_SECONDS, 32, 2 * MB)
GAME_DETAIL_SETTLED = _cache("games.detail.settled", SETTLED_TTL_SECONDS, 256, 12 * MB)

# One game's every play (/games/{date}/{game_id}/plays): the largest body here, so few of them.
GAME_PLAYS_SETTLED = _cache("games.plays.settled", SETTLED_TTL_SECONDS, 40, 6 * MB)

# The Week desk demo's players over each stat window (season, l1 to l99): about 40 lines, 8 KB.
SAMPLE_PLAYER_LINES = _cache("week.sample.lines", DAILY_TTL_SECONDS, 100, 256 * KB)

SCHEDULE_WEEKS = _cache("schedule.weeks", SETTLED_TTL_SECONDS, 8, 64 * KB)

# The live rankings: the boards stored once a morning (services/nba/live_rankings_service.py).
# One board body per season, and one history per player opened in Scout.
LIVE_RANKINGS = _cache("rankings.live", DAILY_TTL_SECONDS, 4, 1 * MB)
LIVE_RANKING_PLAYER = _cache("rankings.live.player", DAILY_TTL_SECONDS, 2048, 4 * MB)

ALL_CACHES: tuple[ResponseCache, ...] = (
    PLAYER_STATS,
    PLAYER_PROFILE,
    PLAYER_PROJECTION,
    PLAYER_PERCENTILES,
    PLAYER_TRENDS,
    PLAYERS_SEASON,
    TEAM_SCHEDULE,
    TEAM_STATS,
    TEAM_ROSTER,
    TEAM_LINES,
    TEAMS,
    GAMES,
    GAMES_SETTLED,
    GAME_DETAIL,
    GAME_DETAIL_SETTLED,
    GAME_PLAYS_SETTLED,
    SAMPLE_PLAYER_LINES,
    SCHEDULE_WEEKS,
    LIVE_RANKINGS,
    LIVE_RANKING_PLAYER,
)


def key(*parts) -> tuple:
    """A cache key: every request input that shapes the body, plus the active season.

    Most of these services read the season from settings rather than the
    request (to scope game logs, pick the calendar, default a projection), so
    it is part of every key: an entry can never answer for another season.
    """
    return (*parts, settings.nba_season)


def clear_all() -> None:
    """Drop every entry (tests, and a future explicit-invalidation route)."""
    for cache in ALL_CACHES:
        cache.clear()
