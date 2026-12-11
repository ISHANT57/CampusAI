FROM python:3.12-slim

WORKDIR /app

# Build with OCR (PaddleOCR for scanned PDFs) only when asked:
#   docker build --build-arg WITH_OCR=true .
# Off by default: PaddlePaddle + OpenCV are most of the image and, once
# imported, most of a 512 MB free-tier instance. Pair with OCR_ENABLED=true.
ARG WITH_OCR=false

# libmagic1: python-magic's content-sniffing library.
# fonts-dejavu-core: lets test fixtures render real, OCR-legible text.
# OCR only -- libgl1/libglib2.0-0: OpenCV on slim Debian; libgomp1: PaddlePaddle's
# compiled core links against OpenMP.
# LibreOffice is gone: it existed only to convert legacy .doc/.ppt/.xls, which
# are no longer accepted (app/core/upload_policy.py).
RUN apt-get update && apt-get install -y --no-install-recommends     libmagic1 fonts-dejavu-core     && if [ "$WITH_OCR" = "true" ]; then          apt-get install -y --no-install-recommends libgl1 libglib2.0-0 libgomp1;        fi     && rm -rf /var/lib/apt/lists/*

# Built from the REPOSITORY ROOT (M-28): the image needs the shared provider
# library in libs/campusai-llm. Locally:
#   docker build -f campusbrain/backend/Dockerfile .
# The root .dockerignore allow-lists what the build may read.
COPY libs/campusai-llm /opt/campusai-llm
COPY campusbrain/backend/requirements.txt campusbrain/backend/requirements-ocr.txt ./
RUN pip install --no-cache-dir /opt/campusai-llm -r requirements.txt     && if [ "$WITH_OCR" = "true" ]; then pip install --no-cache-dir -r requirements-ocr.txt; fi

# unstructured's docx/pptx text-classification heuristics need these two NLTK
# resources. unstructured tries to fetch them from its own S3 mirror at
# runtime if missing, and that mirror currently 403s — pre-installing via
# NLTK's own (reliable) downloader means unstructured's check finds them
# already present and never touches the broken URL.
ENV NLTK_DATA=/usr/local/share/nltk_data
RUN python -m nltk.downloader -d /usr/local/share/nltk_data punkt_tab averaged_perceptron_tagger_eng

COPY campusbrain/backend/ .

# Non-root (P1-14). A home directory because PaddleOCR (WITH_OCR=true builds)
# downloads its models to ~/.paddleocr on first use, writable by the app user.
RUN useradd --create-home --uid 10001 app && chown -R app:app /app
USER app

# Liveness only: /health does not touch the database or Qdrant, so a slow
# dependency does not get a healthy process restarted. Render does its own
# health checks; this serves docker compose and any other runtime.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8000\")}/health', timeout=4)" || exit 1

# The production command, so a deploy that forgets the Docker Command setting
# runs migrations + one worker instead of a dev server. Before (P1-14) this was
# `uvicorn ... --reload`: a file watcher in production, and Render silently
# fell back to it whenever the Docker Command field was left blank.
# docker-compose.yml overrides it with --reload for local development.
CMD ["sh", "scripts/render-start.sh"]
