"""Exact duplicate detection (same SHA-256) and safe resolution.

Resolution never deletes: the extra copies are moved to a quarantine folder on the share that keeps their
original relative path, so everything can be put back by hand. The quarantine folder is excluded from
indexing, so moved files drop out of the index and of search.
"""
import datetime as dt
import posixpath
import re
from dataclasses import dataclass
from typing import List, Optional

from sqlalchemy import delete, func, not_, or_, select, true
from sqlalchemy.orm import Session

from . import search, smb
from .env import env
from .models import DupKept, DupMoved, Node, now
from .settings_store import get_int, load, save

QUARANTINE = "_Duplicates"
# names that suggest a copy or a dumping ground, so a better named sibling is preferred
_JUNK = re.compile(r"\(\d+\)|\bcopy\b|\bkopie\b|\bcopie\b|\bcopia\b|^img_|^scan\d*|^document\d*\.|^untitled|^new ", re.I)
_DUMP = re.compile(r"(^|/)(_?inbox|downloads?|desktop|tmp|temp|nieuwe map|new folder)(/|$)", re.I)


def not_ignored(s: Session):
    """SQL condition: the file is not inside a folder the user told duplicate detection to ignore.
    Same notation as the indexing skip list: a bare name matches a folder of that name at any depth,
    an entry with a slash matches that exact folder."""
    pats = smb.parse_excludes(load(s)["dup_ignore_folders"])
    lp, conds = func.lower(Node.path), []
    for p in pats:
        e = p.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conds.append(lp.like(e + "/%", escape="\\"))
        if "/" not in p:
            conds.append(lp.like("%/" + e + "/%", escape="\\"))
    return not_(or_(*conds)) if conds else true()


@dataclass
class Group:
    sha: str
    size: int
    files: List[Node]
    keep: int  # id of the suggested keeper

    @property
    def wasted(self) -> int:
        return self.size * (len(self.files) - 1)


def score(n: Node) -> tuple:
    """Higher is better. Prefer a descriptive name in a specific, organised folder, then the oldest copy."""
    s = 0
    if _JUNK.search(n.name):
        s -= 5
    if _DUMP.search(n.path):
        s -= 5
    s += min(n.path.count("/"), 6) * 0.5
    return (s, -(n.mtime or 0), -n.id)


def suggest(files: List[Node]) -> int:
    return max(files, key=score).id


def _kept(s: Session) -> set:
    return set(s.scalars(select(DupKept.sha256)))


def groups(s: Session, limit: int = 40, kept: bool = False) -> tuple:
    """Returns (groups, total_groups, total_wasted_bytes) for the hashes that are shown."""
    k = _kept(s)
    ok = not_ignored(s)
    rows = s.execute(
        select(Node.sha256, func.count().label("c"), func.max(Node.size).label("sz"))
        .where(~Node.is_dir, Node.sha256.isnot(None), Node.size > 0, ok)
        .group_by(Node.sha256).having(func.count() > 1)
    ).all()
    rows = [r for r in rows if (r.sha256 in k) == kept]
    rows.sort(key=lambda r: r.sz * (r.c - 1), reverse=True)
    total_wasted = sum(r.sz * (r.c - 1) for r in rows)
    out = []
    for r in rows[:limit]:  # limit=0 skips building groups, only the totals are wanted
        files = list(s.scalars(select(Node).where(Node.sha256 == r.sha256, ~Node.is_dir, ok)
                               .order_by(Node.path)))
        out.append(Group(r.sha256, r.sz, files, suggest(files)))
    return out, len(rows), total_wasted


def kept_count(s: Session) -> int:
    k = _kept(s)
    if not k:
        return 0
    return s.scalar(select(func.count()).select_from(
        select(Node.sha256).where(Node.sha256.in_(k), ~Node.is_dir, not_ignored(s)).group_by(Node.sha256)
        .having(func.count() > 1).subquery()))


def fingerprint_progress(s: Session) -> tuple:
    total = s.scalar(select(func.count()).select_from(Node).where(~Node.is_dir))
    done = s.scalar(select(func.count()).select_from(Node).where(~Node.is_dir, Node.sha256.isnot(None)))
    return done, total


def ensure_quarantine_excluded(s: Session) -> bool:
    """The quarantine folder must be skipped by the scanner, or moved files would be indexed again."""
    cfg = load(s)
    if QUARANTINE.lower() in smb.parse_excludes(cfg["exclude_folders"]):
        return False
    raw = (cfg["exclude_folders"] or "").rstrip()
    save(s, {"exclude_folders": (raw + "\n" if raw else "") + QUARANTINE})
    return True


def resolve(s: Session, sha: str, keep_id: int) -> int:
    """Keep one copy, move the others into the quarantine folder. Returns how many were moved."""
    files = list(s.scalars(select(Node).where(Node.sha256 == sha, ~Node.is_dir, not_ignored(s))))
    if keep_id not in {f.id for f in files}:
        raise ValueError("The chosen file is not part of this group")
    cfg = load(s)
    if not cfg["smb_host"] or not cfg["smb_share"]:
        raise RuntimeError("No NAS is configured yet")
    ensure_quarantine_excluded(s)
    moved = 0
    for f in files:
        if f.id == keep_id:
            continue
        # re-check on the NAS: the file may have changed since the last scan
        if not smb.exists(cfg, f.path):
            _forget(s, f)
            continue
        if smb.sha256_of(cfg, f.path) != sha:
            f.sha256 = None  # changed on disk, no longer a duplicate; the next scan will refresh it
            s.commit()
            continue
        folder = posixpath.dirname(f.path)
        target_dir = posixpath.join(QUARANTINE, folder) if folder else QUARANTINE
        name = smb.unique_name(cfg, target_dir, f.name)
        dest = posixpath.join(target_dir, name)
        smb.move(cfg, f.path, dest)
        s.add(DupMoved(path=dest, orig_path=f.path, size=f.size))
        _forget(s, f)
        moved += 1
    s.execute(delete(DupKept).where(DupKept.sha256 == sha))
    s.commit()
    return moved


def _forget(s: Session, f: Node) -> None:
    fid = f.id
    s.delete(f)
    s.commit()
    search.delete([fid])
    for p in (env.thumbs / ("%d.jpg" % fid), env.previews / ("%d.pdf" % fid), env.previews / ("%d.view.jpg" % fid)):
        p.unlink(missing_ok=True)


def keep_all(s: Session, sha: str) -> None:
    if not s.get(DupKept, sha):
        s.add(DupKept(sha256=sha))
        s.commit()


def review_again(s: Session, sha: str) -> None:
    s.execute(delete(DupKept).where(DupKept.sha256 == sha))
    s.commit()


def resolve_all(s: Session, limit: int = 200) -> tuple:
    """Apply the suggested keeper to every shown group. Returns (groups, files moved)."""
    gs, _, _ = groups(s, limit=limit)
    n_groups = n_files = 0
    for g in gs:
        try:
            n_files += resolve(s, g.sha, g.keep)
            n_groups += 1
        except Exception:  # noqa: BLE001
            s.rollback()
    return n_groups, n_files


# ---------------------------------------------------------------- quarantine cleanup

def quarantine_stats(s: Session) -> dict:
    cfg = load(s)
    days = get_int(cfg, "dup_keep_days")
    n, size, oldest = s.execute(select(func.count(), func.coalesce(func.sum(DupMoved.size), 0),
                                       func.min(DupMoved.moved_at)).select_from(DupMoved)).one()
    due_in = None
    if days > 0 and oldest:
        due_in = (oldest + dt.timedelta(days=days) - now()).total_seconds()
    return {"files": n, "size": int(size), "days": days, "due_in": due_in}


def cleanup(s: Session, everything: bool = False, on_progress=None) -> int:
    """Delete quarantined files that are older than the configured number of days (or all of them).

    Only files recorded in dup_moved are touched. Anything else a person put in the folder stays.
    """
    cfg = load(s)
    days = get_int(cfg, "dup_keep_days")
    if not everything and days <= 0:
        return 0
    q = select(DupMoved)
    if not everything:
        q = q.where(DupMoved.moved_at < now() - dt.timedelta(days=days))
    rows = list(s.scalars(q.order_by(DupMoved.moved_at)))
    deleted = 0
    for r in rows:
        try:
            if smb.exists(cfg, r.path):
                smb.remove(cfg, r.path)
                deleted += 1
            folder = posixpath.dirname(r.path)
            while folder and folder != QUARANTINE and smb.rmdir_if_empty(cfg, folder):
                folder = posixpath.dirname(folder)
        except OSError:
            continue  # keep the record, try again next time
        s.delete(r)
        s.commit()
        if on_progress:
            on_progress(deleted)
    return deleted


def extra_copies(s: Session) -> int:
    """How many files are redundant copies, ignoring groups the user chose to keep. Shown in the menu."""
    k = _kept(s)
    rows = s.execute(
        select(Node.sha256, func.count().label("c")).where(~Node.is_dir, Node.sha256.isnot(None), Node.size > 0, not_ignored(s))
        .group_by(Node.sha256).having(func.count() > 1)).all()
    return sum(r.c - 1 for r in rows if r.sha256 not in k)
