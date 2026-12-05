# syntax=docker/dockerfile:1
FROM python:3.13-alpine

LABEL org.opencontainers.image.title="cf-ddns" \
      org.opencontainers.image.description="Cloudflare dynamic DNS updater with optional web UI" \
      org.opencontainers.image.source="https://github.com/nikpcenicni/cf-ddns"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apk add --no-cache ca-certificates tzdata \
 && adduser -D -H -u 10001 cfddns \
 && mkdir -p /data && chown 10001:10001 /data

WORKDIR /app
COPY app/cf_ddns.py app/auth.py app/store.py app/webui.py /app/

# UI-managed records are written here when STORAGE_BACKEND=file (the default).
VOLUME ["/data"]

USER 10001:10001
EXPOSE 8080

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s \
  CMD wget -qO- http://127.0.0.1:${HTTP_PORT:-8080}/healthz >/dev/null || exit 1

ENTRYPOINT ["python", "/app/cf_ddns.py"]
