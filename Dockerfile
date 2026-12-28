# Build stage - install dependencies with build tools
FROM --platform=linux/amd64 python:3.12-slim-bookworm AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install system dependencies required for building Python packages
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    build-essential \
    libpq-dev \
    libcurl4-openssl-dev \
    libssl-dev \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir --prefer-binary -r requirements.txt --target=/app/dependencies

# Runtime stage - slim image without build tools
FROM --platform=linux/amd64 python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Copy installed packages from builder
COPY --from=builder /app/dependencies /app/dependencies
ENV PYTHONPATH=/app/dependencies
ENV PATH=/app/dependencies/bin:$PATH

# Copy application code
COPY . /app

# Create non-root user for security
RUN useradd -m -u 1000 appuser
USER appuser

EXPOSE 8080

# The deployed API runs two worker processes on the same sockets (serve.py), so
# one page load's requests stop queuing for one core. It ran four from
# 2026-12-04, but each worker held its own copy of the app (~0.25 GB), Railway
# bills memory by the minute, and since the league math moved to the features
# service (Rust) the api's CPU peaks under two cores. The workers now start as
# copies of the launcher and share the app it loaded, so one more costs less
# than half of that (serve.py, share_the_app). The limits below are
# service totals that each worker takes half of (core/settings.py,
# share_limits_across_workers): Postgres has 500 connection slots, so each worker
# runs up to 16 queries at once from a pool of 20, warming 8 at startup; and each
# sends ESPN up to 16 reads at once, so neither a Week desk open nor the Home
# overview's fan-out (a read per team) queues inside one worker. Everything else
# keeps its one-process total, split two ways. A Railway variable of the same
# name wins over these (API_WORKERS=1 is one process again).
#
# MALLOC_ARENA_MAX=2: glibc gives each thread that allocates its own memory
# arena, up to 8 per core of the host (not of the container), and seldom hands
# freed arena memory back. Sync routes and asyncio.to_thread run on thread
# pools, so a long-lived worker's memory creeps up and stays there. Two arenas
# keep the heap compact for a small cost in allocator contention.
ENV API_WORKERS=2 \
    DB_MAX_IN_FLIGHT=32 \
    DB_POOL_MAX_CONNECTIONS=40 \
    DB_POOL_WARM_CONNECTIONS=16 \
    ESPN_MAX_IN_FLIGHT=32 \
    MALLOC_ARENA_MAX=2

# serve.py runs uvicorn on IPv4 (Railway's public proxy) and on IPv6 (its
# private network, where data-platform calls the jobs routes).
CMD ["python", "serve.py"]
