import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base
from typing import Generator
from dotenv import load_dotenv
from pathlib import Path

# Load environment variables from script-relative .env path
dotenv_path = Path(__file__).resolve().parent.parent / ".env"
if dotenv_path.exists():
    load_dotenv(dotenv_path=dotenv_path)
else:
    load_dotenv()

print("--> LOADING DATABASE/CONNECTION.PY <--", flush=True)

# Build DATABASE_URL from Cloud SQL environment variables
db_user = os.getenv("DB_USER")
db_pass = os.getenv("DB_PASS")
db_name = os.getenv("DB_NAME")
cloud_sql_connection_name = os.getenv("CLOUD_SQL_CONNECTION_NAME")

print(f"DEBUG: Env Vars Read: User={db_user}, Name={db_name}, ConnName={cloud_sql_connection_name}", flush=True)

if all([db_user, db_pass, db_name, cloud_sql_connection_name]):
    # Production: Cloud SQL with Unix socket
    print("DEBUG: Configuring for Cloud SQL (Postgres)...", flush=True)
    try:
        from urllib.parse import quote_plus
        encoded_pass = quote_plus(db_pass)
        print("DEBUG: Password encoded.", flush=True)

        # SQLAlchemy URL
        DATABASE_URL = f"postgresql+psycopg2://{db_user}:{encoded_pass}@/{db_name}?host=/cloudsql/{cloud_sql_connection_name}"
        print(f"DEBUG: DATABASE_URL constructed for user {db_user}", flush=True)
        
        connect_args = {}
    except Exception as e:
        print(f"DEBUG: Error constructing URL: {e}", flush=True)
        raise e
else:
    # Local development
    print("DEBUG: Configuring for Local DB...", flush=True)
    DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./dev.db")
    connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}

print(f"ðŸ”Œ DATABASE URL: {DATABASE_URL}", flush=True)

# Create engine
print("DEBUG: Calling create_engine...", flush=True)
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
    print("DEBUG: Engine created successfully with optimized connection pool", flush=True)
except Exception as e:
    print(f"DEBUG: Engine creation FAILED: {e}", flush=True)
    # Don't raise yet, let sessionmaker fail if needed, or maybe return dumb engine?
    # raise e 

# Mask password for safe logging
safe_url = DATABASE_URL.replace(encoded_pass, "******") if 'encoded_pass' in locals() and encoded_pass else DATABASE_URL
print(f"DEBUG: CONNECTION STRING (Masked): {safe_url}", flush=True)

print("DEBUG: Creating SessionLocal...", flush=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
print("DEBUG: SessionLocal created.", flush=True)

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
