# Production image. STATUS: IMPLEMENTED, NOT BUILT here (no Docker daemon in the authoring sandbox). Build it once on your machine or CI before relying on it:
#   docker build -t mosaic . && docker run --rm --env-file deploy/production.env -p 8000:8000 mosaic
# Production needs MongoDB (MONGODB_URI) and an object store (STORAGE_BACKEND=s3): the container holds no state, so a redeploy loses nothing.
FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt
RUN useradd --system --uid 10001 --home /srv mosaic
COPY app app
COPY static static
COPY config config
ENV APP_ENV=production
USER mosaic
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=20s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health',timeout=2).status==200 else 1)"
# ONE worker on purpose: rate limits and in-flight counters are per process, and the maintenance loop (reaper, reconciliation, storage cleanup) must run once.
# Scale UP (a bigger instance), not out, until those are moved out of process (docs/HOSTING.md, "Scaling limits").
CMD ["uvicorn", "app.main:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*"]
