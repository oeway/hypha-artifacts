FROM python:3.11-slim AS builder
WORKDIR /app
COPY pyproject.toml README.md ./
COPY hypha_artifacts/ hypha_artifacts/
RUN pip install --no-cache-dir ".[all]"

FROM python:3.11-slim
WORKDIR /app
COPY --from=builder /usr/local/lib/python3.11/site-packages/ /usr/local/lib/python3.11/site-packages/
COPY --from=builder /usr/local/bin/uvicorn /usr/local/bin/uvicorn
COPY hypha_artifacts/ hypha_artifacts/

# Create non-root user
RUN useradd -r -u 1000 -m appuser
USER appuser

EXPOSE 8000
ENV PORT=8000
CMD ["uvicorn", "hypha_artifacts.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
