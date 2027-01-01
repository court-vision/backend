"""Which rows of `nba.player_projections` are the live projection, and its newest day (read whole in
`services.numbers.live_projection`, and for the days hurt players return in `services.nba.return_days`)."""

from __future__ import annotations

from datetime import date, timedelta

from cv_core.db.models.nba.player_projections import PlayerProjection

SOURCE = "cv_live"

# How old a snapshot may be and still price a board. Yesterday's is what a
# board opened before this morning's run reads; past two days the job has been
# failing and the blend, which reads this season's games directly, is nearer.
FRESH_DAYS = 2


def newest(season: str, day: date):
    """The filter for the season's rows, and its newest day a board counting from `day` may read."""
    of_season = (PlayerProjection.season == season) & (PlayerProjection.source == SOURCE)
    latest = (
        PlayerProjection.select(PlayerProjection.as_of_date)
        .where(of_season
               & (PlayerProjection.as_of_date <= day)
               & (PlayerProjection.as_of_date >= day - timedelta(days=FRESH_DAYS)))
        .order_by(PlayerProjection.as_of_date.desc())
        .limit(1)
        .scalar()
    )
    return of_season, latest
