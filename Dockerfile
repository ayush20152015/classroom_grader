# Cloud Run image: API + OCR. The Playwright publisher is not included:
# browser publishing runs on the teacher's own computer (see README).
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# poppler: PDF → images; libgomp/libgl/libglib: OpenCV + Paddle runtime libs
RUN apt-get update && apt-get install -y --no-install-recommends \
        poppler-utils libgomp1 libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY pyproject.toml ./
COPY app ./app
RUN pip install ".[ocr]"

# Download the OCR models at build time, so cold starts don't fetch them
RUN python -c "from paddleocr import PPStructure; PPStructure(show_log=False, lang='en')"

RUN useradd --create-home appuser
USER appuser

# Cloud Run sets $PORT. Proxy headers make request URLs https:// behind Google's
# load balancer, which the OAuth callback needs.
CMD exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080} \
    --proxy-headers --forwarded-allow-ips='*'
