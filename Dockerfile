FROM python:3.12.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8787 \
    EVABOOT_DATA_DIR=/data \
    EVABOOT_SESSION_ISOLATED=1 \
    EVABOOT_LOG_LEVEL=INFO

WORKDIR /app

COPY dist/evaboot_agentic_workbench-*.whl /tmp/wheels/

RUN pip install --no-cache-dir --no-index --no-deps /tmp/wheels/evaboot_agentic_workbench-*.whl \
    && rm -rf /tmp/wheels \
    && useradd --create-home --uid 10001 appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /data /app

USER appuser

VOLUME ["/data"]
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import os, urllib.request; port = os.getenv('PORT', '8787'); urllib.request.urlopen(f'http://127.0.0.1:{port}/healthz', timeout=2)" || exit 1

ENTRYPOINT ["evaboot-workbench", "serve"]
