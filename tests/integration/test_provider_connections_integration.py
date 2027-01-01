"""
Integration: ESPN connections against the real schema.

Migration 0024's normalize-and-merge of existing rows, the one-row-per-account
upsert that makes a cookie refresh reach every team, the view the client sees,
and owner-scoped deletion.
"""

import itertools
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from cv_core import crypto
from cv_core.errors import ProviderAuthError
from db.base import db
from db.migrate import MIGRATIONS_DIR
from cv_core.db.models.provider_connections import ProviderConnection
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from schemas.common import ApiStatus, FantasyProvider, LeagueInfo
from schemas.espn import ValidateLeagueResp
from services.accounts import connection_service
from services.leagues import credential_service
from services.leagues.espn_service import EspnService
from services.leagues.league_service import LeagueService
from services.leagues.team_service import TeamService
from services.steps import settings_flow

pytestmark = [pytest.mark.integration]

SWID = "{3F2A9C1E-1B2C-4D5E-8F90-A1B2C3D4E5F6}"
OTHER = "{00000000-AAAA-BBBB-CCCC-DDDDDDDDDDDD}"
FORWARD = Path(MIGRATIONS_DIR) / "0024__espn_connection_keys_and_status.sql"
ROLLBACK = Path(MIGRATIONS_DIR) / "0024__espn_connection_keys_and_status.rollback.sql"


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    from core.settings import settings

    monkeypatch.setattr(settings, "credential_keys", f"1:{Fernet.generate_key().decode()}", raising=False)
    crypto.reset_cache()
    yield
    crypto.reset_cache()


@pytest.fixture
def user(integration_db):
    return User.create(email="espn@courtvision.dev", clerk_user_id="user_espn", created_at=datetime.now(timezone.utc))


def _team(user, name, connection_id=None):
    info = {"provider": "espn", "league_id": 1234, "team_name": name, "year": 2027}
    return Team.create(user_id=user.user_id, team_identifier=f"1234{name}", league_info=json.dumps(info),
                       provider_connection=connection_id)


def _payload(team, espn_s2, swid):
    """What TeamService hands persist(): the team's league_info plus the cookies."""
    return {**json.loads(team.league_info), "espn_s2": espn_s2, "swid": swid}


def _legacy_row(user, provider, account, secrets, updated_at):
    """A row as 0005-era code wrote it: the key exactly as pasted, updated_at chosen."""
    ciphertext, version = crypto.encrypt(json.dumps(secrets))
    (row_id,) = db.execute_sql(
        "INSERT INTO usr.provider_connections"
        " (user_id, provider, external_account_id, secret_ciphertext, key_version, updated_at)"
        " VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (user.user_id, provider, account, ciphertext, version, updated_at),
    ).fetchone()
    return row_id


def _columns():
    return {r[0] for r in db.execute_sql(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'usr' AND table_name = 'provider_connections'"
    ).fetchall()}


def test_0024_merges_spellings_of_one_account_into_the_newest(user):
    t0 = datetime(2026, 9, 1, tzinfo=timezone.utc)
    old = _legacy_row(user, "espn", SWID.lower(), {"espn_s2": "AEB-old", "swid": SWID.lower()}, t0)
    new = _legacy_row(user, "espn", SWID.strip("{}"), {"espn_s2": "AEB-new", "swid": SWID.strip("{}")},
                      t0 + timedelta(days=3))
    other = _legacy_row(user, "espn", OTHER, {"espn_s2": "AEB-other", "swid": OTHER}, t0)
    yahoo = _legacy_row(user, "yahoo", "", {"yahoo_refresh_token": "rt"}, t0)
    on_old, on_new, on_other = _team(user, "A", old), _team(user, "B", new), _team(user, "C", other)

    db.execute_sql(FORWARD.read_text())

    rows = {c.id: c for c in ProviderConnection.select().where(ProviderConnection.user == user.user_id)}
    assert set(rows) == {new, other, yahoo}, "the older spelling is merged away"
    assert rows[new].external_account_id == SWID and rows[other].external_account_id == OTHER
    assert rows[yahoo].external_account_id == ""
    assert {t.team_id: t.provider_connection_id for t in Team.select()} == {
        on_old.team_id: new, on_new.team_id: new, on_other.team_id: other,
    }, "no team is left unlinked by the merge"
    assert credential_service.load_provider_tokens(user.user_id, new)["espn_s2"] == "AEB-new"

    db.execute_sql(FORWARD.read_text())                                  # idempotent
    assert ProviderConnection.select().where(ProviderConnection.user == user.user_id).count() == 3


def test_0024_rollback_applies_and_the_forward_file_restores_it(integration_db):
    try:
        db.execute_sql(ROLLBACK.read_text())
        assert not {"verified_at", "auth_failed_at"} & _columns()
    finally:
        db.execute_sql(FORWARD.read_text())                              # the chain's state is untouched
    assert {"verified_at", "auth_failed_at"} <= _columns()


def test_one_row_per_account_however_the_swid_is_spelled(user):
    first, created = credential_service.store_espn_cookies(user.user_id, "AEB-1", SWID.lower())
    again, created_again = credential_service.store_espn_cookies(user.user_id, "AEB-2", SWID.strip("{}"))
    assert created and not created_again and first == again
    row = ProviderConnection.get_by_id(first)
    assert row.external_account_id == SWID and row.verified_at is not None
    assert credential_service.load_provider_tokens(user.user_id, first) == {"espn_s2": "AEB-2", "swid": SWID}


def test_a_refresh_through_one_team_reaches_every_team_on_the_account(user):
    """The rotation case: a new espn_s2 pasted into one team's edit form."""
    a, b = _team(user, "A"), _team(user, "B")
    for team in (a, b):
        credential_service.persist(user.user_id, team, _payload(team, "AEB-old", SWID))
    credential_service.persist(user.user_id, a, _payload(a, "AEB-new", SWID.lower()))

    b = Team.get_by_id(b.team_id)
    assert b.provider_connection_id == a.provider_connection_id
    assert credential_service.hydrate(b, {})["espn_s2"] == "AEB-new"


@pytest.fixture
def public_league(monkeypatch):
    """ESPN with one public league, which answers whatever the cookies are, and no cookie pair that it accepts."""
    async def logged_out(espn_s2, swid):
        return {"anon": True, "preferences": []}

    async def league(league_info, team_id=None):
        during()
        return ValidateLeagueResp(status=ApiStatus.SUCCESS, valid=True, message="")

    async def nothing(*_, **__):
        return None

    def during():
        state["during"]()

    state = {"during": lambda: None}
    monkeypatch.setattr(EspnService, "fetch_fan", staticmethod(logged_out))
    monkeypatch.setattr(TeamService, "_validate_league", staticmethod(league))
    monkeypatch.setattr(LeagueService, "sync_for_team", staticmethod(nothing))
    monkeypatch.setattr(settings_flow, "team_added", nothing)
    return state


def _asks(name, year=2027, **sent):
    return LeagueInfo(provider=FantasyProvider.ESPN, league_id=1234, team_name=name, year=year, **sent)


def _kept(user):
    """Every ESPN sign-in on file, by its account."""
    rows = ProviderConnection.select().where(ProviderConnection.user == user.user_id).order_by(ProviderConnection.id)
    return {r.external_account_id: credential_service.load_provider_tokens(user.user_id, r.id) for r in rows}


@pytest.mark.asyncio
async def test_no_pair_is_kept_that_espn_did_not_accept(user, public_league):
    """A public league answers anybody, and every team on an account goes by the one pair that is kept for it."""
    good = {"espn_s2": "AEB-GOOD", "swid": SWID}
    account, _ = credential_service.store_espn_cookies(user.user_id, **good)
    edited = _team(user, "Edited", account)
    sent = itertools.product((None, "", " ", "AEB-DEAD"), (None, "", "{}", "{ }", SWID, SWID.lower(), OTHER), (None, account))
    refused = 0
    for n, (espn_s2, swid, connection_id) in enumerate(sent):
        cookies = {"espn_s2": espn_s2, "swid": swid, "espn_connection_id": connection_id}
        last_season = Team.create(user_id=user.user_id, team_identifier=f"1234Old {n}", league_info=json.dumps(
            {"provider": "espn", "league_id": 1234, "team_name": f"Old {n}", "year": 2026}), provider_connection=account)
        for write in (
            lambda: TeamService.add_team(user.user_id, _asks(f"New {n}", **cookies)),
            lambda: TeamService.add_team(user.user_id, _asks(f"Old {n}", **cookies)),
            lambda: TeamService.update_team(user.user_id, edited.team_id, _asks("Edited", **cookies)),
        ):
            try:
                await write()
            except ProviderAuthError:
                refused += 1
            assert _kept(user) == {SWID: good}, cookies
        assert Team.get_by_id(last_season.team_id).provider_connection_id == account, cookies
        assert Team.get_by_id(edited.team_id).provider_connection_id == account, cookies
    assert refused


@pytest.mark.asyncio
@pytest.mark.parametrize("write", ["add", "move to this season", "edit"])
async def test_signing_in_again_while_a_team_is_saved_is_not_undone(user, public_league, write):
    """The team goes by the pair on file, which is read before the league is. The newer one must not be written over."""
    account, _ = credential_service.store_espn_cookies(user.user_id, "AEB-OLD", SWID)
    team = _team(user, "Edited", account)
    public_league["during"] = lambda: credential_service.store_espn_cookies(user.user_id, "AEB-NEW", SWID)

    if write == "edit":
        await TeamService.update_team(user.user_id, team.team_id, _asks("Renamed"))
    else:
        resp = await TeamService.add_team(user.user_id, _asks("New" if write == "add" else "Edited", 2028))
        team = Team.get_by_id(resp.team_id)
        assert (resp.moved_from_season is None) == (write == "add")

    assert _kept(user) == {SWID: {"espn_s2": "AEB-NEW", "swid": SWID}}
    assert Team.get_by_id(team.team_id).provider_connection_id == account


@pytest.mark.asyncio
async def test_half_a_pair_is_not_made_whole_with_half_of_an_old_one(user, public_league):
    """A team from before the encrypted store, whose cookies still stand in its league info, moves to this season."""
    old = {"espn_s2": "AEB-OLD", "swid": SWID}
    Team.create(user_id=user.user_id, team_identifier="1234A", league_info=json.dumps(
        {"provider": "espn", "league_id": 1234, "team_name": "A", "year": 2026, **old}))

    resp = await TeamService.add_team(user.user_id, _asks("A", swid=OTHER))

    assert resp.moved_from_season == 2026 and _kept(user) == {SWID: old}


def _fingerprint(user, connection_id):
    _, fingerprint = credential_service.load_with_fingerprint(user.user_id, connection_id)
    return fingerprint


def test_resaving_the_same_cookies_changes_nothing(user):
    """Every team edit re-persists the cookies it merged from the store."""
    team = _team(user, "A")
    credential_service.persist(user.user_id, team, _payload(team, "AEB", SWID))
    connection_id = team.provider_connection_id
    assert credential_service.mark_checked(connection_id, ok=True, fingerprint=_fingerprint(user, connection_id))
    before = ProviderConnection.get_by_id(connection_id)

    credential_service.persist(user.user_id, team, _payload(team, "AEB", SWID))

    after = ProviderConnection.get_by_id(connection_id)
    assert (after.updated_at, after.verified_at) == (before.updated_at, before.verified_at)


def test_new_cookies_clear_the_old_verdict(user):
    connection_id, _ = credential_service.store_espn_cookies(user.user_id, "AEB-1", SWID)
    credential_service.mark_checked(connection_id, ok=False, fingerprint=_fingerprint(user, connection_id))
    team = _team(user, "A")

    credential_service.persist(user.user_id, team, _payload(team, "AEB-2", SWID))

    row = ProviderConnection.get_by_id(connection_id)
    assert row.auth_failed_at is None and row.verified_at is None


def test_a_verdict_lands_only_on_the_cookies_it_checked(user):
    """A check of the old pair must not stamp a pair saved while it ran."""
    connection_id, _ = credential_service.store_espn_cookies(user.user_id, "AEB-1", SWID, verified=False)
    checked = _fingerprint(user, connection_id)
    credential_service.store_espn_cookies(user.user_id, "AEB-2", SWID, verified=False)   # replaced mid-check

    assert credential_service.mark_checked(connection_id, ok=True, fingerprint=checked) is False
    assert ProviderConnection.get_by_id(connection_id).verified_at is None


def test_a_connect_that_loses_the_insert_race_updates_instead(user, monkeypatch):
    """Two connects for one account can both find no row; the second insert
    fails on the unique key and takes the update path instead of erroring."""
    first, _ = credential_service.store_espn_cookies(user.user_id, "AEB-1", SWID)
    real_find = credential_service._find_connection
    lookups = []

    def missed_first(*args):
        lookups.append(args)
        return None if len(lookups) == 1 else real_find(*args)

    monkeypatch.setattr(credential_service, "_find_connection", missed_first)
    again, created = credential_service.store_espn_cookies(user.user_id, "AEB-2", SWID)

    assert (again, created) == (first, False)
    assert credential_service.load_provider_tokens(user.user_id, first)["espn_s2"] == "AEB-2"


def test_the_view_lists_teams_and_never_the_swid(user):
    connection_id, _ = credential_service.store_espn_cookies(user.user_id, "AEB", SWID)
    team = _team(user, "Goblins", connection_id)

    (view,) = connection_service._views(user.user_id)

    assert view.id == connection_id and view.status == "ok" and view.account_hint == "…E5F6"
    assert [(t.team_id, t.team_name) for t in view.teams] == [(team.team_id, "Goblins")]
    assert SWID.strip("{}") not in view.model_dump_json()


def test_delete_unlinks_the_teams_and_is_owner_scoped(user):
    connection_id, _ = credential_service.store_espn_cookies(user.user_id, "AEB", SWID)
    team = _team(user, "A", connection_id)
    stranger = User.create(email="other@courtvision.dev", clerk_user_id="user_other",
                           created_at=datetime.now(timezone.utc))

    assert credential_service.delete_connection(stranger.user_id, connection_id) is None
    assert credential_service.delete_connection(user.user_id, connection_id) == [team.team_id]
    assert Team.get_by_id(team.team_id).provider_connection_id is None


def test_a_new_team_finds_the_users_only_connection(user):
    credential_service.store_espn_cookies(user.user_id, "AEB", SWID)
    resolved = TeamService._resolve_connection_handle(
        user.user_id, LeagueInfo(provider=FantasyProvider.ESPN, league_id=1, team_name="T", year=2027))
    assert resolved.espn_s2 == "AEB" and resolved.swid == SWID


def test_tracked_teams_are_the_users_espn_teams_only(user):
    espn_team = _team(user, "A")
    Team.create(user_id=user.user_id, team_identifier="9Y", league_info=json.dumps(
        {"provider": "yahoo", "league_id": 9, "team_name": "Y", "year": 2027}))

    assert connection_service._tracked_espn_teams(user.user_id) == [
        (espn_team.team_id, json.loads(espn_team.league_info))]


def test_an_accepted_connection_takes_over_the_users_teams_on_that_account(user):
    """Teams saved before the connection existed -- with their own copy of the
    cookies, or none -- join it; teams elsewhere stay put."""
    from schemas.connections import EspnAccountTeam

    def account_team(espn_team_id, name):
        return EspnAccountTeam(league_id=1234, season=2027, espn_team_id=espn_team_id, team_name=name)

    # Saved last season with its own plaintext copy; ESPN has since renamed it
    legacy = Team.create(user_id=user.user_id, team_identifier="1234A", league_info=json.dumps(
        {"provider": "espn", "league_id": 1234, "team_name": "A", "year": 2026, "espn_team_id": 2,
         "espn_s2": "AEB-OLD", "swid": SWID}))
    by_name = _team(user, "B")                                    # a public league, no cookies
    other_id, _ = credential_service.store_espn_cookies(user.user_id, "AEB-X", OTHER)
    elsewhere = _team(user, "Linked", other_id)                   # already on another account
    stranger = Team.create(user_id=user.user_id, team_identifier="9999B", league_info=json.dumps(
        {"provider": "espn", "league_id": 9999, "team_name": "B", "year": 2027}))
    connection_id, _ = credential_service.store_espn_cookies(user.user_id, "AEB-NEW", SWID)

    adopted = connection_service._adopt_account_teams(user.user_id, connection_id, [
        account_team(2, "A (renamed)"), account_team(5, "B"), account_team(7, "Linked"),
    ])

    assert adopted == [legacy.team_id, by_name.team_id]
    legacy = Team.get_by_id(legacy.team_id)
    assert legacy.provider_connection_id == connection_id
    assert not {"espn_s2", "swid"} & set(json.loads(legacy.league_info)), "the old copy is dropped"
    assert credential_service.hydrate(legacy, {})["espn_s2"] == "AEB-NEW"
    assert Team.get_by_id(elsewhere.team_id).provider_connection_id == other_id
    assert Team.get_by_id(stranger.team_id).provider_connection_id is None
    (view,) = connection_service._views(user.user_id, connection_id)
    assert [t.team_id for t in view.teams] == [legacy.team_id, by_name.team_id]


# ---- Yahoo: one row per account, keyed by the guid the callback stores ----

GUID = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
YAHOO = {"yahoo_access_token": "at-1", "yahoo_refresh_token": "rt-1",
         "yahoo_token_expiry": "2026-09-15T13:00:00"}
FORWARD_0025 = Path(MIGRATIONS_DIR) / "0025__provider_connection_scope.sql"
ROLLBACK_0025 = Path(MIGRATIONS_DIR) / "0025__provider_connection_scope.rollback.sql"


def _yahoo_team(user, name, connection_id=None):
    info = {"provider": "yahoo", "league_id": 1, "team_name": name, "year": 2027,
            "yahoo_team_key": "466.l.1.t.3"}
    return Team.create(user_id=user.user_id, team_identifier=f"1{name}", league_info=json.dumps(info),
                       provider_connection=connection_id)


def _rows(user):
    return list(ProviderConnection.select().where(ProviderConnection.user == user.user_id))


def test_0025_rollback_applies_and_the_forward_file_restores_it(integration_db):
    try:
        db.execute_sql(ROLLBACK_0025.read_text())
        assert "scope" not in _columns()
    finally:
        db.execute_sql(FORWARD_0025.read_text())
    assert "scope" in _columns()


def test_a_yahoo_connection_is_one_row_per_account_and_remembers_its_scope(user):
    first = credential_service.store_provider_tokens(user.user_id, "yahoo", YAHOO, account=GUID, scope="fspt-r")
    again = credential_service.store_provider_tokens(
        user.user_id, "yahoo", {**YAHOO, "yahoo_access_token": "at-2"}, account=GUID, scope="fspt-r"
    )
    assert first == again and len(_rows(user)) == 1
    row = ProviderConnection.get_by_id(first)
    assert row.external_account_id == GUID and row.scope == "fspt-r"
    assert credential_service.load_provider_tokens(user.user_id, first)["yahoo_access_token"] == "at-2"


def test_a_second_yahoo_account_is_a_second_row(user):
    first = credential_service.store_provider_tokens(user.user_id, "yahoo", YAHOO, account=GUID, scope="fspt-r")
    second = credential_service.store_provider_tokens(
        user.user_id, "yahoo", {**YAHOO, "yahoo_refresh_token": "rt-other"}, account="OTHERGUID", scope="fspt-r"
    )
    assert first != second and len(_rows(user)) == 2


def test_adding_a_yahoo_team_lands_on_the_callbacks_row_not_a_second_one(user):
    """The add-team path hands persist() the tokens it resolved from the handle,
    with no account id: it must find the callback's keyed row by what it holds
    rather than open an unkeyed one beside it."""
    connection_id = credential_service.store_provider_tokens(
        user.user_id, "yahoo", YAHOO, account=GUID, scope="fspt-r"
    )
    team = _yahoo_team(user, "Y")

    linked = credential_service.persist(user.user_id, team, {**json.loads(team.league_info), **YAHOO})

    assert linked == connection_id and len(_rows(user)) == 1
    assert Team.get_by_id(team.team_id).provider_connection_id == connection_id
    assert "yahoo_access_token" not in json.loads(Team.get_by_id(team.team_id).league_info)


def test_a_linked_yahoo_team_keeps_its_row_when_its_tokens_change(user):
    connection_id = credential_service.store_provider_tokens(
        user.user_id, "yahoo", YAHOO, account=GUID, scope="fspt-r"
    )
    team = _yahoo_team(user, "Y", connection_id)

    linked = credential_service.persist(
        user.user_id, team, {**json.loads(team.league_info), **YAHOO, "yahoo_access_token": "at-3"}
    )

    assert linked == connection_id and len(_rows(user)) == 1
    assert credential_service.hydrate(Team.get_by_id(team.team_id), {})["yahoo_access_token"] == "at-3"
    assert ProviderConnection.get_by_id(connection_id).external_account_id == GUID


def test_a_legacy_yahoo_team_without_a_keyed_row_still_gets_an_unkeyed_one(user):
    """Tokens still sitting in league_info from before the callback stored a
    guid: the pre-0025 behaviour, so nothing a backfill has not reached breaks."""
    team = _yahoo_team(user, "Y")

    linked = credential_service.persist(user.user_id, team, {**json.loads(team.league_info), **YAHOO})

    row = ProviderConnection.get_by_id(linked)
    assert row.external_account_id == "" and row.scope is None


def test_an_update_that_resolved_another_accounts_handle_moves_the_team_there(user):
    """The tokens name the account: writing them over the row the team was on
    would hand every other team on that account the wrong credentials."""
    row_a = credential_service.store_provider_tokens(user.user_id, "yahoo", YAHOO, account=GUID, scope="fspt-r")
    tokens_b = {**YAHOO, "yahoo_access_token": "at-b", "yahoo_refresh_token": "rt-b"}
    row_b = credential_service.store_provider_tokens(user.user_id, "yahoo", tokens_b, account="OTHERGUID", scope="fspt-r")
    team = _yahoo_team(user, "Y", row_a)

    linked = credential_service.persist(user.user_id, team, {**json.loads(team.league_info), **tokens_b})

    assert linked == row_b and len(_rows(user)) == 2
    assert credential_service.load_provider_tokens(user.user_id, row_a) == YAHOO
    assert credential_service.load_provider_tokens(user.user_id, row_b) == tokens_b


def test_a_grant_learned_for_tokens_already_stored_is_recorded(user):
    connection_id = credential_service.store_provider_tokens(user.user_id, "yahoo", YAHOO, account=GUID)
    assert ProviderConnection.get_by_id(connection_id).scope is None

    again = credential_service.store_provider_tokens(user.user_id, "yahoo", YAHOO, account=GUID, scope="fspt-r")

    assert again == connection_id
    assert ProviderConnection.get_by_id(connection_id).scope == "fspt-r"
