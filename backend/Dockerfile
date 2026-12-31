# syntax=docker/dockerfile:1
FROM python:3.14-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    HF_HUB_DISABLE_XET=1 FASTEMBED_CACHE_PATH=/opt/models HF_HOME=/opt/models/hf
WORKDIR /app

# git: Git repository document-sync sources (shallow clones over https)
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install -r requirements.txt

# Optional heavy PDF parser (pulls torch): docker build --build-arg INSTALL_DOCLING=true
ARG INSTALL_DOCLING=false
RUN if [ "$INSTALL_DOCLING" = "true" ]; then pip install "docling>=2.0"; fi

# Bake the embedding model into the image so containers start offline and fast.
ARG EMBEDDING_MODEL=BAAI/bge-small-en-v1.5
# Optional cross-encoder (opt-in at runtime via RERANKER_MODEL): docker build --build-arg RERANKER_MODEL=...
ARG RERANKER_MODEL=
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('${EMBEDDING_MODEL}')" \
 || echo "WARNING: embedding model not pre-downloaded; it will be fetched at runtime"
# fail the build (not the first upload) if the OCR engine can't load in this image
RUN python -c "from rapidocr import RapidOCR; RapidOCR(params={'Global.log_level': 'warning'})"
RUN if [ -n "$RERANKER_MODEL" ]; then \
      python -c "from fastembed.rerank.cross_encoder import TextCrossEncoder; TextCrossEncoder('${RERANKER_MODEL}')"; fi

COPY app ./app
COPY scripts ./scripts
# Translation models for questions in other languages (about 110 MB per direction). Empty to skip; they are then
# downloaded on first use. docker build --build-arg TRANSLATION_LANGUAGES="hi es fr"
ARG TRANSLATION_LANGUAGES="hi es"
RUN if [ -n "$TRANSLATION_LANGUAGES" ]; then \
      python -m scripts.download_translation_models --languages $TRANSLATION_LANGUAGES \
      || echo "WARNING: translation models not pre-downloaded; they will be fetched at first use"; fi
COPY eval ./eval
COPY data/sample_corpus ./data/sample_corpus

RUN useradd --create-home --uid 10001 copilot && mkdir -p /app/data && chown -R copilot /app/data /opt/models
USER copilot

ENV DATA_DIR=/app/data/runtime
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=40s --retries=5 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/ready').status==200 else 1)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
