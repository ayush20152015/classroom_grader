# Small server image (Render, Hugging Face Spaces, Cloud Run). No OCR libraries:
# Claude reads the submission pages directly. The Playwright publisher is not
# included: browser publishing runs on the teacher's own computer (see README).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# uid 1000 is what Hugging Face Spaces expects; harmless elsewhere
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
RUN pip install --user .

EXPOSE 7860
# $PORT is set by the platform (Render: 10000, Cloud Run: 8080, Spaces: 7860).
# Proxy headers make request URLs https:// behind the platform's proxy (OAuth needs it).
CMD exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} \
    --proxy-headers --forwarded-allow-ips='*'
