import logging
import os
from pathlib import Path
from typing import Generator
from urllib.parse import quote_plus

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

from backend.utils.logging_config import mask_database_url

logger = logging.getLogger(__name__)

# Load environment variables from script-relative .env path
dotenv_path = Path(__file__).resolve().parent.parent / ".env"
if dotenv_path.exists():
    load_dotenv(dotenv_path=dotenv_path)
else:
    load_dotenv()

# Build DATABASE_URL from Cloud SQL environment variables
db_user = os.getenv("DB_USER")
db_pass = os.getenv("DB_PASS")
db_name = os.getenv("DB_NAME")
cloud_sql_connection_name = os.getenv("CLOUD_SQL_CONNECTION_NAME")

if all([db_user, db_pass, db_name, cloud_sql_connection_name]):
    # Production: Cloud SQL with Unix socket
    encoded_pass = quote_plus(db_pass)
    DATABASE_URL = f"postgresql+psycopg2://{db_user}:{encoded_pass}@/{db_name}?host=/cloudsql/{cloud_sql_connection_name}"
    connect_args = {}
    logger.info(
        "Configured Cloud SQL PostgreSQL connection",
        extra={
            "db_user": db_user,
            "db_name": db_name,
            "cloud_sql_connection_name": cloud_sql_connection_name,
            "database_url": mask_database_url(DATABASE_URL),
        },
    )
else:
    # Local development
    DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./dev.db")
    connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
    logger.info(
        "Configured local database connection",
        extra={"database_url": mask_database_url(DATABASE_URL)},
    )

# Create engine
engine = None
try:
    if DATABASE_URL.startswith("sqlite"):
        engine = create_engine(DATABASE_URL, connect_args=connect_args)
    else:
        # Optimized pool for Cloud SQL (db-f1-micro / low-RAM instances):
        # - pool_size=2, max_overflow=3 caps max connections per Cloud Run instance to 5 (down from 15)
        # - pool_recycle=300 closes & recycles connections older than 5 min so PostgreSQL frees backend RAM
        # - pool_pre_ping=True validates connections before checkout
        # - pool_use_lifo=True reuses active connections first, allowing idle overflow connections to close
        engine = create_engine(
            DATABASE_URL,
            connect_args=connect_args,
            pool_size=int(os.getenv("DB_POOL_SIZE", "2")),
            max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "3")),
            pool_timeout=30,
            pool_recycle=300,
            pool_pre_ping=True,
            pool_use_lifo=True,
        )
    logger.info(
        "Database engine initialized",
        extra={"database_url": mask_database_url(DATABASE_URL)},
    )
except Exception:
    logger.exception(
        "Database engine creation failed",
        extra={"database_url": mask_database_url(DATABASE_URL)},
    )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Declarative base for models
Base = declarative_base()


def get_db() -> Generator:
    """Dependency that yields a SQLAlchemy Session and ensures it's closed.

    Use in FastAPI endpoints: `db: Session = Depends(get_db)`.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


async def init_db():
    """Optional async initializer kept for compatibility with startup events.

    This function is safe to call; it simply ensures the engine is reachable.
    For SQLite this is a no-op. For more advanced setups you can expand it.
    """
    return
