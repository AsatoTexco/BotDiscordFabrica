FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=America/Sao_Paulo \
    HF_HUB_DISABLE_SYMLINKS_WARNING=1 \
    HF_HOME=/app/models_cache

# Instala FFmpeg (áudio/yt-dlp), libopus (decodificação de voz recebida), libgomp1 e tzdata (Horário de Brasília)
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg libopus0 libopus-dev libffi-dev libnacl-dev libgomp1 tzdata && \
    ln -snf /usr/share/zoneinfo/America/Sao_Paulo /etc/localtime && \
    echo "America/Sao_Paulo" > /etc/timezone && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY BotDC/ ./BotDC/

WORKDIR /app/BotDC

EXPOSE 8022

CMD ["python", "main.py"]
