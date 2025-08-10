#!/usr/bin/env python3
"""
Dynamic Proxy API Server
REST API untuk manajemen domain dan upstream configuration
"""

import os
import json
import time
import asyncio
import logging
from datetime import datetime, timedelta
from typing import List, Dict, Optional, Any
from contextlib import asynccontextmanager

import redis.asyncio as redis
import uvicorn
from fastapi import FastAPI, HTTPException, Depends, status, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, validator
from pydantic_settings import BaseSettings

# Configuration
class Settings(BaseSettings):
    redis_host: str = "redis"
    redis_port: int = 6379
    api_secret_key: str = "your-secret-key-change-this"
    log_level: str = "INFO"
    ssl_cert_path: str = "/app/ssl-certs"
    enable_auth: bool = False
    
    class Config:
        env_file = ".env"

settings = Settings()

# Logging setup
logging.basicConfig(
    level=getattr(logging, settings.log_level),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler('/app/logs/api.log')
    ]
)
logger = logging.getLogger(__name__)

# Pydantic models
class UpstreamConfig(BaseModel):
    host: str
    port: int
    weight: int = 1
    max_fails: int = 3
    fail_timeout: int = 30
    
    @validator('port')
    def validate_port(cls, v):
        if not 1 <= v <= 65535:
            raise ValueError('Port must be between 1 and 65535')
        return v

class DomainConfig(BaseModel):
    domain: str
    upstreams: List[str]
    ssl_enabled: bool = False
    ssl_cert_path: Optional[str] = None
    ssl_key_path: Optional[str] = None
    load_balance_method: str = "round_robin"
    health_check_enabled: bool = True
    health_check_path: str = "/health"
    headers: Optional[Dict[str, str]] = None
    rate_limit: Optional[int] = None
    
    @validator('domain')
    def validate_domain(cls, v):
        if not v or '.' not in v:
            raise ValueError('Invalid domain format')
        return v.lower()
    
    @validator('load_balance_method')
    def validate_load_balance(cls, v):
        allowed = ['round_robin', 'least_conn', 'ip_hash', 'weighted']
        if v not in allowed:
            raise ValueError(f'Load balance method must be one of: {allowed}')
        return v

class DomainResponse(BaseModel):
    domain: str
    upstreams: List[str]
    ssl_enabled: bool
    load_balance_method: str
    health_check_enabled: bool
    created_at: str
    updated_at: str
    stats: Optional[Dict[str, Any]] = None

class HealthCheck(BaseModel):
    status: str
    timestamp: str
    version: str = "1.0.0"
    redis_connected: bool = False
    domains_count: int = 0

# Redis connection
redis_client: Optional[redis.Redis] = None

async def get_redis() -> redis.Redis:
    """Get Redis connection"""
    global redis_client
    if not redis_client:
        redis_client = redis.Redis(
            host=settings.redis_host,
            port=settings.redis_port,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_keepalive=True,
            health_check_interval=30
        )
    return redis_client

# Security (optional)
security = HTTPBearer(auto_error=False)

async def verify_token(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Verify API token if auth is enabled"""
    if not settings.enable_auth:
        return True
    
    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authorization token"
        )
    
    # Simple token validation (implement JWT for production)
    if credentials.credentials != settings.api_secret_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authorization token"
        )
    return True

# Utility functions
async def domain_exists(domain: str) -> bool:
    """Check if domain exists in Redis"""
    redis_conn = await get_redis()
    return await redis_conn.exists(f"domain:{domain}")

async def get_domain_config(domain: str) -> Optional[Dict]:
    """Get domain configuration from Redis"""
    redis_conn = await get_redis()
    config = await redis_conn.get(f"domain:{domain}")
    if config:
        return json.loads(config)
    return None

async def save_domain_config(domain: str, config: DomainConfig) -> bool:
    """Save domain configuration to Redis"""
    try:
        redis_conn = await get_redis()
        
        # Prepare data untuk disimpan
        config_data = config.dict()
        config_data['created_at'] = config_data.get('created_at', datetime.utcnow().isoformat())
        config_data['updated_at'] = datetime.utcnow().isoformat()
        
        # Save ke Redis dengan TTL (optional)
        await redis_conn.set(
            f"domain:{domain}", 
            json.dumps(config_data),
            ex=86400 * 30  # 30 days TTL
        )
        
        # Add ke domain list
        await redis_conn.sadd("domains", domain)
        
        logger.info(f"Domain configuration saved: {domain}")
        return True
        
    except Exception as e:
        logger.error(f"Failed to save domain config: {e}")
        return False

async def delete_domain_config(domain: str) -> bool:
    """Delete domain configuration from Redis"""
    try:
        redis_conn = await get_redis()
        
        # Delete domain config
        await redis_conn.delete(f"domain:{domain}")
        
        # Remove dari domain list
        await redis_conn.srem("domains", domain)
        
        # Clean up related keys
        await redis_conn.delete(f"stats:{domain}:*")
        await redis_conn.delete(f"health:{domain}:*")
        
        logger.info(f"Domain configuration deleted: {domain}")
        return True
        
    except Exception as e:
        logger.error(f"Failed to delete domain config: {e}")
        return False

async def get_domain_stats(domain: str) -> Dict[str, Any]:
    """Get domain statistics"""
    redis_conn = await get_redis()
    stats = {}
    
    # Get request count
    total_requests = await redis_conn.get(f"stats:{domain}:requests") or 0
    
    # Get response times (simplified)
    avg_response_time = await redis_conn.get(f"stats:{domain}:avg_response_time") or 0
    
    # Get error count
    error_count = await redis_conn.get(f"stats:{domain}:errors") or 0
    
    return {
        "total_requests": int(total_requests),
        "avg_response_time": float(avg_response_time),
        "error_count": int(error_count),
        "uptime_percentage": 99.9  # Placeholder
    }

# Background tasks
async def cleanup_expired_domains():
    """Background task untuk cleanup expired domains"""
    while True:
        try:
            redis_conn = await get_redis()
            domains = await redis_conn.smembers("domains")
            
            for domain in domains:
                # Check if domain config still exists
                exists = await redis_conn.exists(f"domain:{domain}")
                if not exists:
                    await redis_conn.srem("domains", domain)
                    logger.info(f"Cleaned up expired domain: {domain}")
            
            # Sleep 1 hour
            await asyncio.sleep(3600)
            
        except Exception as e:
            logger.error(f"Cleanup task error: {e}")
            await asyncio.sleep(300)  # Retry dalam 5 menit

# Lifespan management
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan management"""
    # Startup
    logger.info("Starting Dynamic Proxy API Server")
    
    # Test Redis connection
    try:
        redis_conn = await get_redis()
        await redis_conn.ping()
        logger.info("Redis connection successful")
    except Exception as e:
        logger.error(f"Redis connection failed: {e}")
    
    # Start background tasks
    asyncio.create_task(cleanup_expired_domains())
    
    yield
    
    # Shutdown
    logger.info("Shutting down API Server")
    if redis_client:
        await redis_client.close()

# FastAPI app
app = FastAPI(
    title="Dynamic Proxy API",
    description="REST API untuk manajemen domain dan upstream configuration",
    version="1.0.0",
    lifespan=lifespan
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Configure sesuai kebutuhan
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routes
@app.get("/health", response_model=HealthCheck)
async def health_check():
    """Health check endpoint"""
    redis_connected = False
    domains_count = 0
    
    try:
        redis_conn = await get_redis()
        await redis_conn.ping()
        redis_connected = True
        domains_count = await redis_conn.scard("domains")
    except Exception as e:
        logger.warning(f"Health check Redis error: {e}")
    
    return HealthCheck(
        status="healthy" if redis_connected else "degraded",
        timestamp=datetime.utcnow().isoformat(),
        redis_connected=redis_connected,
        domains_count=domains_count
    )

@app.get("/api/v1/domains", response_model=List[str])
async def list_domains(authenticated: bool = Depends(verify_token)):
    """List all configured domains"""
    try:
        redis_conn = await get_redis()
        domains = await redis_conn.smembers("domains")
        return list(domains)
    except Exception as e:
        logger.error(f"Failed to list domains: {e}")
        raise HTTPException(status_code=500, detail="Failed to retrieve domains")

@app.get("/api/v1/domains/{domain}", response_model=DomainResponse)
async def get_domain(domain: str, authenticated: bool = Depends(verify_token)):
    """Get specific domain configuration"""
    config = await get_domain_config(domain)
    if not config:
        raise HTTPException(status_code=404, detail="Domain not found")
    
    # Get statistics
    stats = await get_domain_stats(domain)
    
    return DomainResponse(
        domain=config['domain'],
        upstreams=config['upstreams'],
        ssl_enabled=config['ssl_enabled'],
        load_balance_method=config['load_balance_method'],
        health_check_enabled=config['health_check_enabled'],
        created_at=config.get('created_at', ''),
        updated_at=config.get('updated_at', ''),
        stats=stats
    )

@app.post("/api/v1/domains", status_code=201)
async def create_domain(
    config: DomainConfig, 
    background_tasks: BackgroundTasks,
    authenticated: bool = Depends(verify_token)
):
    """Create new domain configuration"""
    
    # Check if domain already exists
    if await domain_exists(config.domain):
        raise HTTPException(status_code=409, detail="Domain already exists")
    
    # Validate upstreams format
    for upstream in config.upstreams:
        if ':' not in upstream:
            raise HTTPException(status_code=400, detail=f"Invalid upstream format: {upstream}")
    
    # Save configuration
    success = await save_domain_config(config.domain, config)
    if not success:
        raise HTTPException(status_code=500, detail="Failed to save domain configuration")
    
    logger.info(f"Domain created: {config.domain}")
    
    return {"message": "Domain created successfully", "domain": config.domain}

@app.put("/api/v1/domains/{domain}")
async def update_domain(
    domain: str, 
    config: DomainConfig,
    authenticated: bool = Depends(verify_token)
):
    """Update existing domain configuration"""
    
    # Check if domain exists
    if not await domain_exists(domain):
        raise HTTPException(status_code=404, detail="Domain not found")
    
    # Ensure domain matches
    if config.domain != domain:
        raise HTTPException(status_code=400, detail="Domain mismatch")
    
    # Save updated configuration
    success = await save_domain_config(domain, config)
    if not success:
        raise HTTPException(status_code=500, detail="Failed to update domain configuration")
    
    logger.info(f"Domain updated: {domain}")
    
    return {"message": "Domain updated successfully", "domain": domain}

@app.delete("/api/v1/domains/{domain}")
async def delete_domain(domain: str, authenticated: bool = Depends(verify_token)):
    """Delete domain configuration"""
    
    # Check if domain exists
    if not await domain_exists(domain):
        raise HTTPException(status_code=404, detail="Domain not found")
    
    # Delete configuration
    success = await delete_domain_config(domain)
    if not success:
        raise HTTPException(status_code=500, detail="Failed to delete domain configuration")
    
    logger.info(f"Domain deleted: {domain}")
    
    return {"message": "Domain deleted successfully", "domain": domain}

@app.get("/api/v1/domains/{domain}/stats")
async def get_domain_statistics(domain: str, authenticated: bool = Depends(verify_token)):
    """Get domain statistics"""
    
    if not await domain_exists(domain):
        raise HTTPException(status_code=404, detail="Domain not found")
    
    stats = await get_domain_stats(domain)
    return stats

@app.post("/api/v1/domains/{domain}/reload")
async def reload_domain_config(domain: str, authenticated: bool = Depends(verify_token)):
    """Force reload domain configuration in Nginx"""
    
    if not await domain_exists(domain):
        raise HTTPException(status_code=404, detail="Domain not found")
    
    try:
        # Clear cache di Redis untuk force reload
        redis_conn = await get_redis()
        await redis_conn.delete(f"cache:{domain}")
        
        logger.info(f"Domain config reloaded: {domain}")
        return {"message": "Domain configuration reloaded", "domain": domain}
        
    except Exception as e:
        logger.error(f"Failed to reload domain config: {e}")
        raise HTTPException(status_code=500, detail="Failed to reload configuration")

# Global exception handler
@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    logger.error(f"Unhandled exception: {exc}")
    return HTTPException(status_code=500, detail="Internal server error")

if __name__ == "__main__":
    # Create logs directory
    os.makedirs("/app/logs", exist_ok=True)
    
    # Run server
    uvicorn.run(
        "api_server:app",
        host="0.0.0.0",
        port=5000,
        reload=False,
        log_level=settings.log_level.lower()
    )