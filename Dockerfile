FROM python:3.13-slim-bookworm AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build
COPY pyproject.toml README.md ./
COPY src ./src
RUN python -m pip wheel --wheel-dir /wheels .

FROM python:3.13-slim-bookworm AS runtime

LABEL org.opencontainers.image.title="vaillant-gridx-bridge" \
      org.opencontainers.image.version="0.1.21"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

COPY --from=builder /wheels /wheels
RUN python -m pip install --no-index --find-links=/wheels vaillant-gridx-bridge==0.1.21 \
    && python -c 'import vaillant_gridx_bridge as v; assert v.__version__ == "0.1.21", v.__version__; print("IMAGE_PACKAGE_VERSION=" + v.__version__)' \
    && rm -rf /wheels \
    && mkdir -p /config /state /input

WORKDIR /app

# The service binds an unprivileged TCP port and needs no Linux capabilities.
# Runtime UID/GID is supplied by compose so bind-mounted state files remain owned by the operator.
ENTRYPOINT ["vaillant-gridx-bridge"]
CMD ["run", "--config", "/config/config.toml"]
