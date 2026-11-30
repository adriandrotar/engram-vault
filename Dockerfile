# Engram in a container: for a home server or a Raspberry Pi that already runs Docker.
# Setup:  docker compose run --rm engram setup --vault /vault
# Start:  docker compose up -d
FROM python:3.13-slim-bookworm

# FFmpeg reads voice notes; Tesseract reads text in images (add tesseract-ocr-<lang> for more languages).
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tesseract-ocr \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 engram

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY engram ./engram
RUN pip install --no-cache-dir ".[speech,claude]"

# Settings (with the token and any API key) in /config, the speech model and working files in /cache, your vault at /vault.
ENV ENGRAM_CONFIG_DIR=/config ENGRAM_CACHE=/cache PYTHONUNBUFFERED=1
RUN mkdir -p /config /cache /vault && chown engram:engram /config /cache
VOLUME ["/config", "/cache"]
USER engram

ENTRYPOINT ["engram"]
CMD ["run"]
