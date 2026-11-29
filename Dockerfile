FROM python:3.12-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends libportaudio2 libopus0 alsa-utils openssl tzdata git \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && apt-get purge -y git && apt-get autoremove -y
COPY gateway ./gateway

ENV PYTHONUNBUFFERED=1 \
    PYTHONWARNINGS=ignore::SyntaxWarning \
    DATA_DIR=/data
VOLUME /data

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD ["python", "-m", "gateway", "healthcheck"]

ENTRYPOINT ["python", "-m", "gateway"]
CMD ["run"]
