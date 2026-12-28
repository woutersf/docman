"""Postgres backed job queue plus the three job handlers: scan, index, analyze_upload."""
import datetime as dt
import hashlib
import logging
import os
import posixpath
import re
import shutil
import tempfile
from typing import Optional

from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from . import ai, dedupe, extract, search, smb
from .db import SessionLocal
from .env import env
from .models import Job, Node, SyncPair, Upload, now
from .settings_store import get_int, load

log = logging.getLogger("docman.jobs")
MAX_DOC_CHARS = 200_000


# ---------------------------------------------------------------- queue

def enqueue(s: Session, kind: str, node_id: Optional[int] = None,
            payload: Optional[dict] = None, priority: int = 0) -> Optional[Job]:
    if kind == "scan":
        busy = s.scalar(
            select(Job.id).where(Job.kind == "scan", Job.status.in_(("pending", "running"))).limit(1)
        )
        if busy:
            return None
    job = Job(kind=kind, node_id=node_id, payload=payload, priority=priority)
    s.add(job)
    s.commit()
    return job


def claim(s: Session) -> Optional[Job]:
    job = s.scalars(
        select(Job).where(Job.status == "pending")
        .order_by(Job.priority.desc(), Job.id)
        .with_for_update(skip_locked=True).limit(1)
    ).first()
    if job:
        job.status, job.started_at = "running", now()
        s.commit()
    return job


def reset_stale() -> None:
    with SessionLocal() as s:
        s.execute(text("UPDATE jobs SET status='pending' WHERE status='running'"))
        s.commit()


def run(job_id: int) -> None:
    err = None
    with SessionLocal() as s:
        job = s.get(Job, job_id)
        kind, node_id, payload = job.kind, job.node_id, job.payload or {}
    try:
        if kind == "scan":
            handle_scan(payload.get("path", ""))
        elif kind == "index":
            handle_index(node_id)
        elif kind == "hash":
            handle_hash(node_id)
        elif kind == "cleanup_dups":
            with SessionLocal() as s:
                dedupe.cleanup(s)
        elif kind == "resolve_dups":
            handle_resolve_dups(job_id, payload)
        elif kind == "purge_dups":
            handle_purge_dups(job_id)
        elif kind == "analyze_upload":
            handle_analyze_upload(payload["upload_id"])
        elif kind == "gsync":
            handle_gsync(payload["pair_id"], bool(payload.get("dry")))
    except Exception as e:  # noqa: BLE001
        log.exception("job %s failed", job_id)
        err = "%s: %s" % (type(e).__name__, e)
    with SessionLocal() as s:
        job = s.get(Job, job_id)
        job.status = "failed" if err else "done"
        job.error = err
        job.finished_at = now()
        s.commit()


# ---------------------------------------------------------------- scan

def refresh_kinds(s: Session) -> int:
    """Files filed under "other" whose type docman has learned since (HEIC, say) are indexed again."""
    n = 0
    for node in s.scalars(select(Node).where(~Node.is_dir, Node.kind == "other", Node.ext != "")):
        kind = extract.kind_of(node.ext)
        if kind != "other":
            node.kind, node.status, node.error = kind, "pending", None
            n += 1
    s.commit()
    return n


def ensure_root(s: Session) -> Node:
    root = s.scalar(select(Node).where(Node.path == ""))
    if not root:
        root = Node(path="", name="", is_dir=True, parent_id=None, status="done")
        s.add(root)
        s.commit()
    return root


def _split_ext(name: str) -> str:
    return posixpath.splitext(name)[1].lstrip(".").lower()[:20]


def node_doc(n: Node, content: str = "") -> dict:
    return {
        "id": n.id, "name": n.name, "path": n.path,
        "folder": posixpath.dirname(n.path), "ext": n.ext, "kind": n.kind,
        "size": n.size, "mtime": n.mtime, "content": content,
    }


def handle_scan(root_rel: str) -> None:
    with SessionLocal() as s:
        cfg = load(s)
        if not cfg["smb_host"] or not cfg["smb_share"]:
            raise RuntimeError("SMB is not configured")
        root = ensure_root(s)
        refresh_kinds(s)
        start = s.scalar(select(Node).where(Node.path == root_rel)) if root_rel else root
        if not start:
            return
        prefix = root_rel + "/" if root_rel else ""
        existing = {
            n.path: n for n in s.scalars(
                select(Node).where(Node.path.like(prefix.replace("%", r"\%") + "%", escape="\\")
                                   if prefix else Node.path != "")
            )
        }
        excludes = smb.parse_excludes(cfg["exclude_folders"])
        seen, changed = set(), []
        queue = [(root_rel, start)]
        while queue:
            rel, parent = queue.pop()
            for name, is_dir, size, mtime in smb.scandir(cfg, rel):
                path = posixpath.join(rel, name) if rel else name
                if is_dir and smb.is_excluded(path, name, excludes):
                    continue  # not marked as seen, so anything indexed there is removed below
                seen.add(path)
                n = existing.get(path)
                if n is None:
                    ext = "" if is_dir else _split_ext(name)
                    n = Node(path=path, name=name, is_dir=is_dir, parent_id=parent.id,
                             size=size, mtime=mtime, ext=ext,
                             kind="folder" if is_dir else extract.kind_of(ext),
                             status="done" if is_dir else "pending")
                    s.add(n)
                    s.flush()
                    existing[path] = n
                    if not is_dir:
                        changed.append(n)
                elif not is_dir and (n.size != size or abs(n.mtime - mtime) > 1):
                    n.size, n.mtime, n.status, n.error, n.sha256 = size, mtime, "pending", None, None
                    changed.append(n)
                if is_dir:
                    queue.append((path, n))
            s.commit()
        gone = [n for p, n in existing.items() if p not in seen]
        if gone:
            ids = [n.id for n in gone]
            s.execute(delete(Node).where(Node.id.in_(ids)))
            s.commit()
            search.delete(ids)
            for i in ids:
                for f in (env.thumbs / ("%d.jpg" % i), env.previews / ("%d.pdf" % i), env.previews / ("%d.view.jpg" % i)):
                    f.unlink(missing_ok=True)
        # queue everything that is pending and has no open job (also covers crashes)
        s.execute(text(
            "INSERT INTO jobs (kind, node_id, priority, status, created_at) "
            "SELECT 'index', n.id, 0, 'pending', now() FROM nodes n "
            "WHERE n.status='pending' AND NOT n.is_dir AND NOT EXISTS ("
            " SELECT 1 FROM jobs j WHERE j.kind='index' AND j.node_id=n.id "
            " AND j.status IN ('pending','running'))"
        ))
        s.commit()
        queue_hash_jobs(s)
    log.info("scan of %r done: %d new/changed, %d removed", root_rel, len(changed), len(gone))


# ---------------------------------------------------------------- google drive sync

def handle_gsync(pair_id: int, dry: bool) -> None:
    from . import gdrive, gsync  # imported here: the web app and the other jobs do not need Google's modules
    with SessionLocal() as s:
        cfg = load(s)
        pair = s.get(SyncPair, pair_id)
        if pair is None:
            return
        if not (cfg["google_client_id"] and cfg["google_client_secret"] and cfg["google_refresh_token"]):
            pair.last_run_at, pair.last_status = now(), "failed: Google Drive is not connected"
            s.commit()
            return
        gsync.ensure_trash_excluded(s)
        drive = gdrive.DriveFolder(gdrive.Api(cfg["google_client_id"], cfg["google_client_secret"],
                                              cfg["google_refresh_token"]), pair.drive_folder_id)
        eng = gsync.sync_pair(s, cfg, pair, drive, dry=dry)
        st = eng.stats
        if not dry and (st["down"] or st["renamed"] or st["trashed"] or st["up"]):
            enqueue(s, "scan", priority=3)  # the NAS changed, so the index follows


# ---------------------------------------------------------------- index

def handle_index(node_id: int) -> None:
    with SessionLocal() as s:
        n = s.get(Node, node_id)
        if not n or n.is_dir:
            return
        cfg = load(s)
        path, ext, size = n.path, n.ext, n.size
    if size > get_int(cfg, "max_file_mb") * 1024 * 1024:
        _finish(node_id, "skipped", error="File larger than the configured limit", text="")
        return
    work = tempfile.mkdtemp(dir=str(env.tmp))
    try:
        local = os.path.join(work, "source" + ("." + ext if ext else ""))
        smb.download(cfg, path, local)
        digest = _sha256_file(local)
        res = extract.extract(local, ext, cfg, work)
        thumb = preview = False
        if res.thumb:
            shutil.move(res.thumb, str(env.thumbs / ("%d.jpg" % node_id)))
            thumb = True
        if res.preview_pdf:
            shutil.move(res.preview_pdf, str(env.previews / ("%d.pdf" % node_id)))
            preview = True
        _finish(node_id, "done", text=res.text, thumb=thumb, preview=preview, sha=digest)
    except Exception as e:  # noqa: BLE001
        log.exception("index failed for node %s", node_id)
        _finish(node_id, "error", error="%s: %s" % (type(e).__name__, e), text="")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _finish(node_id: int, status: str, text: str, error: Optional[str] = None,
            thumb: bool = False, preview: bool = False, sha: Optional[str] = None) -> None:
    with SessionLocal() as s:
        n = s.get(Node, node_id)
        if not n:
            return
        n.status, n.error = status, error
        n.snippet = text[:400]
        n.text_len = len(text)
        n.has_thumb, n.has_preview = thumb, preview
        if sha:
            n.sha256 = sha
        n.indexed_at = now()
        s.commit()
        # every file is searchable by name even when it has no text
        search.upsert([node_doc(n, text[:MAX_DOC_CHARS])])


# ---------------------------------------------------------------- fingerprints (duplicate detection)

def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for buf in iter(lambda: f.read(1 << 20), b""):
            h.update(buf)
    return h.hexdigest()


def handle_hash(node_id: int) -> None:
    """Fingerprint a file that was indexed before hashing existed, or was skipped as too large."""
    with SessionLocal() as s:
        n = s.get(Node, node_id)
        if not n or n.is_dir or n.sha256:
            return
        cfg, path = load(s), n.path
    digest = smb.sha256_of(cfg, path)
    with SessionLocal() as s:
        n = s.get(Node, node_id)
        if n:
            n.sha256 = digest
            s.commit()


def _progress(job_id: int, **vals) -> None:
    """Live status for the page: merged into the job payload."""
    with SessionLocal() as s:
        job = s.get(Job, job_id)
        job.payload = {**(job.payload or {}), **vals}
        s.commit()


def handle_resolve_dups(job_id: int, payload: dict) -> None:
    pairs = payload.get("pairs", [])
    moved = failed = 0
    first_error = ""
    for i, (sha, keep) in enumerate(pairs):
        _progress(job_id, done=i, total=len(pairs), moved=moved, failed=failed)
        try:
            with SessionLocal() as s:
                moved += dedupe.resolve(s, sha, keep)
        except Exception as e:  # noqa: BLE001
            log.exception("resolve %s failed", sha)
            failed += 1
            first_error = first_error or "%s: %s" % (type(e).__name__, e)
    _progress(job_id, done=len(pairs), total=len(pairs), moved=moved, failed=failed, error=first_error)


def handle_purge_dups(job_id: int) -> None:
    with SessionLocal() as s:
        total = dedupe.quarantine_stats(s)["files"]
    _progress(job_id, done=0, total=total)
    with SessionLocal() as s:
        deleted = dedupe.cleanup(s, everything=True, on_progress=lambda n: _progress(job_id, done=n, total=total))
    _progress(job_id, done=deleted, total=total, deleted=deleted)


def queue_hash_jobs(s: Session) -> int:
    """One hash job per finished file without a fingerprint. Pending files get theirs while indexing."""
    r = s.execute(text(
        "INSERT INTO jobs (kind, node_id, priority, status, created_at) "
        "SELECT 'hash', n.id, -1, 'pending', now() FROM nodes n "
        "WHERE n.sha256 IS NULL AND NOT n.is_dir AND n.status IN ('done','skipped','error') AND NOT EXISTS ("
        " SELECT 1 FROM jobs j WHERE j.kind='hash' AND j.node_id=n.id "
        " AND j.status IN ('pending','running'))"
    ))
    s.commit()
    return r.rowcount


# ---------------------------------------------------------------- upload analysis

def folder_tree_text(s: Session, depth: int, max_chars: int = 30000) -> str:
    rows = s.execute(select(Node.path).where(Node.is_dir, Node.path != "").order_by(Node.path)).all()
    lines, size = [], 0
    for (p,) in rows:
        if p.count("/") + 1 > depth:
            continue
        size += len(p) + 1
        if size > max_chars:
            lines.append("(list truncated)")
            break
        lines.append(p)
    return "\n".join(lines)


def handle_analyze_upload(upload_id: int) -> None:
    with SessionLocal() as s:
        u = s.get(Upload, upload_id)
        cfg = load(s)
        tree = folder_tree_text(s, get_int(cfg, "tree_depth"))
        local, fname = u.local_path, u.filename
    work = tempfile.mkdtemp(dir=str(env.tmp))
    try:
        ext = _split_ext(fname)
        digest = _sha256_file(local)
        res = extract.extract(local, ext, cfg, work)
        proposal, err = {"folder": "", "filename": fname, "reason": ""}, None
        try:
            proposal = ai.propose(cfg, tree, fname, res.text)
        except Exception as e:  # noqa: BLE001
            err = "No AI proposal: %s" % e
        with SessionLocal() as s:
            u = s.get(Upload, upload_id)
            u.text = res.text[:MAX_DOC_CHARS]
            u.sha256 = digest
            u.folder, u.new_name, u.reason = proposal["folder"], proposal["filename"], proposal["reason"]
            u.error, u.status = err, "proposed"
            s.commit()
    except Exception as e:  # noqa: BLE001
        with SessionLocal() as s:
            u = s.get(Upload, upload_id)
            u.status, u.error = "error", "%s: %s" % (type(e).__name__, e)
            s.commit()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def ensure_dirs(s: Session, folder: str) -> Node:
    """Make sure Node rows exist for every folder on the path and return the deepest one."""
    parent = ensure_root(s)
    walked = ""
    for part in [p for p in folder.split("/") if p]:
        walked = posixpath.join(walked, part)
        d = s.scalar(select(Node).where(Node.path == walked))
        if not d:
            d = Node(path=walked, name=part, is_dir=True, parent_id=parent.id, status="done", kind="folder")
            s.add(d)
            s.flush()
        parent = d
    return parent


_BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def clean_folder_name(name: str) -> str:
    name = _BAD_NAME.sub("", name).strip().strip(".")
    if not name or name in (".", ".."):
        raise ValueError("Give the folder a name")
    return name[:120]


def create_folder(s: Session, parent: str, name: str) -> str:
    """Create a subfolder on the share and in the index. Returns its path. Existing folders are fine."""
    cfg = load(s)
    if not cfg["smb_host"] or not cfg["smb_share"]:
        raise RuntimeError("No NAS is configured yet. Open Settings first.")
    rel = posixpath.join(smb.clean_rel(parent), clean_folder_name(name))
    smb.makedirs(cfg, rel)
    ensure_dirs(s, rel)
    s.commit()
    return rel


def file_upload(s: Session, u: Upload, folder: str, name: str, create: bool) -> Node:
    """Write an approved upload to the share and register it in the index."""
    cfg = load(s)
    if not cfg["smb_host"] or not cfg["smb_share"]:
        raise RuntimeError("No NAS is configured yet. Open Settings, fill in the SMB host and share, then approve again.")
    folder = smb.clean_rel(folder)
    name = name.replace("/", "-").replace("\\", "-").strip() or u.filename
    if folder and not smb.exists(cfg, folder):
        if not create:
            raise FileNotFoundError(folder)
        smb.makedirs(cfg, folder)
    name = smb.unique_name(cfg, folder, name)
    rel = posixpath.join(folder, name) if folder else name
    smb.upload(cfg, rel, u.local_path)
    st = list(e for e in smb.scandir(cfg, folder) if e[0] == name)
    size, mtime = (st[0][2], st[0][3]) if st else (os.path.getsize(u.local_path), 0.0)
    parent = ensure_dirs(s, folder)
    ext = _split_ext(name)
    n = Node(path=rel, name=name, is_dir=False, parent_id=parent.id, size=size, mtime=mtime,
             ext=ext, kind=extract.kind_of(ext), status="pending")
    s.add(n)
    s.flush()
    u.status, u.node_id = "filed", n.id
    s.commit()
    try:
        os.unlink(u.local_path)
    except OSError:
        pass
    enqueue(s, "index", node_id=n.id, priority=8)
    return n
