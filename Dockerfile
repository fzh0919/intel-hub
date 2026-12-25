FROM python:3.12.13-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Europe/London

WORKDIR /app

COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

COPY scripts/prepare_fonts.py ./scripts/prepare_fonts.py
RUN python scripts/prepare_fonts.py /app/assets/fonts

COPY src/ ./src/
COPY scripts/ ./scripts/

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid 10001 --home-dir /app --shell /usr/sbin/nologin app \
    && mkdir -p /app/data/archives/daily /app/data/archives/weekly /app/data/archives/html \
    && chown -R 10001:10001 /app/data

EXPOSE 8100

USER 10001:10001

CMD ["python", "-m", "src.main"]
