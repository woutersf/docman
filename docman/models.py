from __future__ import annotations

import datetime as dt
from typing import Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class Base(DeclarativeBase):
    pass


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class Node(Base):
    """A file or folder on the share. `path` is relative to the configured root, '' is the root."""

    __tablename__ = "nodes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    parent_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("nodes.id", ondelete="CASCADE"), index=True, nullable=True
    )
    path: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    is_dir: Mapped[bool] = mapped_column(Boolean, default=False)
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    mtime: Mapped[float] = mapped_column(default=0.0)
    ext: Mapped[str] = mapped_column(String(20), default="")
    kind: Mapped[str] = mapped_column(String(20), default="other")
    # pending | done | error | skipped
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    snippet: Mapped[str] = mapped_column(Text, default="")
    has_thumb: Mapped[bool] = mapped_column(Boolean, default=False)
    has_preview: Mapped[bool] = mapped_column(Boolean, default=False)
    text_len: Mapped[int] = mapped_column(Integer, default=0)
    # SHA-256 of the file bytes, the basis of exact duplicate detection
    sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    indexed_at: Mapped[Optional[dt.datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class DupKept(Base):
    """A duplicate group the user chose to keep as it is. Keyed by content hash."""

    __tablename__ = "dup_kept"
    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class DupMoved(Base):
    """A file docman moved into the quarantine folder. Only these are ever cleaned up, never anything else in it."""

    __tablename__ = "dup_moved"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    path: Mapped[str] = mapped_column(Text, unique=True)  # where it sits now, relative to the root
    orig_path: Mapped[str] = mapped_column(Text)
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    moved_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(30))  # scan | index | analyze_upload
    node_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    payload: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    # pending | running | done | failed
    status: Mapped[str] = mapped_column(String(20), default="pending")
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    started_at: Mapped[Optional[dt.datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[Optional[dt.datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    __table_args__ = (Index("ix_jobs_claim", "status", "priority", "id"),)


class Upload(Base):
    __tablename__ = "uploads"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch: Mapped[str] = mapped_column(String(32), index=True)
    filename: Mapped[str] = mapped_column(Text)
    local_path: Mapped[str] = mapped_column(Text)
    # analyzing | proposed | needs_create | filed | cancelled | error
    status: Mapped[str] = mapped_column(String(20), default="analyzing")
    text: Mapped[str] = mapped_column(Text, default="")
    folder: Mapped[str] = mapped_column(Text, default="")
    new_name: Mapped[str] = mapped_column(Text, default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    node_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class SyncPair(Base):
    """One Google Drive folder kept in two way sync with one NAS folder."""

    __tablename__ = "sync_pairs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    drive_folder_id: Mapped[str] = mapped_column(String(100))
    drive_folder_name: Mapped[str] = mapped_column(Text, default="")
    nas_path: Mapped[str] = mapped_column(Text)  # relative to the SMB root, for example Officieel/AE20
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str] = mapped_column(Text, default="")
    last_log: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class SyncItem(Base):
    """What both sides looked like at the last successful sync of one file or folder.

    The Drive id is the stable identity (it survives renames and moves), `path` is where the item sits
    on the NAS relative to the pair root. Comparing the current state with this record tells which side changed.
    """

    __tablename__ = "sync_items"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    pair_id: Mapped[int] = mapped_column(ForeignKey("sync_pairs.id", ondelete="CASCADE"), index=True)
    drive_id: Mapped[str] = mapped_column(String(100))
    path: Mapped[str] = mapped_column(Text)
    is_dir: Mapped[bool] = mapped_column(Boolean, default=False)
    size: Mapped[int] = mapped_column(BigInteger, default=0)  # Drive size at last sync
    md5: Mapped[str] = mapped_column(String(40), default="")  # Drive md5 at last sync
    nas_size: Mapped[int] = mapped_column(BigInteger, default=0)
    nas_mtime: Mapped[float] = mapped_column(default=0.0)
    __table_args__ = (Index("ix_sync_items_pair_drive", "pair_id", "drive_id", unique=True),)
