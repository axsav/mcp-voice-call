FROM python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b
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
 && apt-get install -y --no-install-recommends espeak-ng \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 10001 --create-home --shell /usr/sbin/nologin mvc
# a fresh named volume copies this folder's owner, so the container user can write the models volume
RUN mkdir /models && chown 10001:10001 /models
WORKDIR /srv
COPY requirements.txt .
RUN pip install pip==24.3.1 \
 && pip install torch==2.7.1 --index-url https://download.pytorch.org/whl/cu128 \
 && pip install -r requirements.txt \
 && python -m spacy download en_core_web_sm-3.8.0 --direct
COPY app ./app
# fail the build if the start-up path cannot be imported, or if a CPU-only torch slipped in (CUDA 12.8 is needed for
# the newest GPUs)
RUN MVC_SKIP_LOAD=1 python -c "import kokoro, torch, huggingface_hub, app.server, app.fetch_models; assert torch.version.cuda == '12.8', torch.version.cuda"
# licences of what the image holds; the file is in the repo root, passed to the build as the context "notices"
COPY --from=notices THIRD_PARTY_NOTICES.md /usr/share/doc/mcp-voice-call/THIRD_PARTY_NOTICES.md
# the project's code is Apache-2.0; this image also loads GPL-3.0 code in-process (see THIRD_PARTY_NOTICES.md)
LABEL org.opencontainers.image.licenses="Apache-2.0 AND GPL-3.0-or-later"
USER 10001
EXPOSE 9300
# the download step alone may reach the network; the server then starts offline
CMD ["sh", "-c", "HF_HUB_OFFLINE=0 python -m app.fetch_models && exec uvicorn app.server:app --host 0.0.0.0 --port 9300 --workers 1 --no-access-log"]
