#!/bin/sh
set -eu

strip_trailing_slash() {
  printf '%s' "$1" | sed 's:/*$::'
}

derive_host_from_url() {
  printf '%s' "$1" | sed -e 's:^https\?://::' -e 's:/.*$::'
}

ROLE="${1:-nginx}"

case "$ROLE" in
  nginx)
    if [ -z "${JELLYFIN_ORIGIN_URL:-}" ]; then
      echo "[ERROR] JELLYFIN_ORIGIN_URL must be set for the nginx service." >&2
      exit 1
    fi

    JELLYFIN_ORIGIN_URL="$(strip_trailing_slash "$JELLYFIN_ORIGIN_URL")"
    DLNA_PROXY_URL="$(strip_trailing_slash "${DLNA_PROXY_URL:-http://dlna-proxy:8097}")"

    if [ -z "${JELLYFIN_PUBLIC_HOST:-}" ]; then
      if [ -n "${JELLYFIN_PUBLIC_BASE:-}" ]; then
        JELLYFIN_PUBLIC_HOST="$(derive_host_from_url "$(strip_trailing_slash "$JELLYFIN_PUBLIC_BASE")")"
      else
        JELLYFIN_PUBLIC_HOST='$host'
      fi
    fi

    NGINX_HTTP_PORT="${NGINX_HTTP_PORT:-80}"
    NGINX_PROXY_PORT="${NGINX_PROXY_PORT:-8096}"
    CACHE_MAX_SIZE="${CACHE_MAX_SIZE:-2g}"
    CACHE_INACTIVE="${CACHE_INACTIVE:-24h}"
    CACHE_VALID_TTL="${CACHE_VALID_TTL:-12h}"

    if [ "${NGINX_ENABLE_IPV6:-false}" = "true" ]; then
      NGINX_LISTEN_IPV6_HTTP="listen [::]:${NGINX_HTTP_PORT} default_server;"
      NGINX_LISTEN_IPV6_PROXY="listen [::]:${NGINX_PROXY_PORT};"
    else
      NGINX_LISTEN_IPV6_HTTP=""
      NGINX_LISTEN_IPV6_PROXY=""
    fi

    export CACHE_MAX_SIZE CACHE_INACTIVE CACHE_VALID_TTL
    export NGINX_HTTP_PORT NGINX_PROXY_PORT NGINX_LISTEN_IPV6_HTTP NGINX_LISTEN_IPV6_PROXY
    export JELLYFIN_ORIGIN_URL DLNA_PROXY_URL JELLYFIN_PUBLIC_HOST

    envsubst '${CACHE_MAX_SIZE} ${CACHE_INACTIVE} ${CACHE_VALID_TTL} ${NGINX_HTTP_PORT} ${NGINX_PROXY_PORT} ${NGINX_LISTEN_IPV6_HTTP} ${NGINX_LISTEN_IPV6_PROXY} ${JELLYFIN_ORIGIN_URL} ${DLNA_PROXY_URL} ${JELLYFIN_PUBLIC_HOST}' \
      < /app/docker/nginx-jellyfin-cache.conf.template \
      > /etc/nginx/conf.d/default.conf

    mkdir -p /var/cache/nginx/jellyfin
    chown -R nginx:nginx /var/cache/nginx/jellyfin

    nginx -t
    exec nginx -g "daemon off;"
    ;;

  dlna-proxy)
    exec python3 -u /app/jellyfin-dlna-proxy.py
    ;;

  prewarm)
    PREWARM_ON_STARTUP="${PREWARM_ON_STARTUP:-true}"
    PREWARM_INITIAL_DELAY_SEC="${PREWARM_INITIAL_DELAY_SEC:-15}"
    PREWARM_INTERVAL_SEC="${PREWARM_INTERVAL_SEC:-14400}"

    stop=0
    sleep_pid=""
    handle_term() {
      stop=1
      if [ -n "$sleep_pid" ]; then
        kill "$sleep_pid" 2>/dev/null || true
      fi
    }
    trap handle_term TERM INT

    sleep_interruptible() {
      seconds="$1"
      if [ "$seconds" -le 0 ]; then
        return 0
      fi
      sleep "$seconds" &
      sleep_pid="$!"
      wait "$sleep_pid" 2>/dev/null || true
      sleep_pid=""
    }

    if [ "$PREWARM_ON_STARTUP" = "true" ]; then
      echo "[prewarm] Waiting ${PREWARM_INITIAL_DELAY_SEC}s before initial warmup..."
      sleep_interruptible "$PREWARM_INITIAL_DELAY_SEC"
      if [ "$stop" -eq 0 ]; then
        python3 -u /app/jellyfin-cache-prewarm.py || true
      fi
    fi

    while [ "$stop" -eq 0 ]; do
      echo "[prewarm] Sleeping ${PREWARM_INTERVAL_SEC}s until next warmup cycle..."
      sleep_interruptible "$PREWARM_INTERVAL_SEC"
      if [ "$stop" -eq 1 ]; then
        break
      fi
      python3 -u /app/jellyfin-cache-prewarm.py || true
    done
    echo "[prewarm] Exiting cleanly."
    ;;

  prewarm-once)
    exec python3 -u /app/jellyfin-cache-prewarm.py
    ;;

  ssdp)
    exec python3 -u /app/jellyfin-proxy-ssdp.py
    ;;

  *)
    exec "$@"
    ;;
esac
