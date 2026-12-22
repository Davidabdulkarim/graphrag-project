ARG BASE
FROM ${BASE} AS fixture
FROM python:3.11-slim@sha256:d53230baf257e695b3d3096b8bfe47bb24ebde171eb74b9d3c5164cf017849cf
WORKDIR /workspace
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends chromium \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir playwright==1.56.0
COPY --from=fixture /workspace/ ./
RUN python -m pip install --no-cache-dir '.[identity,persistence,dev]'
COPY scripts/persistence/check_login.py scripts/persistence/enterprise_client.py scripts/persistence/check_enterprise.py ./
USER nobody
