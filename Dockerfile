# Basketball-arb paper/live trading system.
#
# The app is installed as a package; /data (a named volume) is the working
# directory and holds everything mutable: arbitrage.db (+ WAL), arb.log
# rotation set. Secrets are NOT baked into the image — pass them at runtime
# via `env_file: .env` in docker-compose.yml.
FROM python:3.13-slim

# Install the application (src layout, hatchling build).
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

# Mutable state lives in /data: ARB_DB_PATH points here and the rotating
# log handler writes to the working directory.
WORKDIR /data
VOLUME /data
ENV ARB_DB_PATH=/data/arbitrage.db \
    PYTHONUNBUFFERED=1

ENTRYPOINT ["basketball-arb"]
