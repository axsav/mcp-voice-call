FROM python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b
LABEL org.opencontainers.image.source=https://github.com/axsav/mcp-voice-call
ARG VERSION=dev
ENV MVC_VERSION=${VERSION} \
    MVC_DATA_DIR=/data \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    PATH=/opt/venv/bin:$PATH
COPY --from=ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 /uv /usr/local/bin/uv
# compose runs the server as the user's own uid (MVC_UID), so nothing but /data may need to be writable; /data is
# only the default for a run without a bind mount
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin mvc \
 && mkdir /data && chown 10001:10001 /data
WORKDIR /srv
# dependencies first, so a change to the code does not reinstall them
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev
# fail the build if the app cannot be imported or the speech detector's model does not load
RUN python -c "import mvc_server.app; from mvc_server.vad import SileroVad; assert SileroVad().prob(b'\0'*1280) < 0.2"
# licences of what the image holds; the file is in the repo root, passed to the build as the context "notices"
COPY --from=notices THIRD_PARTY_NOTICES.md /usr/share/doc/mcp-voice-call/THIRD_PARTY_NOTICES.md
LABEL org.opencontainers.image.licenses="Apache-2.0"
USER 10001
EXPOSE 8765
# uvicorn listens on all interfaces inside the container; compose publishes the port on MVC_BIND (loopback by default)
CMD ["python", "-m", "mvc_server", "--listen", "0.0.0.0:8765"]
