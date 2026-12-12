"""
The Breakouts list read off the live projection (`services.breakouts`) and the service that
hands it each player's next game, from the pricing engine when it answers and from the stored
snapshot when it does not (`services.breakout_service`).

The data platform writes the snapshot rows and the engine answers the nights; these are the same
shapes, built by hand.
"""

from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from services import breakout_service as service
from services import breakouts
from services import live_projection as live
from services.live_price_service import LiveReads
from services.scoring.models import StatLine

pytestmark = pytest.mark.unit

TUE = date(2026, 12, 8)
WED = TUE + timedelta(days=1)
WEMBY = 1641705


def player(pid, season, minutes, *, chance=0.97, games=20, team="SAS", name=None, known=None, espn_id=None):
    """A snapshot row: `season` minutes a game so far, `minutes` and `chance` in his next games."""
    parts = {"season_minutes": season, "games_played": games}
    if known is not None:
        parts["known"] = known
    return live.LivePlayer(
        player_id=pid, name=name or f"P{pid}", espn_id=espn_id, name_normalized=None, team=team,
        line=StatLine(min=minutes, gp=1.0), games=0.0,
        timeline=live.parse_timeline([[TUE.isoformat(), "2026-12-20", 6, chance, minutes, 1.0]]), parts=parts,
    )


def snapshot(*players):
    return live.LiveSnapshot(as_of=TUE, version="v", players={p.player_id: p for p in players}, run_id="run-1")


def nexts(snap, **over):
    out = {pid: breakouts.next_game(p, (WED,), TUE) for pid, p in snap.players.items()}
    out.update({int(k[1:]): v for k, v in over.items()})
    return out


def spurs(**wemby):
    """Wembanyama out, with a starter, two bench players and a deep reserve behind him."""
    return snapshot(
        player(WEMBY, 33.0, 33.0, name="Victor Wembanyama", **{"chance": 0.0, **wemby}),
        player(2, 31.0, 31.5),                       # a starter: a little more, under the floor
        player(3, 18.0, 24.5),                       # the backup big
        player(4, 12.0, 15.0),
        player(5, 6.0, 12.0),                        # too few minutes to list
    )


# ---- his next game --------------------------------------------------------------------------


def test_his_next_game_is_the_first_day_ahead_at_its_runs_chance_and_minutes_under_a_cap():
    p = live.LivePlayer(
        player_id=1, name="P1", espn_id=None, name_normalized=None, team="SAS", line=StatLine(), games=0.0,
        timeline=live.parse_timeline([["2026-12-08", "2026-12-09", 1, 0.9, 30.0, 1.0],
                                      ["2026-12-10", "2026-12-20", 5, 0.8, 26.0, 1.0]]))
    thu = TUE + timedelta(days=2)
    assert breakouts.next_game(p, (WED, thu), TUE) == breakouts.Next(day=WED, chance=0.9, minutes=30.0)
    assert breakouts.next_game(p, (thu,), TUE) == breakouts.Next(day=thu, chance=0.8, minutes=26.0)
    assert breakouts.next_game(p, (WED,), TUE, {WED: 0.05}).chance == 0.05          # a doubtful tag since
    assert breakouts.next_game(p, (WED,), TUE, {thu: 0.0}).chance == 0.9            # a verdict on another game
    assert breakouts.next_game(p, (), TUE) == breakouts.Next(day=None, chance=0.9, minutes=30.0)
    bare = live.LivePlayer(player_id=2, name="P2", espn_id=None, name_normalized=None, team="SAS",
                           line=StatLine(), games=0.0, timeline=())
    assert breakouts.next_game(bare, (WED,), TUE) == breakouts.Next(day=WED, chance=0.0, minutes=None)


# ---- who is listed ---------------------------------------------------------------------------


def test_candidates_are_the_teammates_gaining_minutes_most_gained_first():
    snap = spurs()
    found = breakouts.pick(snap, nexts(snap), TUE, 10)
    assert [(c.player.player_id, round(c.gain, 1), c.rank) for c in found] == [(3, 6.5, 2), (4, 3.0, 3)]
    assert {c.absent.player.name for c in found} == {"Victor Wembanyama"}
    assert (found[0].season_minutes, found[0].minutes, found[0].team) == (18.0, 24.5, "SAS")
    assert breakouts.pick(snap, nexts(snap), TUE, 1) == found[:1]


def test_no_prominent_regular_out_is_no_list():
    healthy = spurs(chance=0.95)
    questionable = spurs(chance=0.15)                # between out and expected: neither
    reserve_out = snapshot(player(1, 20.0, 20.0, chance=0.0), player(3, 18.0, 24.5))
    new_arrival = snapshot(player(1, 34.0, 34.0, chance=0.0, games=2), player(3, 18.0, 24.5))
    for snap in (healthy, questionable, reserve_out, new_arrival):
        assert breakouts.pick(snap, nexts(snap), TUE, 10) == []


def test_a_candidate_is_expected_to_play_and_has_played_enough():
    snap = snapshot(
        player(WEMBY, 33.0, 33.0, chance=0.0),
        player(3, 18.0, 24.5, chance=0.5),           # day to day himself
        player(4, 16.0, 22.0, games=3),              # too few games to call it a rise
        player(6, 14.0, 17.0),
        player(7, 20.0, 26.0, team="DAL"),           # another team, with nobody out
    )
    found = breakouts.pick(snap, nexts(snap), TUE, 10)
    assert [c.player.player_id for c in found] == [6]
    assert found[0].rank == 2                        # behind the three-game player, who is expected to play
    # ruled out since the morning: gone from the list at once
    assert breakouts.pick(snap, nexts(snap, p6=breakouts.Next(WED, 0.0, 17.0)), TUE, 10) == []


def test_a_team_with_no_game_ahead_lists_no_one():
    snap = spurs()
    done = {pid: breakouts.next_game(p, (), TUE) for pid, p in snap.players.items()}
    assert done[3] == breakouts.Next(day=None, chance=0.97, minutes=24.5)      # today's run, no night
    assert breakouts.pick(snap, done, TUE, 10) == []
    # nor is a regular with no game ahead the absence the others fill in for
    assert breakouts.pick(snap, nexts(snap, **{f"p{WEMBY}": done[WEMBY]}), TUE, 10) == []


def test_the_absent_regular_named_is_the_one_whose_minutes_the_averages_do_not_hold_yet():
    long_out = player(10, 35.0, 35.0, chance=0.0, games=5, name="Out since October")
    fresh = player(11, 30.0, 30.0, chance=0.02, games=24, name="Ruled out yesterday",
                   known={"return_date": "2026-12-14"})
    snap = snapshot(long_out, fresh, player(3, 18.0, 24.5, games=25))
    (found,) = breakouts.pick(snap, nexts(snap), TUE, 10)
    assert found.absent.player.name == "Ruled out yesterday"       # 30 x 24/25 a team game against 35 x 5/25
    assert (found.absent.season_minutes, found.absent.return_date) == (30.0, date(2026, 12, 14))
    past = snapshot(player(11, 30.0, 30.0, chance=0.0, known={"return_date": "2026-12-01"}), player(3, 18.0, 24.5))
    assert breakouts.pick(past, nexts(past), TUE, 10)[0].absent.return_date is None   # a date already gone by


def test_the_engines_split_names_the_absent_teammate_owed_the_most():
    snap = snapshot(
        player(10, 35.0, 35.0, chance=0.0, games=24, name="The star"),
        player(11, 22.0, 22.0, chance=0.0, games=24, name="His backup"),
        player(12, 30.0, 30.0, name="Playing"),
        player(3, 18.0, 24.5, games=25),
    )
    plain = breakouts.pick(snap, nexts(snap), TUE, 10)
    assert plain[0].absent.player.name == "The star"
    split = breakouts.Next(WED, 0.97, 24.5, owed=((10, 1.5), (11, 4.0), (12, 9.0), (999, 5.0)))
    owed = breakouts.pick(snap, nexts(snap, p3=split), TUE, 10)
    assert owed[0].absent.player.name == "His backup"              # not the playing one, nor one it does not carry
    assert owed[0].absent.season_minutes == 22.0


def test_one_team_can_be_asked_for():
    snap = snapshot(
        player(WEMBY, 33.0, 33.0, chance=0.0), player(3, 18.0, 24.5),
        player(20, 34.0, 34.0, chance=0.0, team="DAL"), player(21, 16.0, 25.0, team="DAL"),
    )
    assert [c.player.player_id for c in breakouts.pick(snap, nexts(snap), TUE, 10)] == [21, 3]
    assert [c.player.player_id for c in breakouts.pick(snap, nexts(snap), TUE, 10, team="SAS")] == [3]


# ---- the service ---------------------------------------------------------------------------


@pytest.fixture
def wired(monkeypatch):
    """The service over a hand-built morning: no database, no engine unless a test sets one."""
    state = SimpleNamespace(snapshot=spurs(), verdicts={}, engine=None, asked=[])

    def reads():
        return LiveReads(today=TUE, snapshot=state.snapshot, game_days={"SAS": (WED,)}, verdicts=state.verdicts)

    def post(path, payload, timeout):
        state.asked.append(payload)
        if isinstance(state.engine, Exception):
            raise state.engine
        return state.engine

    monkeypatch.setattr(service.live_price_service, "reads", reads)
    monkeypatch.setattr(service.optimizer_client, "enabled", lambda: state.engine is not None)
    monkeypatch.setattr(service.optimizer_client, "post", post)
    monkeypatch.setattr(service, "_season_rows", lambda ids: {3: (21.5, "C"), 4: (11.0, "F")})
    monkeypatch.setattr(service, "get_remaining_games", lambda team: 3)
    monkeypatch.setattr(service, "has_remaining_b2b", lambda team: True)
    service.clear_cache()
    yield state
    service.clear_cache()


def read(**kwargs):
    return service.BreakoutService.get_breakout_candidates.__wrapped__(**kwargs)


def engine_answer(nights, as_of=TUE):
    return {"state": {"as_of": as_of.isoformat(), "version": 7},
            "players": [{"player_id": pid, "team": "SAS", "nights": [night]} for pid, night in nights.items()]}


def night(chance, minutes, **more):
    return {"date": WED.isoformat(), "chance": chance, "minutes": minutes, **more}


def test_the_list_off_the_snapshot_when_no_engine_is_set_up(wired):
    resp = read(limit=20)
    assert resp.data.as_of_date == TUE and wired.asked == []
    first, second = resp.data.candidates
    assert (first.beneficiary.nba_player_id, first.beneficiary.player_id) == (3, 3)
    assert (first.beneficiary.depth_rank, first.beneficiary.avg_min, first.beneficiary.avg_fpts) == (2, 18.0, 21.5)
    assert (first.beneficiary.position, first.beneficiary.games_remaining, first.beneficiary.has_b2b) == ("C", 3, True)
    assert (first.injured_player.player_id, first.injured_player.name) == (WEMBY, "Victor Wembanyama")
    assert (first.injured_player.status, first.injured_player.avg_min) == ("Out", 33.0)
    assert (first.signals.projected_min_boost, first.signals.breakout_score) == (6.5, 6.5)
    assert (first.signals.opp_fpts_avg, first.signals.opp_game_count) == (None, 0)
    assert second.beneficiary.nba_player_id == 4
    assert len(read(limit=1).data.candidates) == 1
    assert read(team_filter="DAL").data.candidates == []


def test_the_engines_nights_are_read_when_it_answers_and_kept_a_minute(wired):
    # the engine has rerun since the morning: the backup's minutes are up again, the forward's are not
    wired.engine = engine_answer({
        WEMBY: night(0.0, 33.0), 2: night(0.97, 31.5), 3: night(0.97, 27.0, owed=[{"player_id": WEMBY, "minutes": 8.0}]),
        4: night(0.97, 12.5), 5: night(0.97, 12.0)})
    resp = read(limit=20)
    assert [(c.beneficiary.nba_player_id, c.signals.projected_min_boost) for c in resp.data.candidates] == [(3, 9.0)]
    (asked,) = wired.asked
    assert asked["players"] == [2, 3, 4, 5, WEMBY] and asked["owed"] is True
    assert (asked["start"], asked["end"]) == ("2026-12-08", "2026-12-18")
    read(limit=20)
    assert len(wired.asked) == 1                                   # the same answer for a minute


def test_a_rerun_the_prices_have_picked_up_is_read_at_once(wired):
    # the morning's state: the backup's boost is the morning's
    wired.snapshot = replace(spurs(), engine_version=7)
    wired.engine = engine_answer({WEMBY: night(0.0, 33.0), 3: night(0.97, 24.5), 4: night(0.97, 12.5)})
    assert [(c.beneficiary.nba_player_id, c.signals.projected_min_boost) for c in read().data.candidates] == [(3, 6.5)]
    # the engine reruns on a ruling and the prices read its new state: the list asks again
    # within the minute and shows the rerun's minutes
    wired.snapshot = replace(spurs(), engine_version=8)
    wired.engine = engine_answer({WEMBY: night(0.0, 33.0), 3: night(0.97, 27.0), 4: night(0.97, 12.5)})
    assert [(c.beneficiary.nba_player_id, c.signals.projected_min_boost) for c in read().data.candidates] == [(3, 9.0)]
    assert len(wired.asked) == 2
    read()
    assert len(wired.asked) == 2                                   # and that answer is kept in turn


def test_an_out_since_the_morning_caps_the_engines_chance_too(wired):
    wired.engine = engine_answer({WEMBY: night(0.0, 33.0), 3: night(0.97, 24.5), 4: night(0.97, 15.0)})
    wired.verdicts = {3: ((TUE, "out"),)}
    assert [c.beneficiary.nba_player_id for c in read().data.candidates] == [4]
    # a regular ruled doubtful since: the engine's chance carries his status (pricing step 8b),
    # and he is listed as that
    wired.snapshot = spurs(chance=0.95)
    wired.verdicts = {WEMBY: ((TUE, "questionable"), (WED, "doubtful"))}
    service.clear_cache()
    wired.engine = engine_answer({WEMBY: night(0.05, 33.0), 3: night(0.97, 24.5), 4: night(0.97, 12.5)})
    (only,) = read().data.candidates
    assert (only.beneficiary.nba_player_id, only.injured_player.status) == (3, "Doubtful")


def test_no_status_but_out_caps_the_engines_chance(wired):
    # the engine says he plays: a questionable tag here no longer takes him below it (pricing step 8b)
    wired.snapshot = spurs(chance=0.95)
    wired.verdicts = {WEMBY: ((WED, "questionable"),)}
    wired.engine = engine_answer({WEMBY: night(0.95, 33.0), 3: night(0.97, 24.5), 4: night(0.97, 12.5)})
    assert read().data.candidates == []


@pytest.mark.parametrize("engine", [
    RuntimeError("503"),                                           # down, slow, or no state yet
    engine_answer({3: night(0.97, 40.0)}, as_of=TUE - timedelta(days=1)),   # not caught up with the morning
    {"players": [{"player_id": 3, "nights": [night(0.97, 40.0)]}]},        # an answer with no state
])
def test_the_snapshot_stands_in_when_the_engine_cannot_be_read(wired, engine):
    wired.engine = engine
    assert [(c.beneficiary.nba_player_id, c.signals.projected_min_boost) for c in read().data.candidates] == [
        (3, 6.5), (4, 3.0)]
    read()
    assert len(wired.asked) == 1                                   # a failure is not retried on every open


def test_a_player_the_engine_leaves_out_or_answers_oddly_keeps_his_snapshot_night(wired):
    wired.engine = engine_answer({WEMBY: night(0.0, 33.0), 3: {"date": "soon", "chance": 0.97, "minutes": 40.0},
                                  4: night(1.7, 40.0)})
    wired.engine["players"].append({"player_id": 2, "absent": "no games this season", "nights": []})
    assert [(c.beneficiary.nba_player_id, c.signals.projected_min_boost) for c in read().data.candidates] == [
        (3, 6.5), (4, 3.0)]


def test_an_engine_night_on_another_date_than_his_next_game_here_is_not_read(wired):
    # the two schedules disagree on the backup's next game: the engine's night would carry no cap
    thu = (WED + timedelta(days=1)).isoformat()
    wired.engine = engine_answer({WEMBY: night(0.0, 33.0), 3: {**night(0.97, 40.0), "date": thu}, 4: night(0.97, 15.0)})
    assert [(c.beneficiary.nba_player_id, c.signals.projected_min_boost) for c in read().data.candidates] == [
        (3, 6.5), (4, 3.0)]
    # so a verdict on his next game here still takes him off the list
    wired.verdicts = {3: ((TUE, "out"),)}
    assert [c.beneficiary.nba_player_id for c in read().data.candidates] == [4]


def test_no_fresh_projection_is_an_empty_list(wired, monkeypatch):
    monkeypatch.setattr(service.live_price_service, "reads", lambda: None)
    monkeypatch.setattr(service.schedule_service, "get_nba_today", lambda: TUE)
    resp = read()
    assert resp.data.candidates == [] and resp.data.as_of_date == TUE and "no live projection" in resp.message
