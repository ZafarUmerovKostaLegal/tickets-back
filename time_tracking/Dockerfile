FROM python:3.12-slim-bookworm

WORKDIR /app

RUN useradd -r -u 10001 -g root appuser

ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    fontconfig \
    fonts-crosextra-carlito \
    fonts-crosextra-caladea \
    fonts-liberation \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY time_tracking/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt \
    && python -m playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/*

COPY backend_common ./backend_common
COPY time_tracking/ ./

EXPOSE 1241

RUN chown -R appuser:root /app
USER appuser

CMD ["python", "-m", "uvicorn", "presentation.api:app", "--host", "0.0.0.0", "--port", "1241", "--no-access-log", "--log-level", "info"]
