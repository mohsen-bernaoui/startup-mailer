# syntax=docker/dockerfile:1
#
# One copy of the application, not two.  The previous version installed the
# package into a venv *and* copied the source to /app; uvicorn puts the working
# directory first on sys.path, so /app/app shadowed site-packages and the
# build-time IANA refresh - written to the installed copy - never had any effect.
# Everything now runs from /app/app, and that is what gets refreshed.

# ---------------------------------------------------------------- builder --
FROM python:3.12-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Dependencies from the lockfile, then the application with --no-deps so pip
# cannot quietly resolve anything else.
#
# pyproject declares `>=` floors with no upper bound. Installing from it
# directly meant two builds of the same commit could produce different
# dependency trees, and a bad release of any transitive package would be picked
# up silently on the next build. requirements.lock is the exact tree the image
# was tested with.
#
# Copied on its own first so the dependency layer is cached until the lock
# actually changes, rather than being invalidated by every source edit.
COPY requirements.lock ./
RUN pip install --upgrade pip setuptools wheel && pip install -r requirements.lock

COPY pyproject.toml README.md ./
COPY app ./app
RUN pip install --no-deps .

# Refresh the IANA TLD list.  The repair rule is only as good as this data, and
# the vendored copy is the fallback so an offline build still works.
COPY docker/fetch-tlds.py /tmp/fetch-tlds.py
RUN python /tmp/fetch-tlds.py /build/app/vendor/tlds.txt || \
    echo "IANA fetch failed - keeping the vendored TLD list"

# ---------------------------------------------------------------- runtime --
FROM python:3.12-slim AS runtime

# postgresql-client provides pg_dump for the nightly backup; curl drives the
# healthcheck; tini forwards SIGTERM so the worker shuts down gracefully.
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client curl tini \
    && rm -rf /var/lib/apt/lists/*

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
# The refreshed tree from the builder, so /app/app and the installed package
# carry identical vendor data.
COPY --from=builder /build/app ./app
COPY alembic.ini ./
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh

RUN chmod +x /usr/local/bin/entrypoint.sh \
    && useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/data /app/inputs /app/cv \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

# /api/health/live, not /api/health: the latter answers 200 even when it reports
# "degraded", so this probe could never fail and a wedged worker was never
# restarted.  The liveness endpoint fails only on conditions a restart repairs.
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD curl -fsS http://localhost:8000/api/health/live || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "25"]
