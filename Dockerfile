# =============================================================================
# Dockerfile  (shared by the "app" and "worker" services)
# -----------------------------------------------------------------------------
# One image, two entrypoints. docker-compose overrides the command so the same
# built image runs either the FastAPI web server or the background worker.
#
# Design notes:
#   - python:3.12-slim keeps the image small; we add no compiler because
#     psycopg[binary] and other wheels ship prebuilt.
#   - Dependencies install in their own layer (copy pyproject first) so code
#     changes don't re-trigger a full dependency reinstall.
#   - Runs as a non-root user.
# =============================================================================

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install dependencies first for better layer caching.
COPY pyproject.toml ./
RUN pip install --upgrade pip && pip install .

# Copy the application source. The DB schema is created on startup from the
# SQLAlchemy metadata (the database is recreated on each `compose up`), so there
# is no separate migrations directory to ship.
COPY app ./app
COPY worker ./worker
COPY data ./data
COPY docs ./docs

# Drop privileges.
RUN useradd --create-home appuser && chown -R appuser /app
USER appuser

EXPOSE 8000

# Default command runs the web app; compose overrides it for the worker.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
