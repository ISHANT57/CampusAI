from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

from app.core.config import settings

# pool_pre_ping (P1-17): Neon suspends idle compute and drops its connections;
# without a ping on checkout, the first query after a quiet spell fails on a
# dead pooled connection instead of transparently reconnecting.
engine = create_engine(
    settings.database_url, pool_pre_ping=True,
    pool_size=settings.db_pool_size, max_overflow=settings.db_max_overflow,
    pool_timeout=settings.db_pool_timeout,
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
