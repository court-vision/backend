# Court Vision — Backend API

FastAPI REST API for [Court Vision](https://courtvision.dev), a fantasy basketball analytics platform. This service handles all user-facing API routes, reads from PostgreSQL, integrates with Clerk for authentication, and asks the features service (Rust) for everything it prices: the stream planner, the streaming line, the trade finder, the league math (projections, odds, values, the move tester), the day's lineup, the streamer list and Dime's what-ifs, priced by the pricing engine there, and the Draft lab's board, its mock seats and recap, and the category scores behind the stats rankings. There is no Python fallback: a question the features service can't answer is an error (503 `PRICING_UNAVAILABLE`).

Runs on port **8000** locally (port **8080** in Docker/Railway).

---

## Tech Stack

| Layer | Technology |
|---|---|
| Framework | FastAPI 0.128, Uvicorn, Starlette |
| Language | Python 3.12 |
| ORM | Peewee 3.18 + psycopg2 |
| Database | PostgreSQL (pooled connections via `playhouse.pool`) |
| Auth | Clerk JWT (RS256 via JWKS) + scoped API keys |
| Data validation | Pydantic v2, pydantic-settings |
| Rate limiting | slowapi (100 req/min public, 1000 req/min API key) |
| Logging | structlog (JSON in production, console in dev) |
| Emails and pushes | gofer's `notifier` |
| Containerization | Docker (multi-stage, linux/amd64, non-root user) |

---

## Directory Structure

```
backend/
├── main.py                  # App entry point: FastAPI setup, middleware, router registration
├── requirements.txt         # Pinned production dependencies
├── requirements-dev.txt     # Dev/test dependencies
├── Dockerfile               # Multi-stage build (builder + runtime)
├── pytest.ini               # Test configuration
├── pyrightconfig.json       # The modules held to the features service's contract
├── ruff.toml                # What the code may not do: wait, work on after its answer, go outside by itself
├── typings/                 # What the type checker is told about Peewee
│
├── api/
│   └── v1/
│       ├── internal/        # Authenticated routes (Clerk JWT required)
│       │   ├── auth.py
│       │   ├── teams.py
│       │   ├── matchups.py
│       │   ├── streamers.py
│       │   ├── espn.py
│       │   ├── yahoo.py
│       │   ├── notifications.py
│       │   └── api_keys.py
│       └── public/          # Unauthenticated routes (rate-limited)
│           ├── rankings.py
│           ├── players.py
│           ├── games.py
│           ├── teams.py
│           ├── ownership.py
│           ├── analytics.py  # API key required (scoped)
│           ├── schedule.py
│           └── live.py
│
├── core/
│   ├── settings.py          # Pydantic Settings, all env var config
│   ├── clerk_auth.py        # Clerk JWT verification + JWKS caching
│   ├── api_key_auth.py      # Scoped API key verification
│   ├── rate_limit.py        # slowapi limiter, rate limit constants
│   └── middleware.py        # CORS, GZip setup
│
├── db/
│   ├── base.py              # DB pool init, plugged into cv-core's tables; applies pending migrations on startup
│   ├── migrate.py           # yoyo-migrations runner (see migrations/README.md)
│   └── models/              # Only the tables no other service has a use for (drafts, stream lanes, Dime's own, ...)
│
├── services/                # In folders with an order: each imports only from those below it (.importlinter)
│   ├── steps/               # What a flow on Restate calls, a step at a time (the flows are in gofer)
│   ├── dime/                # Dime: the chat, the draft room's seat, the check-ins, and its tools
│   ├── desks/               # What one screen asks for
│   ├── drafts/              # Draft rooms: the board, the market, mock drafts and the recap
│   ├── moves/               # Everything that ends in a write to ESPN: adds, drops, lineups, pickups, lanes, late scratches, and what protects a player
│   ├── numbers/             # Questions to the features service: lineups, streams, projections, odds, values
│   ├── accounts/            # Who somebody is: sign-in, guests, and their ESPN and Yahoo connections
│   ├── leagues/             # A league and its teams, as ESPN and Yahoo say them
│   ├── nba/                 # The NBA's facts, read from `nba.*`
│   ├── sports/              # What each sport answers about its own games, tables and points
│   ├── scoring/             # A league's points and categories
│   ├── measures/            # What we send to moxie
│   └── clients/             # The way out: one module for each service that we call
│
├── schemas/                 # Pydantic request/response models
│   ├── common.py            # BaseApiResponse, ApiStatus
│   ├── player.py
│   ├── matchup.py
│   ├── streamer.py
│   └── ...
│
├── static/                  # Static data files (NBA schedule JSON, etc.)
├── scripts/                 # One-off utility scripts
├── migrations/              # yoyo SQL migrations — the schema source of truth for the shared DB
└── tests/
```

### Where a module goes

A folder imports only from those below it: `api`, then `steps`, `dime`, `desks`, `drafts`, `moves`, `numbers`,
`accounts`, `leagues`, `nba`, `sports`, `scoring`, `measures`, `clients`, `db` and `core`. Each folder's
`__init__.py` says what belongs in it, a test refuses a module that sits beside the folders, and
`lint-imports` holds the order in CI. What went against it on the day of the move is listed in
`.importlinter`: that list only gets shorter, since an import that is gone has to leave it too.

### Shared with data-platform

Anything this service and data-platform both need is written once, in
[cv-core](https://github.com/court-vision/cv-core), pinned in `requirements.txt`: the tables both use
(`cv_core.db.models`: players, games, stats, users, teams, ...), the calendar and season rules, ESPN's
words and ids, the scoring vocabulary, error codes, the alert sender, logging, crypto. The cv-core
README says how a table or a column is added, and in which order the pull requests merge.

---

## Setup & Installation

### Prerequisites

- Python 3.12
- PostgreSQL 16 (an empty database is fine — the schema is built by `migrations/` on first start)
- A [Clerk](https://clerk.com) application

### 1. Create and activate a virtual environment

```bash
cd backend
python3.12 -m venv .venv
source .venv/bin/activate
```

### 2. Install dependencies

```bash
pip install -r requirements.txt

# For development/testing:
pip install -r requirements-dev.txt
```

### 3. Configure environment variables

Create a `.env` file in `backend/` (see [Key Environment Variables](#key-environment-variables)):

```bash
cp secrets.env .env   # if a template exists, otherwise create from scratch
```

`.env` is read directly by `core/settings.py` — you do not need to export anything
into your shell. A real environment variable still wins over the file, which is how
Railway supplies configuration in a deployment.

**Point `DATABASE_URL` at the dev database, never production.** On Railway the dev
database is the `Postgres-ZxBc` service (staging environment); the `Postgres` service
is production. Local dev writes real rows and applies pending migrations on startup,
so the two must not be confused.

#### Database roles (`ops/roles.sql`)

The backend connects as the database owner. One more role exists beside it:
`ask_reader`, which the AI agent's `query_stats` tool reads on (SELECT on the two
`nba.ask_*` views only, read-only transactions, a 2 s statement timeout). Create it
once per database as a superuser with `psql "$DATABASE_URL" -f ops/roles.sql` (it
prompts for the password and never stores it), then set `ASK_READER_DATABASE_URL`
on the service. Migrations grant the views to the role when it exists, so a
database without it still migrates, and the tool falls back to the main pool.

### 4. Start the server

```bash
uvicorn main:app --reload --port 8000
```

The API will be available at `http://localhost:8000`.

Interactive docs:
- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`

### Running with Docker

```bash
docker build -t cv-backend .
docker run -p 8000:8080 --env-file .env cv-backend
```

The container starts with `python serve.py`, not the `uvicorn` command line: it
listens on port 8080 over IPv4, which is how Railway's public proxy reaches it, and
over IPv6, which is the only protocol Railway's private network carries in this
environment. gofer calls the flows routes (`/v1/internal/flows/*`) and data-platform the jobs routes (`/v1/internal/jobs/*`) at
`http://backend.railway.internal:8080`; with an IPv4-only listener those calls are
refused.

---

## Key Environment Variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `DATABASE_URL` | Yes | — | PostgreSQL connection URL (`postgresql://user:pass@host/dbname`). Read from `.env` or the environment; use the **dev** database locally (Railway `Postgres-ZxBc`), never production |
| `ASK_READER_DATABASE_URL` | No | — | The read-only `ask_reader` role (`ops/roles.sql`) the AI agent's `query_stats` tool connects as. Only the role and password are read from it; the address is always `DATABASE_URL`'s. Unset, the tool runs on the main pool in a read-only transaction with the same 2 s timeout and logs that once |
| `CLERK_JWKS_URL` | Yes | — | Clerk JWKS endpoint (`https://<your-clerk-api>.clerk.accounts.dev/.well-known/jwks.json`) |
| `CLERK_SECRET_KEY` | Yes | — | Clerk Backend API secret key (`sk_...`) |
| `PIPELINE_API_TOKEN` | Yes | — | Shared bearer token for service-to-service calls (not used by user routes) |
| `ESPN_YEAR` | No | derived (season end year, e.g. `2027`) | ESPN fantasy season year; set to pin |
| `ESPN_LEAGUE_ID` | No | `993431466` | Default ESPN league ID |
| `NBA_SEASON` | No | derived from today (flips Aug 1, e.g. `2026-27`) | NBA season string; selects `static/schedule{yy}-{yy}.json`; set to pin |
| `YAHOO_CLIENT_ID` | No | — | Yahoo OAuth app client ID |
| `YAHOO_CLIENT_SECRET` | No | — | Yahoo OAuth app client secret |
| `YAHOO_REDIRECT_URI` | No | `http://localhost:8000/v1/internal/yahoo/callback` | Yahoo OAuth redirect URI |
| `REDIS_URL` | On Railway | — | Shared Redis storage for rate-limit counters (local development counts in memory, and so does each worker while Redis can't be reached) |
| `FRONTEND_URL` | No | `http://localhost:3000` | Frontend URL (used for OAuth redirects) |
| `NOTIFIER_URL`, `NOTIFIER_TOKEN` | No | — | The notification service ([gofer](https://github.com/court-vision/gofer)'s `notifier`), over private networking on Railway, and the token it takes. It sends every email and push (`services/clients/notifier_client.py`) and has the key that browsers subscribe to pushes with. Unset, nothing is sent and push can't be turned on |
| `LOG_LEVEL` | No | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `LOG_FORMAT` | No | `json` | Log format: `json` (production) or `console` (development) |
| `HTTP_TIMEOUT` | No | `30` | HTTP client timeout in seconds |

---

## API Endpoints

All routes are prefixed under `/v1`. The server exposes two route groups:

### Public Routes (`/v1/...`)

No authentication required. Rate-limited to **100 requests/minute per endpoint per IP**. On Railway, where every public connection comes from Railway's proxy, the IP is the one the proxy names in `X-Real-IP`, and an IPv6 /64 named there counts as one. Off Railway, over the private network, and when that header is missing or malformed, it is the socket's address (`core/rate_limit.py`). Supplying an unverified `X-API-Key` header does not change this quota. The SQLMate visual-query route has its own 30/minute quota, and signing in to cv has its own two (below).

| Method | Path | Description |
|---|---|---|
| `GET` | `/v1/rankings/` | Fantasy player rankings (full season or rolling N-day window) |
| `GET` | `/v1/players/` | List NBA players with optional filters (team, position, name) |
| `GET` | `/v1/players/search` | Search the complete player dimension by name, NBA ID, or ESPN ID |
| `GET` | `/v1/players/stats` | Player stats by ESPN ID, NBA ID, or name+team |
| `GET` | `/v1/players/season` | Every player's team, season averages and injury, in one answer |
| `GET` | `/v1/players/{player_id}/profile` | Player identity and latest biographical profile snapshot |
| `GET` | `/v1/players/{player_id}/games` | Recent game log (box scores) |
| `GET` | `/v1/players/{player_id}/trends` | Performance trends and ownership change |
| `GET` | `/v1/players/{player_id}/percentiles` | Percentile ranks vs. all qualifying players |
| `GET` | `/v1/players/{player_id}/status` | Injury/availability status |
| `GET` | `/v1/players/{player_id}/ownership` | Fantasy ownership percentage + trend |
| `GET` | `/v1/games/{game_date}` | NBA games on a specific date (with live overlay for today) |
| `GET` | `/v1/games/{game_date}/{game_id}` | One game: score by period, score history and every line; a finished game as it stood at the final buzzer |
| `GET` | `/v1/teams/` | Every NBA team's latest statistics, in one answer |
| `GET` | `/v1/teams/{team_abbrev}/schedule` | NBA team schedule |
| `GET` | `/v1/teams/{team_abbrev}/stats` | Latest NBA team statistics |
| `GET` | `/v1/teams/{team_abbrev}/roster` | Last known season-stat roster, including inactive players |
| `GET` | `/v1/teams/{team_abbrev}/lines` | Each player's line in each of the team's games this season |
| `GET` | `/v1/teams/{team_abbrev}/live-game` | Live, upcoming, or most recent team game |
| `GET` | `/v1/rankings/espn` | ESPN draft ranks, ADP, auction values, eligibility, injury snapshot; paginated and historical |
| `GET` | `/v1/rankings/espn/movement` | ESPN rank, ADP, and auction movement between two resolved snapshots |
| `GET` | `/v1/rankings/live` | Court Vision's rest-of-season boards as stored this morning (points and 9-cat): each player's rank, his move over a day and a week, and ESPN's rank beside him |
| `GET` | `/v1/rankings/live/players/{player_id}` | One player's place on this morning's boards, how long ESPN has held its own rank, and his rank on every stored day of the season |
| `GET` | `/v1/players/{player_id}/projection` | ESPN projected games and per-game stats, with source and snapshot date |
| `GET` | `/v1/ownership/trending` | Players with significant ownership changes (velocity-ranked) |
| `GET` | `/v1/schedule/weeks` | All NBA schedule weeks with dates and current week |
| `GET` | `/v1/live/players/today` | Live box score stats for all players with games today (~60s cadence) |
| `POST` | `/v1/cv/login` | Start signing a terminal in (`cv login`): a short code to approve on Court Vision, and the terminal's own long one. 10 a minute |
| `POST` | `/v1/cv/login/token` | How that login stands, and cv's token, once, when it was approved. 120 a minute |

#### Analytics Routes (API Key Required)

These routes live under `/v1/analytics/` and require an `X-API-Key` header with the `analytics` scope. Rate-limited to **1000 requests/minute** per API key.

| Method | Path | Description |
|---|---|---|
| `GET` | `/v1/analytics/breakout-streamers` | Breakout streamer candidates (injury-driven opportunity players) |

---

### Internal Routes (`/v1/internal/...`)

Require a valid **Clerk JWT** in the `Authorization: Bearer <token>` header. The terminal's routes take cv's own token too (see [cv tokens](#cv-tokens-the-terminal-as-its-own-program)). A guest's key opens a few of the reads (see [Guests](#guests-a-league-without-an-account)).

#### A guest

| Method | Path | Description |
|---|---|---|
| `GET` | `/v1/guest/leagues/{league_id}` | The teams of a public ESPN league, to say which is yours (no sign-in) |
| `POST` | `/v1/guest` | Look at one of them without an account: answers with the guest's key (no sign-in) |
| `DELETE` | `/v1/internal/guest` | Delete the guest whose key this is, and their team |

#### Signing in to cv

| Method | Path | Description |
|---|---|---|
| `GET` | `/v1/internal/cv/logins/{code}` | The terminal that shows this code, to check before approving it |
| `POST` | `/v1/internal/cv/logins/{code}/approve` | Sign that terminal in to the caller's account |
| `POST` | `/v1/internal/cv/logins/{code}/deny` | Turn it away |
| `GET` | `/v1/internal/cv/terminals` | The terminals signed in to the account |
| `DELETE` | `/v1/internal/cv/terminals/{id}` | Sign one out |
| `GET`, `DELETE` | `/v1/internal/cv/me` | The calling terminal itself: `cv whoami`, `cv logout` |

#### Teams

| Method | Path | Description |
|---|---|---|
| `GET` | `/v1/internal/teams/` | Get all saved teams for the authenticated user |
| `POST` | `/v1/internal/teams/add` | Save a new ESPN/Yahoo team |
| `DELETE` | `/v1/internal/teams/remove` | Remove a saved team |
| `PUT` | `/v1/internal/teams/update` | Update team credentials |

#### Matchups

| Method | Path | Description |
|---|---|---|
| `GET` | `/v1/internal/matchups/current/{team_id}` | Current matchup for a saved team |
| `GET` | `/v1/internal/matchups/live/{team_id}` | Live matchup with per-player in-game stats (ESPN baseline + live overlay) |
| `GET` | `/v1/internal/matchups/history/{team_id}` | Daily score history for charting matchup progression |
| `GET` | `/v1/internal/matchups/week/{team_id}` | All days in the current matchup period in one request |

#### Streamers

| Method | Path | Description |
|---|---|---|
| `GET` | `/v1/internal/streamers/breakout` | Breakout candidates for logged-in users |
| `POST` | `/v1/internal/teams/{team_id}/streamers/find` | Rank free agents for streaming for a saved team (week or daily mode) |

#### Notifications

| Method | Path | Description |
|---|---|---|
| `GET` | `/v1/internal/notifications/preferences` | Get notification preferences |
| `PUT` | `/v1/internal/notifications/preferences` | Update notification preferences |
| `GET` | `/v1/internal/notifications/team-preferences` | List team-level preference overrides |
| `PUT` | `/v1/internal/notifications/team-preferences/{team_id}` | Upsert a team-level override |
| `DELETE` | `/v1/internal/notifications/team-preferences/{team_id}` | Remove a team-level override |

#### API Keys

| Method | Path | Description |
|---|---|---|
| `GET` | `/v1/internal/api-keys/` | List active API keys for the user |
| `POST` | `/v1/internal/api-keys/` | Create a new API key (raw key returned once) |
| `DELETE` | `/v1/internal/api-keys/{key_id}` | Revoke an API key (soft-delete) |

#### Other Internal Routes

| Module | Routes |
|---|---|
| `auth` | Clerk user auth helpers |
| `espn` | ESPN OAuth flow and data fetch |
| `yahoo` | Yahoo OAuth callback and token management |

---

## Authentication

### Clerk JWT (internal routes)

Internal routes (`/v1/internal/`) use Clerk's RS256 JWT. The backend fetches Clerk's JWKS on first request and caches the public keys. On token expiry or key rotation, the cache is cleared and re-fetched.

**Usage in protected routes:**

```python
from core.clerk_auth import get_current_user

@router.get("/my-endpoint")
async def handler(current_user: dict = Depends(get_current_user)):
    clerk_user_id = current_user["clerk_user_id"]
    email = current_user["email"]
```

The `clerk_user_id` is used to look up or lazily create a local `User` row via `UserSyncService.get_or_create_user()`.

### cv tokens (the terminal as its own program)

`cv login` signs a terminal in without a browser session: it shows a short code, the person approves it on Court Vision's `/cv` page, and the terminal gets a token of its own (`cvt_…`), which it sends as `Authorization: Bearer`. The database keeps only its hash; it ends when it is revoked on the Account desk, on `cv logout`, or after 90 days unused.

`api.deps.get_db_user` is the one place that takes it, and only for the routes in `core/cv_tokens.py`: everything under `/v1/internal/terminal/`, the list of teams, and Dime. Anywhere else it is a 403 `CV_TOKEN_NOT_ALLOWED` (or a 401, where a route asks Clerk directly). A new route the terminal needs goes under `/v1/internal/terminal/`.

### The iPhone app's key

The app opens Court Vision's `/app/sign-in` page in the system's sign-in sheet, with the hash of a secret it just made (OAuth's shape for an app on a phone, RFC 7636 and 8252). The person says yes there, the page goes to an address of the app's own with a code, and the app trades the code and the secret at `POST /v1/app/key` for a key (`cva_…`). A code is good once, for two minutes, and is worth nothing without the secret.

`api.deps.signed_in_user` is the one place that takes the key, and only for the routes in `core/app_keys.py`: a new screen's routes are added there, and none is taken away while a version of the app that calls it is in use. Anywhere else it is a 403 `APP_KEY_NOT_ALLOWED`. The routes that change a team or a setting, connect an ESPN account or add a team (`MOVE_ROUTES`) open only for a key whose code went to `https://www.courtvision.dev/app/signed-in`, which iOS hands to our app alone. One whose code went to `visionapp://`, which any app can claim, only reads: a move with it is a 403 `APP_KEY_READ_ONLY`. Keys are kept as hashes in `usr.cv_tokens` beside the terminals' (`kind`), and end the same way.

### Guests (a league without an account)

Anybody may paste a link to a public ESPN league and look at a team in it. `services/accounts/guests.py` gives them a user and a team like everybody else's, marked by a row in `usr.guests`, and a key (`cvg_…`) their browser sends as `Authorization: Bearer`. The database keeps only its hash.

- **What it opens**: the reads of Home, Week and Team, listed in `core/guests.py`. `api.deps.signed_in_user` is the one place that takes it; any other route is a 403 `GUEST_NEEDS_ACCOUNT`, and a key that has ended a 401 `GUEST_EXPIRED`. Every five minutes of use the league is looked at again, and one that has gone private is a 403 `GUEST_LEAGUE_PRIVATE`. A new read those desks need goes on the list; a write never does.
- **Limits**: each visitor has a rate of their own whatever the key (`core/rate_limit.py`), and all guests together share `espn_guest_max_in_flight` of the calls to ESPN, so they never keep an account waiting.
- **Nothing runs for a guest**: no alerts, no flows, no nightly snapshots. So their Week desk has finished weeks only where an account in the league has had its lineups stored. A query that goes through everybody's teams asks for `of_an_account()` (`cv_core/db/saved_teams.py`).
- **The end**: deleted with their team on asking, or by the daily sweep (`services/steps/retention_flow.py`) after 14 days unused.

### Scoped API Keys (analytics routes)

The `/v1/analytics/` endpoints use `X-API-Key` header authentication. Keys are scoped (e.g., `analytics`) and stored as SHA-256 hashes of high-entropy random keys. Analytics rate limits use the full verified key digest; the display prefix is not an identity.

```bash
curl -H "X-API-Key: cv_..." https://api.courtvision.dev/v1/analytics/breakout-streamers
```

Authenticated users can manage their own keys via `/v1/internal/api-keys/`.

---

## Response Format

All endpoints follow the `BaseApiResponse<T>` pattern:

```json
{
  "status": "success",
  "message": "Human-readable description",
  "data": { ... }
}
```

Failures use HTTP 4xx/5xx with a machine-readable `error_code`; empty datasets remain 200 successes. Rate-limited responses include `Retry-After`. Database unavailability is 503, provider errors 502/504.

`player_id` and player path parameters are **NBA IDs**; `espn_id` is a distinct ESPN ID. `/players/search` reads the player dimension, so it includes mapped rookies and players without season statistics; `/players/` keeps its existing stats-backed ranking/list contract. Profile timestamps are UTC. A profile's team is the team recorded when that profile snapshot was refreshed, not an authoritative current-roster assignment. `/players/stats` supports `window=season` or `window=lN`. Player-stat shooting/advanced percentages use 0–100; team stats, category rankings, and projections use 0–1. Stored fantasy points use the platform's default scoring weights.

ESPN snapshots accept `season=2026-27` and `as_of=2026-09-01` (newest snapshot on or before the date). They do not fall back across seasons or carry missing players forward from older snapshots. Unknown players return 404; known players without projections return 200 with `data: null`. The market collection and a player's projection include mapped rookies even without NBA game stats.

Movement independently resolves both requested dates. Positive rank/ADP changes mean improvement; positive auction changes mean increased value. Players present on only one side have a null observation and null changes.

```text
GET /v1/rankings/espn/movement?season=2026-27&from_as_of=2026-09-01&to_as_of=2026-09-08&metric=rank&direction=up&limit=25
```

```json
{
  "status": "success",
  "message": "ESPN draft market movement",
  "data": {
    "season": "2026-27",
    "source": "espn",
    "from_as_of_date": "2026-09-01",
    "to_as_of_date": "2026-09-07",
    "metric": "rank",
    "direction": "up",
    "players": [
      {
        "player_id": 203999,
        "espn_id": 3112335,
        "name": "Nikola Jokic",
        "before": {"overall_rank": 8, "adp": 7.4, "auction_value": 54.0, "auction_value_avg": 52.1},
        "after": {"overall_rank": 5, "adp": 5.8, "auction_value": 58.0, "auction_value_avg": 55.2},
        "changes": {"overall_rank": 3, "adp": 1.6, "auction_value": 4.0, "auction_value_avg": 3.1}
      }
    ],
    "total": 1,
    "limit": 25,
    "offset": 0
  }
}
```

See [the public API audit](docs/PUBLIC_API_AUDIT.md) for changes, validation, migration cleanup, and scoped follow-ups.

---

## Resilience

Every read of ESPN and Yahoo goes through `services/leagues/providers/http.py`: a bounded number at once, two attempts at one that failed for a reason that passes, and identical reads in flight share one request.

Error classification: `RateLimitError` (429), `ServerError` (5xx), `NetworkError` (timeout/connection), `ClientError` (4xx, not retried).

---

## Middleware Stack

Middleware is applied outermost-first (first added = outermost wrapper):

1. `CorrelationMiddleware` — attaches a `X-Correlation-ID` to every request/response
2. CORS and centralized exception handlers (via `setup_middleware`)

Peewee work runs in bounded `run_db` workers, which acquire and release connections. No request-wide database middleware is installed.

---

## How It Fits Into Court Vision

```
┌─────────────┐     Clerk JWT      ┌─────────────────────┐
│   Frontend  │ ─────────────────► │  backend (port 8000) │
│  (Next.js)  │ ◄───────────────── │  FastAPI + Peewee    │
└─────────────┘   JSON responses   └──────────┬──────────┘
                                              │  reads
                                   ┌──────────▼──────────┐
                                   │     PostgreSQL        │
                                   │ nba league usr ops   │
                                   └──────────▲──────────┘
                                              │  writes
                                   ┌──────────┴──────────┐
                                   │  data-platform       │
                                   │  (port 8001, ETL)    │
                                   └──────────▲──────────┘
                                              │  triggers
                                   ┌──────────┴──────────┐
                                   │  gofer (Go)          │
                                   └─────────────────────┘
```

- **gofer** asks **data-platform** for its reads and ETL jobs: its clock for the outside sources, and its flows on Restate for everything that follows from a change or comes due. There is no event bus and no database trigger: whoever makes a change tells the flow it concerns
- **data-platform** fetches from NBA API / ESPN and writes to PostgreSQL
- **backend** reads from PostgreSQL and serves user-facing API routes
- The stream planner, the streaming line and the trade finder run on the **features** service (Rust); `services/numbers/optimizer_client.py` asks it
- The Team desk's league projection, values over a window, the move tester, the day's lineup, the streamer list, Dime's what-ifs, the win chance where the league projection has none, the stream lanes' nightly prices and the Breakouts list's next games run on the features service as well, priced by the pricing engine in process; `services/numbers/fantasy_client.py` asks it
- The Draft lab's board (`services/drafts/draft_board_engine.py`), the mock seats' picks, the draft recap and the category scores of a pool of stat lines (the stats rankings, a category league's streamer values, Dime's matchup values) are worked out there too: the backend reads the facts and lays the answer out
- There is no Python fallback: a question the features service can't answer is an error (503 `PRICING_UNAVAILABLE`)
- What those requests and answers look like is the features service's contract, read here as types from the registry (`from typestry import features`): a route's constant (`features.LEAGUE_VALUES`) carries its path and the types of its body and its answer, and `optimizer_client.post` reads every answer against them, so one that isn't the contract's is the same 503. Nothing of the service's is typed again here. To use a field features added or renamed, move the `typestry` pin in `requirements.txt` past it: until then the answer's new fields are dropped as it is read. The modules that build a request or read an answer are held to the types by pyright (`pyrightconfig.json`), in CI
- What we measure goes to the metrics proxy ([court-vision/moxie](https://github.com/court-vision/moxie)), which keeps it, checks its rules and alerts. A metric or a little check is declared at the top of the module it is about, with what to do when it goes wrong (`services/measures/move_metrics.py`: every move sent to ESPN; and one each in `services/dime/service.py`, `services/leagues/league_service.py`, `services/leagues/yahoo/oauth.py`, `services/steps/late_scratch_flow.py` and `services/moves/scheduled_pickup_service.py`). `services/measures/request_metrics.py` sends how long every request took and where the time went, who used the app that day and which desks (the web app names its desk in `X-Desk`; the totals that are kept for good hold how many, never who); `services/measures/browser_timings.py` the way there and back as the browser saw it; `services/measures/page_metrics.py` which pages of the website were opened, by how many people that day, where they came from and how fast the pages were (each page says so to `POST /v1/pages/seen`; who it was is never kept, see `core/visitors.py`); `services/measures/signup_steps.py` how many got from a look at their league to an account, a team, ESPN and a first move; `services/numbers/optimizer_client.py` every question to the features service. `services/leagues/providers/http.py` every read of ESPN and Yahoo. How much memory and processor the container takes is read each time gofer's clock asks for it, at `POST /hardware` with `METRICS_TOKEN`. What matters most also warns when it often fails or gets slow, by the rules `often` and `over` (moxie's README has all four). An ordinary no is `refused`, which no rule counts; only what went wrong is `failed`. A point holds ids and fixed words, never a name or what a provider said. Recording one returns at once and never raises, and no code here may read one back to decide anything. Without `METRICS_URL` and `METRICS_TOKEN` nothing is kept
- A scheduled pickup, a stream lane and something a user asks Dime to do at a time are durable flows: the backend checks what is asked and sends a command to Restate (`services/clients/flows_client.py`), gofer's `flows` service holds the timer and calls the step back here (`api/v1/internal/flows.py`; `services/steps/pickup_flow.py`, `lane_flow.py`, `ask_flow.py`). Nothing scans for due rows. Without `RESTATE_INGRESS_URL` a development backend runs the step itself, so the row is stored and nothing times it
- A save of settings, a late scratch's swap and a look at a team Dime runs are steps of durable flows too (`services/steps/settings_flow.py`, `late_scratch_flow.py`, `team_flow.py`): what is due on a team follows from what was saved, a verdict change is answered once per team, and a team is looked at when its next check-in opens or something comes in about its players. Settings are saved once Restate has them, and in force when the save answers: with no answer from the flow in two seconds the backend runs its step itself. Each save is stored once (`usr.settings_saves`), so one that is tried again never undoes a later one
- One of Dime's check-ins (or a timed ask) is a flow of its own whose one step is the whole turn (`services/steps/checkin_flow.py`). A deploy lets it finish; when its process dies, Restate asks again at once and it runs a second time, told what the first run had decided, so nothing is sent twice. Between two mornings a check-in runs only when its board holds a question Dime hasn't weighed yet (`services/dime/checkin_graph_runs.py`); otherwise it ends as skipped, without a call to Claude. A lock in Postgres (`core/locks.py`) makes a repeated call wait for a run that is still going. Without Restate it runs in the process that started it. An ask may carry one move that the user named, and once they have let Dime send it (`PUT /v1/internal/ai/asks/{ask_id}/approval`), the run sends that very move whatever the team's automations say, and no other (`services/dime/ask_moves.py`)
- What other services call here, and the commands sent to them, is in two contracts: `backend`, which gofer's flows read (`schemas/flows.py`), and `backend-jobs`, the seven job routes the data platform calls (`api/v1/internal/jobs.py`). `api/contract.py` writes both from the routes and models, and CI publishes them to the type registry ([court-vision/typestry](https://github.com/court-vision/typestry)), which generates the other side's types. A change to one is made here and nowhere else; the registry's README has the rules for one

The backend has no pipeline or ETL code, and it never asks the NBA for anything: the data platform is the only service that does (`ruff.toml` and `tests/unit/test_concurrency_architecture.py` hold it to that). A page about games reads the tables the data platform fills, so it is as fresh as the live pipeline.

---

## Testing

```bash
# Run all tests
pytest

# Run with coverage
pytest --cov=. --cov-report=term-missing
```

Test configuration is in `pytest.ini`.

CI runs all of them on every pull request, the integration tests on a Postgres that the migrations made. It also runs
`ruff check .`, which refuses what this service may not do: wait, go on after its answer, open a connection outside a
client, or write to ESPN outside a move. The list is in `ruff.toml`, and a line that has to do one of these says why.

```bash
# Check the messages against the features service's contract (CI does before the tests)
pyright
```

No Rust binary runs in the tests: one that needs an answer of the features service's stands in for it with `tests/features_standin.py`, which holds what the test's service is asked and what it answers to the contract.
