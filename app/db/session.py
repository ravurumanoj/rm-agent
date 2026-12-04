from urllib.parse import quote_plus
from collections.abc import Generator
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, declarative_base, sessionmaker

from app.config import settings
from app.utils.logger import logger

Base = declarative_base()


def _connection_string() -> str:
    password = quote_plus(settings.POSTGRES_PASSWORD)
    return (
        f"postgresql+psycopg://{settings.POSTGRES_USER}:{password}"
        f"@{settings.POSTGRES_HOST}:{settings.POSTGRES_PORT}/{settings.POSTGRES_DATABASE}"
    )


engine = (
    create_engine(
        _connection_string(),
        pool_pre_ping=True,
        echo=settings.DB_ECHO,
        connect_args={"connect_timeout": settings.DB_CONNECT_TIMEOUT_SECONDS},
    )
    if settings.POSTGRES_ENABLED
    else None
)
SessionLocal = (
    sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False) if engine is not None else None
)


@contextmanager
def session_scope() -> Generator[Session]:
    """Provide a transaction scope that always closes the session."""
    if SessionLocal is None:
        raise RuntimeError("Postgres is disabled (POSTGRES_ENABLED=false).")

    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Generator[Session | None]:
    """FastAPI dependency that yields one DB session per request."""
    if SessionLocal is None:
        yield None
        return

    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def ensure_database_exists(
    url: str,
    *,
    maintenance_database: str = "postgres",
    connect_timeout: int = 5,
) -> bool:
    """Create the database named in `url` if the server does not have it yet. True if this call created it.

    `CREATE DATABASE` can run neither from inside the database being created nor inside a transaction, so this
    opens a short-lived AUTOCOMMIT connection to `maintenance_database` — the one database every Postgres server
    is installed with. It takes a plain connection URL and reads no settings, so it is importable as-is anywhere.

    Safe to call from several instances at once: losing the race to create it ends the same way as finding it
    already there. Any other failure (no CREATEDB privilege, server unreachable) is raised to the caller.
    """
    target = make_url(url)
    if not target.database:
        raise ValueError("Connection URL has no database name")

    admin_engine = create_engine(
        target.set(database=maintenance_database),
        isolation_level="AUTOCOMMIT",
        connect_args={"connect_timeout": connect_timeout},
    )
    exists = text("SELECT 1 FROM pg_database WHERE datname = :name")
    try:
        with admin_engine.connect() as conn:
            if conn.execute(exists, {"name": target.database}).scalar():
                return False
            try:
                # A database name is an identifier, so it cannot be a bind parameter — quote it instead.
                name = admin_engine.dialect.identifier_preparer.quote(target.database)
                conn.execute(text(f"CREATE DATABASE {name}"))
                return True
            except Exception:
                # Another instance may have created it a moment ago; only a still-missing database is an error.
                if conn.execute(exists, {"name": target.database}).scalar():
                    return False
                raise
    finally:
        admin_engine.dispose()


def init_db() -> None:
    """Create the database and any missing tables. Called once on app startup."""
    if engine is None:
        logger.debug("[DB] init_skipped reason=POSTGRES_ENABLED=false")
        return

    # Never the connection string: it carries the password. Host, port, database and user are what identifies
    # which server a deployment actually talks to, which is the usual thing to get wrong.
    logger.info(
        "[DB] init_started host=%s port=%s database=%s user=%s connect_timeout_s=%s echo=%s",
        settings.POSTGRES_HOST, settings.POSTGRES_PORT, settings.POSTGRES_DATABASE, settings.POSTGRES_USER,
        settings.DB_CONNECT_TIMEOUT_SECONDS, settings.DB_ECHO,
    )

    if not ping_db():
        # Unreachable most often means the database was never created, so try that before giving up on it.
        try:
            if ensure_database_exists(_connection_string(), connect_timeout=settings.DB_CONNECT_TIMEOUT_SECONDS):
                logger.info("[DB] database_created name=%s", settings.POSTGRES_DATABASE)
        except Exception as exc:
            # Not raised here: create_all below fails with the underlying error, which startup already handles.
            logger.warning("[DB] database_create_failed name=%s error=%s", settings.POSTGRES_DATABASE, exc)

    from app.db import models  # noqa: F401  (ensure models are registered)

    Base.metadata.create_all(bind=engine)
    logger.info("[DB] tables_ready tables=%s", sorted(Base.metadata.tables))


def ping_db() -> bool:
    """Cheap connectivity check used by the /health endpoint."""
    if engine is None:
        return False

    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        # The caller only ever sees True/False, so without this line a database the app cannot reach shows up as
        # "degraded" with nothing anywhere saying why. DEBUG, not WARNING: /health calls this on every probe, and
        # startup calls it on a database it may be about to create, where a failure is expected.
        logger.debug(
            "[DB] ping_failed host=%s database=%s error=%s: %s",
            settings.POSTGRES_HOST, settings.POSTGRES_DATABASE, type(exc).__name__, exc,
        )
        return False
