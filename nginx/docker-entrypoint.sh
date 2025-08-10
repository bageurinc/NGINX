#!/bin/sh
# Docker entrypoint untuk nginx dynamic proxy
# Inisialisasi dan setup environment sebelum nginx start

set -e

echo "[INIT] Starting Nginx Dynamic Proxy initialization..."

# Create required directories jika belum ada
mkdir -p /var/log/nginx
mkdir -p /var/www/acme-challenge
mkdir -p /etc/ssl/certs
mkdir -p /tmp/nginx
mkdir -p /var/cache/nginx

# Set proper permissions
chown -R nginx:nginx /var/log/nginx 2>/dev/null || true
chown -R nginx:nginx /var/www/acme-challenge 2>/dev/null || true
chown -R nginx:nginx /tmp/nginx 2>/dev/null || true
chown -R nginx:nginx /var/cache/nginx 2>/dev/null || true

# Generate default self-signed certificate jika belum ada
if [ ! -f /etc/ssl/certs/default.crt ] || [ ! -f /etc/ssl/certs/default.key ]; then
    echo "[INIT] Generating default self-signed SSL certificate..."
    
    openssl req -x509 -nodes -days 365 -newkey rsa:2048 \
        -keyout /etc/ssl/certs/default.key \
        -out /etc/ssl/certs/default.crt \
        -subj "/C=ID/ST=West Java/L=Bogor/O=Dynamic Proxy/OU=IT Department/CN=localhost"
    
    chown nginx:nginx /etc/ssl/certs/default.*
    chmod 600 /etc/ssl/certs/default.key
    chmod 644 /etc/ssl/certs/default.crt
    
    echo "[INIT] Default SSL certificate created"
fi

# Test Redis connection
echo "[INIT] Testing Redis connection..."
REDIS_HOST=${REDIS_HOST:-redis}
REDIS_PORT=${REDIS_PORT:-6379}

max_attempts=30
attempt=1

while [ $attempt -le $max_attempts ]; do
    if nc -z "$REDIS_HOST" "$REDIS_PORT"; then
        echo "[INIT] Redis connection successful"
        break
    else
        echo "[INIT] Redis not ready, attempt $attempt/$max_attempts. Waiting 2 seconds..."
        sleep 2
        attempt=$((attempt + 1))
    fi
done

if [ $attempt -gt $max_attempts ]; then
    echo "[ERROR] Failed to connect to Redis after $max_attempts attempts"
    echo "[ERROR] Redis Host: $REDIS_HOST, Port: $REDIS_PORT"
    exit 1
fi

# Test API server connection (optional, tidak blocking)
echo "[INIT] Testing API server connection..."
API_SERVER=${API_SERVER:-http://api-server:5000}
API_HOST=$(echo "$API_SERVER" | sed 's|http://||' | cut -d':' -f1)
API_PORT=$(echo "$API_SERVER" | sed 's|http://||' | cut -d':' -f2)
API_PORT=${API_PORT:-5000}

api_attempts=10
api_attempt=1

while [ $api_attempt -le $api_attempts ]; do
    if nc -z "$API_HOST" "$API_PORT"; then
        echo "[INIT] API server connection successful"
        break
    else
        echo "[INIT] API server not ready, attempt $api_attempt/$api_attempts. Waiting 2 seconds..."
        sleep 2
        api_attempt=$((api_attempt + 1))
    fi
done

if [ $api_attempt -gt $api_attempts ]; then
    echo "[WARNING] API server not available, continuing anyway..."
fi

# Validate nginx configuration
echo "[INIT] Validating nginx configuration..."
if ! /usr/local/openresty/bin/openresty -t -c /etc/nginx/nginx.conf; then
    echo "[ERROR] Nginx configuration test failed!"
    exit 1
fi

echo "[INIT] Nginx configuration is valid"

# Setup environment variables untuk Lua scripts
export REDIS_HOST
export REDIS_PORT
export API_SERVER

# Create PID directory
mkdir -p /var/run
chown nginx:nginx /var/run 2>/dev/null || true

echo "[INIT] Environment setup completed"
echo "[INIT] Redis: $REDIS_HOST:$REDIS_PORT"
echo "[INIT] API Server: $API_SERVER"
echo "[INIT] Starting nginx..."

# Execute the main command dengan explicit config path
exec /usr/local/openresty/bin/openresty -g "daemon off;" -c /etc/nginx/nginx.conf