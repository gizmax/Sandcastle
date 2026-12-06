# Node major for the dashboard build and for the runtime stage's `node`
# (current active LTS). One ARG so the two never drift apart.
ARG NODE_VERSION=26

# -- Dashboard builder stage --
FROM node:${NODE_VERSION}-slim AS dashboard-builder

WORKDIR /dashboard

COPY dashboard/package*.json ./
RUN npm ci

COPY dashboard/ ./
RUN npm run build


# -- Python builder stage --
FROM python:3.14-slim AS builder

WORKDIR /build

# Install build dependencies
RUN pip install --no-cache-dir hatchling

# Copy project metadata and source for pip install
COPY pyproject.toml README.md ./
COPY src/ src/
COPY --from=dashboard-builder /dashboard/dist dashboard/dist/

# Build a wheel and install into a virtual environment
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
# docker: aiodocker for the docker sandbox backend. memory: mem0ai + fastembed
# for Agent Memory - the dashboard ships the Memory page, so the official image
# must be able to back it (a missing module surfaced as "Failed to initialize
# local Mem0 backend" at runtime).
RUN pip install --no-cache-dir ".[docker,memory]"


# -- Runtime stage --
FROM python:3.14-slim

# DejaVu gives the PDF renderer a Unicode font - without it non-latin-1
# text (Czech, Polish, ...) degrades to '?' via the Helvetica fallback.
# libatomic1 + libstdc++6 are the shared libraries the official Node binary
# links against beyond glibc (copied in below).
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-dejavu-core libatomic1 libstdc++6 \
    && rm -rf /var/lib/apt/lists/*

# Node runtime for `type: tool` connector steps, which the executor runs as
# `node <connector>.mjs` on the API host (and npx for ACP agent steps).
# Only the node binary and npm are taken from the official image - no
# headers, no docs, no yarn - and the build fails here if node cannot start.
COPY --from=dashboard-builder /usr/local/bin/node /usr/local/bin/node
COPY --from=dashboard-builder /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && node --version && npm --version
LABEL maintainer="Tomas Pflanzer @gizmax"

# Create non-root user
RUN groupadd --gid 1000 sandcastle \
    && useradd --uid 1000 --gid sandcastle --create-home sandcastle

# Copy installed packages from builder
COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/app/data \
    WORKFLOWS_DIR=/app/workflows

WORKDIR /app

# Copy application source, migrations, and workflow definitions
COPY alembic.ini ./
COPY alembic/ alembic/
COPY src/ src/
# Example workflows ship OUTSIDE the live WORKFLOWS_DIR: a fresh install starts
# with an empty Workflows page (plus what the wizard saves); the samples moved
# into the template hub (src/sandcastle/templates). Support dirs stay as examples.
COPY workflows/ example-workflows/

# Create data directory for local storage
RUN mkdir -p /app/data && chown -R sandcastle:sandcastle /app

USER sandcastle

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/api/health')" || exit 1

# Keep the image single-worker by default.  Uvicorn runs the FastAPI lifespan in
# every worker, while scheduler ownership is configured separately in Compose.
# Set UVICORN_WORKERS deliberately only when SCHEDULER_ENABLED=false.
CMD ["sh", "-c", "python -m sandcastle db migrate && python -m sandcastle serve --host 0.0.0.0 --port 8080 --workers ${UVICORN_WORKERS:-1}"]
