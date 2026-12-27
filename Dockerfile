FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080 \
    WORK_ROOT=/tmp/tgdl \
    HOME=/tmp

RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg ca-certificates curl unzip tzdata \
    && rm -rf /var/lib/apt/lists/*

# Deno: yt-dlp needs a JS runtime for YouTube signatures / n-sig challenges
RUN curl -fsSL https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip -o /tmp/deno.zip \
    && unzip -q /tmp/deno.zip -d /usr/local/bin \
    && chmod +x /usr/local/bin/deno \
    && rm /tmp/deno.zip \
    && deno --version

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY . .

EXPOSE 8080
CMD ["python", "bot.py"]
