# SSL Manager Dockerfile
# Python service untuk otomatis SSL certificate management

FROM python:3.11-alpine

# Install system dependencies
RUN apk add --no-cache \
    gcc \
    musl-dev \
    libffi-dev \
    openssl-dev \
    openssl \
    curl \
    && rm -rf /var/cache/apk/*

# Set working directory
WORKDIR /app

COPY requirements.txt .
# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Create necessary directories
RUN mkdir -p /app/logs \
    && mkdir -p /app/ssl-certs \
    && mkdir -p /app/acme-challenge \
    && mkdir -p /app/config \
    && mkdir -p /app/scripts

# Copy application files
COPY ssl_manager.py .

# Create non-root user
RUN addgroup -g 1001 -S sslgroup && \
    adduser -u 1001 -S ssluser -G sslgroup

# Set permissions
RUN chown -R ssluser:sslgroup /app

# Health check
HEALTHCHECK --interval=60s --timeout=10s --start-period=10s --retries=3 \
    CMD python -c "import ssl_manager; ssl_manager.health_check()" || exit 1

# Switch to non-root user
USER ssluser

# Environment variables
ENV PYTHONPATH=/app
ENV PYTHONUNBUFFERED=1

# Run the application
CMD ["python", "ssl_manager.py"]