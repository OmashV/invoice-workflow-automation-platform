from alembic import context
from sqlalchemy.engine import Connection

from app.db import get_engine
from app.models import Base


def run_offline() -> None:
    context.configure(
        url=get_engine().url,
        target_metadata=Base.metadata,
        literal_binds=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def migrate(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=Base.metadata, compare_server_default=True)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_offline()
elif (connection := context.config.attributes.get("connection")) is not None:
    migrate(connection)
else:
    with get_engine().connect() as connection:
        migrate(connection)
