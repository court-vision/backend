"""
Which fixture a box-score row belongs to.

`nba.player_game_stats` carries a `game_id` since migration 0019, so the usual
path is a lookup by that id and nothing is inferred at all.

Rows written before it — or whose game is genuinely missing from `nba.games` —
have no id, and those fall back to the join the whole table used to need:
(game_date, team). That pair identifies a fixture because an NBA team plays at
most once a day, which is a fact about the sport rather than a guarantee of the
schema, and is exactly why the id is stored now.

Batched on purpose. Resolving per row would be one query per game in a log; one
query covers the whole log, and the result is a dict the caller reads from.

Ambiguity resolves to nothing rather than to a guess: if the schedule somehow
offers two candidates for a (date, team), the row comes back without context. An
absent opponent costs a label; a wrong one names the wrong team.
"""

from typing import Iterable

from cv_core.db.models.nba.games import Game
from schemas.player_games import GameLog


class GameContext:
    """Fixture lookup for a set of box-score rows, resolved in one query."""

    def __init__(self, by_date_team: dict[tuple, list], by_id: dict | None = None):
        self._by_date_team = by_date_team
        self._by_id = by_id or {}

    @classmethod
    def for_rows(cls, rows: Iterable) -> "GameContext":
        rows = list(rows)
        by_id: dict[str, object] = {}
        by_date_team: dict[tuple, list] = {}
        if not rows:
            return cls(by_date_team, by_id)

        ids = {r.game_id for r in rows if getattr(r, "game_id", None)}
        if ids:
            for game in Game.select().where(Game.game_id.in_(list(ids))):
                by_id[game.game_id] = game

        # Only the rows the id could not answer for need the old join, so a
        # table that has been through the backfill does not pay for it at all.
        # A row whose stored id found no game counts as one of them: the FK is
        # ON DELETE SET NULL so it should not happen, but if it ever does, the
        # fallback has to have been loaded or `of` has nothing to fall back to.
        legacy = [r for r in rows if by_id.get(getattr(r, "game_id", None)) is None]
        teams = {r.team_id for r in legacy if r.team_id}
        dates = {r.game_date for r in legacy}
        if teams and dates:
            for game in Game.select().where(
                Game.game_date.in_(list(dates))
                & (Game.home_team.in_(list(teams)) | Game.away_team.in_(list(teams)))
            ):
                for team_id in (game.home_team_id, game.away_team_id):
                    by_date_team.setdefault((game.game_date, team_id), []).append(game)
        return cls(by_date_team, by_id)

    def _game(self, row):
        """The row's game, or None when unresolvable."""
        game = self._by_id.get(getattr(row, "game_id", None))
        if game is not None:
            return game
        # No stored id: fall back to the inference, which refuses to guess
        # when the schedule offers more than one candidate.
        candidates = self._by_date_team.get((row.game_date, row.team_id), [])
        return candidates[0] if len(candidates) == 1 else None

    def of(self, row) -> dict:
        """`{game_id, home, opponent}` for one row, or `{}` when unresolvable.

        Returned as a dict so callers can splat it into a `GameLog(...)` and let
        the model's own defaults stand in when the fixture is unknown.
        """
        game = self._game(row)
        if game is None:
            return {}
        home = game.home_team_id == row.team_id
        return {
            "game_id": game.game_id,
            "home": home,
            "opponent": game.away_team_id if home else game.home_team_id,
        }

    def score(self, row) -> dict:
        """`{team_score, opp_score}` for one row once its game is final, else `{}`.

        The row's own team first. Only a final game answers: a score stored
        while the game runs is not the result yet, and a game the row cannot be
        tied to has no result to show. Like `of`, splat it into a `GameLog(...)`.
        """
        game = self._game(row)
        if game is None or game.status != "final" or game.home_score is None or game.away_score is None:
            return {}
        # A row without a team (or with neither side's) can't say whose score is whose.
        if row.team_id not in (game.home_team_id, game.away_team_id):
            return {}
        home = game.home_team_id == row.team_id
        return {
            "team_score": game.home_score if home else game.away_score,
            "opp_score": game.away_score if home else game.home_score,
        }

    def log(self, row) -> GameLog:
        """One row as a game-log line."""
        return GameLog(
            date=row.game_date.isoformat(),
            **self.of(row),
            **self.score(row),
            fpts=row.fpts,
            pts=row.pts,
            reb=row.reb,
            ast=row.ast,
            stl=row.stl,
            blk=row.blk,
            tov=row.tov,
            min=row.min,
            fgm=row.fgm,
            fga=row.fga,
            fg3m=row.fg3m,
            fg3a=row.fg3a,
            ftm=row.ftm,
            fta=row.fta,
        )
