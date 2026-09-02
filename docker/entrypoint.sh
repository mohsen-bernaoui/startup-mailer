#!/bin/sh
# Check the writable paths, wait for Postgres, migrate, guard against a crash
# loop, then start.
set -eu

DATA_DIR="${DATA_DIR:-/app/data}"
INPUT_DIR="${INPUT_DIR:-/app/inputs}"
# Outside DATA_DIR: see the comment on the bind mount in docker-compose.yml.
RESUME_PATH="${RESUME_PATH:-/app/resume.pdf}"
BOOT_LOG="$DATA_DIR/.boots"
MAX_BOOTS_IN_WINDOW=5
WINDOW_SECONDS=600
COOLDOWN_SECONDS=300

log() { echo "[entrypoint] $*"; }
die() { echo "[entrypoint] FATAL: $*" >&2; exit 1; }

# --- writable data directory ------------------------------------------------
# The image runs as uid 10001, but ./data is a bind mount and the host's
# ownership wins.  The application's very first act is to write into it, so an
# unwritable mount used to kill the container at boot with a bare traceback.
if ! mkdir -p "$DATA_DIR" 2>/dev/null; then
    die "cannot create $DATA_DIR. Create it on the host and make it writable by
     this container, e.g.:  mkdir -p data && sudo chown $(id -u):$(id -g) data"
fi
if ! touch "$DATA_DIR/.write-test" 2>/dev/null; then
    die "$DATA_DIR is not writable by uid $(id -u).
     The bind mount keeps the host directory's ownership, so fix it there:
       sudo chown -R $(id -u):$(id -g) data
     or run the app service as your own user by setting UID/GID in .env."
fi
rm -f "$DATA_DIR/.write-test"
mkdir -p "$DATA_DIR/preview" "$DATA_DIR/backups"

# --- bind mounts that must be files, not directories ------------------------
# Docker silently creates a *directory* when a bind-mount source is missing.
# That passes an existence check and then fails at send time with
# IsADirectoryError, after the campaign has already started.
if [ -d "$RESUME_PATH" ]; then
    die "$RESUME_PATH is a directory, which means the host file it should mount
     does not exist. Check the path in docker-compose.yml, then:
       docker compose down && docker compose up -d"
fi
if [ ! -e "$RESUME_PATH" ]; then
    log "WARNING: no CV at $RESUME_PATH - dry runs work, real sends will not."
fi
if [ ! -d "$INPUT_DIR" ]; then
    log "WARNING: input folder $INPUT_DIR is missing; extraction will find nothing."
fi

# --- crash-loop guard -------------------------------------------------------
# A container restarting every two seconds because of a bad password looks
# identical to a healthy one from outside.  Counting boots makes it visible and
# slows the loop instead of hammering Gmail or Postgres.
now=$(date +%s)
touch "$BOOT_LOG"
awk -v cutoff="$((now - WINDOW_SECONDS))" '$1 >= cutoff' "$BOOT_LOG" > "$BOOT_LOG.tmp" || true
mv "$BOOT_LOG.tmp" "$BOOT_LOG"
echo "$now" >> "$BOOT_LOG"

boots=$(wc -l < "$BOOT_LOG" | tr -d ' ')
if [ "$boots" -gt "$MAX_BOOTS_IN_WINDOW" ]; then
    log "WARNING: $boots restarts in the last $((WINDOW_SECONDS / 60)) minutes."
    log "Something is failing at startup - read the logs above this line."
    log "Sleeping ${COOLDOWN_SECONDS}s so the loop does not spin."
    sleep "$COOLDOWN_SECONDS"
fi

# --- configuration ----------------------------------------------------------
# Before anything retries, check that .env can be read at all.  A malformed
# DATABASE_URL is a permanent failure, and letting the retry loop below swallow
# it meant two silent minutes followed by "database still unreachable" - which
# points at Postgres when the problem is a typo in a URL.
# Only the messages are printed, never the parsed values: a pydantic validation
# error carries the whole settings object as its ``input``, and that object holds
# GMAIL_APP_PASSWORD.
if ! config_error=$(python -c "
import sys
from pydantic import ValidationError
from app.settings import get_settings
try:
    get_settings()
except ValidationError as exc:
    for error in exc.errors():
        field = '.'.join(str(p) for p in error['loc']) or 'configuration'
        print(f\"  {field}: {error['msg'].removeprefix('Value error, ')}\", file=sys.stderr)
    sys.exit(1)
except Exception as exc:
    print(f'  {exc}', file=sys.stderr)
    sys.exit(1)
" 2>&1); then
    printf '%s\n' "$config_error" >&2
    die "the configuration in .env is not usable - see the error above.
     Nothing was started; fix .env and run: docker compose up -d"
fi

# --- wait for the database, then migrate ------------------------------------
if [ -n "${DATABASE_URL:-}" ] && [ "${DATABASE_URL#*sqlite}" = "$DATABASE_URL" ]; then
    log "waiting for the database ..."
    attempt=0
    until python -c "
import sys
from sqlalchemy import create_engine, text
from app.settings import get_settings
try:
    engine = create_engine(get_settings().database_url, pool_pre_ping=True)
    with engine.connect() as connection:
        connection.execute(text('SELECT 1'))
except Exception as exc:
    print(exc, file=sys.stderr)
    sys.exit(1)
" 2>/dev/null; do
        attempt=$((attempt + 1))
        if [ "$attempt" -ge 60 ]; then
            # Show why, rather than only that.  The loop suppresses stderr so a
            # database still starting does not fill the log with tracebacks, but
            # the last failure is the only useful thing at this point.
            python -c "
from sqlalchemy import create_engine, text
from app.settings import get_settings
engine = create_engine(get_settings().database_url, pool_pre_ping=True)
with engine.connect() as connection:
    connection.execute(text('SELECT 1'))
" >&2 || true
            die "database still unreachable after 60 attempts - see the error above.
     Check that DATABASE_URL's host matches the compose service name (db), and
     that its user/password match POSTGRES_USER/POSTGRES_PASSWORD."
        fi
        sleep 2
    done
    log "database is up"

    log "running migrations ..."
    alembic upgrade head
    log "migrations done"
fi

log "starting: $*"
exec "$@"
