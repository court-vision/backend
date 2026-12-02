"""Moves tested against the league (services/league_moves.py and its service): a move made on
the rosters it touches, the league projected with and without it, the trade finder's lineups,
swaps and bounds, and the service's reads and notes around them."""

import asyncio
from datetime import date, timedelta

import pytest

from core.errors import BadRequestError
from schemas.common import FantasyProvider, LeagueInfo
from schemas.league_moves import LeagueMoveTestData, LeagueTradesData
from services import league_moves as lm
from services import league_moves_service as lms
from services import league_projection as lp
from services import league_projection_service as lps

pytestmark = pytest.mark.unit

MON = date(2026, 11, 23)
WEEK1 = MON - timedelta(7)
ALL = frozenset({"ATL", "BOS", "CHI", "DEN"})
WEEKS = [lp.DatedWeek(n, WEEK1 + timedelta(7 * (n - 1)), (ALL,) * 7) for n in range(1, 5)]


def player(espn_id, name, team, value, slots=("UT",), slot="BE", chance=1.0):
    return lp.ProjPlayer(name=name, team=team, value=value, slots=frozenset(slots), chance=chance,
                         espn_id=espn_id, slot=slot, player_id=1000 + espn_id)


def league(rosters, slots, **over):
    """Four teams, three regular-season matchups (the second under way on Monday of week 2),
    two make the one-week final."""
    ids = [r.league_team_id for r in rosters]
    standings = tuple(lp.Standing(t, r.team_name, i + 1, 1, 0, 0, 100.0, 90.0)
                      for i, (t, r) in enumerate(zip(ids, rosters)))
    schedule = (
        lp.Pairing(1, ids[0], ids[1], 100.0, 90.0, "home"), lp.Pairing(1, ids[2], ids[3], 100.0, 90.0, "home"),
        lp.Pairing(2, ids[0], ids[2], 0.0, 0.0), lp.Pairing(2, ids[1], ids[3], 0.0, 0.0),
        lp.Pairing(3, ids[0], ids[3]), lp.Pairing(3, ids[1], ids[2]),
    )
    data = dict(rosters=tuple(rosters), standings=standings, schedule=schedule, periods={},
                current_matchup=2, regular_season_matchups=3, playoff_teams=2, roster_slots=slots, mine=ids[0])
    data.update(over)
    return lp.League(**data)


# a C seat and a PG seat: Atlas has a centre too many, Bricks a point guard
FIT_SLOTS = {"PG": 1, "C": 1, "BE": 1}
C1 = player(11, "Centre One", "ATL", 30, ("C",), "C")
C2 = player(12, "Centre Two", "BOS", 25, ("C",))
PG1 = player(13, "Guard One", "CHI", 10, ("PG",), "PG")
PG2 = player(21, "Guard Two", "DEN", 28, ("PG",), "PG")
PG3 = player(22, "Guard Three", "ATL", 22, ("PG",))
C3 = player(23, "Centre Three", "BOS", 12, ("C",), "C")
FIT = [
    lp.Roster(1, "Atlas", (C1, C2, PG1)),
    lp.Roster(2, "Bricks", (PG2, PG3, C3)),
    lp.Roster(3, "Cookers", (player(31, "Cook A", "ATL", 15, ("C",), "C"), player(32, "Cook B", "BOS", 15, ("PG",), "PG"),
                             player(33, "Cook C", "CHI", 2, ("PG",)))),
    lp.Roster(4, "Dunkers", (player(41, "Dunk A", "DEN", 14, ("C",), "C"), player(42, "Dunk B", "ATL", 14, ("PG",), "PG"),
                             player(43, "Dunk C", "BOS", 1, ("C",)))),
]
FAS = [player(91, "Free Big", "CHI", 9, ("C",), None), player(92, "Free Small", "DEN", 4, ("PG",), None)]


def fit_league(**over):
    return league(FIT, FIT_SLOTS, **over)


# two UT seats: Bricks has one star and little behind him, Atlas two good players and a good
# spare on its bench; no free agent beats a starter anywhere
DEPTH_SLOTS = {"UT": 2, "BE": 1}
A = player(51, "Able", "ATL", 30)
B = player(52, "Baker", "BOS", 29)
C = player(53, "Carter", "CHI", 15)
S = player(61, "Star", "DEN", 50)
T = player(62, "Thin", "ATL", 6)
U = player(63, "Usher", "BOS", 5)
DEPTH = [
    lp.Roster(1, "Atlas", (A, B, C)),
    lp.Roster(2, "Bricks", (S, T, U)),
    lp.Roster(3, "Cookers", (player(71, "Cook", "ATL", 20), player(72, "Cook Two", "BOS", 20),
                             player(73, "Cook Three", "CHI", 2))),
    lp.Roster(4, "Dunkers", (player(81, "Dunk", "DEN", 20), player(82, "Dunk Two", "ATL", 20),
                             player(83, "Dunk Three", "BOS", 2))),
]
DEPTH_FAS = [player(95, "Fill", "CHI", 4), player(96, "Scrap", "DEN", 3)]


def depth_league(**over):
    return league(DEPTH, DEPTH_SLOTS, **over)


def value_of(lg, fas, from_day=MON + timedelta(1)):
    return lm.worth([*(p for r in lg.rosters for p in r.players), *fas], lm.season_days(lg, WEEKS, from_day))


# ------------------------------- a move on the rosters ------------------------------- #


@pytest.mark.parametrize("move, code", [
    (lm.Move(), "LEAGUE_MOVE_EMPTY"),
    (lm.Move(drop=(11, 11)), "LEAGUE_MOVE_BAD_PLAYER"),
    (lm.Move(give=(11,), get=(21,)), "LEAGUE_MOVE_NO_PARTNER"),
    (lm.Move(give=(11,), get=(12,), partner=1), "LEAGUE_MOVE_BAD_PARTNER"),
    (lm.Move(give=(11,), get=(21,), partner=9), "LEAGUE_MOVE_BAD_PARTNER"),
    (lm.Move(drop=(21,)), "LEAGUE_MOVE_NOT_YOURS"),
    (lm.Move(give=(11,), get=(31,), partner=2), "LEAGUE_MOVE_NOT_THEIRS"),
    (lm.Move(add=(21,), drop=(13,)), "LEAGUE_MOVE_NOT_FREE"),
    (lm.Move(add=(91,)), "LEAGUE_MOVE_ROSTER_FULL"),
    (lm.Move(give=(11,), get=(21, 22), partner=2), "LEAGUE_MOVE_ROSTER_FULL"),
])
def test_a_move_that_can_t_be_made_says_why(move, code):
    lg = fit_league()
    with pytest.raises(lm.MoveError) as e:
        lm.apply_move(lg, FAS, move, value_of(lg, FAS))
    assert e.value.code == code


def test_a_trade_benches_what_comes_in_and_the_partner_fits_his_roster():
    lg = fit_league()
    # one for two: you drop to make room; Bricks, a player short, picks up the best free agent
    moved = lm.apply_move(lg, FAS, lm.Move(give=(11,), get=(21, 22), drop=(13,), partner=2), value_of(lg, FAS))
    mine = {p.espn_id: p for p in moved.rosters[1].players}
    assert set(mine) == {12, 21, 22} and mine[21].slot == "BE" and mine[22].slot == "BE"
    assert [p.espn_id for p in moved.partner_adds] == [91] and not moved.partner_drops
    assert {p.espn_id for p in moved.rosters[2].players} == {23, 11, 91}
    # two for one: Bricks, a player over, drops his fewest points a game (never the one he got)
    moved = lm.apply_move(lg, FAS, lm.Move(give=(12, 13), get=(21,), partner=2), value_of(lg, FAS))
    assert [p.name for p in moved.partner_drops] == ["Centre Three"]
    assert {p.espn_id for p in moved.rosters[2].players} == {22, 12, 13}
    assert moved.open_spots == 1                          # yours, left open: you didn't add


def test_a_partner_a_player_over_cuts_his_weakest_not_a_star_who_misses_games():
    # Hurt scores 40 a game but plays a tenth of them, so he is worth less over the season
    # than Centre Three (12 a game, every game); a manager still cuts Centre Three
    hurt = player(24, "Hurt", "ATL", 40, ("C",), chance=0.1)
    lg = league([FIT[0], lp.Roster(2, "Bricks", (PG2, hurt, C3)), *FIT[2:]], FIT_SLOTS)
    value = value_of(lg, FAS)
    assert value[24] < value[23]
    moved = lm.apply_move(lg, FAS, lm.Move(give=(12, 13), get=(21,), partner=2), value)
    assert [p.name for p in moved.partner_drops] == ["Centre Three"]


def test_a_trade_the_partner_has_nobody_to_drop_for_is_refused():
    # one seat and a bench: Bricks holds only the star it gives, so three coming back can't fit
    lg = league([lp.Roster(1, "Atlas", (A, B, C)), lp.Roster(2, "Bricks", (S,)), *DEPTH[2:]], {"UT": 1, "BE": 1})
    with pytest.raises(lm.MoveError) as e:
        lm.apply_move(lg, DEPTH_FAS, lm.Move(give=(51, 52, 53), get=(61,), partner=2), value_of(lg, DEPTH_FAS))
    assert e.value.code == "LEAGUE_MOVE_PARTNER_ROSTER_FULL" and "Bricks" in e.value.message


def test_a_drop_alone_leaves_a_spot_and_an_add_fills_it():
    lg = fit_league()
    assert lm.apply_move(lg, FAS, lm.Move(drop=(13,)), value_of(lg, FAS)).open_spots == 1
    moved = lm.apply_move(lg, FAS, lm.Move(drop=(13,), add=(92,)), value_of(lg, FAS))
    assert moved.open_spots == 0 and list(moved.rosters) == [1]


# ------------------------------- testing a move ------------------------------- #


def test_a_tested_trade_moves_both_teams_from_the_day_it_counts():
    out = lm.move_test(fit_league(), WEEKS, MON, FAS, lm.Move(give=(12,), get=(21,), partner=2), runs=2000, seed=4)
    assert out["from_day"] == (MON + timedelta(1)).isoformat()
    # Atlas starts Guard Two for Guard One: 18 a day more; Bricks seats Centre Two and Guard Three: 7 more
    assert out["you"]["change"]["regular_season_week"] == pytest.approx(18 * 7)
    assert out["partner"]["change"]["regular_season_week"] == pytest.approx(7 * 7)
    assert out["you"]["change"]["playoff_week"] == pytest.approx(18 * 7)
    assert out["you"]["after"]["projected_wins"] >= out["you"]["before"]["projected_wins"]
    # this week's matchup gains only from Tuesday: six days
    now = out["matchups"][0]
    assert now["status"] == "current" and now["after"]["you"] - now["before"]["you"] == pytest.approx(18 * 6)
    assert [m["matchup"] for m in out["matchups"]] == [2, 3, 4]
    assert [p["name"] for p in out["move"]["give"]] == ["Centre Two"] and out["move"]["partner_name"] == "Bricks"


def test_the_same_runs_make_a_move_worth_nothing_change_nothing():
    worthless = player(14, "Nobody", None, 0, ("PG",))
    lg = league([lp.Roster(1, "Atlas", (C1, PG1, worthless)), *FIT[1:]], FIT_SLOTS)
    out = lm.move_test(lg, WEEKS, MON, FAS, lm.Move(drop=(14,)), runs=2000, seed=4)
    assert all(v in (0, 0.0) for v in out["you"]["change"].values())
    assert out["partner"] is None and out["move"]["open_spots"] == 1


def test_a_tested_move_that_can_t_be_made_is_refused():
    with pytest.raises(lm.MoveError):
        lm.move_test(fit_league(), WEEKS, MON, FAS, lm.Move(add=(91,)), runs=100)


# ------------------------------- the finder's lineups ------------------------------- #


def test_the_finder_s_lineups_are_the_projection_s_and_a_swap_is_a_full_change():
    slots = ("PG", "C", "UT")
    days = [(MON + timedelta(i), frozenset({"ATL", "BOS"}) if i % 2 else ALL) for i in range(6)]
    lu = lm.Lineups(days, slots)
    players = [player(i, f"P{i}", ["ATL", "BOS", "CHI", "DEN"][i % 4], 10 + 3 * i,
                      [("PG", "UT"), ("C", "UT"), ("PG", "C", "UT"), ("UT",)][i % 4],
                      chance=[1.0, 0.5, 0.8][i % 3]) for i in range(1, 8)]
    keys = [lu.register(p) for p in players[:5]]
    for d, teams in days:
        i = next(j for j, (dd, _) in enumerate(lu.days) if dd == d)
        playing = frozenset(k for k in keys if i in lu.ev[k])
        assert lu.day(i, playing) == pytest.approx(lp.day_value(players[:5], teams, d, slots))
    base = lu.by_day(keys)
    for out in keys:
        loss = -lu.change(base, [out], [])
        for into in (lu.register(players[5]), lu.register(players[6])):
            assert lu.swap(base, loss, out, into) == pytest.approx(lu.change(base, [out], [into]))


def test_the_finder_keeps_the_trades_both_teams_gain_from_best_for_you_first():
    out = lm.find_trades(fit_league(), WEEKS, MON, FAS, 2, 4, partner=2)
    top = out["trades"][0]
    assert (top["kind"], [p["name"] for p in top["give"]], [p["name"] for p in top["get"]]) == (
        "1-for-1", ["Centre Two"], ["Guard Two"])
    assert top["you_gain_week"] == pytest.approx(18 * 7) and top["them_gain_week"] == pytest.approx(7 * 7)
    assert all(t["you_gain_week"] >= lm.MIN_GAIN and t["them_gain_week"] >= lm.MIN_GAIN for t in out["trades"])
    scores = [min(t["you_gain"], 2 * t["them_gain"]) for t in out["trades"]]
    assert scores == sorted(scores, reverse=True)
    assert out["complete"] and out["start"] == (MON + timedelta(1)).isoformat()


def test_a_protected_player_is_never_offered():
    out = lm.find_trades(fit_league(), WEEKS, MON, FAS, 2, 4, protected=frozenset({12}))
    assert out["trades"] and all(12 not in [p["espn_id"] for p in t["give"]] for t in out["trades"])


def test_two_for_one_consolidates_and_fills_the_spot_as_a_tested_move_does():
    lg = depth_league()
    out = lm.find_trades(lg, WEEKS, MON, DEPTH_FAS, 2, 4)
    top = out["trades"][0]
    assert top["kind"] == "2-for-1" and [p["name"] for p in top["get"]] == ["Star"]
    assert {p["name"] for p in top["give"]} == {"Able", "Baker"}
    assert [p["name"] for p in top["add"]] == ["Fill"] and len(top["partner_drops"]) == 1
    # Atlas: Star and Carter start for Able and Baker, 6 a day; Bricks: Able and Baker for Star and Thin, 3
    assert top["you_gain_week"] == pytest.approx(6 * 7) and top["them_gain_week"] == pytest.approx(3 * 7)
    assert not out["free_agent_moves"] and not out["partner_free_agent_moves"]
    move = lm.Move(give=tuple(p["espn_id"] for p in top["give"]), get=(61,), add=(95,), partner=2)
    tested = lm.apply_move(lg, DEPTH_FAS, move, value_of(lg, DEPTH_FAS))
    assert [p.espn_id for p in tested.partner_drops] == [p["espn_id"] for p in top["partner_drops"]]


def test_a_trade_worth_only_a_free_agent_its_partner_could_add_alone_isn_t_kept():
    # Ace on waivers: Bricks gains 19 a day adding him for Usher with no trade, so Able and
    # Baker for Star (3 a day to Bricks without Ace) now costs it 16 a day and isn't kept
    ace = player(97, "Ace", "CHI", 25)
    out = lm.find_trades(depth_league(), WEEKS, MON, [*DEPTH_FAS, ace], 2, 4)
    bricks = [m for m in out["partner_free_agent_moves"] if m["partner_name"] == "Bricks"]
    assert [(m["add"]["name"], m["drop"]["name"]) for m in bricks] == [("Ace", "Usher")]
    assert bricks[0]["gain_week"] == pytest.approx(19 * 7)
    assert not any({p["name"] for p in t["give"]} == {"Able", "Baker"} and t["get"][0]["name"] == "Star"
                   for t in out["trades"])
    assert all("Ace" not in [p["name"] for p in (*t["add"], *t["partner_adds"])] for t in out["trades"])


def test_your_own_free_agent_move_comes_first_and_the_trades_count_from_it():
    # Atlas starts a 3 beside Able; Fill (12) for the spare adds 9 a day with no trade
    lg = league([lp.Roster(1, "Atlas", (A, player(54, "Weak", "BOS", 3), player(55, "Spare", "CHI", 2))),
                 *DEPTH[1:]], DEPTH_SLOTS)
    fill = player(95, "Fill", "CHI", 12)
    out = lm.find_trades(lg, WEEKS, MON, [fill], 2, 4)
    assert [(m["add"]["name"], m["drop"]["name"]) for m in out["free_agent_moves"]] == [("Fill", "Spare")]
    assert out["free_agent_moves"][0]["gain_week"] == pytest.approx(9 * 7)
    for t in out["trades"]:
        assert "Fill" not in [p["name"] for p in (*t["give"], *t["add"], *t["drop"], *t["partner_adds"])]
        assert "Spare" not in [p["name"] for p in t["give"]]


def test_a_partner_keeps_a_star_its_lineup_can_spare_for_now():
    # Star is out most games (a tenth of them), so his lineup loses nothing without him, but a
    # manager keeps a 50-a-game player: Bricks adds Ace for Usher instead
    hurt = player(61, "Star", "DEN", 50, chance=0.1)
    lg = league([DEPTH[0], lp.Roster(2, "Bricks", (hurt, T, U)), *DEPTH[2:]], DEPTH_SLOTS)
    out = lm.find_trades(lg, WEEKS, MON, [player(97, "Ace", "CHI", 25)], 2, 4)
    bricks = [(m["add"]["name"], m["drop"]["name"]) for m in out["partner_free_agent_moves"]
              if m["partner_name"] == "Bricks"]
    assert bricks == [("Ace", "Usher")]


def test_a_partner_doesn_t_drop_a_player_the_free_agent_only_ties_per_game():
    # Twin and Thin both score 6 a game; Thin plays half his games, so Twin is worth more over
    # the season, but not better per game: Bricks drops Usher (5 a game) for him instead
    thin = player(62, "Thin", "ATL", 6, chance=0.5)
    lg = league([DEPTH[0], lp.Roster(2, "Bricks", (S, thin, U)), *DEPTH[2:]], DEPTH_SLOTS)
    out = lm.find_trades(lg, WEEKS, MON, [player(98, "Twin", "CHI", 6)], 2, 4)
    bricks = [(m["add"]["name"], m["drop"]["name"]) for m in out["partner_free_agent_moves"]
              if m["partner_name"] == "Bricks"]
    assert bricks == [("Twin", "Usher")]


def test_a_partner_never_takes_the_free_agent_your_move_takes():
    # Fill would start for Bricks too (12 over Thin's 6), but he is your move
    lg = league([lp.Roster(1, "Atlas", (A, player(54, "Weak", "BOS", 3), player(55, "Spare", "CHI", 2))),
                 *DEPTH[1:]], DEPTH_SLOTS)
    out = lm.find_trades(lg, WEEKS, MON, [player(95, "Fill", "CHI", 12)], 2, 4)
    assert [m["add"]["name"] for m in out["free_agent_moves"]] == ["Fill"]
    assert out["partner_free_agent_moves"] == []


def week_three(*days):
    """The calendar with matchup 3's week played on `days` (the NBA teams of each), the rest of
    that week empty."""
    return [*WEEKS[:2], lp.DatedWeek(3, WEEKS[2].start, (*days, *(frozenset(),) * (7 - len(days)))), *WEEKS[3:]]


ONE_SEAT = {"UT": 1, "BE": 1}
ZERO = player(56, "Zero One", "DEN", 1)         # DEN doesn't play in week 3
ZERO_TWO = player(57, "Zero Two", "DEN", 1)


def test_a_later_free_agent_move_never_drops_an_earlier_one():
    # one seat and two game days: Flex plays both, Grip the first, Hook the second. Flex comes
    # first, then Grip for the other spot; Hook for Flex would gain 4 more, but a player added
    # only to be dropped is no move, so the list stops at two
    weeks = week_three(frozenset({"ATL", "BOS"}), frozenset({"ATL", "CHI"}))
    lg = league([lp.Roster(1, "Atlas", (ZERO, ZERO_TWO)), *DEPTH[1:]], ONE_SEAT)
    fas = [player(97, "Flex", "ATL", 6), player(98, "Grip", "BOS", 10), player(99, "Hook", "CHI", 10)]
    moves = lm.find_trades(lg, weeks, MON, fas, 3, 3)["free_agent_moves"]
    assert [(m["add"]["name"], m["drop"]["name"]) for m in moves] == [("Flex", "Zero One"), ("Grip", "Zero Two")]
    assert [m["gain_week"] for m in moves] == [pytest.approx(12), pytest.approx(4)]


def test_a_free_agent_move_worth_exactly_the_minimum_is_made():
    # an open spot, and Edge's one game is worth MIN_GAIN over the week
    lg = league([lp.Roster(1, "Atlas", (ZERO,)), *DEPTH[1:]], ONE_SEAT)
    out = lm.find_trades(lg, week_three(frozenset({"ATL"})), MON, [player(97, "Edge", "ATL", lm.MIN_GAIN)], 3, 3)
    assert [(m["add"]["name"], m["drop"]) for m in out["free_agent_moves"]] == [("Edge", None)]


def test_the_finder_refuses_a_partner_outside_the_league():
    with pytest.raises(lm.MoveError):
        lm.find_trades(fit_league(), WEEKS, MON, FAS, 2, 4, partner=1)


# ------------------------------- the service ------------------------------- #


def _league_info(provider=FantasyProvider.ESPN):
    return LeagueInfo(provider=provider, league_id=1, team_name="Atlas", year=2026)


def _read(lg, snapshot=None):
    return lps.LeagueRead(payload={"settings": {"name": "Test League"}}, league=lg, weeks=list(WEEKS),
                          snapshot=snapshot, entries=[], seed=7, today=MON, tiebreaker=None, divisions=1)


def _patch(monkeypatch, lg, fas, loaded=True, protected=frozenset()):
    """`protected` an exception: the protections read fails with it."""
    from services import roster_protection

    async def read(info, today):
        return _read(lg), list(fas), loaded

    async def direct(_name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def ids(team_id):
        if isinstance(protected, Exception):
            raise protected
        return protected

    monkeypatch.setattr(lms, "_read", read)
    monkeypatch.setattr(lms, "run_cpu", direct)
    monkeypatch.setattr(roster_protection, "ids", ids)


def test_the_service_tests_a_move_and_says_what_the_partner_was_made_to_do(monkeypatch):
    _patch(monkeypatch, fit_league(), FAS)
    out = asyncio.run(lms.move_test(_league_info(), lm.Move(give=(12, 13), get=(21,), partner=2), today=MON,
                                    runs=500))
    data = LeagueMoveTestData.model_validate(out)
    assert data.league_name == "Test League" and data.partner.team_name == "Bricks"
    assert data.move.partner_drops[0].name == "Centre Three" and data.move.open_spots == 1
    joined = " ".join(data.notes)
    assert "counts from Tue Nov 24" in joined and "drops Centre Three" in joined and "1 open roster spot" in joined


def test_the_service_refuses_a_bad_move_with_its_code(monkeypatch):
    _patch(monkeypatch, fit_league(), FAS)
    with pytest.raises(BadRequestError) as e:
        asyncio.run(lms.move_test(_league_info(), lm.Move(add=(91,)), today=MON, runs=100))
    assert e.value.error_code == "LEAGUE_MOVE_ROSTER_FULL"


def test_the_service_finds_trades_over_the_rest_of_the_season_by_default(monkeypatch):
    _patch(monkeypatch, fit_league(), FAS, protected=frozenset({11}))
    out = asyncio.run(lms.find_trades(7, _league_info(), today=MON))
    data = LeagueTradesData.model_validate(out)
    assert (data.window.key, data.window.first_matchup, data.window.last_matchup) == ("rest_of_season", 2, 4)
    assert data.window.playoffs and data.protected == ["Centre One"]
    assert data.trades and all("Centre One" not in [p.name for p in t.give] for t in data.trades)
    assert any("protected players aren't offered: Centre One" in n for n in data.notes)


def test_protections_that_can_t_be_read_are_said_not_passed_off_as_none(monkeypatch):
    _patch(monkeypatch, fit_league(), FAS, protected=RuntimeError("database down"))
    data = LeagueTradesData.model_validate(asyncio.run(lms.find_trades(7, _league_info(), today=MON)))
    assert data.protections_read is False and data.protected == []
    assert any("protected players couldn't be read" in n for n in data.notes)
    _patch(monkeypatch, fit_league(), FAS)
    data = LeagueTradesData.model_validate(asyncio.run(lms.find_trades(7, _league_info(), today=MON)))
    assert data.protections_read is True and not any("couldn't be read" in n for n in data.notes)


def test_the_service_says_your_free_agent_move_comes_before_any_trade(monkeypatch):
    lg = league([lp.Roster(1, "Atlas", (A, player(54, "Weak", "BOS", 3), player(55, "Spare", "CHI", 2))),
                 *DEPTH[1:]], DEPTH_SLOTS)
    _patch(monkeypatch, lg, [player(95, "Fill", "CHI", 12)])
    data = LeagueTradesData.model_validate(asyncio.run(lms.find_trades(7, _league_info(), today=MON)))
    assert data.free_agent_moves[0].add.name == "Fill" and data.free_agent_moves[0].drop.name == "Spare"
    assert any(n.startswith("Before any trade, your best free-agent move: add Fill for Spare, worth +63.0 a week")
               for n in data.notes)


def test_notes_put_weeks_in_order_and_end_on_one_full_stop():
    notes = lms._common_notes(_read(fit_league()), "2026-11-24", [8, 7, 12])
    assert "weeks 7, 8 and 12 that" in notes[1]
    assert lms._sentence("Not offered: Sam Hale Jr.") == "Not offered: Sam Hale Jr."
    assert lms._sentence("Not offered: Sam Hale") == "Not offered: Sam Hale."


def test_the_service_refuses_a_window_with_its_code(monkeypatch):
    _patch(monkeypatch, fit_league(), FAS)
    with pytest.raises(BadRequestError) as e:
        asyncio.run(lms.find_trades(7, _league_info(), first_matchup=1, last_matchup=1, today=MON))
    assert e.value.error_code == "LEAGUE_VALUES_WINDOW_OVER"


def test_a_yahoo_team_is_told_moves_are_espn_only():
    with pytest.raises(BadRequestError):
        asyncio.run(lms.move_test(_league_info(FantasyProvider.YAHOO), lm.Move(drop=(1,))))


def test_a_two_for_one_you_d_have_to_drop_a_protected_player_for_is_skipped_not_an_error():
    # Atlas gets two for its star but every other player is protected: nobody to drop
    lg = league([lp.Roster(1, "Atlas", (player(51, "Star", "ATL", 50), player(52, "Keep", "BOS", 1),
                                        player(53, "Keep Two", "CHI", 1))),
                 lp.Roster(2, "Bricks", (player(61, "Good", "DEN", 30), player(62, "Fine", "ATL", 29),
                                         player(63, "Spare", "BOS", 2))), *DEPTH[2:]], DEPTH_SLOTS)
    out = lm.find_trades(lg, WEEKS, MON, DEPTH_FAS, 2, 4, protected=frozenset({52, 53}))
    assert all(len(t["get"]) == 1 for t in out["trades"])
