FROM python:3.11-slim
WORKDIR /workspace
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY pyproject.toml ./
COPY src ./src
RUN python -m pip install --no-cache-dir -e '.[dev]'
COPY synthetic_data.yml ./
COPY tests/integration ./tests/integration
COPY scripts/run_neo4j_integration.py ./scripts/
ENTRYPOINT ["python", "scripts/run_neo4j_integration.py", "_pytest"]
