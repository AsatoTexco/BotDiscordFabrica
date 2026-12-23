FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HF_HUB_DISABLE_SYMLINKS_WARNING=1 \
    HF_HOME=/app/models_cache

# Instala FFmpeg (áudio/yt-dlp), libopus (decodificação de voz recebida) e libgomp1 (fallback CPU faster-whisper)
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg libopus0 libopus-dev libffi-dev libnacl-dev libgomp1 && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY BotDC/ ./BotDC/

WORKDIR /app/BotDC

EXPOSE 8022

CMD ["python", "main.py"]
