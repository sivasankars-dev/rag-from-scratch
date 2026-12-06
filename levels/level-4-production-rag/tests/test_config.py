import pytest
from app.config import load_settings, load_database_settings

@pytest.fixture(autouse=True)
def jwt_test_settings(monkeypatch, tmp_path):
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        PublicFormat,
    )

    private_key = rsa.generate_private_key(
        public_exponent=65537,
        key_size=2048,
    )

    public_key = private_key.public_key().public_bytes(
        encoding=Encoding.PEM,
        format=PublicFormat.SubjectPublicKeyInfo,
    )

    key_file = tmp_path / "public.pem"
    key_file.write_bytes(public_key)

    monkeypatch.setenv("JWT_PUBLIC_KEY_PATH", str(key_file))
    monkeypatch.setenv("JWT_ISSUER", "https://auth.example.test")
    monkeypatch.setenv("JWT_AUDIENCE", "production-rag-api")

def test_uses_default_embedding_model(monkeypatch):
    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)

    settings = load_settings()

    assert settings.embedding_model == "all-MiniLM-L6-v2"


def test_relative_jwt_key_path_from_repository_root(monkeypatch, tmp_path):
    from pathlib import Path
    import app.config as config

    # Reuse the fixture's valid key in an isolated Level 4 directory stand-in.
    # Do not read or modify the real .env or depend on a developer's key file.
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setenv("JWT_PUBLIC_KEY_PATH", "public.pem")
    monkeypatch.chdir(Path(__file__).resolve().parents[3])

    settings = load_settings()

    assert settings.jwt_public_key == (tmp_path / "public.pem").read_bytes()

def test_with_invalid_embedding_model(monkeypatch):
    monkeypatch.setenv("EMBEDDING_MODEL", "example-model")

    settings = load_settings()

    assert settings.embedding_model == "example-model"

def test_rejects_blank_embedding_model(monkeypatch):
    monkeypatch.setenv("EMBEDDING_MODEL", "   ")

    with pytest.raises(
        ValueError,
        match="EMBEDDING_MODEL must not be empty",
    ):
        load_settings()

def test_rejects_missing_jwt_public_key(monkeypatch):
    monkeypatch.delenv("JWT_PUBLIC_KEY_PATH", raising=False)

    with pytest.raises(
        ValueError,
        match="JWT_PUBLIC_KEY_PATH is required",
    ):
        load_settings()


def test_database_connection_defaults(monkeypatch):
    for name in ("DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_POOL_TIMEOUT_SECONDS",
                 "DB_CONNECT_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    settings = load_database_settings()
    assert (settings.pool_size, settings.max_overflow) == (5, 1)
    assert settings.pool_timeout_seconds == 2
    assert settings.connect_timeout_seconds == 3


def test_database_connection_settings_reach_engine(monkeypatch):
    from unittest.mock import patch
    from app.database import create_db_engine
    for name, value in {"DB_POOL_SIZE": "4", "DB_MAX_OVERFLOW": "0",
                        "DB_POOL_TIMEOUT_SECONDS": "0.5",
                        "DB_CONNECT_TIMEOUT_SECONDS": "5"}.items():
        monkeypatch.setenv(name, value)
    with patch("app.database.create_engine") as create:
        engine = create_db_engine("postgresql+psycopg://localhost/test")
    assert engine is create.return_value
    create.assert_called_once_with(
        "postgresql+psycopg://localhost/test", pool_pre_ping=True,
        hide_parameters=True, pool_size=4, max_overflow=0, pool_timeout=0.5,
        connect_args={"connect_timeout": 5},
    )


@pytest.mark.parametrize("name,value", [
    ("DB_POOL_SIZE", "0"), ("DB_POOL_SIZE", "-1"), ("DB_POOL_SIZE", ""),
    ("DB_MAX_OVERFLOW", "-1"), ("DB_MAX_OVERFLOW", "1.5"),
    ("DB_POOL_TIMEOUT_SECONDS", "0"), ("DB_POOL_TIMEOUT_SECONDS", "nan"),
    ("DB_POOL_TIMEOUT_SECONDS", "inf"), ("DB_POOL_TIMEOUT_SECONDS", "bad"),
    ("DB_CONNECT_TIMEOUT_SECONDS", "0"), ("DB_CONNECT_TIMEOUT_SECONDS", "1"),
    ("DB_CONNECT_TIMEOUT_SECONDS", "2.5"),
])
def test_rejects_unbounded_or_invalid_database_settings(monkeypatch, name, value):
    for setting in ("DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_POOL_TIMEOUT_SECONDS",
                    "DB_CONNECT_TIMEOUT_SECONDS"):
        monkeypatch.delenv(setting, raising=False)
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        load_database_settings()
