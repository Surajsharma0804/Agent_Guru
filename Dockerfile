FROM python:3.12-slim AS builder
WORKDIR /build
COPY requirements-docker.txt requirements-lock.txt ./
# Constrain the API graph without installing desktop packages.
RUN --mount=type=cache,target=/root/.cache/pip \
    pip wheel --only-binary=:all: -c requirements-lock.txt -r requirements-docker.txt -w /wheels

# Separate wheel metadata keeps pip check meaningful without desktop dependencies.
COPY README.md LICENSE ./
COPY Agent_Guru/ Agent_Guru/
COPY <<'TOML' pyproject.toml
[build-system]
requires = ["setuptools>=83.0.0", "wheel"]
build-backend = "setuptools.build_meta"

[project]
name = "agent-guru-reasoning-api"
version = "1.0.0"
requires-python = ">=3.12,<3.14"
readme = "README.md"
dynamic = ["dependencies"]

[tool.setuptools.dynamic]
dependencies = {file = ["requirements-docker.txt"]}

[tool.setuptools.packages.find]
include = ["Agent_Guru*"]
exclude = ["*.tests", "*.tests.*"]

[tool.setuptools.package-data]
Agent_Guru = ["recipes/*.toml", "reasoning/data/intent_patterns.yaml"]
TOML
RUN --mount=type=cache,target=/root/.cache/pip pip wheel --no-deps -w /wheels .

FROM python:3.12-slim
ARG BUILD_DATE
ARG VCS_REF
ARG VERSION=1.0.0
LABEL org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.source="https://github.com/Surajsharma0804/Agent_Guru" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.title="Agent Guru Reasoning API"

RUN --mount=from=builder,source=/wheels,target=/wheels \
    pip install --no-cache-dir --no-index --find-links=/wheels agent-guru-reasoning-api && pip check
RUN useradd --create-home --uid 1000 agentguru && \
    mkdir -p /app/Agent_Guru/reasoning/data && chown agentguru /app/Agent_Guru/reasoning/data
WORKDIR /app
USER agentguru
# This image ships the fast router and host LLM client, without ONNX or spaCy models.
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HF_HUB_OFFLINE=1 \
    AGENT_GURU_DISABLE_NEURAL_INTENT=1
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).close()"]
CMD ["python", "-m", "uvicorn", "Agent_Guru.reasoning.api.app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
