from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.core.database import Base, settings
from app.models import User  # noqa: F401 - register model metadata

from app.models.refresh_token import RefreshToken
from app.models.support_ticket import SupportTicket  # noqa: F401 - register model metadata
from app.models.call import Call  # noqa: F401 - register model metadata
from app.models.call_history import CallHistory  # noqa: F401 - register model metadata
from app.models.admin_user import AdminUser  # noqa: F401 - register model metadata
from app.models.admin_auth import AdminRefreshToken  # noqa: F401 - register model metadata
from app.models.admin_audit_log import AdminAuditLog  # noqa: F401 - register model metadata

config = context.config
config.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))


if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
