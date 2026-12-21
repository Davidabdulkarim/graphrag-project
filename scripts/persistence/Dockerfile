FROM python:3.11-slim@sha256:d53230baf257e695b3d3096b8bfe47bb24ebde171eb74b9d3c5164cf017849cf
WORKDIR /workspace
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY pyproject.toml ./
COPY src/graphrag/__init__.py src/graphrag/
COPY src/graphrag/persistence src/graphrag/persistence
RUN python -m pip install --no-cache-dir '.[persistence]'
COPY scripts/persistence/probe.py ./
CMD ["python", "-m", "graphrag.persistence.migrate"]
