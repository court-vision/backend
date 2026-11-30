"""Shim over cv_core.espn_vocab — the shared implementation lives in cv-core.

Kept so the repo's own import paths stay stable while consumers migrate;
data-platform carries the same shim, and the pair is watched by its
mirror-drift guard. Do not add code here — change cv-core and bump the pin.
"""

from cv_core.espn_vocab import (  # noqa: F401
    ACTIVE_SLOT_IDS,
    AVG_WINDOW_MAP,
    BENCH_SLOT_ID,
    ESPN_INJURY_STATUSES,
    ESPN_SCORING_TYPES,
    ESPN_SITE_ABBREVS,
    IR_SLOT_ID,
    IR_STATUSES,
    MAY_SIT_STATUSES,
    OUT_STATUSES,
    POSITION_MAP,
    PRO_TEAM_MAP,
    STAT_ID_MAP,
    STATS_MAP,
    TEAM_ABBREV_CORRECTIONS,
    UTIL_SLOT_ID,
    espn_scoring_format,
    first_values,
    json_parsing,
    normalize_nba_abbrev,
)
