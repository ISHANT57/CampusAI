FROM python:3.12-slim

WORKDIR /app

# libmagic1: python-magic's content-sniffing library.
# libgl1/libglib2.0-0: opencv (PaddleOCR's dependency) needs these on slim Debian.
# libgomp1: paddlepaddle's compiled core is linked against OpenMP and won't import without it.
# fonts-dejavu-core: lets test fixtures render real, OCR-legible text.
# libreoffice: unstructured's doc/ppt/xls[legacy binary Office] extras shell
# out to `soffice` to convert those formats before parsing them — added for
# .doc/.ppt/.xls support (upload_policy.py). NOT build-verified (no local
# Docker daemon while writing this) and it's a large package — expect a real
# image-size and cold-start increase on Render's free tier. If that cost
# isn't worth 3 file formats, drop this line and remove .doc/.ppt/.xls from
# upload_policy.py's SUPPORTED_TYPES instead.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libmagic1 libgl1 libglib2.0-0 libgomp1 fonts-dejavu-core libreoffice \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# unstructured's docx/pptx text-classification heuristics need these two NLTK
# resources. unstructured tries to fetch them from its own S3 mirror at
# runtime if missing, and that mirror currently 403s — pre-installing via
# NLTK's own (reliable) downloader means unstructured's check finds them
# already present and never touches the broken URL.
ENV NLTK_DATA=/usr/local/share/nltk_data
RUN python -m nltk.downloader -d /usr/local/share/nltk_data punkt_tab averaged_perceptron_tagger_eng

COPY . .

# Non-root (P1-14). A home directory because PaddleOCR downloads its models to
# ~/.paddleocr on first use, and that must be writable by the app user.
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
