#!/bin/sh
echo "entrypoint start"
mkdir -p /tmp/warp
cd /tmp/warp

if [ -z "$WARP_DISABLE" ]; then
  if [ ! -f wgcf-account.toml ]; then
    /usr/local/bin/wgcf register --accept-tos >/tmp/warp/reg.log 2>&1 || echo "warp register failed"
  fi
  if [ -f wgcf-account.toml ]; then
    /usr/local/bin/wgcf generate -p wgcf-profile.conf >/tmp/warp/gen.log 2>&1 || echo "warp generate failed"
  fi
  if [ -f wgcf-profile.conf ]; then
    if ! grep -q '\[Socks5\]' wgcf-profile.conf; then
      printf '\n[Socks5]\nBindAddress = 127.0.0.1:25344\n' >> wgcf-profile.conf
    fi
    /usr/local/bin/wireproxy -c wgcf-profile.conf >/tmp/warp/wireproxy.log 2>&1 &
    sleep 6
    if curl -s -m 10 --socks5-hostname 127.0.0.1:25344 https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null | grep -q '^ip='; then
      export PROXY_URL="socks5h://127.0.0.1:25344"
      echo "WARP proxy up"
    else
      echo "WARP proxy not reachable; running without proxy"
    fi
  fi
fi

cd /app
exec python bot.py
