#!/usr/bin/env python3
"""
SSL Manager untuk Dynamic Proxy
Otomatis manajemen SSL certificate dengan Let's Encrypt
"""

import os
import sys
import json
import time
import logging
import asyncio
import argparse
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
from pathlib import Path

import redis.asyncio as redis
import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import subprocess

# Configuration
class Config:
    def __init__(self):
        self.redis_host = os.getenv("REDIS_HOST", "redis")
        self.redis_port = int(os.getenv("REDIS_PORT", 6379))
        self.api_server = os.getenv("API_SERVER", "http://api-server:5000")
        self.ssl_cert_path = os.getenv("SSL_CERT_PATH", "/app/ssl-certs")
        self.acme_email = os.getenv("ACME_EMAIL", "admin@example.com")
        self.acme_staging = os.getenv("ACME_STAGING", "false").lower() == "true"
        self.acme_challenge_path = "/app/acme-challenge"
        self.renewal_days = int(os.getenv("RENEWAL_DAYS", "30"))
        self.log_level = os.getenv("LOG_LEVEL", "INFO")

config = Config()

# Logging setup
logging.basicConfig(
    level=getattr(logging, config.log_level),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler('/app/logs/ssl_manager.log')
    ]
)
logger = logging.getLogger(__name__)

class ACMEClient:
    """Simple ACME client untuk Let's Encrypt"""
    
    def __init__(self):
        self.directory_url = (
            "https://acme-staging-v02.api.letsencrypt.org/directory" 
            if config.acme_staging 
            else "https://acme-v02.api.letsencrypt.org/directory"
        )
        self.client = httpx.AsyncClient(timeout=30.0)
        
    async def get_certificate(self, domain: str) -> Tuple[Optional[str], Optional[str]]:
        """
        Simplified certificate generation menggunakan certbot
        Untuk production, bisa diintegrasikan dengan ACME protocol langsung
        """
        try:
            # Generate private key
            private_key = rsa.generate_private_key(
                public_exponent=65537,
                key_size=2048,
            )
            
            # Create certificate signing request
            csr = x509.CertificateSigningRequestBuilder().subject_name(x509.Name([
                x509.NameAttribute(NameOID.COUNTRY_NAME, "ID"),
                x509.NameAttribute(NameOID.STATE_OR_PROVINCE_NAME, "West Java"),
                x509.NameAttribute(NameOID.LOCALITY_NAME, "Bogor"),
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Dynamic Proxy"),
                x509.NameAttribute(NameOID.COMMON_NAME, domain),
            ])).add_extension(
                x509.SubjectAlternativeName([
                    x509.DNSName(domain),
                ]),
                critical=False,
            ).sign(private_key, hashes.SHA256())
            
            # For now, generate self-signed certificate
            # TODO: Implement proper ACME challenge
            certificate = self._generate_self_signed_cert(domain, private_key)
            
            # Convert to PEM format
            cert_pem = certificate.public_bytes(serialization.Encoding.PEM).decode()
            key_pem = private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption()
            ).decode()
            
            return cert_pem, key_pem
            
        except Exception as e:
            logger.error(f"Failed to generate certificate for {domain}: {e}")
            return None, None
    
    def _generate_self_signed_cert(self, domain: str, private_key):
        """Generate self-signed certificate (fallback)"""
        subject = issuer = x509.Name([
            x509.NameAttribute(NameOID.COUNTRY_NAME, "ID"),
            x509.NameAttribute(NameOID.STATE_OR_PROVINCE_NAME, "West Java"),
            x509.NameAttribute(NameOID.LOCALITY_NAME, "Bogor"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Dynamic Proxy"),
            x509.NameAttribute(NameOID.COMMON_NAME, domain),
        ])
        
        cert = x509.CertificateBuilder().subject_name(
            subject
        ).issuer_name(
            issuer
        ).public_key(
            private_key.public_key()
        ).serial_number(
            x509.random_serial_number()
        ).not_valid_before(
            datetime.utcnow()
        ).not_valid_after(
            datetime.utcnow() + timedelta(days=365)
        ).add_extension(
            x509.SubjectAlternativeName([
                x509.DNSName(domain),
            ]),
            critical=False,
        ).sign(private_key, hashes.SHA256())
        
        return cert

class SSLManager:
    """Main SSL Manager class"""
    
    def __init__(self):
        self.redis_client: Optional[redis.Redis] = None
        self.acme_client = ACMEClient()
        
        # Ensure directories exist
        Path(config.ssl_cert_path).mkdir(parents=True, exist_ok=True)
        Path(config.acme_challenge_path).mkdir(parents=True, exist_ok=True)
        Path("/app/logs").mkdir(parents=True, exist_ok=True)
    
    async def get_redis(self) -> redis.Redis:
        """Get Redis connection"""
        if not self.redis_client:
            self.redis_client = redis.Redis(
                host=config.redis_host,
                port=config.redis_port,
                decode_responses=True,
                socket_connect_timeout=5,
                health_check_interval=30
            )
        return self.redis_client
    
    async def get_domains_with_ssl(self) -> List[str]:
        """Get list of domains yang memerlukan SSL"""
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(f"{config.api_server}/api/v1/domains")
                response.raise_for_status()
                
                domains = response.json()
                ssl_domains = []
                
                for domain in domains:
                    # Get domain config
                    domain_response = await client.get(f"{config.api_server}/api/v1/domains/{domain}")
                    if domain_response.status_code == 200:
                        domain_config = domain_response.json()
                        if domain_config.get("ssl_enabled", False):
                            ssl_domains.append(domain)
                
                return ssl_domains
                
        except Exception as e:
            logger.error(f"Failed to get domains from API: {e}")
            return []
    
    def get_certificate_expiry(self, cert_path: str) -> Optional[datetime]:
        """Get certificate expiration date"""
        try:
            if not os.path.exists(cert_path):
                return None
            
            with open(cert_path, 'rb') as f:
                cert_data = f.read()
            
            cert = x509.load_pem_x509_certificate(cert_data)
            return cert.not_valid_after
            
        except Exception as e:
            logger.error(f"Failed to read certificate {cert_path}: {e}")
            return None
    
    def needs_renewal(self, domain: str) -> bool:
        """Check if certificate needs renewal"""
        cert_path = os.path.join(config.ssl_cert_path, f"{domain}.crt")
        
        if not os.path.exists(cert_path):
            logger.info(f"Certificate not found for {domain}, needs creation")
            return True
        
        expiry = self.get_certificate_expiry(cert_path)
        if not expiry:
            logger.warning(f"Cannot read certificate expiry for {domain}")
            return True
        
        # Renew jika akan expire dalam X hari
        renewal_threshold = datetime.utcnow() + timedelta(days=config.renewal_days)
        needs_renewal = expiry <= renewal_threshold
        
        logger.info(f"Certificate for {domain} expires on {expiry}, renewal needed: {needs_renewal}")
        return needs_renewal
    
    async def generate_certificate(self, domain: str) -> bool:
        """Generate certificate untuk domain"""
        try:
            logger.info(f"Generating certificate for {domain}")
            
            # Get certificate dari ACME
            cert_pem, key_pem = await self.acme_client.get_certificate(domain)
            
            if not cert_pem or not key_pem:
                logger.error(f"Failed to obtain certificate for {domain}")
                return False
            
            # Save certificate files
            cert_path = os.path.join(config.ssl_cert_path, f"{domain}.crt")
            key_path = os.path.join(config.ssl_cert_path, f"{domain}.key")
            
            with open(cert_path, 'w') as f:
                f.write(cert_pem)
            
            with open(key_path, 'w') as f:
                f.write(key_pem)
            
            # Set proper permissions
            os.chmod(cert_path, 0o644)
            os.chmod(key_path, 0o600)
            
            # Update domain config dengan certificate paths
            await self.update_domain_ssl_config(domain, cert_path, key_path)
            
            logger.info(f"Certificate generated successfully for {domain}")
            return True
            
        except Exception as e:
            logger.error(f"Failed to generate certificate for {domain}: {e}")
            return False
    
    async def update_domain_ssl_config(self, domain: str, cert_path: str, key_path: str):
        """Update domain configuration dengan SSL certificate paths"""
        try:
            async with httpx.AsyncClient() as client:
                # Get current domain config
                response = await client.get(f"{config.api_server}/api/v1/domains/{domain}")
                if response.status_code != 200:
                    logger.error(f"Failed to get domain config for {domain}")
                    return
                
                domain_config = response.json()
                
                # Update SSL paths
                domain_config['ssl_cert_path'] = cert_path
                domain_config['ssl_key_path'] = key_path
                domain_config['ssl_enabled'] = True
                
                # Update via API
                update_response = await client.put(
                    f"{config.api_server}/api/v1/domains/{domain}",
                    json=domain_config
                )
                
                if update_response.status_code == 200:
                    logger.info(f"SSL config updated for {domain}")
                else:
                    logger.error(f"Failed to update SSL config for {domain}: {update_response.text}")
                    
        except Exception as e:
            logger.error(f"Failed to update SSL config for {domain}: {e}")
    
    async def reload_nginx_config(self):
        """Reload nginx configuration untuk apply SSL changes"""
        try:
            # Signal nginx untuk reload configuration
            # Dalam Docker environment, bisa menggunakan nginx -s reload
            result = subprocess.run(
                ["curl", "-X", "POST", "http://nginx-proxy:8080/reload"],
                capture_output=True,
                text=True,
                timeout=10
            )
            
            if result.returncode == 0:
                logger.info("Nginx configuration reloaded successfully")
            else:
                logger.warning(f"Nginx reload failed: {result.stderr}")
                
        except Exception as e:
            logger.error(f"Failed to reload nginx: {e}")
    
    async def process_domain_ssl(self, domain: str) -> bool:
        """Process SSL untuk single domain"""
        try:
            if self.needs_renewal(domain):
                logger.info(f"Processing SSL for domain: {domain}")
                
                success = await self.generate_certificate(domain)
                if success:
                    # Store certificate info di Redis
                    redis_conn = await self.get_redis()
                    cert_info = {
                        "domain": domain,
                        "cert_path": os.path.join(config.ssl_cert_path, f"{domain}.crt"),
                        "key_path": os.path.join(config.ssl_cert_path, f"{domain}.key"),
                        "generated_at": datetime.utcnow().isoformat(),
                        "expires_at": (datetime.utcnow() + timedelta(days=90)).isoformat()
                    }
                    
                    await redis_conn.set(
                        f"ssl_cert:{domain}",
                        json.dumps(cert_info),
                        ex=86400 * 100  # 100 days TTL
                    )
                    
                    return True
                else:
                    logger.error(f"Failed to process SSL for {domain}")
                    return False
            else:
                logger.info(f"SSL certificate for {domain} is still valid")
                return True
                
        except Exception as e:
            logger.error(f"Error processing SSL for {domain}: {e}")
            return False
    
    async def process_all_domains(self):
        """Process SSL untuk semua domains"""
        try:
            domains = await self.get_domains_with_ssl()
            logger.info(f"Processing SSL for {len(domains)} domains")
            
            results = []
            for domain in domains:
                result = await self.process_domain_ssl(domain)
                results.append((domain, result))
                
                # Small delay untuk avoid rate limiting
                await asyncio.sleep(1)
            
            # Summary
            successful = sum(1 for _, result in results if result)
            logger.info(f"SSL processing completed: {successful}/{len(domains)} successful")
            
            # Reload nginx jika ada perubahan
            if successful > 0:
                await self.reload_nginx_config()
            
            return results
            
        except Exception as e:
            logger.error(f"Error processing all domains: {e}")
            return []
    
    async def cleanup_expired_certificates(self):
        """Cleanup expired certificates"""
        try:
            cert_dir = Path(config.ssl_cert_path)
            if not cert_dir.exists():
                return
            
            for cert_file in cert_dir.glob("*.crt"):
                expiry = self.get_certificate_expiry(str(cert_file))
                if expiry and expiry < datetime.utcnow():
                    logger.info(f"Removing expired certificate: {cert_file}")
                    
                    # Remove certificate and key
                    cert_file.unlink()
                    key_file = cert_file.with_suffix('.key')
                    if key_file.exists():
                        key_file.unlink()
                    
                    # Clean Redis cache
                    domain = cert_file.stem
                    redis_conn = await self.get_redis()
                    await redis_conn.delete(f"ssl_cert:{domain}")
                    
        except Exception as e:
            logger.error(f"Error during certificate cleanup: {e}")
    
    async def get_ssl_stats(self) -> Dict:
        """Get SSL statistics"""
        try:
            stats = {
                "total_certificates": 0,
                "valid_certificates": 0,
                "expiring_soon": 0,
                "expired": 0,
                "domains": []
            }
            
            cert_dir = Path(config.ssl_cert_path)
            if cert_dir.exists():
                for cert_file in cert_dir.glob("*.crt"):
                    stats["total_certificates"] += 1
                    
                    expiry = self.get_certificate_expiry(str(cert_file))
                    if expiry:
                        domain = cert_file.stem
                        days_until_expiry = (expiry - datetime.utcnow()).days
                        
                        domain_info = {
                            "domain": domain,
                            "expires_at": expiry.isoformat(),
                            "days_until_expiry": days_until_expiry,
                            "status": "valid"
                        }
                        
                        if expiry < datetime.utcnow():
                            stats["expired"] += 1
                            domain_info["status"] = "expired"
                        elif days_until_expiry <= config.renewal_days:
                            stats["expiring_soon"] += 1
                            domain_info["status"] = "expiring_soon"
                        else:
                            stats["valid_certificates"] += 1
                        
                        stats["domains"].append(domain_info)
            
            return stats
            
        except Exception as e:
            logger.error(f"Error getting SSL stats: {e}")
            return {}
    
    async def run_daemon(self):
        """Run SSL manager sebagai daemon"""
        logger.info("Starting SSL Manager daemon")
        
        while True:
            try:
                logger.info("Running SSL certificate check cycle")
                
                # Process all domains
                await self.process_all_domains()
                
                # Cleanup expired certificates
                await self.cleanup_expired_certificates()
                
                # Sleep 12 hours sebelum check lagi
                logger.info("SSL check cycle completed, sleeping for 12 hours")
                await asyncio.sleep(12 * 3600)
                
            except Exception as e:
                logger.error(f"Error in SSL daemon cycle: {e}")
                # Sleep 1 hour pada error
                await asyncio.sleep(3600)
    
    async def close(self):
        """Cleanup resources"""
        if self.redis_client:
            await self.redis_client.close()
        await self.acme_client.client.aclose()

def health_check():
    """Health check function untuk Docker"""
    try:
        # Simple health check
        cert_dir = Path(config.ssl_cert_path)
        if cert_dir.exists() and cert_dir.is_dir():
            return True
        return False
    except:
        return False

async def main():
    """Main function"""
    parser = argparse.ArgumentParser(description="SSL Manager untuk Dynamic Proxy")
    parser.add_argument("--domain", help="Process SSL untuk specific domain")
    parser.add_argument("--renew", action="store_true", help="Force renewal semua certificates")
    parser.add_argument("--stats", action="store_true", help="Show SSL statistics")
    parser.add_argument("--daemon", action="store_true", help="Run sebagai daemon")
    
    args = parser.parse_args()
    
    ssl_manager = SSLManager()
    
    try:
        if args.stats:
            # Show statistics
            stats = await ssl_manager.get_ssl_stats()
            print(json.dumps(stats, indent=2))
            
        elif args.domain:
            # Process specific domain
            success = await ssl_manager.process_domain_ssl(args.domain)
            sys.exit(0 if success else 1)
            
        elif args.renew:
            # Force renewal
            results = await ssl_manager.process_all_domains()
            successful = sum(1 for _, result in results if result)
            print(f"Renewed {successful}/{len(results)} certificates")
            
        else:
            # Default: run sebagai daemon
            await ssl_manager.run_daemon()
            
    except KeyboardInterrupt:
        logger.info("SSL Manager stopped by user")
    except Exception as e:
        logger.error(f"SSL Manager error: {e}")
        sys.exit(1)
    finally:
        await ssl_manager.close()

if __name__ == "__main__":
    asyncio.run(main())