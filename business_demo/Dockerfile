ARG PYTHON_IMAGE=public.ecr.aws/docker/library/python:3.11-slim-bookworm
FROM ghcr.io/astral-sh/uv:0.11.26 AS uv

FROM ${PYTHON_IMAGE} AS base
ARG DEBIAN_MIRROR=https://deb.debian.org
RUN sed -i "s|http://deb.debian.org|${DEBIAN_MIRROR}|g" /etc/apt/sources.list.d/debian.sources

FROM base AS build
COPY --from=uv /uv /usr/local/bin/uv
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential pkg-config default-libmysqlclient-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/wren/business_demo
COPY core/wren/pyproject.toml core/wren/README.md ../core/wren/
COPY business_demo/pyproject.toml business_demo/uv.lock ./
ARG PYPI_INDEX=https://pypi.org/simple
ARG WITH_MEMORY=false
RUN --mount=type=cache,target=/root/.cache/uv \
    case "$WITH_MEMORY" in \
        false) set -- ;; \
        true) set -- --extra memory ;; \
        *) echo "WITH_MEMORY must be true or false" >&2; exit 1 ;; \
    esac \
    && uv export --quiet --locked "$@" --no-dev --no-emit-project --no-emit-package wrenai -o requirements.txt \
    && uv venv --python /usr/local/bin/python .venv \
    && UV_LINK_MODE=copy uv pip sync --require-hashes --default-index "$PYPI_INDEX" --python .venv/bin/python requirements.txt

COPY core/wren/src ../core/wren/src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --no-deps --default-index "$PYPI_INDEX" --python .venv/bin/python ../core/wren

FROM base
RUN apt-get update \
    && apt-get install -y --no-install-recommends libmariadb3 libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 wren \
    && install -d -o wren -g wren /home/wren/.wren /home/wren/.cache/huggingface /project/.wren/memory
COPY --from=build /opt/wren/business_demo/.venv /opt/wren/business_demo/.venv
ENV PATH="/opt/wren/business_demo/.venv/bin:${PATH}" \
    WREN_MCP_PUBLIC_ADDRESS=127.0.0.1:8080
WORKDIR /project
USER wren
EXPOSE 8080
ENTRYPOINT ["wren"]
CMD ["serve", "mcp", "--transport", "http", "--merchant-scoped", "--host", "0.0.0.0", "--port", "8080", "--profile", "business-db"]
