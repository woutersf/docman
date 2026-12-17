from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from .env import env
from .models import Base

engine = create_engine(env.database_url, pool_pre_ping=True, pool_size=10)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def init_db() -> None:
    Base.metadata.create_all(engine)
    # create_all never alters existing tables, so add columns introduced later by hand
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS finished_at timestamptz"))
        conn.execute(text("ALTER TABLE nodes ADD COLUMN IF NOT EXISTS sha256 varchar(64)"))
        conn.execute(text("ALTER TABLE uploads ADD COLUMN IF NOT EXISTS sha256 varchar(64)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_uploads_sha256 ON uploads (sha256)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_nodes_sha256 ON nodes (sha256)"))
