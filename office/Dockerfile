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
# /data/hr and /data/contacts are where the hr_data and contacts_data volumes are mounted.
RUN sed -i 's/\r$//' /docker-entrypoint.sh && chmod +x /docker-entrypoint.sh \
    && mkdir -p /app/media/vacation_leave_requests /data/hr /data/contacts \
    && chown -R appuser:root /app /data

EXPOSE 1235 1237 1238 1239 1240 1244 1245 1248 1250

USER root
ENTRYPOINT ["/bin/sh", "/docker-entrypoint.sh"]
CMD ["python", "-m", "office.main"]
