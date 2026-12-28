"""FastAPI app. Server rendered HTML; htmx only swaps #main so links, back button and middle click keep working."""
import datetime as dt
import hmac
import os
import tempfile
import mimetypes
import posixpath
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import List, Optional
from urllib.parse import quote

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer
from markupsafe import Markup, escape
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import ai, dedupe, extract, gdrive, jobs, search, smb
from ..db import SessionLocal, init_db
from ..env import env
from ..models import Job, Node, Setting, SyncItem, SyncPair, Upload
from ..settings_store import DEFAULTS, SECRET_KEYS, get_int, load, save

HERE = Path(__file__).parent
app = FastAPI(title="docman", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
templates = Jinja2Templates(directory=str(HERE / "templates"))
# changes whenever a static file changes, so browsers never keep a stale stylesheet or script
templates.env.globals["asset_v"] = int(max(f.stat().st_mtime for f in (HERE / "static").iterdir()))
signer = None
COOKIE = "docman_session"


class LoginRequired(Exception):
    pass


@app.on_event("startup")
def startup() -> None:
    global signer
    if not env.secret_key or not env.admin_password:
        raise RuntimeError("SECRET_KEY and ADMIN_PASSWORD must be set")
    env.ensure_dirs()
    init_db()
    try:  # files indexed before fingerprints existed get theirs in the background
        with SessionLocal() as s:
            jobs.queue_hash_jobs(s)
    except Exception:  # noqa: BLE001
        pass
    signer = URLSafeTimedSerializer(env.secret_key, salt="docman-session")


@app.middleware("http")
async def vary(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["Vary"] = "HX-Request"
    return resp


@app.exception_handler(LoginRequired)
async def login_required(request: Request, exc: LoginRequired):
    target = "/login?next=" + quote(request.url.path)
    if request.headers.get("HX-Request"):
        return HTMLResponse("", headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


def db():
    with SessionLocal() as s:
        yield s


def auth(request: Request) -> None:
    token = request.cookies.get(COOKIE, "")
    try:
        signer.loads(token, max_age=30 * 86400)
    except BadSignature:
        raise LoginRequired()


# ------------------------------------------------------------------ helpers

def breadcrumbs(path: str):
    out, acc = [("Home", "")], ""
    for part in [p for p in path.split("/") if p]:
        acc = posixpath.join(acc, part)
        out.append((part, acc))
    return out


def ancestors_open(s: Session, path: str) -> set:
    paths, acc = [""], ""
    for part in [p for p in path.split("/") if p]:
        acc = posixpath.join(acc, part)
        paths.append(acc)
    return set(s.scalars(select(Node.id).where(Node.path.in_(paths))))


def tree_nodes(s: Session, parent_id: Optional[int], open_ids: set) -> list:
    kids = s.scalars(
        select(Node).where(Node.parent_id == parent_id, Node.is_dir)
        .order_by(func.lower(Node.name))
    ).all()
    if not kids:
        return []
    with_kids = set(s.scalars(
        select(Node.parent_id).where(Node.is_dir, Node.parent_id.in_([k.id for k in kids])).distinct()
    ))
    out = []
    for k in kids:
        is_open = k.id in open_ids
        out.append({
            "node": k, "has_kids": k.id in with_kids, "open": is_open,
            "kids": tree_nodes(s, k.id, open_ids) if is_open and k.id in with_kids else None,
        })
    return out


def render(request: Request, s: Session, name: str, status_code: int = 200, with_tree: bool = True, **ctx):
    partial = request.headers.get("HX-Request") == "true" and not request.headers.get("HX-History-Restore-Request")
    tree = []
    if with_tree or not partial:
        root = s.scalar(select(Node).where(Node.path == ""))
        if root:
            tree = tree_nodes(s, root.id, ancestors_open(s, ctx.get("path", "")))
    ctx.update(
        request=request, partial=partial, quote=lambda p: quote(p, safe="/"), tree=tree,
        oob_tree=with_tree, dup_count=dedupe.extra_copies(s), layout="_partial.html" if partial else "base.html", q=ctx.get("q", ""),
    )
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def finder_url(cfg: dict, folder: str) -> str:
    base = cfg["smb_public_base"].rstrip("/") or "smb://%s/%s" % (cfg["smb_host"], cfg["smb_share"])
    return base + ("/" + quote(folder) if folder else "")


def highlight(text: str) -> Markup:
    safe = str(escape(text))
    return Markup(safe.replace(escape(search.PRE), "<mark>").replace(escape(search.POST), "</mark>"))


templates.env.filters["human_size"] = lambda n: (
    "%d B" % n if n < 1024 else "%.1f KB" % (n / 1024) if n < 1 << 20
    else "%.1f MB" % (n / (1 << 20)) if n < 1 << 30 else "%.2f GB" % (n / (1 << 30))
)
templates.env.filters["date"] = lambda t: time.strftime("%Y-%m-%d", time.localtime(t)) if t else ""


# ------------------------------------------------------------------ login

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    return templates.TemplateResponse(request, "login.html", {"next": next, "error": None, "partial": False})


@app.post("/login")
def login(request: Request, password: str = Form(...), next: str = Form("/")):
    if not hmac.compare_digest(password.encode(), env.admin_password.encode()):
        time.sleep(1)
        return templates.TemplateResponse(
            request, "login.html", {"next": next, "error": "Wrong password", "partial": False}, status_code=401
        )
    dest = next if next.startswith("/") and not next.startswith("//") else "/"
    resp = RedirectResponse(dest, status_code=303)
    resp.set_cookie(COOKIE, signer.dumps("ok"), max_age=30 * 86400, httponly=True, samesite="lax")
    return resp


@app.post("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE)
    return resp


# ------------------------------------------------------------------ browse

@app.get("/")
def home(_=Depends(auth)):
    return RedirectResponse("/browse/", status_code=303)


@app.get("/tree/{node_id}", response_class=HTMLResponse)
def tree_children(request: Request, node_id: int, s: Session = Depends(db), _=Depends(auth)):
    return templates.TemplateResponse(
        request, "_tree.html",
        {"nodes": tree_nodes(s, node_id, set()), "quote": lambda p: quote(p, safe="/")},
    )


@app.get("/browse/{path:path}", response_class=HTMLResponse)
def browse(request: Request, path: str = "", view: str = "grid", limit: int = 1000, notice: str = "",
           s: Session = Depends(db), _=Depends(auth)):
    path = path.strip("/")
    node = s.scalar(select(Node).where(Node.path == path))
    if not node or not node.is_dir:
        if path == "":
            return render(request, s, "browse.html", path="", node=None, entries=[], crumbs=breadcrumbs(""),
                          view=view, cfg=load(s), finder=None, total=0, limit=limit,
                          empty_root=True, notice=notice, counts={})
        raise HTTPException(404, "Folder not found")
    entries = s.scalars(
        select(Node).where(Node.parent_id == node.id)
        .order_by(Node.is_dir.desc(), func.lower(Node.name)).limit(limit)
    ).all()
    total = s.scalar(select(func.count()).select_from(Node).where(Node.parent_id == node.id))
    cfg = load(s)
    return render(request, s, "browse.html", path=path, node=node, entries=entries,
                  crumbs=breadcrumbs(path), view="list" if view == "list" else "grid", cfg=cfg,
                  finder=finder_url(cfg, path) if cfg["smb_host"] else None,
                  total=total, limit=limit, empty_root=False, notice=notice,
                  counts=folder_file_counts(s))


def folder_file_counts(s: Session) -> dict:
    """Folder id -> number of files in it and in every folder below it. Folders themselves are not counted."""
    parents = dict(s.execute(select(Node.id, Node.parent_id).where(Node.is_dir)).all())
    total = {i: 0 for i in parents}
    for pid, c in s.execute(select(Node.parent_id, func.count()).where(~Node.is_dir).group_by(Node.parent_id)).all():
        while pid is not None and pid in total:  # add to the folder and each ancestor
            total[pid] += c
            pid = parents.get(pid)
    return total


def _back(path: str, notice: str = "") -> RedirectResponse:
    url = "/browse/" + quote(path.strip("/"), safe="/")
    return RedirectResponse(url + ("?notice=" + quote(notice) if notice else ""), status_code=303)


@app.post("/folder/new")
def folder_new(parent: str = Form(""), name: str = Form(...), s: Session = Depends(db), _=Depends(auth)):
    try:
        rel = jobs.create_folder(s, parent, name)
    except (ValueError, RuntimeError) as e:
        return _back(parent, str(e))
    except Exception as e:  # noqa: BLE001
        return _back(parent, "Could not create the folder: %s" % e)
    return _back(rel)


@app.post("/folder/upload")
async def folder_upload(folder: str = Form(""), files: List[UploadFile] = File(...),
                        s: Session = Depends(db), _=Depends(auth)):
    folder = smb.clean_rel(folder)
    tmp = env.uploads / ("direct-" + secrets.token_hex(6))
    tmp.mkdir(parents=True, exist_ok=True)
    saved, failed = 0, []
    for i, f in enumerate(files):
        if not f.filename:
            continue
        safe = posixpath.basename(f.filename.replace("\\", "/"))
        dest = tmp / ("%d_%s" % (i, safe))
        with open(dest, "wb") as out:
            shutil.copyfileobj(f.file, out)
        u = Upload(batch="direct", filename=safe, local_path=str(dest), status="proposed")
        s.add(u)
        s.flush()
        try:
            jobs.file_upload(s, u, folder, safe, create=False)
            saved += 1
        except Exception as e:  # noqa: BLE001
            u.status, u.error = "error", str(e)
            s.commit()
            failed.append("%s (%s)" % (safe, e))
    shutil.rmtree(tmp, ignore_errors=True)
    msg = "Uploaded %d file%s." % (saved, "" if saved == 1 else "s")
    if failed:
        msg += " Failed: " + "; ".join(failed)
    return _back(folder, msg)


@app.post("/rescan")
def rescan(path: str = Form(""), next: str = Form(""), s: Session = Depends(db), _=Depends(auth)):
    jobs.enqueue(s, "scan", payload={"path": path.strip("/")}, priority=9)
    if next.startswith("/") and not next.startswith("//"):
        return RedirectResponse(next, status_code=303)
    return RedirectResponse("/browse/" + quote(path.strip("/"), safe="/"), status_code=303)


# ------------------------------------------------------------------ search

@app.get("/search", response_class=HTMLResponse)
def search_page(request: Request, q: str = "", kind: str = "", page: int = 1,
                s: Session = Depends(db), _=Depends(auth)):
    q = q.strip()
    results, total, error = [], 0, None
    if q:
        try:
            data = search.query(q, kind or None, offset=(max(page, 1) - 1) * 30)
            total = data.get("estimatedTotalHits", 0)
            for h in data["hits"]:
                f = h.get("_formatted", {})
                results.append({
                    "id": h["id"], "name": h["name"], "folder": h.get("folder", ""),
                    "ext": h.get("ext", ""), "kind": h.get("kind", ""), "size": h.get("size", 0),
                    "mtime": h.get("mtime", 0),
                    "name_html": highlight(f.get("name", h["name"])),
                    "snippet": highlight(f.get("content", "")) if f.get("content") else "",
                })
            thumbs = set(s.scalars(select(Node.id).where(Node.id.in_([r["id"] for r in results]), Node.has_thumb)))
            for r in results:
                r["has_thumb"] = r["id"] in thumbs
        except Exception as e:  # noqa: BLE001
            error = "Search is unavailable: %s" % e
    return render(request, s, "search.html", q=q, kind=kind, results=results, total=total,
                  page=page, error=error, path="", with_tree=False)


# ------------------------------------------------------------------ document view and files

def _node(s: Session, node_id: int) -> Node:
    n = s.get(Node, node_id)
    if not n or n.is_dir:
        raise HTTPException(404)
    return n


@app.get("/doc/{node_id}", response_class=HTMLResponse)
def doc(request: Request, node_id: int, s: Session = Depends(db), _=Depends(auth)):
    n = _node(s, node_id)
    cfg = load(s)
    folder = posixpath.dirname(n.path)
    viewer = "pdf" if n.kind == "pdf" or (n.kind == "office" and n.has_preview) else n.kind
    if n.ext.lower() == "ai" and not n.has_thumb:
        viewer = "none"  # an old Illustrator file without a PDF inside cannot be shown
    text = search.content_of(n.id) if n.text_len else ""
    return render(request, s, "doc.html", path=folder, node=n, folder=folder, viewer=viewer,
                  video_type=mimetypes.guess_type(n.name)[0] or "video/mp4",
                  text=text[:20000], crumbs=breadcrumbs(folder),
                  finder=finder_url(cfg, folder) if cfg["smb_host"] else None,
                  smb_path=finder_url(cfg, n.path) if cfg["smb_host"] else "")


def _disposition(kind: str, name: str) -> str:
    return "%s; filename*=UTF-8''%s" % (kind, quote(name))


@app.get("/file/{node_id}/{mode}")
def file(request: Request, node_id: int, mode: str, s: Session = Depends(db), _=Depends(auth)):
    n = _node(s, node_id)
    if mode not in ("inline", "download"):
        raise HTTPException(404)
    if mode == "inline" and n.has_preview:
        return FileResponse(env.previews / ("%d.pdf" % n.id), media_type="application/pdf",
                            headers={"Content-Disposition": _disposition("inline", n.name + ".pdf")})
    cfg = load(s)
    if mode == "inline" and n.ext.lower() in extract.BROWSER_UNSAFE:
        return _viewable_jpeg(n, cfg)
    ctype = mimetypes.guess_type(n.name)[0] or "application/octet-stream"
    if n.ext.lower() == "ai":  # PDF inside (the thumbnail only exists when poppler could read it)
        ctype = "application/pdf" if n.has_thumb else "application/octet-stream"
    if mode == "inline" and ctype not in ("application/pdf",) and not ctype.startswith(("image/", "text/", "video/")):
        mode = "download"
    if ctype == "text/html":  # never render stored HTML in our origin
        ctype = "text/plain"
    headers = {"Content-Disposition": _disposition(mode, n.name), "Content-Length": str(n.size),
               "X-Content-Type-Options": "nosniff", "Accept-Ranges": "bytes"}
    rng = _parse_range(request.headers.get("range"), n.size)
    if rng == "bad":
        return Response(status_code=416, headers={"Content-Range": "bytes */%d" % n.size})
    if rng:
        start, end = rng
        headers["Content-Range"] = "bytes %d-%d/%d" % (start, end, n.size)
        headers["Content-Length"] = str(end - start + 1)
        return StreamingResponse(smb.stream(cfg, n.path, start, end, expect=end - start + 1), status_code=206,
                                 media_type=ctype, headers=headers)
    return StreamingResponse(smb.stream(cfg, n.path, expect=n.size), media_type=ctype, headers=headers)


def _parse_range(header: Optional[str], size: int):
    """One byte range like 'bytes=0-', 'bytes=100-199' or 'bytes=-500'. None means no range, 'bad' is unsatisfiable."""
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", (header or "").strip())
    if not m or size <= 0 or not (m.group(1) or m.group(2)):
        return None
    a, b = m.groups()
    if not a:  # suffix: the last N bytes
        start, end = max(size - int(b), 0), size - 1
    else:
        start, end = int(a), int(b) if b else size - 1
    end = min(end, size - 1)
    return "bad" if start > end or start >= size else (start, end)


def _viewable_jpeg(n: Node, cfg: dict) -> FileResponse:
    """Browsers cannot show HEIC (or TIFF), so convert once and cache next to the previews."""
    cached = env.previews / ("%d.view.jpg" % n.id)
    if not cached.exists():
        work = tempfile.mkdtemp(dir=str(env.tmp))
        try:
            src = os.path.join(work, "source." + n.ext)
            smb.download(cfg, n.path, src)
            out = os.path.join(work, "view.jpg")
            if not extract.to_jpeg(src, out):
                raise HTTPException(415, "This image could not be converted for viewing")
            shutil.move(out, str(cached))
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return FileResponse(cached, media_type="image/jpeg", headers={
        "Content-Disposition": _disposition("inline", n.name + ".jpg"), "Cache-Control": "private, max-age=86400"})


@app.get("/thumb/{node_id}")
def thumb(node_id: int, _=Depends(auth)):
    p = env.thumbs / ("%d.jpg" % node_id)
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


# ------------------------------------------------------------------ duplicates

def _dups_back(notice: str = "", kept: bool = False) -> RedirectResponse:
    url = "/duplicates" + ("?show=kept" if kept else "")
    if notice:
        url += ("&" if "?" in url else "?") + "notice=" + quote(notice)
    return RedirectResponse(url, status_code=303)


@app.get("/duplicates", response_class=HTMLResponse)
def duplicates_page(request: Request, show: str = "", notice: str = "", s: Session = Depends(db), _=Depends(auth)):
    kept = show == "kept"
    gs, total, wasted = dedupe.groups(s, kept=kept)
    done, files = dedupe.fingerprint_progress(s)
    return render(request, s, "duplicates.html", groups=gs, total=total, wasted=wasted, kept=kept,
                  kept_count=dedupe.kept_count(s), quar=dedupe.quarantine_stats(s), active=_active_dup_job(s), hashed=done, files=files, notice=notice,
                  scanning=bool(s.scalar(select(Job.id).where(Job.kind == "scan", Job.status.in_(("pending", "running"))).limit(1))),
                  quarantine=dedupe.QUARANTINE, excluded=dedupe.QUARANTINE.lower() in
                  smb.parse_excludes(load(s)["exclude_folders"]), path="", with_tree=False)


@app.post("/duplicates/resolve")
def duplicates_resolve(sha: str = Form(...), keep: int = Form(...), s: Session = Depends(db), _=Depends(auth)):
    try:
        moved = dedupe.resolve(s, sha, keep)
    except Exception as e:  # noqa: BLE001
        s.rollback()
        return _dups_back("Could not move the copies: %s" % e)
    return _dups_back("Kept one copy and moved %d to %s." % (moved, dedupe.QUARANTINE))


def _active_dup_job(s: Session):
    """The running or queued bulk job, or the newest finished one if it was started in the last minute."""
    return s.scalars(select(Job).where(Job.kind.in_(("resolve_dups", "purge_dups")),
                                       Job.status.in_(("pending", "running"))).order_by(Job.id.desc()).limit(1)).first()


@app.post("/duplicates/purge")
def duplicates_purge(s: Session = Depends(db), _=Depends(auth)):
    if not _active_dup_job(s):
        jobs.enqueue(s, "purge_dups", priority=9)
    return RedirectResponse("/duplicates", status_code=303)


@app.get("/duplicates/progress", response_class=HTMLResponse)
def duplicates_progress(request: Request, s: Session = Depends(db), _=Depends(auth)):
    job = s.scalars(select(Job).where(Job.kind.in_(("resolve_dups", "purge_dups"))).order_by(Job.id.desc()).limit(1)).first()
    if not job or job.status in ("pending", "running"):
        return templates.TemplateResponse(request, "_dup_progress.html", {"job": job})
    p = job.payload or {}
    if job.status == "failed":
        msg = "The job failed: %s" % job.error
    elif job.kind == "purge_dups":
        msg = "Deleted %d moved duplicate%s for good." % (p.get("deleted", 0), "" if p.get("deleted", 0) == 1 else "s")
    else:
        msg = "Resolved %d group%s and moved %d cop%s to %s." % (
            p.get("total", 0) - p.get("failed", 0), "" if p.get("total", 0) - p.get("failed", 0) == 1 else "s",
            p.get("moved", 0), "y" if p.get("moved", 0) == 1 else "ies", dedupe.QUARANTINE)
        if p.get("failed"):
            msg += " %d group%s could not be moved: %s" % (p["failed"], "" if p["failed"] == 1 else "s", p.get("error", ""))
    return Response(status_code=200, headers={"HX-Redirect": "/duplicates?notice=" + quote(msg)})


@app.post("/duplicates/keep")
def duplicates_keep(sha: str = Form(...), s: Session = Depends(db), _=Depends(auth)):
    dedupe.keep_all(s, sha)
    return _dups_back("Kept all copies. You can review this group again under Kept.")


@app.post("/duplicates/review")
def duplicates_review(sha: str = Form(...), s: Session = Depends(db), _=Depends(auth)):
    dedupe.review_again(s, sha)
    return _dups_back("Group is back in the review list.", kept=True)


@app.post("/duplicates/resolve-all")
def duplicates_resolve_all(s: Session = Depends(db), _=Depends(auth)):
    if not _active_dup_job(s):
        gs, _n, _w = dedupe.groups(s, limit=200)
        if gs:
            jobs.enqueue(s, "resolve_dups", payload={"pairs": [[g.sha, g.keep] for g in gs], "total": len(gs), "done": 0},
                         priority=9)
    return RedirectResponse("/duplicates", status_code=303)


# ------------------------------------------------------------------ system status

def _ago(when) -> str:
    if not when:
        return "never"
    secs = int((dt.datetime.now(dt.timezone.utc) - when).total_seconds())
    return _dur(secs) + " ago" if secs >= 5 else "just now"


def _dur(secs) -> str:
    secs = int(secs)
    if secs >= 172800:
        return "%d days" % round(secs / 86400)
    if secs < 90:
        return "%ds" % secs
    if secs < 5400:
        return "%d min" % round(secs / 60)
    if secs < 172800:
        return "%.1f h" % (secs / 3600)
    return "%d days" % round(secs / 86400)


def _until(when) -> str:
    if not when:
        return "manual only"
    secs = int((when - dt.datetime.now(dt.timezone.utc)).total_seconds())
    return "any moment" if secs <= 5 else "in " + _dur(secs)


templates.env.filters["until"] = _until
def _dups_of(u) -> list:
    """Files already on the NAS with the same content as an upload, for the warning on its card."""
    if not getattr(u, "sha256", None) or u.status not in ("proposed", "needs_create"):
        return []
    with SessionLocal() as s:
        rows = s.execute(select(Node.id, Node.path).where(Node.sha256 == u.sha256, ~Node.is_dir)
                         .order_by(Node.path).limit(5)).all()
    return [{"id": r.id, "path": r.path} for r in rows]


templates.env.globals["dups_of"] = _dups_of
templates.env.filters["ago"] = _ago
templates.env.filters["dur"] = _dur


def system_stats(s: Session) -> dict:
    cfg = load(s)
    now_ = dt.datetime.now(dt.timezone.utc)
    by_status = dict(s.execute(select(Node.status, func.count()).where(~Node.is_dir).group_by(Node.status)).all())
    total = sum(by_status.values())
    done, pending = by_status.get("done", 0), by_status.get("pending", 0)
    folders = s.scalar(select(func.count()).select_from(Node).where(Node.is_dir, Node.path != ""))
    recent = s.scalar(select(func.count()).select_from(Node).where(
        ~Node.is_dir, Node.indexed_at > now_ - dt.timedelta(minutes=5)))
    per_min = recent / 5.0
    eta = (pending / per_min * 60) if per_min > 0 and pending else None
    jobs_by = dict(s.execute(select(Job.status, func.count()).group_by(Job.status)).all())
    running = s.execute(
        select(Job.kind, Job.started_at, Node.path).outerjoin(Node, Node.id == Job.node_id)
        .where(Job.status == "running").order_by(Job.started_at).limit(8)).all()
    last_scan = s.scalars(select(Job).where(Job.kind == "scan").order_by(Job.id.desc()).limit(1)).first()
    interval = get_int(cfg, "scan_interval_min") * 60
    next_scan = None
    if last_scan and interval > 0:
        next_scan = last_scan.created_at + dt.timedelta(seconds=interval)
    errors = s.scalars(select(Node).where(Node.status == "error").order_by(Node.indexed_at.desc()).limit(8)).all()
    failed_jobs = s.scalars(select(Job).where(Job.status == "failed").order_by(Job.id.desc()).limit(5)).all()
    hb = s.get(Setting, "_heartbeat")
    hb_age = None
    if hb:
        try:
            hb_age = time.time() - float(hb.value)
        except ValueError:
            pass
    try:
        meili = search.stats()
        meili_docs, meili_busy, meili_err = meili.get("numberOfDocuments", 0), meili.get("isIndexing", False), None
    except Exception as e:  # noqa: BLE001
        meili_docs, meili_busy, meili_err = None, False, str(e)
    du = shutil.disk_usage(env.data_dir)
    return {
        "configured": bool(cfg["smb_host"] and cfg["smb_share"]),
        "total": total, "done": done, "pending": pending, "error": by_status.get("error", 0),
        "skipped": by_status.get("skipped", 0), "folders": folders,
        "pct": int(100 * done / total) if total else 0,
        "per_min": per_min, "eta": eta, "jobs": jobs_by, "running": running,
        "last_scan": last_scan, "next_scan": next_scan, "errors": errors, "failed_jobs": failed_jobs,
        "worker_age": hb_age, "worker_ok": hb_age is not None and hb_age < 60,
        "meili_docs": meili_docs, "meili_busy": meili_busy, "meili_err": meili_err,
        "disk_free_gb": du.free / 1e9, "disk_total_gb": du.total / 1e9,
        "hashed": dedupe.fingerprint_progress(s)[0],
        "dup_groups": dedupe.groups(s, limit=0)[1:],
        "dup_job": s.scalars(select(Job).where(Job.kind.in_(("resolve_dups", "purge_dups", "cleanup_dups")))
                             .order_by(Job.id.desc()).limit(1)).first(),
        "hash_jobs": s.scalar(select(func.count()).select_from(Job).where(
            Job.kind == "hash", Job.status.in_(("pending", "running")))),
        "quar": dedupe.quarantine_stats(s),
        "excludes": [e.strip() for e in re.split(r"[\n,]", cfg["exclude_folders"]) if e.strip()],
        "interval_min": get_int(cfg, "scan_interval_min"),
    }


@app.get("/system", response_class=HTMLResponse)
def system_page(request: Request, s: Session = Depends(db), _=Depends(auth)):
    return render(request, s, "system.html", st=system_stats(s), path="", with_tree=False)


@app.get("/system/panel", response_class=HTMLResponse)
def system_panel(request: Request, s: Session = Depends(db), _=Depends(auth)):
    return templates.TemplateResponse(request, "_system_panel.html", {"st": system_stats(s)})


# ------------------------------------------------------------------ settings

FIELDS = [k for k in DEFAULTS]


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, saved: int = 0, s: Session = Depends(db), _=Depends(auth)):
    cfg = load(s)
    counts = dict(s.execute(select(Node.status, func.count()).where(~Node.is_dir).group_by(Node.status)).all())
    jobs_ = dict(s.execute(select(Job.status, func.count()).group_by(Job.status)).all())
    return render(request, s, "settings.html", cfg=cfg, secret_keys=SECRET_KEYS, saved=saved,
                  counts=counts, jobs=jobs_, path="", result=None)


@app.post("/settings")
async def settings_save(request: Request, s: Session = Depends(db), _=Depends(auth)):
    form = await request.form()
    updates = {}
    for k in FIELDS:
        if k not in form:
            continue
        v = str(form[k]).strip() if k != "filing_prompt" else str(form[k]).replace("\r\n", "\n")
        if k in SECRET_KEYS and not v:
            continue  # blank means keep
        updates[k] = v
    before = load(s)["exclude_folders"]
    save(s, updates)
    if "exclude_folders" in updates and updates["exclude_folders"] != before:
        jobs.enqueue(s, "scan", priority=9)  # apply the new exclusions right away
    return RedirectResponse("/settings?saved=1", status_code=303)


@app.post("/settings/test/{what}", response_class=HTMLResponse)
def settings_test(what: str, s: Session = Depends(db), _=Depends(auth)):
    cfg = load(s)
    try:
        msg = smb.test(cfg) if what == "smb" else ai.test(cfg)
        return HTMLResponse('<p class="ok">%s</p>' % escape(msg))
    except Exception as e:  # noqa: BLE001
        return HTMLResponse('<p class="bad">%s</p>' % escape("%s: %s" % (type(e).__name__, e)))


@app.post("/settings/retry-failed")
def retry_failed(next: str = Form(""), s: Session = Depends(db), _=Depends(auth)):
    ids = list(s.scalars(select(Node.id).where(Node.status == "error")))
    for i in ids:
        jobs.enqueue(s, "index", node_id=i)
    s.query(Node).filter(Node.status == "error").update({"status": "pending"})
    s.commit()
    if next.startswith("/") and not next.startswith("//"):
        return RedirectResponse(next, status_code=303)
    return RedirectResponse("/settings?saved=1", status_code=303)


# ------------------------------------------------------------------ Google Drive sync

def _g_connected(cfg: dict) -> bool:
    return bool(cfg["google_client_id"] and cfg["google_client_secret"] and cfg["google_refresh_token"])


def _g_api(cfg: dict) -> "gdrive.Api":
    return gdrive.Api(cfg["google_client_id"], cfg["google_client_secret"], cfg["google_refresh_token"])


def _gsync_busy(s: Session) -> set:
    return {j.payload.get("pair_id") for j in s.scalars(
        select(Job).where(Job.kind == "gsync", Job.status.in_(("pending", "running")))) if j.payload}


@app.get("/sync", response_class=HTMLResponse)
def sync_page(request: Request, msg: str = "", s: Session = Depends(db), _=Depends(auth)):
    cfg = load(s)
    pairs = list(s.scalars(select(SyncPair).order_by(SyncPair.id)))
    counts = dict(s.execute(select(SyncItem.pair_id, func.count()).where(~SyncItem.is_dir).group_by(SyncItem.pair_id)).all())
    nas_dirs = list(s.scalars(select(Node.path).where(Node.is_dir, Node.path != "", ~Node.path.like("%/%/%/%"))
                              .order_by(Node.path)))
    return render(request, s, "sync.html", cfg=cfg, connected=_g_connected(cfg), pairs=pairs, counts=counts,
                  busy=_gsync_busy(s), msg=msg, nas_dirs=nas_dirs, path="",
                  auth_link=gdrive.auth_url(cfg["google_client_id"]) if cfg["google_client_id"] else "",
                  has_client=bool(cfg["google_client_id"] and cfg["google_client_secret"]), redirect=gdrive.REDIRECT)


def _sync_back(msg: str):
    return RedirectResponse("/sync?msg=" + quote(msg), status_code=303)


@app.post("/sync/credentials")
def sync_credentials(google_client_id: str = Form(""), google_client_secret: str = Form(""),
                     gsync_interval_min: str = Form("60"), s: Session = Depends(db), _=Depends(auth)):
    upd = {"google_client_id": google_client_id.strip(), "gsync_interval_min": gsync_interval_min.strip() or "60"}
    if google_client_secret.strip():
        upd["google_client_secret"] = google_client_secret.strip()
    old = load(s)
    if upd["google_client_id"] != old["google_client_id"]:
        upd["google_refresh_token"] = ""  # a different Google app needs a new login
    save(s, upd)
    return _sync_back("Saved.")


@app.post("/sync/connect")
def sync_connect(code: str = Form(""), s: Session = Depends(db), _=Depends(auth)):
    cfg = load(s)
    try:
        token = gdrive.exchange_code(cfg["google_client_id"], cfg["google_client_secret"], code)
        save(s, {"google_refresh_token": token})
    except Exception as e:  # noqa: BLE001
        return _sync_back("Could not connect: %s" % e)
    return _sync_back("Connected to Google Drive.")


@app.post("/sync/disconnect")
def sync_disconnect(s: Session = Depends(db), _=Depends(auth)):
    save(s, {"google_refresh_token": ""})
    return _sync_back("Disconnected. Your pairs and their history are kept.")


@app.post("/sync/test", response_class=HTMLResponse)
def sync_test(s: Session = Depends(db), _=Depends(auth)):
    try:
        who = _g_api(load(s)).about()
        return HTMLResponse('<p class="ok">%s</p>' % escape("Connected as %s." % who))
    except Exception as e:  # noqa: BLE001
        return HTMLResponse('<p class="bad">%s</p>' % escape("%s: %s" % (type(e).__name__, e)))


@app.get("/sync/folders", response_class=HTMLResponse)
def sync_folders(request: Request, parent: str = "root", name: str = "My Drive", s: Session = Depends(db), _=Depends(auth)):
    """The folder picker: the sub folders of one Drive folder."""
    try:
        folders = _g_api(load(s)).folders(parent)
    except Exception as e:  # noqa: BLE001
        return HTMLResponse('<p class="bad">%s</p>' % escape(str(e)))
    return templates.TemplateResponse(request, "_sync_folders.html", {"folders": folders, "parent": parent, "pname": name})


@app.post("/sync/pairs")
def sync_pair_add(name: str = Form(""), drive_folder_id: str = Form(""), drive_folder_name: str = Form(""),
                  nas_path: str = Form(""), s: Session = Depends(db), _=Depends(auth)):
    nas_path = smb.clean_rel(nas_path.strip().strip("/"))
    if not drive_folder_id.strip():
        return _sync_back("Choose a Google Drive folder first.")
    if not nas_path:
        return _sync_back("Fill in the NAS folder, for example Officieel/AE20.")
    cfg = load(s)
    try:
        if smb.exists(cfg, nas_path) is False:
            smb.makedirs(cfg, nas_path)
    except Exception as e:  # noqa: BLE001
        return _sync_back("The NAS folder is not usable: %s" % e)
    pair = SyncPair(name=(name.strip() or drive_folder_name or nas_path)[:100], drive_folder_id=drive_folder_id.strip(),
                    drive_folder_name=drive_folder_name.strip(), nas_path=nas_path)
    s.add(pair)
    s.commit()
    return _sync_back("Added. Press Preview to see what a first sync would do before anything is copied.")


def _pair(s: Session, pair_id: int) -> SyncPair:
    pair = s.get(SyncPair, pair_id)
    if pair is None:
        raise HTTPException(404)
    return pair


@app.post("/sync/pairs/{pair_id}/run")
def sync_pair_run(pair_id: int, dry: str = Form(""), s: Session = Depends(db), _=Depends(auth)):
    _pair(s, pair_id)
    if not _g_connected(load(s)):
        return _sync_back("Connect Google Drive first.")
    if pair_id not in _gsync_busy(s):
        jobs.enqueue(s, "gsync", payload={"pair_id": pair_id, "dry": bool(dry)}, priority=8)
    return _sync_back("Preview started." if dry else "Sync started.")


@app.post("/sync/pairs/{pair_id}/toggle")
def sync_pair_toggle(pair_id: int, s: Session = Depends(db), _=Depends(auth)):
    pair = _pair(s, pair_id)
    pair.enabled = not pair.enabled
    s.commit()
    return _sync_back("Paused." if not pair.enabled else "Resumed.")


@app.post("/sync/pairs/{pair_id}/delete")
def sync_pair_delete(pair_id: int, s: Session = Depends(db), _=Depends(auth)):
    pair = _pair(s, pair_id)
    s.query(SyncItem).filter(SyncItem.pair_id == pair.id).delete()
    s.delete(pair)
    s.commit()
    return _sync_back("Removed. No files were touched on either side.")


# ------------------------------------------------------------------ upload and AI filing

@app.get("/upload", response_class=HTMLResponse)
def upload_page(request: Request, s: Session = Depends(db), _=Depends(auth)):
    cfg = load(s)
    warnings = []
    if not cfg["smb_host"] or not cfg["smb_share"]:
        warnings.append("No NAS is configured yet, so approved files cannot be saved. Set it up in Settings first.")
    elif not s.scalar(select(Node.id).where(Node.is_dir, Node.path != "").limit(1)):
        warnings.append("The folder index is empty. Press Rescan in Settings first, otherwise the AI cannot see your folders.")
    return render(request, s, "upload.html", path="", warnings=warnings)


@app.post("/upload")
async def upload(files: List[UploadFile] = File(...), s: Session = Depends(db), _=Depends(auth)):
    batch = secrets.token_hex(8)
    folder = env.uploads / batch
    folder.mkdir(parents=True, exist_ok=True)
    count = 0
    for f in files:
        if not f.filename:
            continue
        safe = posixpath.basename(f.filename.replace("\\", "/"))
        dest = folder / ("%d_%s" % (count, safe))
        with open(dest, "wb") as out:
            shutil.copyfileobj(f.file, out)
        u = Upload(batch=batch, filename=safe, local_path=str(dest))
        s.add(u)
        s.flush()
        jobs.enqueue(s, "analyze_upload", payload={"upload_id": u.id}, priority=10)
        count += 1
    s.commit()
    if not count:
        return RedirectResponse("/upload", status_code=303)
    return RedirectResponse("/upload/%s" % batch, status_code=303)


def _batch_ctx(s: Session, batch: str):
    ups = s.scalars(select(Upload).where(Upload.batch == batch).order_by(Upload.id)).all()
    if not ups:
        raise HTTPException(404)
    folders = list(s.scalars(select(Node.path).where(Node.is_dir, Node.path != "").order_by(Node.path).limit(8000)))
    return ups, folders


@app.get("/upload/{batch}", response_class=HTMLResponse)
def upload_batch(request: Request, batch: str, s: Session = Depends(db), _=Depends(auth)):
    ups, folders = _batch_ctx(s, batch)
    busy = any(u.status == "analyzing" for u in ups)
    return render(request, s, "upload_batch.html", batch=batch, ups=ups, folders=folders, busy=busy, path="")


def _card(request: Request, s: Session, u: Upload):
    return templates.TemplateResponse(request, "_upload_card.html", {"u": u, "quote": quote})


@app.get("/upload/card/{upload_id}", response_class=HTMLResponse)
def upload_card(request: Request, upload_id: int, s: Session = Depends(db), _=Depends(auth)):
    return _card(request, s, s.get(Upload, upload_id) or _404())


def _404():
    raise HTTPException(404)


def _approve(s: Session, u: Upload, folder: str, name: str, create: bool) -> None:
    if u.status not in ("proposed", "needs_create"):
        return
    u.folder, u.new_name = smb.clean_rel(folder), name
    try:
        jobs.file_upload(s, u, u.folder, name, create)
    except FileNotFoundError:
        u.status = "needs_create"
        s.commit()
    except Exception as e:  # noqa: BLE001
        u.status, u.error = "proposed", "Could not save: %s" % e
        s.commit()


@app.post("/upload/card/{upload_id}/approve", response_class=HTMLResponse)
def upload_approve(request: Request, upload_id: int, folder: str = Form(""), name: str = Form(""),
                   create: int = Form(0), s: Session = Depends(db), _=Depends(auth)):
    u = s.get(Upload, upload_id) or _404()
    try:
        _approve(s, u, folder, name or u.filename, bool(create))
    except ValueError as e:
        u.error = str(e)
        s.commit()
    return _card(request, s, u)


@app.post("/upload/card/{upload_id}/reset", response_class=HTMLResponse)
def upload_reset(request: Request, upload_id: int, s: Session = Depends(db), _=Depends(auth)):
    u = s.get(Upload, upload_id) or _404()
    if u.status == "needs_create":
        u.status = "proposed"
        s.commit()
    return _card(request, s, u)


@app.post("/upload/card/{upload_id}/cancel", response_class=HTMLResponse)
def upload_cancel(request: Request, upload_id: int, s: Session = Depends(db), _=Depends(auth)):
    u = s.get(Upload, upload_id) or _404()
    if u.status != "filed":
        u.status = "cancelled"
        s.commit()
        Path(u.local_path).unlink(missing_ok=True)
    return _card(request, s, u)


@app.post("/upload/{batch}/approve-all")
def upload_approve_all(batch: str, s: Session = Depends(db), _=Depends(auth)):
    for u in s.scalars(select(Upload).where(Upload.batch == batch, Upload.status == "proposed")):
        try:
            _approve(s, u, u.folder, u.new_name or u.filename, False)
        except ValueError:
            pass
    return RedirectResponse("/upload/%s" % batch, status_code=303)
