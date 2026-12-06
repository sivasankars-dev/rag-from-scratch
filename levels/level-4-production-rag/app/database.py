from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from contextlib import contextmanager
from sqlalchemy import text
from app.config import load_database_url, load_database_settings

def create_db_engine(database_url: str):
    settings = load_database_settings()
    return create_engine(
        database_url,
        pool_pre_ping=True,
        hide_parameters=True,
        pool_size=settings.pool_size,
        max_overflow=settings.max_overflow,
        pool_timeout=settings.pool_timeout_seconds,
        connect_args={"connect_timeout": settings.connect_timeout_seconds},
    )

def create_session_factory(engine):
    return sessionmaker(
        bind=engine,
        expire_on_commit=False,
    )

@contextmanager
def create_database_resources():
    engine = create_db_engine(load_database_url())

    try:
        # Engine creation alone does not verify connectivity.
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))

        session_factory = create_session_factory(engine)

        yield engine, session_factory
    finally:
        engine.dispose()

def create_claim_session_factory(engine):
    """Dedicated claim sessions; override server defaults without changing other users.

    The option engine shares the parent's pool. Disposing the parent engine is
    sufficient; transaction isolation is reset when connections return to it.
    """
    return sessionmaker(
        bind=engine.execution_options(isolation_level="READ COMMITTED"),
        expire_on_commit=False,
    )
