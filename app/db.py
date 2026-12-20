from functools import lru_cache

from sqlalchemy import URL, Engine, create_engine, text

from app.config import Settings


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    settings = Settings()
    url = URL.create(
        drivername="postgresql+psycopg",
        host=settings.postgres_host,
        port=settings.postgres_port,
        database=settings.postgres_db,
        username=settings.postgres_user,
        password=settings.postgres_password.get_secret_value(),
    )
    engine = create_engine(
        url,
        connect_args={"connect_timeout": 3},
        pool_logging_name="invoice_readiness",
        pool_pre_ping=True,
        pool_timeout=3,
        hide_parameters=True,
    )
    # Pool cleanup can log raw driver errors. The readiness endpoint logs a safe event.
    engine.pool.logger.disabled = True
    return engine


def check_database() -> None:
    with get_engine().connect() as connection:
        connection.execute(text("SELECT 1"))
