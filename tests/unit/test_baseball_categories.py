"""A category league of another sport than basketball, through the same code: its categories are its own
sport's, its rates are counted per what they are (nine innings, or two rates added up), and what the
features service is asked says which sport it is about. Baseball isn't on offer: nobody has such a team yet."""

from datetime import date, datetime
from types import SimpleNamespace

import pytest

from cv_core.sports import MLB, NFL
from schemas.common import LeagueInfo
from services.numbers import fantasy_client as fc
from services.numbers import matchup_whatif
from services.leagues.league_service import LeagueService
from services.scoring.categories import CategoryScoring
from services.scoring.category_value import rankable_categories
from services.scoring.models import CategoryDef, CategoryTeamScoreData, StatLine
from services.scoring.providers.espn_settings import parse_espn_category_score, parse_espn_settings
from services.scoring.resolver import resolve_scoring

pytestmark = pytest.mark.unit

# ESPN's own default categories: R, HR, RBI, SB, AVG, K, W, SV, HLD, ERA, WHIP, by statId
STANDARD = {20: False, 5: False, 21: False, 23: False, 2: False, 48: False, 53: False, 57: False, 60: False,
            47: True, 41: True}


def side(scores: dict[int, float | str]) -> dict:
    return {"cumulativeScore": {"wins": 0, "losses": 0, "ties": 0,
                                "scoreByStat": {str(i): {"score": v, "result": None} for i, v in scores.items()}}}


# one team's week as ESPN sent it, with the counts its rates are made of
WEEK = {20: 31, 5: 4, 21: 32, 23: 7, 2: 0.20118343, 48: 80, 53: 6, 57: 0, 60: 7, 47: 4.63519313, 41: 1.36480687,
        0: 338, 1: 68, 34: 233, 45: 40, 37: 79, 39: 27}


def a_league(**fields):
    return SimpleNamespace(**{"sport": "mlb", "scoring_type": "categories", "category_win_mode": "each_category",
                              "categories": [], "point_weights": {}, "position_weights": {},
                              "settings_synced_at": datetime(2026, 4, 1), **fields})


def standard() -> list[CategoryDef]:
    items = [{"statId": i, "isReverseItem": reverse, "points": 0} for i, reverse in STANDARD.items()]
    read = parse_espn_settings({"settings": {"scoringSettings": {"scoringType": "H2H_CATEGORY", "scoringItems": items}}}, MLB)
    assert read.scoring_type == "categories" and not read.unsupported and not read.warnings
    return read.categories


def test_its_categories_are_read_with_its_own_stats():
    cats = standard()
    assert [c.key for c in cats] == ["r", "hr", "rbi", "sb", "avg", "k", "w", "sv", "hld", "era", "whip"]
    assert [c.key for c in cats if not c.higher_is_better] == ["era", "whip"]
    assert [c.key for c in cats if c.is_rate] == ["avg", "era", "whip"]


def test_a_week_reads_as_espn_has_it():
    score = parse_espn_category_score(side(WEEK), MLB)
    assert (score.totals["era"], score.totals["hr"], score.totals["k"]) == (4.63519313, 4, 80)
    assert (score.raw["er"], score.raw["outs"], score.raw["p_wh"]) == (40, 233, 106)
    # basketball's reader takes the same numbers for its own
    assert parse_espn_category_score(side(WEEK)).totals["pts"] == 338


def test_what_is_still_to_come_goes_into_an_era_by_the_inning():
    cats = CategoryScoring(standard())
    base = parse_espn_category_score(side(WEEK), MLB)
    assert cats.overlay(base, StatLine()).totals["era"] == pytest.approx(4.63519313, abs=1e-4)
    more = SimpleNamespace(get=lambda key: {"er": 2.0, "outs": 18.0}.get(key, 0.0))
    out = cats.overlay(base, more)
    assert out.totals["era"] == round(27 * 42 / 251, 4) and out.raw["outs"] == 251


def test_a_staff_that_has_not_pitched_does_not_have_the_best_era():
    cats = CategoryScoring(standard())
    idle = parse_espn_category_score(side({**{i: 0 for i in WEEK}, 47: "Infinity", 41: "Infinity"}), MLB)
    assert not {"era", "whip"} & set(idle.totals) and idle.totals["avg"] == 0
    for theirs in (idle, cats.overlay(idle, StatLine())):
        won = {i.key: i.winner for i in cats.compare(parse_espn_category_score(side(WEEK), MLB).totals, theirs.totals).items}
        assert (won["era"], won["whip"], won["avg"], won["sv"]) == ("tie", "tie", "you", "tie")


def test_a_rate_stands_when_what_it_is_made_of_was_not_sent():
    ops = CategoryScoring([CategoryDef.for_key("ops", sport=MLB), CategoryDef.for_key("era", sport=MLB)])
    base = CategoryTeamScoreData(totals={"ops": 0.812, "era": 3.0}, raw={"er": 3.0, "outs": 27.0, "tb": 90.0, "ab": 200.0})
    assert ops.overlay(base, StatLine()).totals == {"ops": 0.812, "era": 3.0}


def test_the_service_is_told_the_sport_and_what_each_rate_is_counted_per():
    keys = ("hr", "avg", "era", "ops")
    league = a_league(categories=[CategoryDef.for_key(k, sport=MLB).to_json() for k in keys])
    body = fc.scoring_body(resolve_scoring(league))
    assert (body["sport"], body["weights"]) == ("mlb", {})
    hr, avg, era, ops = body["categories"]
    assert hr == {"key": "hr", "higher_is_better": True, "numerator": None, "denominator": None}
    assert avg == {"key": "avg", "higher_is_better": True, "numerator": "h", "denominator": "ab"}
    assert era == {"key": "era", "higher_is_better": False, "numerator": "er", "denominator": "outs", "per": 27.0}
    assert (ops["numerator"], ops["denominator"]) == ("on_base", "on_base_pa") and "per" not in ops
    assert ops["plus"] == {"numerator": "tb", "denominator": "ab", "per": 1.0}


def test_a_matchups_odds_are_asked_for_its_own_sport():
    def asked(scoring: fc.Scoring):
        return matchup_whatif.request(start=date(2026, 6, 1), today=date(2026, 6, 2), last_day=6, scoring=scoring,
                                      current=(0.0, 0.0), you=[], opponent=[])

    body = asked(fc.scoring_body(resolve_scoring(a_league(categories=[CategoryDef.for_key("era", sport=MLB).to_json()]))))
    assert (body["sport"], body["position_weights"]) == ("mlb", {})
    # basketball's question names none, as before
    assert not {"sport", "position_weights"} & set(asked(fc.scoring_body(resolve_scoring(None))))


def test_a_value_is_made_of_the_leagues_categories_or_its_sports():
    own = a_league(categories=[CategoryDef.for_key(k, sport=MLB).to_json() for k in ("hr", "era")])
    assert [c.key for c in rankable_categories(resolve_scoring(own))] == ["hr", "era"]
    # a points league shown on categories: baseball's standard ones, not basketball's nine
    points = a_league(scoring_type="points")
    shown = resolve_scoring(points, preview="categories")
    assert [c.key for c in rankable_categories(shown)] == list(MLB.default_categories)
    nba = resolve_scoring(None, preview="categories")
    assert shown.fingerprint[-1] == "mlb" and nba.fingerprint[-1] == "each_category"


def test_the_league_shown_on_categories_gets_its_sports_and_football_none():
    def shown(sport: str):
        info = LeagueInfo(league_id=1, team_name="T", year=2026, sport=sport, scoring_preview="categories")
        return LeagueService.summary_for_team(None, info)

    assert [c.key for c in shown("mlb").categories] == list(MLB.default_categories)
    assert shown("nba").categories[0].key == "fg_pct"
    assert not NFL.has_categories and shown("nfl") is None
