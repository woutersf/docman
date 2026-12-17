"""Process level configuration from environment variables.

Everything the user edits at runtime (SMB, AI, prompts) lives in the database,
see settings_store.py. Only infrastructure and secrets bootstrap live here.
"""
import os
from pathlib import Path


class Env:
    database_url = os.environ.get(
        "DATABASE_URL", "postgresql+psycopg://docman:docman@db:5432/docman"
    )
    meili_url = os.environ.get("MEILI_URL", "http://search:7700")
    meili_key = os.environ.get("MEILI_MASTER_KEY", "")
    secret_key = os.environ.get("SECRET_KEY", "")
    admin_password = os.environ.get("ADMIN_PASSWORD", "")
    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    workers = int(os.environ.get("WORKERS", "2"))

    @property
    def thumbs(self) -> Path:
        return self.data_dir / "thumbs"

    @property
    def previews(self) -> Path:
        return self.data_dir / "previews"

    @property
    def uploads(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def tmp(self) -> Path:
        return self.data_dir / "tmp"

    def ensure_dirs(self) -> None:
        for p in (self.thumbs, self.previews, self.uploads, self.tmp):
            p.mkdir(parents=True, exist_ok=True)


env = Env()
