# syntax=docker/dockerfile:1
# DejaVault Export: read only configuration export for Cisco Meraki.
#
#   docker run --rm -it -e MERAKI_DASHBOARD_API_KEY --user "$(id -u):$(id -g)" -v "$PWD:/out" \
#     tessarosystems/dejavault-export --org 123456
#
# python:3.13-slim, pinned to its multi arch index digest (2026-11-29).
ARG PYTHON_IMAGE=python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

FROM ${PYTHON_IMAGE} AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
WORKDIR /src
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY src ./src
RUN pip wheel --no-deps --wheel-dir /wheels .

FROM ${PYTHON_IMAGE}
ARG VERSION=1.0.1
LABEL org.opencontainers.image.title="DejaVault Export" \
      org.opencontainers.image.description="Read only configuration export for Cisco Meraki" \
      org.opencontainers.image.source="https://github.com/tessarosystems/dejavault-export" \
      org.opencontainers.image.url="https://tessarosystems.com/dejavault/meraki-backup" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.vendor="Tessaro Systems LLC" \
      org.opencontainers.image.version="${VERSION}"
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# The dependencies come from constraints.txt, pinned with hashes; the tool's own wheel is mounted
# from the build stage for the install only, so it leaves no copy in a layer.
RUN --mount=type=bind,source=constraints.txt,target=/tmp/constraints.txt \
    --mount=type=bind,from=build,source=/wheels,target=/tmp/wheels \
    pip install --require-hashes --no-deps -r /tmp/constraints.txt \
 && pip install --no-deps --no-index /tmp/wheels/*.whl \
 && pip check \
 && groupadd --gid 10001 export \
 && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin export \
 && mkdir /out \
 && chown 10001:10001 /out
# The default user owns /out. To write into a folder mounted from the host as the host user, run with
# --user "$(id -u):$(id -g)"; the tool needs no home folder and writes only under its working folder.
USER 10001:10001
WORKDIR /out
ENTRYPOINT ["dejavault-export"]
