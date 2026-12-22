FROM python:3.11-slim@sha256:d53230baf257e695b3d3096b8bfe47bb24ebde171eb74b9d3c5164cf017849cf
WORKDIR /workspace
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY pyproject.toml ./
COPY src/graphrag src/graphrag
RUN python -m pip install --no-cache-dir '.[persistence,dev]'
COPY scripts/persistence/probe.py ./
COPY scripts/persistence/graph_target.py scripts/persistence/check_graphs.py ./
COPY scripts/persistence/check_lifecycle.py scripts/persistence/check_controller.py tests/test_audit.py tests/test_governed_ingestion.py ./
COPY tests/test_authorization.py tests/test_enterprise_conversation.py tests/test_graph_retriever.py ./
COPY tests/integration/publication_fixture.py ./integration/
COPY scripts/persistence/check_audit.py ./
CMD ["python", "-m", "graphrag.persistence.migrate"]
