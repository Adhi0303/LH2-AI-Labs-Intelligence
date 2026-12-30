# Two images from one codebase. `web` is last, so it is what a plain `docker build` produces.
FROM python:3.12-slim AS worker
WORKDIR /srv
ENV PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
COPY requirements.txt requirements-worker.txt ./
# Only the headless browser: a small image means "Run now" starts sooner.
# libatomic1 is needed by the Node runtime inside Playwright and is missing from the slim base image.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && pip install --no-cache-dir -r requirements-worker.txt \
    && playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/*
COPY app ./app
RUN useradd --create-home app
USER app
ENTRYPOINT ["python", "-m", "app.worker"]

FROM python:3.12-slim AS web
WORKDIR /srv
ENV PYTHONUNBUFFERED=1
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
RUN useradd --create-home app
USER app
EXPOSE 8000
CMD ["sh", "-c", "uvicorn app.web:app --host 0.0.0.0 --port ${PORT:-8000}"]
