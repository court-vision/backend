import unicodedata

# ------------------------------------------ ESPN Fantasy Data ------------------------------------------
POSITION_MAP = {
    0: 'PG',
    1: 'SG',
    2: 'SF',
    3: 'PF',
    4: 'C',
    5: 'G',
    6: 'F',
    7: 'SG/SF',
    8: 'G/F',
    9: 'PF/C',
    10: 'F/C',
    11: 'UT',
    12: 'BE',
    13: 'IR',
    14: '',
    15: 'Rookie',
    # reverse
    'PG': 0,
    'SG': 1,
    'SF': 2,
    'PF': 3,
    'C': 4,
    'G': 5,
    'F': 6,
    'SG/SF': 7,
    'G/F': 8,
    'PF/C': 9,
    'F/C': 10,
    'UT': 11,
    'BE': 12,
    'IR': 13,
    'Rookie': 15,
}

# ESPN uses PHL/PHO where the NBA (and nba.teams) use PHI/PHX.
TEAM_ABBREV_CORRECTIONS = {"PHL": "PHI", "PHO": "PHX"}


def normalize_nba_abbrev(abbrev: str) -> str:
    return TEAM_ABBREV_CORRECTIONS.get(abbrev, abbrev)


PRO_TEAM_MAP = {
    0: 'FA',
    1: 'ATL',
    2: 'BOS',
    3: 'NOP',
    4: 'CHI',
    5: 'CLE',
    6: 'DAL',
    7: 'DEN',
    8: 'DET',
    9: 'GSW',
    10: 'HOU',
    11: 'IND',
    12: 'LAC',
    13: 'LAL',
    14: 'MIA',
    15: 'MIL',
    16: 'MIN',
    17: 'BKN',
    18: 'NYK',
    19: 'ORL',
    20: 'PHL',
    21: 'PHO',
    22: 'POR',
    23: 'SAC',
    24: 'SAS',
    25: 'OKC',
    26: 'UTA',
    27: 'WAS',
    28: 'TOR',
    29: 'MEM',
    30: 'CHA',
}

STATS_MAP = {
    '0': 'PTS',
    '1': 'BLK',
    '2': 'STL',
    '3': 'AST',
    '4': 'OREB',
    '5': 'DREB',
    '6': 'REB',
    '7': 'EJ',
    '8': 'FF',
    '9': 'PF',
    '10': 'TF',
    '11': 'TO',
    '12': 'DQ',
    '13': 'FGM',
    '14': 'FGA',
    '15': 'FTM',
    '16': 'FTA',
    '17': '3PM',
    '18': '3PA',
    '19': 'FG%',
    '20': 'FT%',
    '21': '3PT%',
    '22': 'AFG%',
    '23': 'FGMI',
    '24': 'FTMI',
    '25': '3PMI',
    '26': 'APG',
    '27': 'BPG',
    '28': 'MPG',
    '29': 'PPG',
    '30': 'RPG',
    '31': 'SPG',
    '32': 'TOPG',
    '33': '3PG',
    '34': 'PPM',
    '35': 'A/TO',
    '36': 'STR',
    '37': 'DD',
    '38': 'TD',
    '39': 'QD',
    '40': 'MIN',
    '41': 'GS',
    '42': 'GP',
    '43': 'TW',
    '44': 'FTR',
    '45': '45',
}

STAT_ID_MAP = {
    '00': 'total',
    '10': 'projected',
    '01': 'last_7',
    '02': 'last_15',
    '03': 'last_30',
}

# Maps user-friendly window names to ESPN stat ID prefixes
AVG_WINDOW_MAP = {
    "season": "total",       # Maps to STAT_ID_MAP '00'
    "last_7": "last_7",      # Maps to STAT_ID_MAP '01'
    "last_14": "last_15",    # ESPN uses 15-day window, maps to '02'
    "last_30": "last_30",    # Maps to STAT_ID_MAP '03'
}

ACTIVITY_MAP = {
    178: 'FA ADDED',
    180: 'WAIVER ADDED',
    179: 'DROPPED',
    181: 'DROPPED',
    188: 'MOVED',
    239: 'DROPPED',
    244: 'TRADED',
    'FA': 178,
    'WAIVER': 180,
    'TRADED': 244,
}

TRANSACTION_TYPES = {
    'DRAFT',
    'TRADE_ACCEPT',
    'WAIVER',
    'TRADE_VETO',
    'FUTURE_ROSTER',
    'ROSTER',
    'RETRO_ROSTER',
    'TRADE_PROPOSAL',
    'TRADE_UPHOLD',
    'FREEAGENT',
    'TRADE_DECLINE',
    'WAIVER_ERROR',
    'TRADE_ERROR'
}

NINE_CAT_STATS = {
    '3PM',
    'AST',
    'BLK',
    'FG%',
    'FT%',
    'PTS',
    'REB',
    'STL',
    'TO',
}

def json_parsing(obj, key):
    """Recursively pull values of specified key from nested JSON."""
    arr = []

    def extract(obj, arr, key):
        """Return all matching values in an object."""
        if isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(v, (dict)) or (isinstance(v, (list)) and  v and isinstance(v[0], (list, dict))):
                    extract(v, arr, key)
                elif k == key:
                    arr.append(v)
        elif isinstance(obj, list):
            for item in obj:
                extract(item, arr, key)
        return arr

    results = extract(obj, arr, key)
    return results[0] if results else results


def first_values(obj, keys) -> dict:
    """`json_parsing` for several keys in one walk: each key's first match, found in the
    same depth-first order. A key with no match is left out (`json_parsing` answers []).

    `Player` reads nine keys from a player's JSON, and a walk per key was most of the
    CPU of a free-agent read (300 players: about 60 ms, on the one event loop).
    """
    wanted = frozenset(keys)
    found: dict = {}

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, dict) or (isinstance(v, list) and v and isinstance(v[0], (list, dict))):
                    walk(v)
                elif k in wanted and k not in found:
                    found[k] = v
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(obj)
    return found

def remove_diacritics(s: str) -> str:
    """Removes diacritics from a string"""
    return ''.join(c for c in unicodedata.normalize('NFD', s) if unicodedata.category(c) != 'Mn')
