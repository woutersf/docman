"""Two way sync between one Google Drive folder and one NAS folder.

How it decides what to do
-------------------------
Every synced file or folder has a SyncItem row that records how both sides looked after the last sync.
The Drive id is the identity, so a rename or move on Drive is recognised as the same file with a new
path (the NAS file is renamed, nothing is downloaded again). The NAS has no stable id, so a rename there
shows up as "an old path vanished, a new path with the same size and modified time appeared" and is
turned into a rename or move on Drive. A file that changed on one side only is copied to the other side.
A file that changed on both sides keeps both versions: the newer one stays under the name, the older one
is saved next to it as a copy.

Nothing is deleted for good. A file removed on one side goes to a recoverable place on the other side:
the Drive trash (30 days) or the `_SyncTrash` folder on the NAS. If far more files than normal vanish in
one run (an unmounted share, a revoked login) the run stops instead of mirroring that.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import posixpath
import re
import tempfile
from dataclasses import dataclass
from typing import Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import smb
from .models import SyncItem, SyncPair, now

log = logging.getLogger("docman.gsync")

TRASH_DIR = "_SyncTrash"
TMP_SUFFIX = ".gsync-tmp"
# pointer files that Google Drive for desktop writes for Docs, Sheets and the like: not real documents
STUBS = (".gdoc", ".gsheet", ".gslides", ".gdraw", ".gform", ".gsite", ".gmap", ".gjam", ".gscript", ".gtable")
_BAD = re.compile(r'[\\:*?"<>|\x00-\x1f]')


class GuardError(RuntimeError):
    pass


@dataclass
class DItem:
    id: str
    path: str  # relative to the pair root, already safe as a NAS name
    is_dir: bool
    size: int = 0
    md5: str = ""
    modified: float = 0.0


def safe_name(name: str) -> str:
    """Drive allows characters that SMB does not. Replace them, and trailing dots or spaces."""
    n = _BAD.sub("_", name).rstrip(" .")
    return n or "_"


def _depth(p: str) -> int:
    return p.count("/")


def _parent(p: str) -> str:
    return posixpath.dirname(p)


def _copy_name(path: str, label: str) -> str:
    stem, ext = posixpath.splitext(path)
    return "%s (%s %s)%s" % (stem, label, dt.date.today().isoformat(), ext)


class NasSide:
    """The NAS folder of one pair. All paths are relative to it."""

    def __init__(self, cfg: dict, base: str):
        self.cfg, self.base = cfg, smb.clean_rel(base)

    def full(self, rel: str = "") -> str:
        return posixpath.join(self.base, rel) if rel else self.base

    def walk(self) -> Dict[str, tuple]:
        out, stack = {}, [""]
        while stack:
            rel = stack.pop()
            for name, is_dir, size, mtime in smb.scandir(self.cfg, self.full(rel)):
                if name.endswith(TMP_SUFFIX) or name.lower().endswith(STUBS):
                    continue
                p = posixpath.join(rel, name) if rel else name
                out[p] = (is_dir, size, mtime)
                if is_dir:
                    stack.append(p)
        return out

    def read(self, rel: str):
        return smb.stream(self.cfg, self.full(rel))

    def write(self, rel: str, chunks) -> None:
        smb.write_stream(self.cfg, self.full(rel), chunks)

    def stat(self, rel: str):
        return smb.stat_path(self.cfg, self.full(rel))

    def md5(self, rel: str) -> str:
        import hashlib
        h = hashlib.md5()  # noqa: S324 (Drive reports md5, this is a comparison and not security)
        for buf in self.read(rel):
            h.update(buf)
        return h.hexdigest()

    def rename(self, old: str, new: str) -> None:
        smb.move(self.cfg, self.full(old), self.full(new))

    def mkdir(self, rel: str) -> None:
        smb.makedirs(self.cfg, self.full(rel))

    def rmdir(self, rel: str) -> bool:
        return smb.rmdir_if_empty(self.cfg, self.full(rel))

    def trash(self, rel: str, tag: str) -> None:
        # the trash sits at the top of the share, outside the pair, so it is never synced back
        smb.move(self.cfg, self.full(rel), posixpath.join(TRASH_DIR, tag, rel))


class Engine:
    def __init__(self, s: Session, pair: SyncPair, drive, nas, dry: bool = False):
        self.s, self.pair, self.drive, self.nas, self.dry = s, pair, drive, nas, dry
        self.log: List[str] = []
        self.stats = {"down": 0, "up": 0, "renamed": 0, "trashed": 0, "conflicts": 0, "adopted": 0}
        self.tag = "%s/%s" % (re.sub(r"[^\w .-]", "_", pair.name), dt.date.today().isoformat())

    # ------------------------------------------------------------ helpers

    def act(self, text: str) -> bool:
        """Record an action. False means a dry run: describe it, do not do it."""
        self.log.append(("would: " if self.dry else "") + text)
        return not self.dry

    def _save(self, item: SyncItem) -> None:
        self.s.add(item)
        self.s.commit()

    def _forget(self, item: SyncItem) -> None:
        self.items.pop(item.drive_id, None)
        self.s.delete(item)
        self.s.commit()

    def _track(self, d: DItem, path: str, nas_size: int = 0, nas_mtime: float = 0.0) -> None:
        item = self.items.get(d.id)
        if item is None:
            item = SyncItem(pair_id=self.pair.id, drive_id=d.id, path=path, is_dir=d.is_dir)
            self.items[d.id] = item
        item.path, item.size, item.md5 = path, d.size, d.md5
        item.nas_size, item.nas_mtime = nas_size, nas_mtime
        self._save(item)

    def _prefix_rewrite(self, old: str, new: str) -> None:
        """A folder moved: every tracked path and every known NAS path below it moves with it."""
        for it in self.items.values():
            if it.path.startswith(old + "/"):
                it.path = new + it.path[len(old):]
        for p in [p for p in self.N if p.startswith(old + "/")]:
            self.N[new + p[len(old):]] = self.N.pop(p)
        self.s.commit()

    def _ensure_dir(self, rel: str) -> str:
        """Make sure a folder exists on Drive, and track it and its parents so a later rename or delete is understood."""
        parts, prefix, fid = [p for p in rel.split("/") if p], "", self.drive.ensure_dir("")
        for part in parts:
            prefix = prefix + "/" + part if prefix else part
            fid = self.drive.ensure_dir(prefix)
            if fid not in self.items:
                d = DItem(id=fid, path=prefix, is_dir=True)
                self.D[fid] = d
                self._track(d, prefix)
        return fid

    def _tmpcopy(self, rel: str) -> str:
        fd, tmp = tempfile.mkstemp(prefix="gsync-")
        with os.fdopen(fd, "wb") as out:
            for buf in self.nas.read(rel):
                out.write(buf)
        return tmp

    def _pull(self, d: DItem, path: str) -> None:
        """Drive to NAS: write the file, then record what both sides look like."""
        self.nas.write(path, self.drive.download(d.id))
        size, mtime = self.nas.stat(path)
        self.N[path] = (False, size, mtime)
        self._track(d, path, size, mtime)
        self.stats["down"] += 1

    def _push_new(self, path: str) -> None:
        tmp = self._tmpcopy(path)
        try:
            parent = self._ensure_dir(_parent(path))
            d = self.drive.upload_new(parent, posixpath.basename(path), tmp)
        finally:
            os.unlink(tmp)
        d.path = path
        self.D[d.id] = d
        _, size, mtime = self.N[path]
        self._track(d, path, size, mtime)
        self.stats["up"] += 1

    def _push_update(self, item: SyncItem) -> None:
        tmp = self._tmpcopy(item.path)
        try:
            d = self.drive.upload_update(item.drive_id, tmp)
        finally:
            os.unlink(tmp)
        d.path = item.path
        self.D[d.id] = d
        _, size, mtime = self.N[item.path]
        self._track(d, item.path, size, mtime)
        self.stats["up"] += 1

    # ------------------------------------------------------------ run

    def run(self) -> List[str]:
        self.D: Dict[str, DItem] = self.drive.tree()
        self.N: Dict[str, tuple] = self.nas.walk()
        self.items: Dict[str, SyncItem] = {
            i.drive_id: i for i in self.s.scalars(select(SyncItem).where(SyncItem.pair_id == self.pair.id))
        }
        if len(self.items) > 4 and not self.D:
            raise GuardError("The Drive folder is empty or unreadable but %d items are tracked. Nothing was changed." % len(self.items))
        self._drive_renames()
        self._nas_renames()
        self._changes()
        self._deletes()
        self._creates()
        self.s.commit()
        return self.log

    # ------------------------------------------------------------ 1. renames and moves made on Drive

    def _drive_renames(self) -> None:
        moved = [i for i in self.items.values() if i.drive_id in self.D and self.D[i.drive_id].path != i.path]
        for i in sorted(moved, key=lambda i: _depth(i.path)):  # folders before what is inside them
            old, new = i.path, self.D[i.drive_id].path
            if old == new:  # already carried along by a folder rename
                continue
            if old not in self.N:
                continue  # gone on the NAS, the delete step decides
            if new in self.N:
                self.log.append("conflict: Drive moved %s to %s but that already exists on the NAS, left as it is" % (old, new))
                self.stats["conflicts"] += 1
                continue
            if not self.act("rename on NAS: %s to %s (renamed on Drive)" % (old, new)):
                continue
            if _parent(new):
                self.nas.mkdir(_parent(new))
            self.nas.rename(old, new)
            self.N[new] = self.N.pop(old)
            i.path = new
            if i.is_dir:
                self._prefix_rewrite(old, new)
            self.s.commit()
            self.stats["renamed"] += 1

    # ------------------------------------------------------------ 2. renames and moves made on the NAS

    def _nas_renames(self) -> None:
        paths = {i.path for i in self.items.values()}
        gone = [i for i in self.items.values() if not i.is_dir and i.path not in self.N and i.drive_id in self.D]
        fresh = [p for p, v in self.N.items() if not v[0] and p not in paths]
        by_gone, by_fresh = {}, {}
        for i in gone:
            by_gone.setdefault((i.nas_size, int(i.nas_mtime)), []).append(i)
        for p in fresh:
            by_fresh.setdefault((self.N[p][1], int(self.N[p][2])), []).append(p)
        for key, olds in by_gone.items():
            news = by_fresh.get(key, [])
            if len(olds) != 1 or len(news) != 1:
                continue  # ambiguous, treat as delete plus new so nothing can be mixed up
            i, new = olds[0], news[0]
            if not self.act("rename on Drive: %s to %s (renamed on the NAS)" % (i.path, new)):
                continue
            parent = self._ensure_dir(_parent(new))
            self.drive.move(i.drive_id, posixpath.basename(new), parent)
            self.D[i.drive_id].path = new
            i.path = new
            self.s.commit()
            self.stats["renamed"] += 1

    # ------------------------------------------------------------ 3. content changes on files present on both sides

    def _changes(self) -> None:
        for i in list(self.items.values()):
            if i.is_dir or i.drive_id not in self.D or i.path not in self.N or self.N[i.path][0]:
                continue
            d, (_, size, mtime) = self.D[i.drive_id], self.N[i.path]
            nas_changed = size != i.nas_size or abs(mtime - i.nas_mtime) > 1
            drive_changed = (d.md5 != i.md5) if (d.md5 and i.md5) else d.size != i.size
            if not nas_changed and not drive_changed:
                continue
            if drive_changed and not nas_changed:
                if self.act("download newer version from Drive: %s" % i.path):
                    self._pull(d, i.path)
            elif nas_changed and not drive_changed:
                if self.act("upload newer version to Drive: %s" % i.path):
                    self._push_update(i)
            else:  # both changed: keep both, the newer one keeps the name
                self.stats["conflicts"] += 1
                if mtime >= d.modified:
                    if self.act("conflict on %s: NAS is newer, Drive version kept as a copy on the NAS" % i.path):
                        copy = _copy_name(i.path, "Drive copy")
                        self.nas.write(copy, self.drive.download(d.id))
                        self.N[copy] = (False,) + self.nas.stat(copy)
                        self._push_update(i)
                else:
                    if self.act("conflict on %s: Drive is newer, NAS version kept as a copy" % i.path):
                        copy = _copy_name(i.path, "NAS copy")
                        self.nas.rename(i.path, copy)
                        self.N[copy] = self.N.pop(i.path)
                        self._pull(d, i.path)

    # ------------------------------------------------------------ 4. deletes (always recoverable)

    def _deletes(self) -> None:
        gone_drive = [i for i in self.items.values() if i.drive_id not in self.D]
        gone_nas = [i for i in self.items.values() if i.drive_id in self.D and i.path not in self.N]
        limit = max(5, len(self.items) // 2)
        if len(gone_drive) > limit or len(gone_nas) > limit:
            raise GuardError(
                "Refusing to sync: %d items vanished on Drive and %d on the NAS out of %d tracked. "
                "That looks like a missing share or login, not deletes. Nothing was deleted." % (len(gone_drive), len(gone_nas), len(self.items)))
        # removed on Drive: the NAS copy goes to _SyncTrash, unless it was changed since the last sync
        for i in sorted(gone_drive, key=lambda i: (i.is_dir, -_depth(i.path))):
            if i.path in self.N and not i.is_dir:
                _, size, mtime = self.N[i.path]
                if size != i.nas_size or abs(mtime - i.nas_mtime) > 1:
                    self.log.append("kept %s: deleted on Drive but changed on the NAS, it will be uploaded again" % i.path)
                elif self.act("move to NAS trash: %s (deleted on Drive)" % i.path):
                    self.nas.trash(i.path, self.tag)
                    self.N.pop(i.path, None)
                    self.stats["trashed"] += 1
            elif i.path in self.N and i.is_dir and self.act("remove empty folder on NAS: %s (deleted on Drive)" % i.path):
                if self.nas.rmdir(i.path):
                    self.N.pop(i.path, None)
            if not self.dry:
                self._forget(i)
        # removed on the NAS: the Drive copy goes to the Drive trash, unless it was changed since the last sync
        for i in sorted(gone_nas, key=lambda i: (i.is_dir, -_depth(i.path))):
            d = self.D[i.drive_id]
            if i.is_dir:
                if any(x.path.startswith(i.path + "/") for x in self.D.values() if x.id != d.id):
                    if self.act("recreate folder on NAS: %s (still has files on Drive)" % i.path):
                        self.nas.mkdir(i.path)
                        self.N[i.path] = (True, 0, 0.0)
                    continue
                if self.act("move to Drive trash: folder %s (deleted on the NAS)" % i.path):
                    self.drive.trash(d.id)
                    self.D.pop(d.id, None)
                    self._forget(i)
                continue
            drive_changed = (d.md5 != i.md5) if (d.md5 and i.md5) else d.size != i.size
            if drive_changed:
                if self.act("download again: %s (deleted on the NAS but changed on Drive)" % i.path):
                    self._pull(d, i.path)
            elif self.act("move to Drive trash: %s (deleted on the NAS)" % i.path):
                self.drive.trash(d.id)
                self.D.pop(d.id, None)
                self._forget(i)
                self.stats["trashed"] += 1

    # ------------------------------------------------------------ 5. new files and folders

    def _creates(self) -> None:
        # new on Drive: folders first, then files
        fresh = sorted((d for d in self.D.values() if d.id not in self.items), key=lambda d: (not d.is_dir, _depth(d.path)))
        for d in fresh:
            here = self.N.get(d.path)
            if d.is_dir:
                if here is None and self.act("create folder on NAS: %s" % d.path):
                    self.nas.mkdir(d.path)
                    self.N[d.path] = (True, 0, 0.0)
                if here is None and self.dry:
                    continue
                self._track(d, d.path) if not self.dry else None
                continue
            if here is not None and not here[0] and here[1] == d.size and d.md5 and self.nas.md5(d.path) == d.md5:
                if not self.dry:
                    self._track(d, d.path, here[1], here[2])
                self.stats["adopted"] += 1
                continue
            if here is not None:  # a different file already sits under this name
                self.stats["conflicts"] += 1
                if not self.act("conflict on %s: new on Drive, a different file exists on the NAS, NAS file kept as a copy" % d.path):
                    continue
                copy = _copy_name(d.path, "NAS copy")
                self.nas.rename(d.path, copy)
                self.N[copy] = self.N.pop(d.path)
            if self.act("download from Drive: %s" % d.path):
                self._pull(d, d.path)
        # new on the NAS
        tracked = {i.path for i in self.items.values()}
        new = sorted((p for p in self.N if p not in tracked), key=lambda p: (not self.N[p][0], _depth(p)))
        for p in new:
            if self.N[p][0]:
                if self.act("create folder on Drive: %s" % p):
                    self._ensure_dir(p)
            elif self.act("upload to Drive: %s" % p):
                self._push_new(p)


def ensure_trash_excluded(s: Session) -> bool:
    """The NAS trash folder must be skipped by the indexer, like the duplicates quarantine."""
    from .settings_store import load, save
    cfg = load(s)
    if TRASH_DIR.lower() in smb.parse_excludes(cfg["exclude_folders"]):
        return False
    raw = (cfg["exclude_folders"] or "").rstrip()
    save(s, {"exclude_folders": (raw + "\n" if raw else "") + TRASH_DIR})
    return True


def sync_pair(s: Session, cfg: dict, pair: SyncPair, drive, nas=None, dry: bool = False) -> Engine:
    """Run one pair and store the outcome on it. `drive` is a gdrive.DriveFolder, `nas` defaults to the real share."""
    nas = nas or NasSide(cfg, pair.nas_path)
    eng = Engine(s, pair, drive, nas, dry)
    try:
        eng.run()
        st = eng.stats
        status = "ok" if not dry else "preview"
        status += ": %d down, %d up, %d renamed, %d to trash, %d conflicts" % (
            st["down"], st["up"], st["renamed"], st["trashed"], st["conflicts"])
    except Exception as e:  # noqa: BLE001
        log.exception("sync of pair %s failed", pair.id)
        s.rollback()
        status = "failed: %s: %s" % (type(e).__name__, e)
    pair = s.get(SyncPair, pair.id)
    pair.last_run_at, pair.last_status = now(), status
    pair.last_log = "\n".join(eng.log)[-20000:]
    s.commit()
    return eng
