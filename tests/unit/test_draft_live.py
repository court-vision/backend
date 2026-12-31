"""What stands beside a Draft lab board in season (services/drafts/draft_live.py): the
moves between two stored boards, ESPN's rank that morning and how long it has
stood, and the one line of reason read off the live projection."""

from datetime import date

import pytest

from services.drafts.draft_live import EspnNow, espn_now, moves_of, near, reason_of

pytestmark = pytest.mark.unit

D = [date(2026, 11, day) for day in range(17, 24)]      # the 17th to the 23rd
TODAY = D[-1]


def test_a_stored_board_is_read_only_when_it_is_near_enough():
    assert near(D[6], TODAY) == D[6]
    assert near(D[3], TODAY) == D[3]            # three days back: the morning job missed a weekend
    assert near(D[2], TODAY) is None            # four: it has been failing, and a move off it is last week's
    assert near(date(2026, 11, 24), TODAY) is None
    assert near(None, TODAY) is None


def test_a_move_is_places_gained_and_none_where_he_was_not_ranked_then():
    moves = moves_of({1: 3, 2: 10, 3: 7}, day={1: 4, 2: 8}, week={1: 9})

    assert moves == {1: (1, 6), 2: (-2, None), 3: (None, None)}


def test_espns_rank_is_the_mornings_with_the_day_it_became_that():
    rows = [
        (1, D[0], 12, 30.0), (1, D[1], 9, 31.0), (1, D[2], 9, 32.0),     # moved on the 18th
        (2, D[0], 5, 50.0), (2, D[1], 5, 50.0), (2, D[2], 5, None),      # never moved
        (3, D[0], 40, 2.0), (3, D[1], 41, 2.0),                          # off its board by the 19th
    ]

    now = espn_now(rows, stored=D[:3], as_of=D[2])

    assert now[1] == EspnNow(rank=9, value=32.0, since=D[1], since_first_stored=False)
    # Held since the first morning its ranks were stored: at least that old
    assert now[2] == EspnNow(rank=5, value=None, since=D[0], since_first_stored=True)
    # A rank ESPN no longer gives him is not his rank
    assert 3 not in now


def test_a_read_newer_than_the_morning_shown_is_not_counted():
    rows = [(1, D[0], 12, None), (1, D[1], 12, None), (1, D[2], 3, None)]

    now = espn_now(rows, stored=D[:3], as_of=D[1])

    assert (now[1].rank, now[1].since) == (12, D[0])


def test_an_absence_is_the_reason_before_anything_else():
    hurt = {"known": {"return_date": "2026-12-08", "out_next": True}, "recent_minutes": 20.0, "season_minutes": 30.0}

    assert reason_of(hurt, TODAY, moved=-9, espn_back=date(2026, 12, 8)) == "Out until about Dec 8 (ESPN's estimate)"
    assert reason_of({"known": {"out_for_season": True, "note": 41}}, TODAY) == "Out for the season (from a note)"
    assert reason_of({"known": {"return_date": "2026-12-08", "note": 41}}, TODAY) == (
        "Out until about Dec 8 (from a note)")
    # A return date that has come is no longer a reason
    assert reason_of({"known": {"return_date": "2026-11-23"}}, TODAY) is None
    # ... while he is not ruled out of the next game
    assert reason_of({"known": {"return_date": "2026-11-23", "out_next": True}, "streak": 4}, TODAY) == (
        "Out, no return date: 4 games missed")


def test_a_player_who_is_back_gets_no_return_line():
    # A preseason note's day stays on file after he plays, and the projection doesn't read it then
    on_file = {"return_date": "2027-04-01", "out_next": False, "out_for_season": False}
    assert reason_of({"known": on_file, "streak": 0}, TODAY) is None
    assert reason_of({"known": on_file, "streak": 0, "note": {"id": 3, "usage": 0.9}}, TODAY) == (
        "Note: a smaller share of the offense")
    # While he is out it counts, and it isn't ESPN's
    for parts in ({"streak": 3}, {"streak": 0, "not_yet_played": True}):
        assert reason_of({"known": on_file, **parts}, TODAY).startswith("Out until about Apr 1")
    assert reason_of({"known": on_file, "streak": 3}, TODAY, espn_back=date(2027, 3, 2)) == (
        "Out until about Apr 1: 3 games missed")


def test_an_absence_says_until_when_then_with_what_and_how_long():
    def line(known, injury="Ankle", **parts):
        return reason_of({"known": known, **parts}, TODAY, injury=injury, season_end=date(2027, 4, 11),
                         espn_back=date.fromisoformat(known["return_date"]) if "return_date" in known else None)

    march = {"return_date": "2027-03-02", "out_next": True}
    assert line(march, streak=29) == "Out until about Mar 2 (ESPN's estimate): Ankle, 29 games missed"
    assert line({**march, "note": 41}, streak=1) == "Out until about Mar 2 (from a note): Ankle, 1 game missed"
    assert line(march, streak=17, not_yet_played=True) == (
        "Out until about Mar 2 (ESPN's estimate): Ankle, hasn't played this season")
    # ESPN gives a player who is done for the year a day next fall
    assert line({"return_date": "2027-10-01", "out_next": True}, streak=8) == (
        "Out for the season (ESPN's estimate): Ankle, 8 games missed")
    assert line({"out_for_season": True, "note": 41}, streak=8) == (
        "Out for the season (from a note): Ankle, 8 games missed")
    # Nobody has given a day: that itself is worth saying, but not of a player who has missed nothing yet
    assert line({"out_next": True}, "Left Hamstring; Strain", streak=3) == (
        "Out, no return date: Left Hamstring Strain, 3 games missed")
    assert line({"out_next": True}, "Illness", streak=0) == "Out of his team's next game: Illness"
    assert line({"out_next": True}, None, streak=0) == "Out of his team's next game"


def test_a_note_in_force_says_what_it_sets_and_how_long_it_holds():
    names = {7: "Big Man"}

    assert reason_of({"note": {"id": 3, "minutes": 32.0, "depends_on": 7, "through": "2026-12-01"}},
                     TODAY, names=names) == "Note: 32 minutes a game while Big Man is out"
    assert reason_of({"note": {"id": 3, "minutes": 28.5, "until": "2026-12-05"}}, TODAY) == (
        "Note: 28.5 minutes a game through Dec 5")
    assert reason_of({"note": {"id": 3, "usage": 1.15, "through": "2026-11-30"}}, TODAY) == (
        "Note: a bigger share of the offense through Nov 30")
    assert reason_of({"note": {"id": 3, "usage": 0.9}}, TODAY) == "Note: a smaller share of the offense"
    # A note that sets neither is no reason
    assert reason_of({"note": {"id": 3}}, TODAY) is None


def test_a_note_that_ended_before_the_day_read_is_no_reason():
    """The projection is read for up to two days after it was written, so a
    note it recorded can have run out by the day the board counts from."""
    names = {7: "Big Man"}

    # Its own last day is behind today, or the last game it was likely to hold in is
    assert reason_of({"note": {"id": 3, "minutes": 32.0, "until": "2026-11-22"}}, TODAY) is None
    assert reason_of({"note": {"id": 3, "usage": 1.15, "through": "2026-11-21"}}, TODAY) is None
    # Whoever it depended on: the teammate was likely back by yesterday
    assert reason_of({"note": {"id": 3, "minutes": 32.0, "depends_on": 7, "through": "2026-11-22"}},
                     TODAY, names=names) is None
    # Dated to a later day but with no game left it holds in after yesterday's
    assert reason_of({"note": {"id": 3, "minutes": 32.0, "until": "2026-11-25", "through": "2026-11-22"}},
                     TODAY) is None
    # Its last day is today: still in force
    assert reason_of({"note": {"id": 3, "minutes": 32.0, "until": "2026-11-23"}}, TODAY) == (
        "Note: 32 minutes a game through Nov 23")
    assert reason_of({"note": {"id": 3, "minutes": 32.0, "depends_on": 7, "through": "2026-11-23"}},
                     TODAY, names=names) == "Note: 32 minutes a game while Big Man is out"


def test_what_else_is_known_is_the_reason_once_a_note_has_ended():
    ended = {"id": 3, "minutes": 32.0, "until": "2026-11-22"}

    assert reason_of({"note": ended, "known": {"out_next": True}}, TODAY) == "Out of his team's next game"
    assert reason_of({"note": ended, "recent_minutes": 34.2, "season_minutes": 29.5}, TODAY, moved=8) == (
        "Minutes up: 34.2 lately, 29.5 on the season")


def test_minutes_are_the_reason_only_for_a_plain_move_the_same_way():
    up = {"recent_minutes": 34.2, "season_minutes": 29.5}

    assert reason_of(up, TODAY, moved=8) == "Minutes up: 34.2 lately, 29.5 on the season"
    assert reason_of({"recent_minutes": 22.0, "season_minutes": 27.4}, TODAY, moved=-6) == (
        "Minutes down: 22.0 lately, 27.4 on the season")
    assert reason_of(up, TODAY, moved=4) is None            # a small move needs no reason
    assert reason_of(up, TODAY, moved=-8) is None           # more minutes do not explain a fall
    assert reason_of(up, TODAY) is None                     # no board to measure a move against
    assert reason_of({"recent_minutes": 30.0, "season_minutes": 29.5}, TODAY, moved=8) is None


def test_no_reason_without_what_the_projection_read():
    assert reason_of(None, TODAY, moved=12) is None
    assert reason_of({}, TODAY, moved=12) is None
    assert reason_of({"known": "garbled", "note": 5, "recent_minutes": "x"}, TODAY, moved=12) is None
