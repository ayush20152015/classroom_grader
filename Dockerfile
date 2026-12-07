# Server image (Hugging Face Spaces, also works on Cloud Run): API + OCR.
# The Playwright publisher is not included: browser publishing runs on the
# teacher's own computer (see README).
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# poppler: PDF → images; libgomp/libgl/libglib: OpenCV + Paddle runtime libs
RUN apt-get update && apt-get install -y --no-install-recommends \
        poppler-utils libgomp1 libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# Spaces run containers as uid 1000
RUN useradd --create-home --uid 1000 appuser
USER appuser
ENV HOME=/home/appuser \
    PATH=/home/appuser/.local/bin:$PATH \
    PORT=7860 \
    STORAGE_DIR=/tmp/grader/storage \
    PUBLISH_OUTPUT_DIR=/tmp/grader/publish_output \
    SECURE_COOKIES=true

WORKDIR /home/appuser/app
COPY --chown=appuser pyproject.toml ./
COPY --chown=appuser app ./app
RUN pip install --user ".[ocr]"

# Download the OCR models at build time (as appuser, so they land in its home)
RUN python -c "from paddleocr import PPStructure; PPStructure(show_log=False, lang='en')"

EXPOSE 7860
# Proxy headers make request URLs https:// behind the platform's proxy,
# which the OAuth callback needs.
CMD exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} \
    --proxy-headers --forwarded-allow-ips='*'
