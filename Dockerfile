# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183

FROM python:3.15@sha256:df4a11766eb1fc814c2c6ee97f40f2b1344721187b8ba625cd4339577823c1c3 AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /uvx /bin/

WORKDIR /build

# Compile bytecode for faster startup and ensure uv copies wheels instead of hardlinking across layers
ENV UV_COMPILE_BYTECODE=1
# Match the optimization level of the final stage, otherwise the bytecode is not used
ENV PYTHONOPTIMIZE=1
ENV UV_LINK_MODE=copy
ENV UV_PYTHON_DOWNLOADS=0
ENV UV_PROJECT_ENVIRONMENT=/app/.venv

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project --no-dev

COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-editable --no-dev
ENV PATH="/app/.venv/bin:$PATH"

# pre-build the frontend for serving on `/` and on `/consent`, using a placeholder for
# the api url that is replaced at runtime (see `mex/consent/frontend.py`),
# the root build uses an empty frontend path, because `/` breaks the vite base url
ENV REFLEX_API_URL=http://mex-api-url-placeholder
RUN REFLEX_FRONTEND_PATH= reflex export --frontend-only --no-zip --no-ssr \
    && mkdir dist \
    && mv .web/build/client dist/root \
    && rm -rf .web
RUN REFLEX_FRONTEND_PATH=/consent reflex export --frontend-only --no-zip --no-ssr \
    && mv .web/build/client dist/consent \
    && rm -rf .web

FROM python:3.15-slim@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f

LABEL org.opencontainers.image.authors="mex@rki.de"
LABEL org.opencontainers.image.description="GDPR consent micro-site for employees."
LABEL org.opencontainers.image.licenses="MIT"
LABEL org.opencontainers.image.url="https://github.com/robert-koch-institut/mex-consent"
LABEL org.opencontainers.image.vendor="robert-koch-institut"

ENV PYTHONUNBUFFERED=1
ENV PYTHONOPTIMIZE=1

ENV REFLEX_APP_NAME=mex
ENV REFLEX_FRONTEND_PORT=8040
ENV REFLEX_DEPLOY_URL=http://localhost:8040
ENV REFLEX_BACKEND_PORT=8041
ENV REFLEX_API_URL=http://localhost:8041
ENV REFLEX_TELEMETRY_ENABLED=False
ENV REFLEX_ENV_MODE=prod

WORKDIR /app

COPY --from=builder --chown=10001:10001 /app/.venv /app/.venv
COPY --from=builder --chown=10001 /build/assets assets
COPY --from=builder --chown=10001 /build/rxconfig.py rxconfig.py
COPY --from=builder --chown=10001 /build/dist dist

RUN chown 10001 /app
ENV PATH="/app/.venv/bin:$PATH"

USER 10001

EXPOSE 8040
EXPOSE 8041

ENTRYPOINT [ "consent-frontend" ]
