ARG BASE_IMAGE
FROM ${BASE_IMAGE}
WORKDIR /app
# Whitelist application files. Never COPY .env, production uploads or backups.
COPY app.py config.py db.py extensions.py start_server.py docker-entrypoint.sh requirements.txt /app/
COPY routes /app/routes
COPY services /app/services
COPY utils /app/utils
COPY templates /app/templates
COPY static/css /app/static/css
COPY static/js /app/static/js
COPY static/vendor /app/static/vendor
COPY deploy/loadtest/seed.py /app/deploy/loadtest/seed.py
RUN rm -f /app/.env && python -c "from pathlib import Path; p=Path('/app/docker-entrypoint.sh'); p.write_bytes(p.read_bytes().replace(bytes([13,10]),bytes([10])))" && chmod +x /app/docker-entrypoint.sh
