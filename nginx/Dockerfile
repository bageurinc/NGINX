# Menggunakan OpenResty sebagai base image (Nginx + Lua JIT)
FROM openresty/openresty:1.25.3.1-0-alpine

# Install dependencies untuk performance dan SSL
RUN apk add --no-cache \
    curl \
    ca-certificates \
    openssl \
    pcre \
    zlib \
    && rm -rf /var/cache/apk/*

# Install additional Lua modules via LuaRocks (only if needed)
# OpenResty sudah include banyak lua-resty modules by default
RUN /usr/local/openresty/luajit/bin/luarocks install lua-resty-redis || true \
    && /usr/local/openresty/luajit/bin/luarocks install lua-resty-http || true \
    && /usr/local/openresty/luajit/bin/luarocks install lua-cjson || true

# Create nginx user and necessary directories
RUN addgroup -g 101 -S nginx \
    && adduser -S -D -H -u 101 -h /var/cache/nginx -s /sbin/nologin -G nginx -g nginx nginx \
    && mkdir -p /etc/nginx/lua \
    && mkdir -p /etc/nginx/conf.d \
    && mkdir -p /var/log/nginx \
    && mkdir -p /etc/ssl/certs \
    && mkdir -p /usr/local/openresty/nginx/logs

# Copy Lua scripts
COPY lua/ /etc/nginx/lua/

# Copy nginx configuration
COPY nginx.conf /etc/nginx/nginx.conf

# Copy mime.types dari OpenResty default location
RUN cp /usr/local/openresty/nginx/conf/mime.types /etc/nginx/mime.types || true

# Create directories for additional configs (optional)
RUN mkdir -p /etc/nginx/conf.d \
    && echo "# Additional nginx configurations can be placed here" > /etc/nginx/conf.d/README

# Set proper permissions
RUN chown -R nginx:nginx /var/log/nginx \
    && chown -R nginx:nginx /etc/nginx/lua \
    && chmod +x /etc/nginx/lua/*.lua \
    && chown -R nginx:nginx /etc/ssl/certs

# Create health check script yang lebih robust
RUN echo '#!/bin/sh' > /usr/local/bin/health-check.sh \
    && echo 'curl -f http://127.0.0.1:8080/health >/dev/null 2>&1 || exit 1' >> /usr/local/bin/health-check.sh \
    && chmod +x /usr/local/bin/health-check.sh

# Expose ports
EXPOSE 80 443 8080

# Add custom entrypoint for initialization
COPY docker-entrypoint.sh /usr/local/bin/
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD /usr/local/bin/health-check.sh

# Note: We keep running as root for now, switch to nginx user in entrypoint if needed
# USER nginx

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD []