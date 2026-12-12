FROM python:3.12.13-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Europe/London

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY scripts/prepare_fonts.py ./scripts/prepare_fonts.py
RUN python scripts/prepare_fonts.py /app/assets/fonts

COPY src/ ./src/
COPY scripts/ ./scripts/

RUN mkdir -p /app/data/archives/daily /app/data/archives/weekly /app/data/archives/html

EXPOSE 8100

CMD ["python", "-m", "src.main"]
