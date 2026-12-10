from logging.config import fileConfig

from sqlalchemy import engine_from_config
from sqlalchemy import pool

from alembic import context

# Import custom settings and models
from app.infrastructure.settings import get_settings
from app.db.postgres.models import Base

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Override sqlalchemy.url with our settings
settings = get_settings()
config.set_main_option("sqlalchemy.url", settings.sync_database_url)

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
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
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection, target_metadata=target_metadata
        )

        with context.begin_transaction():
            context.run_migrations()

        # Senha do papel da aplicação (CREDLY_APP_DATABASE_URL), depois que as migrações criaram o
        # papel e as grants. Só roda com a credencial do dono; sem a variável, não faz nada.
        if settings.uses_app_database_role:
            from app.db.app_role import provision_app_role

            provision_app_role(connection, settings.app_database_url.get_secret_value())
            connection.commit()

        # Chave do contexto RLS (derivada de JWT_SECRET_KEY): regravada a cada execução, para que a
        # rotação do segredo chegue ao banco sem nova revisão. Sem o schema do RLS (banco antes da
        # revisão v3c7e1a9d5b2, ou depois do downgrade dela) não faz nada.
        from app.db.rls_context import provision_rls_key

        if provision_rls_key(connection, settings):
            connection.commit()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
