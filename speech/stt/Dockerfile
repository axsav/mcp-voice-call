FROM nvidia/cuda:12.8.1-cudnn-runtime-ubuntu24.04@sha256:ac55d124da4882b497f732d8dfd9a702d5447a5f29d08d56da6f64f0a1eb34bc
LABEL org.opencontainers.image.source=https://github.com/axsav/mcp-voice-call
ARG VERSION=dev
ENV MVC_DEVICE=cuda \
    MVC_VERSION=${VERSION} \
    HF_HUB_OFFLINE=1 \
    HF_HOME=/models/.hf \
    MVC_MODELS_DIR=/models \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 10001 --create-home --shell /usr/sbin/nologin mvc
# a fresh named volume copies this folder's owner, so the container user can write the models volume
RUN mkdir /models && chown 10001:10001 /models
# Ubuntu 24.04 does not let pip write to the system Python: packages go in a venv
RUN python3 -m venv /opt/venv
WORKDIR /srv
COPY requirements.txt .
RUN /opt/venv/bin/pip install pip==24.3.1 \
 && /opt/venv/bin/pip install -r requirements.txt
COPY app ./app
# fail the build if the start-up path cannot be imported
RUN MVC_SKIP_LOAD=1 /opt/venv/bin/python -c "import ctranslate2, faster_whisper, huggingface_hub, app.server, app.fetch_models"
# licences of what the image holds; the file is in the repo root, passed to the build as the context "notices"
COPY --from=notices THIRD_PARTY_NOTICES.md /usr/share/doc/mcp-voice-call/THIRD_PARTY_NOTICES.md
LABEL org.opencontainers.image.licenses="Apache-2.0 AND GPL-2.0-or-later"
USER 10001
EXPOSE 9200
# the download step alone may reach the network; the server then starts offline
CMD ["sh", "-c", "HF_HUB_OFFLINE=0 /opt/venv/bin/python -m app.fetch_models && exec /opt/venv/bin/uvicorn app.server:app --host 0.0.0.0 --port 9200 --workers 1 --no-access-log"]
