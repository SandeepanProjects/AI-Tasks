"""Lazy AWS client factory with bounded SDK retries and connection pooling."""
from functools import lru_cache
from app.config import settings

@lru_cache(maxsize=8)
def client(service_name: str):
    try:
        import boto3
        from botocore.config import Config
    except ImportError as exc:
        raise RuntimeError("AWS integrations require: pip install -e '.[aws]'") from exc
    config = Config(
        retries={"mode": "adaptive", "max_attempts": 8},
        connect_timeout=5,
        read_timeout=60,
        max_pool_connections=32,
        user_agent_extra="financial-compliance-platform/3.4",
    )
    return boto3.client(service_name, region_name=settings.aws_region, config=config)
