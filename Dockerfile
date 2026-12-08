# ── Web UI (Vite/React + SVAR File Manager) ──
FROM node:22-alpine AS ui
WORKDIR /src/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build   # -> /src/hypha_artifacts/ui_dist

FROM python:3.11-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY hypha_artifacts/ hypha_artifacts/
# Install EXACTLY the locked dependency set the test suite runs against (uv.lock). A plain
# `pip install .` resolves fresh versions and once shipped FastAPI 0.165 / Starlette 1.10
# while tests ran 0.135 — the generated API docs came out empty in production.
RUN uv export --frozen --no-dev --extra all --no-hashes --no-emit-project -o /tmp/requirements.txt \
 && pip install --no-cache-dir -r /tmp/requirements.txt \
 && pip install --no-cache-dir --no-deps .

FROM python:3.11-slim
WORKDIR /app
COPY --from=builder /usr/local/lib/python3.11/site-packages/ /usr/local/lib/python3.11/site-packages/
COPY --from=builder /usr/local/bin/uvicorn /usr/local/bin/uvicorn
COPY hypha_artifacts/ hypha_artifacts/
COPY --from=ui /src/hypha_artifacts/ui_dist/ hypha_artifacts/ui_dist/

# Create non-root user
RUN useradd -r -u 1000 -m appuser
USER appuser

EXPOSE 8000
ENV PORT=8000
CMD ["uvicorn", "hypha_artifacts.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
