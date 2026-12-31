"""
Integration: migration 0035 (news items, availability, roster_moves reactions),
0061 (day-to-day as its own verdict) and 0062 (what a decision model read a
news item as saying about a player's next game).

The models round-trip against the real tables; the generated `search` column
fills itself; one counted availability reaction per (team, day, trigger player)
is a database fact while the auto-lineup once-per-day index is untouched; and
the rollback applies and the forward file restores it.
"""

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from peewee import IntegrityError

from db.base import db
from db.migrate import MIGRATIONS_DIR
from cv_core.db.models.nba import (
    AvailabilityReport,
    NBATeam,
    NewsClaim,
    NewsItem,
    NewsItemPlayer,
    NewsItemTeam,
    Player,
    PlayerAvailability,
)
from db.models.roster_moves import RosterMove
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from services.nba import availability_service

pytestmark = [pytest.mark.integration]

DAY = date(2026, 10, 20)
NOW = datetime(2026, 10, 20, 22, 30, tzinfo=timezone.utc)
NEW_TABLES = ("news_items", "news_item_players", "news_item_teams", "availability_reports", "player_availability")


@pytest.fixture
def player(integration_db):
    return Player.create(id=1628983, espn_id=4278073, name="Shai Gilgeous-Alexander",
                         name_normalized="shai gilgeous-alexander",
                         created_at=datetime.utcnow(), updated_at=datetime.utcnow())


@pytest.fixture
def team(integration_db):
    user = User.create(email="avail@courtvision.dev", clerk_user_id="user_avail", created_at=datetime.utcnow())
    info = {"provider": "espn", "league_id": 552315826, "team_name": "Test", "year": 2027}
    return Team.create(user_id=user.user_id, team_identifier="552315826Test", league_info=json.dumps(info))


def _reaction(team, status, trigger, source="availability", day=DAY):
    return RosterMove.create(user=team.user_id, team=team.team_id, nba_date=day, scoring_period_id=1,
                             source=source, status=status, trigger_player_id=trigger,
                             moves=[{"player_id": 1, "from_slot_id": 4, "to_slot_id": 12}])


def _tables() -> set[str]:
    rows = db.execute_sql(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'nba' AND table_name = ANY(%s)",
        (list(NEW_TABLES),),
    ).fetchall()
    return {r[0] for r in rows}


def _trigger_column() -> bool:
    return db.execute_sql(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = 'usr' "
        "AND table_name = 'roster_moves' AND column_name = 'trigger_player_id'"
    ).fetchone() is not None


def test_news_item_round_trip_with_links_and_search(player):
    team, _ = NBATeam.get_or_create(id="OKC", defaults={
        "name": "Oklahoma City Thunder", "conference": "West", "division": "Northwest",
        "created_at": datetime.utcnow(), "updated_at": datetime.utcnow()})
    item = NewsItem.create(source="espn_player_news", source_item_id="rw-1",
                           published_at=NOW, headline="Gilgeous-Alexander ruled out Tuesday",
                           body="He will miss the game with a left knee sprain.", kind="availability",
                           raw={"id": "rw-1"})
    NewsItemPlayer.create(news_item=item, player=player, linked_by="espn_id")
    NewsItemTeam.create(news_item=item, team=team)

    hits = db.execute_sql(
        "SELECT id FROM nba.news_items WHERE search @@ plainto_tsquery('english', 'knee sprain')"
    ).fetchall()
    assert hits == [(item.id,)]
    assert [link.news_item_id for link in player.news_links] == [item.id]
    with pytest.raises(IntegrityError), db.atomic():
        NewsItem.create(source="espn_player_news", source_item_id="rw-1", headline="dup")
    with pytest.raises(IntegrityError), db.atomic():
        NewsItem.create(source="x", source_item_id="k", headline="h", kind="gossip")


def test_availability_report_and_verdict_round_trip(player):
    report = AvailabilityReport.create(player=player, game_id="0022600003", game_date=DAY,
                                       source="nba_report", status="out", reason="Left Knee",
                                       detail="Injury/Illness - Left Knee; Sprain",
                                       source_time=NOW, confidence=90)
    PlayerAvailability.create(player=player, game_date=DAY, game_id="0022600003", verdict="out",
                              decided_by="nba_report", reason="Left Knee", confidence=90,
                              previous_verdict="questionable", changed_at=NOW)
    verdict = PlayerAvailability.get(PlayerAvailability.player == player, PlayerAvailability.game_date == DAY)
    assert (verdict.verdict, verdict.final, verdict.previous_verdict) == ("out", False, "questionable")
    assert AvailabilityReport.get_by_id(report.id).confidence == 90
    with pytest.raises(IntegrityError), db.atomic():   # one verdict per player per game date
        PlayerAvailability.create(player=player, game_date=DAY, verdict="available")
    with pytest.raises(IntegrityError), db.atomic():
        AvailabilityReport.create(player=player, game_date=DAY, source="twitter", status="out", confidence=50)
    with pytest.raises(IntegrityError), db.atomic():
        AvailabilityReport.create(player=player, game_date=DAY, source="nba_report", status="gtd", confidence=50)


def test_espn_s_injury_list_as_it_last_stood(player):
    def said(status, at, back=None, source="espn_injuries", day=DAY):
        AvailabilityReport.create(player=player, game_date=day, source=source, status=status, reason="Knee",
                                  expected_return=back, observed_at=at, confidence=70)

    def ask(today=DAY):
        return AvailabilityReport.espn_list(today, [player.id])

    assert ask() == {}
    said("out", NOW - timedelta(hours=2), DAY + timedelta(days=9))
    said("out", NOW - timedelta(hours=1), DAY + timedelta(days=5))
    said("out", NOW, source="nba_report")                    # the NBA's report gives no day
    assert ask() == {player.id: ("out", "Knee", DAY + timedelta(days=5))}
    said("available", NOW)                                   # ESPN has left him off its list since
    assert ask() == {player.id: ("available", "Knee", None)}
    assert ask(DAY + timedelta(days=3)) == {}                # a list that stopped coming says nothing


def test_one_counted_reaction_per_scratch_per_team_per_day(team):
    _reaction(team, "failed", trigger=1628983)      # a refused attempt does not count
    _reaction(team, "applied", trigger=1628983)
    with pytest.raises(IntegrityError), db.atomic():
        _reaction(team, "noop", trigger=1628983)
    _reaction(team, "applied", trigger=203999)      # a second scratch the same night gets its own write
    _reaction(team, "applied", trigger=1628983, day=date(2026, 10, 21))
    _reaction(team, "applied", trigger=None, source="auto")   # the morning pass is its own index
    assert RosterMove.select().where(RosterMove.source == "availability").count() == 4


def test_the_source_check_refuses_an_unknown_source(team):
    with pytest.raises(IntegrityError), db.atomic():
        _reaction(team, "applied", trigger=1, source="news")


def test_0035_rollback_applies_and_the_forward_file_restores_it(event_bus):
    forward = (Path(MIGRATIONS_DIR) / "0035__news_and_availability.sql").read_text()
    rollback = (Path(MIGRATIONS_DIR) / "0035__news_and_availability.rollback.sql").read_text()
    acting_forward = (Path(MIGRATIONS_DIR) / "0044__dime_acting.sql").read_text()
    daily_forward = (Path(MIGRATIONS_DIR) / "0057__daily_actions_level.sql").read_text()
    day_to_day_forward = (Path(MIGRATIONS_DIR) / "0061__day_to_day_verdict.sql").read_text()
    claims_forward = (Path(MIGRATIONS_DIR) / "0062__news_claims.sql").read_text()
    claims_rollback = (Path(MIGRATIONS_DIR) / "0062__news_claims.rollback.sql").read_text()
    times_forward = (Path(MIGRATIONS_DIR) / "0083__polls_and_teams_in_flows.sql").read_text()
    assert _tables() == set(NEW_TABLES) and _trigger_column()
    try:
        with db.atomic():
            db.execute_sql(claims_rollback)         # 0062's table references the items: it goes first
            db.execute_sql(rollback)
        assert _tables() == set() and not _trigger_column()
    finally:
        with db.atomic():
            db.execute_sql(forward)                 # the chain's state is untouched
            db.execute_sql(acting_forward)          # 0044 widened the source CHECK after it ('autopilot')
            db.execute_sql(daily_forward)           # and 0057 after that ('daily_actions')
            db.execute_sql(day_to_day_forward)      # and 0061 the verdict CHECKs ('day_to_day')
            db.execute_sql(claims_forward)          # and 0062 the claims read from the items
            db.execute_sql(times_forward)           # and 0083 when a verdict moved and was news
    assert _tables() == set(NEW_TABLES) and _trigger_column()
    with db.atomic():
        db.execute_sql(forward)                     # idempotent: a second apply is a no-op
        db.execute_sql(acting_forward)
        db.execute_sql(daily_forward)


def test_0061_day_to_day_is_a_verdict_and_its_rollback_reads_it_as_questionable(player):
    forward = (Path(MIGRATIONS_DIR) / "0061__day_to_day_verdict.sql").read_text()
    rollback = (Path(MIGRATIONS_DIR) / "0061__day_to_day_verdict.rollback.sql").read_text()
    with db.atomic():
        db.execute_sql(forward)                     # idempotent; the 0035 test may have rebuilt the tables
    AvailabilityReport.create(player=player.id, game_date=DAY, source="espn_injuries", status="day_to_day",
                              observed_at=NOW, confidence=80)
    PlayerAvailability.create(player=player.id, game_date=DAY, verdict="day_to_day",
                              previous_verdict="day_to_day", changed_at=NOW, updated_at=NOW)
    try:
        with db.atomic():
            db.execute_sql(rollback)
        row = PlayerAvailability.get(PlayerAvailability.player == player.id)
        assert (row.verdict, row.previous_verdict) == ("questionable", "questionable")
        assert AvailabilityReport.get(AvailabilityReport.player == player.id).status == "questionable"
        with pytest.raises(IntegrityError), db.atomic():
            PlayerAvailability.update(verdict="day_to_day").execute()
    finally:
        with db.atomic():
            db.execute_sql(forward)
    PlayerAvailability.update(verdict="day_to_day").execute()
    assert PlayerAvailability.get(PlayerAvailability.player == player.id).verdict == "day_to_day"


def _claims_table() -> bool:
    return db.execute_sql("SELECT to_regclass('nba.news_claims') IS NOT NULL").fetchone()[0]


def test_0062_a_claim_is_kept_once_per_item_and_player_and_goes_with_its_item(player):
    item = NewsItem.create(source="rotowire_rss", source_item_id="rw-2", published_at=NOW,
                           headline="Gilgeous-Alexander: Questionable for Wednesday",
                           body="Gilgeous-Alexander (knee) is questionable for Wednesday's game against Denver.",
                           kind="availability")
    claim = NewsClaim.create(news_item=item, player=player, game_date=date(2026, 10, 21), game_id="0022600017",
                             claimed_at=NOW, states_status=0.97, status="questionable", confidence=0.86,
                             probabilities={"out": 0.01, "doubtful": 0.04, "questionable": 0.89,
                                            "probable": 0.05, "available": 0.01},
                             blurb_status="questionable", model="typesafe/jev-1.14-20261014",
                             input_tokens=412, cost_usd=0.000017304)
    stored = NewsClaim.get_by_id(claim.id)
    assert (stored.status, stored.blurb_status, stored.probabilities["questionable"]) == (
        "questionable", "questionable", 0.89)
    assert stored.cost_usd == pytest.approx(0.000017304) and stored.created_at is not None

    # A question the model refused leaves its columns empty; the row still says the item was read.
    other = Player.create(id=203999, espn_id=3112335, name="Nikola Jokić", name_normalized="nikola jokic",
                          created_at=datetime.utcnow(), updated_at=datetime.utcnow())
    refused = NewsClaim.create(news_item=item, player=other, game_date=date(2026, 10, 21), game_id="0022600017",
                               claimed_at=NOW, model="typesafe/jev-1.14-20261014")
    assert (refused.states_status, refused.status, refused.input_tokens, refused.cost_usd) == (None, None, 0, 0)

    with pytest.raises(IntegrityError), db.atomic():   # one reading per item and player
        NewsClaim.create(news_item=item, player=player, game_date=date(2026, 10, 21), game_id="0022600017",
                         claimed_at=NOW, model="typesafe/jev-1.14")
    with pytest.raises(IntegrityError), db.atomic():   # day-to-day is ESPN's word, never a claim's
        NewsClaim.update(status="day_to_day").where(NewsClaim.id == claim.id).execute()
    with pytest.raises(IntegrityError), db.atomic():   # a probability, not a percentage
        NewsClaim.update(states_status=97).where(NewsClaim.id == claim.id).execute()

    item.delete_instance()
    assert NewsClaim.select().count() == 0


def test_0062_rollback_applies_and_the_forward_file_restores_it(integration_db):
    forward = (Path(MIGRATIONS_DIR) / "0062__news_claims.sql").read_text()
    rollback = (Path(MIGRATIONS_DIR) / "0062__news_claims.rollback.sql").read_text()
    assert _claims_table()
    try:
        with db.atomic():
            db.execute_sql(rollback)
        assert not _claims_table()
    finally:
        with db.atomic():
            db.execute_sql(forward)
    assert _claims_table()
    with db.atomic():
        db.execute_sql(forward)                     # idempotent: a second apply is a no-op
