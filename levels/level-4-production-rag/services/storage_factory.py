import os
import math
from dataclasses import dataclass

import boto3
from botocore.config import Config

from services.minio_storage import MinIOStorage


@dataclass(frozen=True)
class StorageSettings:
    endpoint: str
    access_key: str
    secret_key: str
    bucket: str
    region: str
    connect_timeout_seconds: float = 3.0
    read_timeout_seconds: float = 30.0
    total_max_attempts: int = 1

    def __post_init__(self):
        for name, value in (
            ("MINIO_CONNECT_TIMEOUT_SECONDS", self.connect_timeout_seconds),
            ("MINIO_READ_TIMEOUT_SECONDS", self.read_timeout_seconds),
        ):
            if (type(value) not in (int, float)
                    or not math.isfinite(value) or value <= 0):
                raise ValueError(f"{name} must be a finite positive number")
        if type(self.total_max_attempts) is not int or self.total_max_attempts < 1:
            raise ValueError("MINIO_TOTAL_MAX_ATTEMPTS must be a positive integer")


def _load_number(name, default, convert):
    try:
        return convert(os.getenv(name, str(default)).strip())
    except ValueError as exc:
        raise ValueError(f"Invalid numeric storage setting '{name}'") from exc


def load_storage_settings() -> StorageSettings:
    values = {
        "endpoint": os.getenv("MINIO_ENDPOINT", "").strip(),
        "access_key": os.getenv("MINIO_ACCESS_KEY", "").strip(),
        "secret_key": os.getenv("MINIO_SECRET_KEY", "").strip(),
        "bucket": os.getenv("MINIO_BUCKET", "").strip(),
        "region": os.getenv("MINIO_REGION", "").strip(),
    }

    for name, value in values.items():
        if not value:
            raise ValueError(f"Storage setting '{name}' is required")

    return StorageSettings(
        **values,
        connect_timeout_seconds=_load_number("MINIO_CONNECT_TIMEOUT_SECONDS", 3, float),
        read_timeout_seconds=_load_number("MINIO_READ_TIMEOUT_SECONDS", 30, float),
        total_max_attempts=_load_number("MINIO_TOTAL_MAX_ATTEMPTS", 1, int),
    )


def create_document_storage(
    settings: StorageSettings,
) -> MinIOStorage:
    client = boto3.client(
        "s3",
        endpoint_url=settings.endpoint,
        aws_access_key_id=settings.access_key,
        aws_secret_access_key=settings.secret_key,
        region_name=settings.region,
        config=Config(
            connect_timeout=settings.connect_timeout_seconds,
            read_timeout=settings.read_timeout_seconds,
            retries={"mode": "standard", "total_max_attempts": settings.total_max_attempts},
        ),
    )

    return MinIOStorage(
        client=client,
        bucket=settings.bucket,
    )
