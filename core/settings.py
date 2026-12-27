"""
Centralized Settings Configuration

Uses Pydantic Settings to load configuration from environment variables
with validation and type coercion.
"""

from typing import Optional
from urllib.parse import urlsplit
from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from cv_core import crypto, season
from cv_core.season import espn_year_for, season_key, validate_season


# The limits that guard something every worker process shares: Postgres's
# connections, the providers' and our own services' capacity. With API_WORKERS
# above 1 each is the service's total, and a process takes its share.
WORKER_SHARED_LIMITS = (
    "db_pool_max_connections",
    "db_max_in_flight",
    "db_pool_warm_connections",
    "espn_max_in_flight",
    "espn_guest_max_in_flight",
    "yahoo_max_in_flight",
    "nba_max_in_flight",
    "sqlmate_max_in_flight",
    "email_max_in_flight",
    "fantasy_writer_max_in_flight",
)


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # Worker processes serving the API (serve.py). 1 is one process, as it always
    # was. With more, every limit in WORKER_SHARED_LIMITS below is the service's
    # total and each process takes its share (`share_limits_across_workers`), so
    # the API as a whole holds no more Postgres connections and sends ESPN,
    # Yahoo, NBA and our own services no more calls at once than one process
    # did. cpu_max_in_flight stays per process: each has its own GIL. What the
    # processes must agree on (the write fence, the late-scratch lock, the
    # check-in leader) goes through Redis: core/shared_state.py.
    api_workers: int = 1

    # Database
    database_url: str
    db_pool_max_connections: int = 20
    db_max_in_flight: int = 16
    db_queue_timeout_seconds: float = 2.0
    # Peewee closes a pooled connection this long after it was opened (its age,
    # not its idle time) and opens new ones one at a time under a process-wide
    # lock. At 300 s every connection had aged out between two visits, so the
    # next page open queued its parallel requests behind ~11 serial reconnects
    # (TCP + TLS + SCRAM, 14-28 ms each in prod): 90-330 ms on every request of
    # the burst (docs/PERF_AUDIT_2026-10.md, A2).
    db_pool_stale_timeout_seconds: int = 3600
    # Peewee's pool does not ping a connection at checkout, so run_db pings one
    # that has sat idle at least this long before using it, and swaps a dead one
    # (one whose server restarted) for a live one instead of failing a request
    # with it. A connection used more recently than this is trusted: one round
    # trip saved on each query of a burst. 0 pings at every checkout.
    db_pool_ping_after_idle_seconds: float = 30.0
    # Connections opened at startup, before the first request, so the first
    # page open after a deploy does not queue behind those serial connects.
    # 8 covers most of the Week desk's first wave (9-11 parallel requests);
    # 0 turns the warm-up off. At most db_max_in_flight are opened.
    db_pool_warm_connections: int = 8

    # CPU-bound request work (category z-scoring, response assembly) runs in its
    # own small pool -- see core/compute.py. GIL-bound, so this is a
    # monopolisation limit rather than a throughput setting.
    cpu_max_in_flight: int = 2
    cpu_queue_timeout_seconds: float = 5.0

    # Rendered-response cache for the public rankings endpoint (core/cache.py).
    # Rankings change once a day, after post-game; the TTL only bounds how long
    # a replica may lag that. 0 disables the cache (kill switch).
    rankings_cache_ttl_seconds: float = 300.0
    # ~350 KB per category body: 32 entries is a ~11 MB ceiling, against a real
    # key space of 8 (2 formats x 4 windows) plus per-caller min_games variants.
    rankings_cache_max_entries: int = 32
    # League-scored rankings are cached per league scoring configuration, not per
    # user, so this bounds distinct league setups rather than sign-ups.
    league_rankings_cache_max_entries: int = 64
    # The same rendered-response cache for the public reads Scout and Week make
    # (player and team sheets, games, schedule weeks); TTLs and memory budgets
    # live with the caches in core/public_read_cache.py. False is the kill
    # switch: every route answers exactly as it did before it was cached,
    # percentiles included (their league pool is aggregated per call again).
    public_read_cache_enabled: bool = True
    # Category leagues value players against a z-scored pool of every player
    # (services.player_value_service). The pool comes from the once-a-day
    # rolling snapshot, so each process keeps it for this long instead of
    # rebuilding it 10-13 times per Week open. 0 disables the cache (kill switch).
    category_value_cache_ttl_seconds: float = 300.0
    # Per cache: the loaded pools (~0.55 MB each, one per window) and the scored
    # pools (~0.1 MB each, one per window per league category set), so the bound
    # is on distinct league setups.
    category_value_cache_max_entries: int = 64

    # Shared fixed-window counters for SlowAPI. Railway injects REDIS_URL when
    # a Redis service is linked; RATE_LIMIT_STORAGE_URI is the explicit alias.
    # Local development may omit it and uses the limits in-memory backend.
    rate_limit_storage_uri: Optional[SecretStr] = Field(
        default=None,
        validation_alias=AliasChoices("RATE_LIMIT_STORAGE_URI", "REDIS_URL"),
    )

    # Season. Both default to the current season derived from today's date
    # (flips on Aug 1); set NBA_SEASON / ESPN_YEAR to pin them.
    nba_season: str = ""
    espn_year: int = 0

    # ESPN Configuration
    espn_league_id: int = 993431466

    # Resilience
    retry_max_attempts: int = 3
    retry_base_delay: float = 2.0
    retry_max_delay: float = 30.0
    http_timeout: int = 30
    provider_queue_timeout_seconds: float = 5.0
    espn_max_in_flight: int = 8
    # How many of those guests (core/guests.py) may hold at once, so they never keep an account waiting
    espn_guest_max_in_flight: int = 4
    yahoo_max_in_flight: int = 8
    nba_max_in_flight: int = 4
    # Concurrent identical provider GETs share one upstream request (core/inflight.py):
    # a Week open fired 11 ESPN reads at once, and 3 of them repeated one in flight.
    # In flight only (nothing is cached), never across credentials, and never across
    # a roster write. False sends every read on its own again (kill switch). The
    # write fence reaches other processes through Redis (core/inflight.py).
    provider_read_coalescing: bool = True
    # The Rust optimizers on the same features service (services/optimizer_client.py) are
    # called only with this shared token (FEATURES_TOKEN, set on both services). Unset, the
    # backend never calls them, and everything they price answers PRICING_UNAVAILABLE (503).
    features_token: Optional[SecretStr] = None
    # SQLMate is reached only over Railway private networking in deployed
    # environments. The browser talks to the public/internal proxy routes on
    # this API instead of connecting to SQLMate directly.
    sqlmate_internal_url: str = "http://localhost:8081"
    sqlmate_max_in_flight: int = 4
    sqlmate_timeout_seconds: float = 30.0
    # Outbound email is synchronous and low-volume; it gets its own small
    # pool so a burst of alerts can never consume the NBA workers.
    email_max_in_flight: int = 2

    # Lineup writes go through the private fantasy-writer service (the only
    # place the ESPN transaction protocol lives). ROSTER_WRITES_ENABLED is the
    # kill switch: off, every write route answers 403 ROSTER_WRITE_DISABLED and
    # the lineup read reports can_write=false / writes_disabled, while reads and
    # plans keep working. The writer is reached only over Railway private
    # networking (http://fantasy-writer.railway.internal:8080).
    roster_writes_enabled: bool = False
    fantasy_writer_url: str = "http://localhost:8090"
    fantasy_writer_token: Optional[SecretStr] = None
    fantasy_writer_timeout_seconds: float = 30.0  # > the writer's own 20 s ESPN timeout
    fantasy_writer_max_in_flight: int = 2
    # The late-scratch swap (POST /events/late-scratch, services/late_scratch_service.py):
    # a verdict change benches a ruled-out starter or starts a bench player now
    # available, as source 'availability', on each team whose Late scratches level
    # is act (notify only plans it, for the email). A team gets at most
    # LATE_SCRATCH_SWAPS_PER_DAY a day, one per player, and ROSTER_WRITES_ENABLED
    # off turns each into a plan.
    late_scratch_swaps_per_day: int = 3

    # Durable flows on Restate (Backboard row restate-flows): scheduled pickups, stream lanes, what a
    # user asks Dime to do at a time and a save of settings are commands to Restate's ingress on the
    # private network (http://restate.railway.internal:8080), and the flows service's objects store and
    # time them (services/flows_client.py). Unset in development, a command's step runs here and nothing
    # times it; unset anywhere else, a command is refused (503) and settings are written directly.
    restate_ingress_url: Optional[str] = None
    # How long a command waits on Restate's answer before the backend settles it itself: seconds.
    restate_timeout_seconds: float = 15.0

    # AI layer (docs/AI_LAYER_PLAN.md). AI_ENABLED is the kill switch: off, every
    # AI route answers 503 AI_DISABLED before any model call, so shipping the code
    # spends nothing until both the flag and ANTHROPIC_API_KEY are set. The hard
    # dollar ceiling is the Anthropic Console workspace spend limit; the monthly
    # budgets and per-turn bounds below sit under it.
    ai_enabled: bool = False
    anthropic_api_key: Optional[SecretStr] = None
    # An Admin API key, only to read what Anthropic bills the organization (the Usage
    # and Cost Analytics API, services/ai/bill.py) for the AI spend page's bill check.
    # It can't send a message; unset, the check says so and nothing else changes.
    anthropic_admin_key: Optional[SecretStr] = None

    # The AI agent (docs/AI_AGENT_PLAN.md): the AI desk's conversations. Also off
    # unless AI_ENABLED, and then only for the users listed here (internal
    # usr.users ids; env format is JSON: [12]). Opus 5.6 is the user's choice
    # (2026-12-22, every model call on it), at medium effort (2026-10-13).
    ai_agent_user_ids: list[int] = []
    ai_agent_model: str = "claude-opus-5-6"
    ai_agent_effort: str = "medium"
    # Every agent turn, priced from its token meters, counts against this in each
    # calendar month (UTC). Each allowed user may spend the budget divided by the
    # allowlist's size. The Console workspace spend limit stays the last line.
    # This and the two monthly budgets below are defaults: a cap set on the data
    # platform's AI spend page (usr.ai_caps, migration 0054) replaces any of them,
    # and can give one user a cap of their own on the desk or autopilot line.
    ai_monthly_budget_usd: float = 100.0
    # The whole app's AI spend in a calendar month (UTC): the desk, check-ins and the
    # analyst together (James, 2026-11-23: his Claude plan's $100 a month). Every
    # reservation is held to it on top of its own line's cap; a cap set on the AI
    # spend page (line 'app', migration 0056) replaces it.
    ai_app_monthly_budget_usd: float = 100.0
    # One turn's bounds. Past the spend ceiling its next model call is its last,
    # made without tools; and a turn is refused while less than the ceiling is
    # left in the month, so no turn can carry spend far past a cap. A turn's tool
    # calls are its lookups: past them a lookup is refused, but what records or shows
    # the answer still runs (services/ai/agent.py ANSWER_TOOL_NAMES).
    ai_agent_turn_max_usd: float = 1.0
    ai_agent_max_model_calls: int = 8
    ai_agent_max_tool_calls: int = 20
    ai_agent_turn_timeout_seconds: float = 150.0
    # A conversation past either limit is closed: start a new one. Every turn
    # resends the whole history, so a long conversation costs more per turn.
    ai_agent_max_turns: int = 20
    ai_agent_max_context_tokens: int = 150_000

    # Dime's check-ins (the Dime autopilot plan, step 3; services/ai/checkins.py):
    # turns Dime starts itself on a schedule. They run on a team of an account with CV
    # AI access (AI_AGENT_USER_IDS) that has a usr.autopilot row with check-ins on (set
    # in the Account desk's AI and automation), and only while AUTOPILOT_ENABLED and
    # AI_ENABLED are on. (AUTOPILOT_TEAM_IDS, the team allowlist, went on 2026-11-15:
    # every team of such an account can be set to AI or autopilot; a leftover value is
    # ignored.) They are priced like any turn
    # (AI_AGENT_TURN_MAX_USD is the ceiling of each) but on their own monthly line,
    # shared by every autopilot team, so they can't eat the AI desk's budget. A
    # check-in reads more than a chat answer, so it gets more steps and more time.
    autopilot_enabled: bool = True
    autopilot_monthly_budget_usd: float = 60.0
    autopilot_checkins_per_day: int = 6
    autopilot_checkin_max_model_calls: int = 12
    autopilot_checkin_max_tool_calls: int = 32
    autopilot_checkin_timeout_seconds: float = 360.0
    # Check-ins started together (every team's slot comes due in the same tick) would each
    # write Dime's fixed prefix to the prompt cache, since a call can read it only once the
    # call that wrote it has begun to answer. The first of them starts at once and the
    # rest wait this long after it, then read the prefix (services/ai/checkins.py
    # `_stagger`). 0 starts every check-in at once; at most 60.
    autopilot_checkin_stagger_seconds: float = 15.0
    # The decision graph beside the check-ins (services/ai/checkin_graph_runs.py): what each
    # check-in's calls come to without Claude, recorded and never acted on. Its close calls go to
    # Jev through OpenRouter, at a fraction of a cent a check-in, so the key is also its switch:
    # without one no graph is run, and once it is set the next check-in works out the ones before.
    openrouter_api_key: Optional[SecretStr] = None
    checkin_graph_model: str = "typesafe/jev-1.14"
    # Steering, acting, event check-ins and the draft (the plan's steps 4 to 7) have no
    # switch of their own. Steering (services/ai/steering.py: the steer, set_lane and
    # cancel_pickup tools, their chips, and the pins a sent lineup chip leaves) and Dime in
    # the Draft desk (services/ai/draft.py) come with the AI desk: AI_ENABLED and the
    # account's place on AI_AGENT_USER_IDS. Acting (services/ai/acting.py) and event
    # check-ins (services/ai/events.py) happen only on a team of an account with CV AI
    # access, and only for an automation its owner put at AI. AUTOPILOT_ENABLED, ROSTER_WRITES_ENABLED
    # and the team's Pause stop them.
    # The policy every move Dime sends itself is held to. The day's cap counts Dime's own adds
    # (lanes keep their own budget); over the matchup and the season Dime keeps to the league's
    # own add limits, ESPN's settings, which every add counts toward, and may use all of them
    # (James, 2026-11-15). It never drops a player the user protected (the roster lock); a team
    # Dime starts acting on gets its first this-many draft picks still on the roster protected,
    # once (services/roster_protection.py `seed`). A player Dime added may be dropped the next
    # day (streaming a spot).
    autopilot_adds_per_day: int = 2
    autopilot_seed_protected: int = 6
    # Auto-pause: the team pauses (and the user gets an email) after this many refused writes
    # in a day, this many blocks by the same rule in a day, or any ESPN credential error.
    autopilot_pause_refused: int = 2
    autopilot_pause_same_block: int = 2
    # The live rankings' analyst (the Live rankings plan, step 4; services/ai/analyst.py):
    # one short read per player the data platform's morning screen picks, answered as a
    # note in the projection's own inputs (a return date, minutes, a share of the offense)
    # with the stored items it rests on. It runs while AI_ENABLED and ANALYST_ENABLED are
    # on, belongs to no user, and spends on a monthly line of its own, so a morning of
    # reads can't use up the AI desk's budget or the check-ins'. Each read reserves
    # ANALYST_READ_MAX_USD before its one model call and is settled to what it cost.
    analyst_enabled: bool = True
    analyst_model: str = "claude-opus-5-6"
    analyst_effort: str = "medium"
    analyst_monthly_budget_usd: float = 40.0
    analyst_read_max_usd: float = 0.30
    analyst_read_timeout_seconds: float = 75.0
    # Dime in the Draft desk (the Dime autopilot plan, step 7; services/ai/draft.py): a plan before
    # the draft (set as the room's punts), a note when the user's pick is near, a read of the recap,
    # and the user's seat in a mock room (Dime makes the user's picks through the room's own pick
    # path; a live ESPN draft stays advice, since nothing writes a pick to ESPN). Every note is a
    # turn on the AI desk's spend line, started from the room, for an account on the AI desk's list
    # with its Dime in draft rooms switch on. A note answers one question with the board already
    # read, so it gets a short leash.
    dime_draft_max_model_calls: int = 5
    dime_draft_max_tool_calls: int = 10
    dime_draft_timeout_seconds: float = 120.0
    # Dime's event check-ins (the Dime autopilot plan, step 6; services/ai/events.py): when an
    # availability verdict changes or a news item lands about a player on a team Dime runs with
    # its Late scratches row at AI, the team gets a check-in about it, before his game locks.
    # At most this many event check-ins a day per team, and never one that would take a
    # scheduled check-in's place under AUTOPILOT_CHECKINS_PER_DAY; an event that comes in this
    # close before a scheduled check-in opens waits for it. A team's roster is read from ESPN at
    # most once per this many seconds.
    autopilot_event_checkins_per_day: int = 3
    autopilot_event_fold_minutes: int = 20
    autopilot_event_roster_ttl_seconds: int = 600
    # The connection the agent's query_stats tool reads on (services/ai/stats/
    # reader.py; docs/QUERY_STATS_PLAN.md): the read-only ask_reader role from
    # ops/roles.sql, as postgresql://ask_reader:<password>@<host>/<db>. Only the
    # role and its password are read from it: the address is always
    # DATABASE_URL's. Unset, the tool runs on the main pool in a read-only
    # transaction with the same 2 s timeout and says so in the log.
    ask_reader_database_url: Optional[str] = None

    # Logging
    log_level: str = "INFO"
    log_format: str = "json"  # "json" or "console"
    service_name: str = "court-vision-api"

    # Pipeline Auth
    pipeline_api_token: SecretStr

    # Clerk Auth
    clerk_jwks_url: str
    clerk_secret_key: SecretStr
    # JWT issuer to verify against; derived from clerk_jwks_url when unset
    clerk_issuer: Optional[str] = None
    # Frontend origins allowed as the token's `azp` (authorized party).
    # Empty disables the check. Env format is JSON: ["http://localhost:3000"]
    clerk_authorized_parties: list[str] = []

    # The app map's account (docs/APP_MAP_PLAN.md): the Clerk user the crawler
    # signs in as to map the signed-in desks. The account writes like any other;
    # the crawl's own requests carry core/app_map_crawl.APP_MAP_CRAWL_HEADER and are
    # refused anything but GET/HEAD/OPTIONS and the two searches in
    # APP_MAP_READS (403 APP_MAP_READ_ONLY). APP_MAP_TOKEN is the bearer the crawl presents to
    # POST /v1/internal/app-map/sign-in-token for a one-time sign-in as that
    # user; CI never holds the Clerk secret or the account's password.
    app_map_clerk_user_id: Optional[str] = None
    app_map_token: Optional[SecretStr] = None
    # The bearer the workflow's upload step presents to
    # PUT /v1/internal/app-map/maps/{build}. A token of its own: it can replace
    # the map CV AI reads, so only the upload step holds it, never the crawl.
    app_map_upload_token: Optional[SecretStr] = None

    # Yahoo OAuth Configuration
    yahoo_client_id: Optional[str] = None
    yahoo_client_secret: Optional[SecretStr] = None
    yahoo_redirect_uri: str = "http://localhost:8000/v1/internal/yahoo/callback"
    frontend_url: str = "http://localhost:3000"

    # Resend (email notifications)
    resend_api_key: Optional[SecretStr] = None
    notification_from_email: str = "alerts@courtvision.dev"
    lineup_alert_window_minutes: int = 150  # broad outer gate; must be >= max user-configurable value (150)

    # Web push (push alerts, phone screens step 2b): the VAPID private key, the 32-byte P-256
    # scalar in base64url (cv_core.web_push.generate_vapid_keys). Unset, alerts only email.
    # The browser's public key is derived from it, so it is the one value to set, the same on
    # the backend and the data platform. The subject tells push services who sends.
    vapid_private_key: Optional[SecretStr] = None
    vapid_subject: str = "https://www.courtvision.dev"

    # Deployment metadata (Railway injects these at runtime; unset locally)
    railway_git_commit_sha: Optional[str] = None
    railway_environment_name: Optional[str] = None

    # Sentry. No DSN -> SDK not initialised (dev, tests).
    sentry_dsn: Optional[SecretStr] = None
    sentry_environment: Optional[str] = None  # defaults to the Railway environment name, else "development"
    sentry_traces_sample_rate: float = 0.0

    # Request timing (core/tracing.py, services/request_timings.py): every
    # request's time, split into ESPN, Postgres, our own code and the rest, is
    # written to ops.request_timings for the data-platform dashboard's Latency
    # page. Rows are inserted in batches every flush interval and kept for the
    # retention period. Off: no spans, no rows (Railway tracing then sees only
    # its own edge spans).
    request_timings_enabled: bool = True
    request_timings_flush_seconds: float = 10.0
    request_timings_retention_days: int = 30
    request_timings_queue_max: int = 5000

    # Our own metrics (the repo moxie; services/move_metrics.py is the first to record any): where the
    # metrics proxy is, over private networking on Railway, and the token it takes. Without both,
    # nothing is kept or sent, and nothing else changes.
    metrics_url: Optional[str] = None
    metrics_token: Optional[SecretStr] = None

    # Event-loop watchdog: exit the process (Railway restarts it) when the loop has not
    # serviced a heartbeat for this many seconds. 0 disables (tests, local dev).
    loop_watchdog_stall_s: float = 45.0

    # Envelope-encryption keys for stored provider credentials, as
    # "1:<fernet-key>,2:<fernet-key>" (newest last). Empty disables the
    # encrypted store and falls back to the legacy plaintext column -- see
    # cv_core/crypto.py. Not a SecretStr: it is parsed once at import and the
    # wrapper only makes that awkward without hiding anything (Sentry scrubbing
    # already covers keys named like this).
    credential_keys: str = ""

    # Live matchup overlay: pick the overlay day from the baseline's stored day
    # watermark (services/matchup_window.py) instead of the old wall-clock rule.
    # ON since 2026-08-30: the ordering question the opening-night probe was
    # built to answer (does ESPN advance latestScoringPeriod before totalPoints
    # absorbs the day?) stopped mattering when the write side started enforcing
    # the pairing — data-platform's daily_matchup_scores refuses to store a
    # watermark whose totals haven't moved, so a baseline can never claim
    # coverage it lacks. Both rules are still computed on every request and
    # disagreements logged as `matchup_window_divergence`; the probe stays
    # deployed as confirmation. Flip via LIVE_WINDOW_FROM_WATERMARK=false if
    # opening week says otherwise.
    live_window_from_watermark: bool = True

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        """Validate log level is a valid Python logging level."""
        valid_levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        upper_v = v.upper()
        if upper_v not in valid_levels:
            raise ValueError(f"log_level must be one of {valid_levels}")
        return upper_v

    @field_validator("ai_agent_effort", "analyst_effort")
    @classmethod
    def validate_ai_effort(cls, v: str) -> str:
        allowed = {"low", "medium", "high", "xhigh", "max"}
        lower_v = v.lower()
        if lower_v not in allowed:
            raise ValueError(f"effort must be one of {sorted(allowed)}")
        return lower_v

    @field_validator("log_format")
    @classmethod
    def validate_log_format(cls, v: str) -> str:
        """Validate log format is either json or console."""
        lower_v = v.lower()
        if lower_v not in {"json", "console"}:
            raise ValueError("log_format must be 'json' or 'console'")
        return lower_v

    @model_validator(mode="after")
    def validate_concurrency_limits(self) -> "Settings":
        limits = {
            "db_pool_max_connections": self.db_pool_max_connections,
            "db_max_in_flight": self.db_max_in_flight,
            "cpu_max_in_flight": self.cpu_max_in_flight,
            "espn_max_in_flight": self.espn_max_in_flight,
            "espn_guest_max_in_flight": self.espn_guest_max_in_flight,
            "yahoo_max_in_flight": self.yahoo_max_in_flight,
            "nba_max_in_flight": self.nba_max_in_flight,
            "sqlmate_max_in_flight": self.sqlmate_max_in_flight,
            "email_max_in_flight": self.email_max_in_flight,
            "fantasy_writer_max_in_flight": self.fantasy_writer_max_in_flight,
        }
        invalid = [name for name, value in limits.items() if value <= 0]
        if invalid:
            raise ValueError(f"concurrency limits must be positive: {', '.join(invalid)}")
        if self.db_max_in_flight >= self.db_pool_max_connections:
            raise ValueError("db_max_in_flight must be smaller than db_pool_max_connections")
        if self.db_pool_stale_timeout_seconds <= 0:
            # 0 would mean "never recycle" to Peewee, whose pool does not ping
            # a connection on checkout; keep a finite lifetime.
            raise ValueError("db_pool_stale_timeout_seconds must be positive")
        if self.db_pool_warm_connections < 0:
            raise ValueError("db_pool_warm_connections must not be negative")
        if self.db_pool_ping_after_idle_seconds < 0:
            raise ValueError("db_pool_ping_after_idle_seconds must not be negative")
        timeouts = (
            self.db_queue_timeout_seconds,
            self.provider_queue_timeout_seconds,
            self.cpu_queue_timeout_seconds,
            self.sqlmate_timeout_seconds,
            self.fantasy_writer_timeout_seconds,
        )
        if any(t <= 0 for t in timeouts):
            raise ValueError("concurrency queue timeouts must be positive")
        if self.rankings_cache_ttl_seconds < 0 or self.rankings_cache_max_entries < 0:
            raise ValueError("rankings cache settings must not be negative")
        if self.category_value_cache_ttl_seconds < 0 or self.category_value_cache_max_entries < 0:
            raise ValueError("category value cache settings must not be negative")
        return self

    @model_validator(mode="after")
    def share_limits_across_workers(self) -> "Settings":
        """Each worker process's share of the service-wide limits (`api_workers`).

        Rounded up, so a share is never 0 and the service's total can exceed the
        setting by less than one per process. The pool keeps one connection more
        than the process may use at once (validate_concurrency_limits), and the
        warm-up stays off when it was off. Guests are the other way round: their
        share is rounded down and stays under ESPN's, whatever the workers and
        the settings, so there is always a call to ESPN they can't hold.
        """
        if self.api_workers < 1:
            raise ValueError("api_workers must be at least 1")
        workers = self.api_workers
        guests = self.espn_guest_max_in_flight // workers
        if workers > 1:
            for name in WORKER_SHARED_LIMITS:
                setattr(self, name, -(-getattr(self, name) // workers))
            self.db_pool_max_connections = max(self.db_pool_max_connections, self.db_max_in_flight + 1)
        self.espn_max_in_flight = max(self.espn_max_in_flight, 2)
        self.espn_guest_max_in_flight = max(1, min(guests, self.espn_max_in_flight - 1))
        return self

    @model_validator(mode="after")
    def require_private_sqlmate_on_railway(self) -> "Settings":
        """A deployed API must never proxy SQLMate through a public hostname."""
        if not self.railway_environment_name:
            return self

        parsed = urlsplit(self.sqlmate_internal_url)
        hostname = parsed.hostname or ""
        if parsed.scheme != "http" or not hostname.endswith(".railway.internal"):
            raise ValueError(
                "SQLMATE_INTERNAL_URL must use an http://*.railway.internal private domain on Railway"
            )
        return self

    @model_validator(mode="after")
    def require_private_fantasy_writer_on_railway(self) -> "Settings":
        """Writes on a deployed API only ever leave over private networking, with a token."""
        if not self.railway_environment_name or not self.roster_writes_enabled:
            return self

        parsed = urlsplit(self.fantasy_writer_url)
        hostname = parsed.hostname or ""
        if parsed.scheme != "http" or not hostname.endswith(".railway.internal"):
            raise ValueError(
                "FANTASY_WRITER_URL must use an http://*.railway.internal private domain on Railway"
            )
        if not self.fantasy_writer_token:
            raise ValueError("FANTASY_WRITER_TOKEN is required when ROSTER_WRITES_ENABLED is on")
        return self

    @model_validator(mode="after")
    def require_complete_ai_config(self) -> "Settings":
        """AI_ENABLED without a key, or with a zero budget, is a misconfiguration, not a mode."""
        if not self.ai_enabled:
            return self
        if not self.anthropic_api_key:
            raise ValueError("ANTHROPIC_API_KEY is required when AI_ENABLED is on")
        bounds = {
            "ai_monthly_budget_usd": self.ai_monthly_budget_usd,
            "ai_app_monthly_budget_usd": self.ai_app_monthly_budget_usd,
            "ai_agent_turn_max_usd": self.ai_agent_turn_max_usd,
            "ai_agent_max_model_calls": self.ai_agent_max_model_calls,
            "ai_agent_max_tool_calls": self.ai_agent_max_tool_calls,
            "ai_agent_turn_timeout_seconds": self.ai_agent_turn_timeout_seconds,
            "ai_agent_max_turns": self.ai_agent_max_turns,
            "ai_agent_max_context_tokens": self.ai_agent_max_context_tokens,
            "autopilot_monthly_budget_usd": self.autopilot_monthly_budget_usd,
            "autopilot_checkins_per_day": self.autopilot_checkins_per_day,
            "autopilot_checkin_max_model_calls": self.autopilot_checkin_max_model_calls,
            "autopilot_checkin_max_tool_calls": self.autopilot_checkin_max_tool_calls,
            "autopilot_checkin_timeout_seconds": self.autopilot_checkin_timeout_seconds,
            "autopilot_event_checkins_per_day": self.autopilot_event_checkins_per_day,
            "autopilot_event_roster_ttl_seconds": self.autopilot_event_roster_ttl_seconds,
            "dime_draft_max_model_calls": self.dime_draft_max_model_calls,
            "dime_draft_max_tool_calls": self.dime_draft_max_tool_calls,
            "dime_draft_timeout_seconds": self.dime_draft_timeout_seconds,
            "analyst_monthly_budget_usd": self.analyst_monthly_budget_usd,
            "analyst_read_max_usd": self.analyst_read_max_usd,
            "analyst_read_timeout_seconds": self.analyst_read_timeout_seconds,
        }
        invalid = [name for name, value in bounds.items() if value <= 0]
        if invalid:
            raise ValueError(f"AI bounds must be positive: {', '.join(invalid)}")
        if not 0 <= self.autopilot_checkin_stagger_seconds <= 60:
            raise ValueError("AUTOPILOT_CHECKIN_STAGGER_SECONDS must be between 0 and 60")
        return self

    @model_validator(mode="after")
    def derive_season(self) -> "Settings":
        """NBA_SEASON defaults to today's season; ESPN_YEAR to the season's end year."""
        if not self.nba_season:
            self.nba_season = season_key()
        validate_season(self.nba_season)
        if not self.espn_year:
            self.espn_year = espn_year_for(self.nba_season)
        return self

    @model_validator(mode="after")
    def derive_sentry_environment(self) -> "Settings":
        if not self.sentry_environment:
            self.sentry_environment = self.environment
        return self

    @model_validator(mode="after")
    def require_shared_rate_limits_on_railway(self) -> "Settings":
        if self.railway_environment_name and not self.rate_limit_storage_uri:
            raise ValueError(
                "REDIS_URL or RATE_LIMIT_STORAGE_URI is required on Railway so rate limits "
                "are shared across replicas"
            )
        return self

    @property
    def environment(self) -> str:
        """Deployment environment name: Railway's, else "development"."""
        return self.railway_environment_name or "development"

    @property
    def version(self) -> str:
        """Short git SHA of the deployed build ("dev" outside Railway)."""
        return (self.railway_git_commit_sha or "")[:7] or "dev"

    @model_validator(mode="after")
    def derive_clerk_issuer(self) -> "Settings":
        """Clerk's issuer is the JWKS host, e.g. https://<instance>.clerk.accounts.dev."""
        if not self.clerk_issuer:
            self.clerk_issuer = self.clerk_jwks_url.removesuffix("/.well-known/jwks.json").rstrip("/")
        return self


def get_settings() -> Settings:
    """
    Get application settings.

    This function creates a new Settings instance each time,
    allowing for testing with different configurations.
    For production use, consider caching with functools.lru_cache.
    """
    return Settings()


# Default settings instance for convenience
# Import this for quick access: from core.settings import settings
settings = Settings()

# What cv-core asks a service for: its keyring and its season. Read from the
# settings each time, so a local `.env` and a test's own values count.
crypto.set_keys_source(lambda: settings.credential_keys)
season.set_season_source(lambda: settings.nba_season)

# cv_core.pipeline_auth reads the pipeline token from the process environment.
# Railway sets it there; a local `.env` only reaches pydantic, so hand the value on.
import os as _os  # noqa: E402

_os.environ.setdefault("PIPELINE_API_TOKEN", settings.pipeline_api_token.get_secret_value())
