FROM cgr.dev/chainguard/wolfi-base@sha256:02dab76bd852a70556b5b2002195c8a5fdab77d323c433bf6642aab080489795 AS python-base

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=60 \
    PIP_NO_CACHE_DIR=1 \
    PIP_RETRIES=10 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER root

RUN apk add --no-cache ca-certificates libgomp python-3.12 \
    && python3.12 -m venv /opt/venv \
    && find /opt/venv /usr/lib/python3.12 -maxdepth 4 \
      \( -name 'msgpack*' -o -name 'setuptools*' \) \
      -exec rm -rf {} + \
    && (apk del --no-network py3.12-msgpack py3.12-setuptools || true)
ENV PATH="/opt/venv/bin:${PATH}"

FROM python-base AS builder

WORKDIR /build

COPY requirements.txt .
RUN pip install --require-hashes -r requirements.txt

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

# pip is build-only; remove its vendored packages from the production image.
RUN rm -rf \
    /opt/venv/bin/pip \
    /opt/venv/bin/pip3 \
    /opt/venv/bin/pip3.12 \
    /opt/venv/lib/python3.12/site-packages/pip \
    /opt/venv/lib/python3.12/site-packages/pip-*.dist-info

COPY --chown=65532:65532 echobot ./echobot
COPY --chown=65532:65532 assets ./assets
COPY --chown=65532:65532 skills ./skills
COPY --chown=65532:65532 README.md README_EN.md LICENSE NOTICE.md ./

USER 65532:65532

EXPOSE 8000
VOLUME ["/app/.echobot"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=5).read()"

CMD ["python", "-m", "echobot", "app", "--host", "127.0.0.1", "--port", "8000"]
