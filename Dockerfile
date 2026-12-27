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

# Cloudflare WARP (free, no card) as a SOCKS5 proxy for yt-dlp: YouTube blocks
# datacenter IPs, and WARP egress gets through.
RUN curl -sL -o /usr/local/bin/wgcf "https://github.com/ViRb3/wgcf/releases/latest/download/$(curl -s https://api.github.com/repos/ViRb3/wgcf/releases/latest | grep -o 'wgcf_[0-9.]*_linux_amd64' | head -1)" \
    && chmod +x /usr/local/bin/wgcf \
    && curl -sL -o /tmp/wireproxy.tgz "https://github.com/windtf/wireproxy/releases/download/v1.1.3/wireproxy_linux_amd64.tar.gz" \
    && tar xzf /tmp/wireproxy.tgz -C /usr/local/bin wireproxy \
    && chmod +x /usr/local/bin/wireproxy \
    && rm -f /tmp/wireproxy.tgz \
    && /usr/local/bin/wireproxy --version

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY . .

EXPOSE 8080
CMD ["/app/entrypoint.sh"]
