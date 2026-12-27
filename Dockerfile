FROM nginx:1.27-alpine

LABEL org.opencontainers.image.title="jellyfin-cache-proxy" \
      org.opencontainers.image.description="High-performance Nginx caching reverse proxy, smart UPnP/DLNA slicing proxy, cache pre-warmer, and SSDP advertiser for Jellyfin" \
      org.opencontainers.image.source="https://github.com/mobulum/jellyfin-cache-proxy" \
      org.opencontainers.image.licenses="MIT"

RUN apk add --no-cache python3 gettext-envsubst

WORKDIR /app

COPY jellyfin-dlna-proxy.py jellyfin-cache-prewarm.py jellyfin-proxy-ssdp.py /app/
COPY docker/entrypoint.sh docker/nginx-jellyfin-cache.conf.template /app/docker/

RUN chmod +x /app/docker/entrypoint.sh /app/jellyfin-*.py \
    && mkdir -p /var/cache/nginx/jellyfin \
    && chown -R nginx:nginx /var/cache/nginx/jellyfin

VOLUME ["/var/cache/nginx/jellyfin"]
EXPOSE 80 8096 8097

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD wget -qO- "http://127.0.0.1:${NGINX_PROXY_PORT:-8096}/healthz" | grep -q ok || exit 1

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["nginx"]
