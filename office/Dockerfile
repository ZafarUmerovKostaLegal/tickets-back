FROM python:3.12-slim

WORKDIR /app

RUN useradd -r -u 10001 -g root appuser

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    curl \
    fonts-dejavu-core \
    fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

COPY office/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY backend_common ./backend_common
COPY office ./office

COPY office/entrypoint.sh /docker-entrypoint.sh
# /data/<module> is where that module's volume is mounted (hr_data, contacts_data, legal_hub_data, ...).
# The old containers ran as the same appuser (uid 10001), so files already in the volumes keep working.
RUN sed -i 's/\r$//' /docker-entrypoint.sh && chmod +x /docker-entrypoint.sh \
    && mkdir -p /app/media/vacation_leave_requests /data/hr /data/contacts /data/legal_hub /data/file_manager /data/file_guard \
    && chown -R appuser:root /app /data

EXPOSE 1235 1237 1238 1239 1240 1244 1245 1248 1250 1253 1254 1255

USER root
ENTRYPOINT ["/bin/sh", "/docker-entrypoint.sh"]
CMD ["python", "-m", "office.main"]
