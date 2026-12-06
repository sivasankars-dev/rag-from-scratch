import os
import math
from dataclasses import dataclass
from dotenv import load_dotenv
from pathlib import Path
from sqlalchemy.engine import make_url
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
load_dotenv(dotenv_path=ENV_FILE)

DEFAULT_UPLOAD_MAX_CONCURRENCY = 4
DEFAULT_UPLOAD_BODY_IDLE_TIMEOUT_SECONDS = 30.0
DEFAULT_UPLOAD_BODY_TOTAL_TIMEOUT_SECONDS = 300.0


def _load_positive_seconds(name: str, default: float) -> float:
    try:
        seconds = float(os.getenv(name, str(default)).strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a finite positive number") from exc
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return seconds


def load_upload_max_concurrency() -> int:
    raw = os.getenv("UPLOAD_MAX_CONCURRENCY", str(DEFAULT_UPLOAD_MAX_CONCURRENCY)).strip()
    try:
        limit = int(raw)
    except ValueError as exc:
        raise ValueError("UPLOAD_MAX_CONCURRENCY must be a positive integer") from exc
    if limit < 1:
        raise ValueError("UPLOAD_MAX_CONCURRENCY must be a positive integer")
    return limit


@dataclass(frozen=True)
class DatabaseSettings:
    pool_size: int
    max_overflow: int
    pool_timeout_seconds: float
    connect_timeout_seconds: int


def load_database_settings() -> DatabaseSettings:
    def integer(name, default, minimum):
        try:
            value = int(os.getenv(name, str(default)).strip())
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer >= {minimum}") from exc
        if value < minimum:
            raise ValueError(f"{name} must be an integer >= {minimum}")
        return value

    return DatabaseSettings(
        pool_size=integer("DB_POOL_SIZE", 5, 1),
        max_overflow=integer("DB_MAX_OVERFLOW", 1, 0),
        pool_timeout_seconds=_load_positive_seconds("DB_POOL_TIMEOUT_SECONDS", 2),
        connect_timeout_seconds=integer("DB_CONNECT_TIMEOUT_SECONDS", 3, 2),
    )


@dataclass(frozen=True)
class Settings:
    embedding_model: str
    jwt_public_key: bytes
    jwt_issuer: str
    jwt_audience: str
    upload_max_concurrency: int = DEFAULT_UPLOAD_MAX_CONCURRENCY
    upload_body_idle_timeout_seconds: float = DEFAULT_UPLOAD_BODY_IDLE_TIMEOUT_SECONDS
    upload_body_total_timeout_seconds: float = DEFAULT_UPLOAD_BODY_TOTAL_TIMEOUT_SECONDS


def load_settings() -> Settings:
    upload_max_concurrency = load_upload_max_concurrency()
    upload_body_idle_timeout_seconds = _load_positive_seconds(
        "UPLOAD_BODY_IDLE_TIMEOUT_SECONDS", DEFAULT_UPLOAD_BODY_IDLE_TIMEOUT_SECONDS,
    )
    upload_body_total_timeout_seconds = _load_positive_seconds(
        "UPLOAD_BODY_TOTAL_TIMEOUT_SECONDS", DEFAULT_UPLOAD_BODY_TOTAL_TIMEOUT_SECONDS,
    )
    model = os.getenv(
        "EMBEDDING_MODEL",
        "all-MiniLM-L6-v2",
    ).strip()

    if not model:
        raise ValueError("EMBEDDING_MODEL must not be empty")

    public_key_path = os.getenv("JWT_PUBLIC_KEY_PATH", "").strip()
    issuer = os.getenv("JWT_ISSUER", "").strip()
    audience = os.getenv("JWT_AUDIENCE", "").strip()

    if not public_key_path:
        raise ValueError("JWT_PUBLIC_KEY_PATH is required")

    if not issuer:
        raise ValueError("JWT_ISSUER is required")

    if not audience:
        raise ValueError("JWT_AUDIENCE is required")

    key_path = Path(public_key_path).expanduser()
    if not key_path.is_absolute():
        key_path = ENV_FILE.parent / key_path
    if not key_path.is_file():
        raise ValueError("JWT public key file does not exist")

    public_key = key_path.read_bytes()

    try:
        parsed_key = load_pem_public_key(public_key)
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid JWT public key") from exc

    if not isinstance(parsed_key, RSAPublicKey):
        raise ValueError("JWT public key must be RSA")

    return Settings(
        embedding_model=model,
        jwt_public_key=public_key,
        jwt_issuer=issuer,
        jwt_audience=audience,
        upload_max_concurrency=upload_max_concurrency,
        upload_body_idle_timeout_seconds=upload_body_idle_timeout_seconds,
        upload_body_total_timeout_seconds=upload_body_total_timeout_seconds,
    )

    return Settings(embedding_model=model)

def load_database_url() -> str:
    database_url = os.getenv("DATABASE_URL", "").strip()

    if not database_url:
        raise ValueError("DATABASE_URL must not be empty")

    return database_url

def load_test_database_url() -> str:
    database_url = load_database_url()
    test_database_url = os.getenv("TEST_DATABASE_URL")

    if not test_database_url:
        raise RuntimeError("TEST_DATABASE_URL is required")

    development = make_url(database_url)
    testing = make_url(test_database_url)

    if development == testing:
        raise RuntimeError(
            "TEST_DATABASE_URL must differ from DATABASE_URL"
        )

    if not testing.database or not testing.database.endswith("_test"):
        raise RuntimeError(
            "Test database name must end with '_test'"
        )

    return test_database_url
