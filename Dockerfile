FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MEMEBOT_CONFIG=/data/config.yaml \
    MEMEBOT_ENV_FILE=""

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY memebot ./memebot
COPY config.example.yaml ./

# Unprivileged user; all state (SQLite DB + config.yaml) lives on the /data volume.
# uid 1000 matches the first user on a fresh Ubuntu VPS, so ./data stays editable on the host.
RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin bot \
    && mkdir -p /data \
    && chown -R bot:bot /data
USER bot
VOLUME ["/data"]

# SIGTERM (docker stop) triggers a clean shutdown that never interrupts a trade.
STOPSIGNAL SIGTERM
ENTRYPOINT ["python", "-m", "memebot"]
CMD ["run"]
