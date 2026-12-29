# syntax=docker/dockerfile:1

# Stage 1: Build static Nuxt frontend (no Node runtime in final image)
FROM node:20.19-slim AS frontend-build

ENV NUXT_TELEMETRY_DISABLED=1 \
    NUXT_SSR=false

WORKDIR /frontend

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY frontend/nuxt.config.ts frontend/tsconfig.json ./
COPY frontend/app ./app
COPY frontend/public ./public

RUN npm run generate


# Stage 2: Production Python runtime serving FastAPI (/api/*) + static SPA (/*)
FROM python:3.11.11-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/tmp \
    TMPDIR=/tmp \
    JOBLIB_TEMP_FOLDER=/tmp \
    APP_PORT=8000 \
    STATIC_DIR=/app/static \
    MODEL_DIR=/app/data/models

WORKDIR /app

COPY backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --home-dir /app --shell /usr/sbin/nologin --no-create-home app \
    && mkdir -p /app/data/models /app/static \
    && chown 10001:10001 /app/data/models

COPY backend ./backend
COPY --from=frontend-build /frontend/.output/public ./static

USER 10001:10001

EXPOSE 8000

CMD ["uvicorn", "backend.hosts.production:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers", "--no-access-log"]
