"""Alembic environment. The connection comes from `fleet.storage.migrate`."""

from alembic import context

from fleet.storage import Base

context.configure(connection=context.config.attributes["connection"], target_metadata=Base.metadata)
with context.begin_transaction():
    context.run_migrations()
