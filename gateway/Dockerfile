# Build from the repository root (the image needs ../sql):
#   docker build -f gateway/Dockerfile -t nexus-gateway .
FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY gateway/pyproject.toml gateway/
COPY gateway/nexus_gateway gateway/nexus_gateway
RUN pip install ./gateway

# Single source of truth for the key/quota SQL, shared with the n8n workflows.
COPY sql /app/sql
ENV SQL_DIR=/app/sql HOST=0.0.0.0 PORT=8080

RUN useradd --system --uid 10001 --no-create-home gateway
USER gateway
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4).status == 200 else 1)"
CMD ["nexus-gateway"]
