FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    JOB_TRACKER_DB_PATH=/data/job_tracker.db \
    JOB_TRACKER_WEB_HOST=0.0.0.0 \
    JOB_TRACKER_WEB_PORT=8000

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

COPY pyproject.toml README.md LICENSE ./
COPY src ./src
COPY samples ./samples

RUN uv pip install --system --no-cache . && mkdir -p /data

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health').read()"

CMD ["job-tracker", "serve", "--host", "0.0.0.0", "--port", "8000"]
