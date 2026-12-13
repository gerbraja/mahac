from __future__ import with_statement
import os
import sys
from pathlib import Path
from logging.config import fileConfig

# Ensure repository root is importable regardless of working directory
REPO_ROOT = str(Path(__file__).resolve().parents[1])
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from sqlalchemy import engine_from_config, pool, text as sa_text
from alembic import context

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
fileConfig(config.config_file_name)

# Prefer DATABASE_URL from env, otherwise fall back to a config value
DATABASE_URL = os.getenv('DATABASE_URL') or config.get_main_option('sqlalchemy.url')
if DATABASE_URL:
    config.set_main_option('sqlalchemy.url', DATABASE_URL)

# Import the project's MetaData (target_metadata) for 'autogenerate'.
# Try multiple likely import locations to be robust in this workspace.
target_metadata = None
try:
    # Preferred: backend.database.connection exports Base
    from backend.database.connection import Base
    target_metadata = Base.metadata
except Exception:
    try:
        # Fallback to backend.main which may import Base
        from backend.main import Base as MainBase
        target_metadata = MainBase.metadata
    except Exception:
        # Final fallback: attempt to import models package and reflect at runtime
        try:
            # some projects expose Base at backend.database.__init__
            from backend.database import Base as DBBase
            target_metadata = DBBase.metadata
        except Exception:
            target_metadata = None


def run_migrations_offline():
    url = config.get_main_option("sqlalchemy.url")
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True)

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    connectable = engine_from_config(
        config.get_section(config.config_ini_section),
        prefix='sqlalchemy.',
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        # Ensure alembic_version supports revision IDs longer than 32 chars (e.g. 0011_auth_sessions_and_token_version)
        with connection.begin():
            connection.execute(
                sa_text(
                    "CREATE TABLE IF NOT EXISTS alembic_version ("
                    "version_num VARCHAR(64) NOT NULL, "
                    "CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"
                )
            )
            if connection.dialect.name == "postgresql":
                connection.execute(
                    sa_text(
                        "ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(64)"
                    )
                )

        context.configure(connection=connection, target_metadata=target_metadata)

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
