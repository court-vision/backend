import os

from cv_core.sports import get_sport

# ------------------------------- Routes ------------------------------- #
FEATURES_SERVER_ENDPOINT = os.getenv('FEATURES_SERVER_ENDPOINT', 'http://localhost:8080')

# ----------------------------- Provider credentials ----------------------------- #
# ESPN has no OAuth "connection" to reconnect: its credentials are the espn_s2 and
# SWID cookies a user pastes, plus the season the team was saved under — ESPN
# answers 401/403 for a private league its account cannot see in that season. So
# name all three suspects instead of sending people to redo cookies that are
# usually fine. Yahoo genuinely is an OAuth connection, so its wording stands.
PROVIDER_AUTH_MESSAGES = {
	'espn': "ESPN rejected this league's credentials — check espn_s2, SWID and the season in Account",
	'yahoo': 'Your Yahoo connection expired — reconnect it in Account',
}

# Used when the provider refused a request we sent *no* credentials on. Public
# ESPN leagues need none and answer 200, so reaching here means the league is
# private and nothing was loaded for it — a different fault from a rejected
# credential, and pointing at the wrong one costs hours.
PROVIDER_AUTH_MISSING_MESSAGES = {
	'espn': 'This ESPN league is private and no credentials were sent — add espn_s2 and SWID in Account',
	'yahoo': 'No Yahoo credentials were sent — reconnect Yahoo in Account',
}


def espn_league_url(league_info) -> str:
	"""ESPN's address of a team's league (a `LeagueInfo`), in the game its sport is."""
	return get_sport(league_info.sport).espn_league_url(league_info.year, league_info.league_id)
