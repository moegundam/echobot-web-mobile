FROM node:24-bookworm@sha256:64af3819f9275802414d7cdc38c27e9d82bd564dec4d4da87d008255d36c63b4 AS web-build

WORKDIR /build
COPY .ci/package*.json ./.ci/
RUN npm ci --prefix .ci --ignore-scripts --no-audit --no-fund
COPY .ci/web-bundle.mjs ./.ci/
COPY echobot/app/web/ ./echobot/app/web/
RUN node .ci/web-bundle.mjs

FROM cgr.dev/chainguard/wolfi-base@sha256:0832f44406b8c9adac5783a829e2cae1daa7a7f32f56e61135f13151995385fc AS python-base

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=60 \
    PIP_NO_CACHE_DIR=1 \
    PIP_RETRIES=10 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER root

RUN apk add --no-cache ca-certificates libgomp python-3.12 \
    && python3.12 -m venv --without-pip /opt/venv \
    && find /opt/venv /usr/lib/python3.12 -maxdepth 4 \
      \( -name 'msgpack*' -o -name 'setuptools*' \) \
      -exec rm -rf {} + \
    && (apk del --no-network py3.12-msgpack py3.12-setuptools || true)
ENV PATH="/opt/venv/bin:${PATH}"

FROM python-base AS builder

WORKDIR /build

COPY requirements.txt .
COPY .ci/pillow_backport.py ./.ci/pillow_backport.py
COPY security/pillow-backport.json ./security/pillow-backport.json
# Keep the installer in the builder. Wolfi's ensurepip requires SHA-224 for its cache.
RUN apk add --no-cache build-base python-3.12-dev uv \
    && uv pip install --no-cache --python /opt/venv/bin/python \
        --only-binary=:all: --require-hashes -r requirements.txt \
    && test -f "$(python -c 'import sysconfig; from pathlib import Path; print(Path(sysconfig.get_config_var("INCLUDEPY")) / "Python.h")')" \
    && python .ci/pillow_backport.py apply \
    && python .ci/pillow_backport.py verify \
    && uv pip check --python /opt/venv/bin/python

FROM python-base AS runtime-assets

ARG ECHOBOT_RUNTIME_VARIANT=standard

WORKDIR /prepare

COPY .ci/runtime-assets.py ./.ci/runtime-assets.py
COPY echobot ./echobot
COPY assets ./assets
RUN python .ci/runtime-assets.py \
    --source /prepare \
    --output /runtime-assets \
    --variant "$ECHOBOT_RUNTIME_VARIANT"

FROM python-base AS runtime

ENV PATH="/opt/venv/bin:${PATH}" \
    HOME=/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ECHOBOT_SHELL_SAFETY_MODE=workspace-write \
    ECHOBOT_DEPLOYMENT_PROFILE=production \
    ECHOBOT_TRUSTED_USER_HEADER_ENABLED=true \
    ECHOBOT_TRUSTED_USER_REQUIRED=true \
    ECHOBOT_TRUSTED_USER_ASSERTION_REQUIRED=true \
    ECHOBOT_ADMIN_REQUIRED=true

USER root

RUN mkdir -p /app/.echobot \
    && chown -R 65532:65532 /app

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv

COPY --from=runtime-assets --chown=65532:65532 /runtime-assets/echobot ./echobot
COPY --from=runtime-assets --chown=65532:65532 /runtime-assets/assets ./assets
COPY --chown=65532:65532 skills ./skills
COPY --chown=65532:65532 README.md README_EN.md LICENSE NOTICE.md ./

COPY --from=web-build --chown=65532:65532 /build/echobot/app/web/dist/ ./echobot/app/web/dist/

USER 65532:65532

EXPOSE 8000
VOLUME ["/app/.echobot"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=5).read()"

CMD ["python", "-m", "echobot", "app", "--host", "127.0.0.1", "--port", "8000"]
