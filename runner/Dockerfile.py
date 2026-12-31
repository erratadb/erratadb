# ErrataDB Python Sandbox Base Image
# Stage A installs pinned binary wheels via uv; Stage B runs user MREs with --network=none --read-only.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONNOUSERSITE=1 \
    UV_CACHE_DIR=/tmp/uv-cache \
    UV_LINK_MODE=copy

COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /usr/local/bin/uv

# Ensure non-root writable temp dirs exist for read-only container execution with tmpfs mounts
RUN mkdir -p /entry /env /tmp/work && chmod 1777 /tmp/work

WORKDIR /tmp/work
