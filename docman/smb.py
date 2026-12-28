"""Thin wrapper around smbprotocol's high level `smbclient` API. All paths are relative to the configured root."""
import os
import hashlib
import posixpath
import re
import threading
from typing import Iterator, Optional, Tuple

import smbclient

CHUNK = 1024 * 1024
IGNORED = {
    "@eaDir", "#recycle", "$RECYCLE.BIN", "System Volume Information",
    ".DS_Store", "Thumbs.db", "desktop.ini", "@Recycle", ".Trash",
}

_lock = threading.Lock()
_registered = None


def _ensure(cfg: dict) -> None:
    global _registered
    key = (cfg["smb_host"], cfg["smb_port"], cfg["smb_user"], cfg["smb_password"])
    with _lock:
        if _registered == key:
            return
        smbclient.reset_connection_cache()
        smbclient.register_session(
            cfg["smb_host"],
            username=cfg["smb_user"] or None,
            password=cfg["smb_password"] or None,
            port=int(cfg["smb_port"] or 445),
            connection_timeout=30,
        )
        _registered = key


def clean_rel(rel: str) -> str:
    """Normalise a user or AI supplied relative path and block traversal."""
    parts = [p for p in rel.replace("\\", "/").split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError("path traversal is not allowed")
    return "/".join(parts)


def unc(cfg: dict, rel: str = "") -> str:
    rel = clean_rel(rel)
    root = clean_rel(cfg["smb_root"])
    tail = "/".join(p for p in (root, rel) if p).replace("/", "\\")
    base = "\\\\%s\\%s" % (cfg["smb_host"], cfg["smb_share"].strip("\\/"))
    return base + ("\\" + tail if tail else "")


def is_ignored(name: str) -> bool:
    return name in IGNORED or name.startswith("~$") or name.startswith("._")


def parse_excludes(raw: str) -> list:
    """One entry per line or comma. A bare name matches a folder of that name at any depth,
    an entry with a slash matches that exact path relative to the root. Case insensitive."""
    items = [p.strip().strip("/").lower() for p in re.split(r"[\n,]", raw or "")]
    return [p for p in items if p]


def is_excluded(path: str, name: str, patterns: list) -> bool:
    path, name = path.lower(), name.lower()
    return any((path == p) if "/" in p else (name == p) for p in patterns)


def scandir(cfg: dict, rel: str = "") -> Iterator[Tuple[str, bool, int, float]]:
    _ensure(cfg)
    for e in smbclient.scandir(unc(cfg, rel)):
        if is_ignored(e.name):
            continue
        try:
            st = e.stat()
            yield e.name, e.is_dir(), int(st.st_size), float(st.st_mtime)
        except OSError:
            continue


def download(cfg: dict, rel: str, dest: str) -> None:
    _ensure(cfg)
    with smbclient.open_file(unc(cfg, rel), mode="rb") as src, open(dest, "wb") as out:
        while True:
            buf = src.read(CHUNK)
            if not buf:
                break
            out.write(buf)


def reconnect(cfg: dict) -> None:
    """Drop the cached SMB connection and open a fresh one. A long running process can end up with a
    dead connection (NAS reboot, idle timeout) that fails or silently returns nothing."""
    global _registered
    with _lock:
        _registered = None
    _ensure(cfg)


def _read(cfg: dict, rel: str, start: int, end: Optional[int]) -> Iterator[bytes]:
    with smbclient.open_file(unc(cfg, rel), mode="rb") as src:
        if start:
            src.seek(start)
        left = None if end is None else end - start + 1
        while left is None or left > 0:
            buf = src.read(CHUNK if left is None else min(CHUNK, left))
            if not buf:
                break
            if left is not None:
                left -= len(buf)
            yield buf


def stream(cfg: dict, rel: str, start: int = 0, end: Optional[int] = None, expect: int = 0) -> Iterator[bytes]:
    """Yield the file, or bytes start..end inclusive. Ranges let browsers seek inside videos.
    `expect` is how many bytes the caller promised. When the first read fails or returns nothing
    although bytes were expected, the connection is renewed and the read is tried once more."""
    _ensure(cfg)
    for attempt in (1, 2):
        sent = False
        try:
            for buf in _read(cfg, rel, start, end):
                sent = True
                yield buf
            if sent or not expect or attempt == 2:
                return
        except Exception:
            if sent or attempt == 2:
                raise
        reconnect(cfg)


def sha256_of(cfg: dict, rel: str) -> str:
    h = hashlib.sha256()
    for buf in stream(cfg, rel):
        h.update(buf)
    return h.hexdigest()


def move(cfg: dict, src: str, dst: str) -> None:
    """Move within the share. Never overwrites: the destination must not exist.

    Tries a plain rename first. Some servers refuse it, so the fallback copies the file, checks that the copy
    has the same SHA-256, and only then removes the original. If anything fails the original stays.
    """
    _ensure(cfg)
    if exists(cfg, dst):
        raise FileExistsError(dst)
    smbclient.makedirs(unc(cfg, posixpath.dirname(clean_rel(dst))), exist_ok=True)
    try:
        smbclient.rename(unc(cfg, src), unc(cfg, dst))
        return
    except OSError:
        pass
    want = sha256_of(cfg, src)
    with smbclient.open_file(unc(cfg, dst), mode="xb") as out:
        for buf in stream(cfg, src):
            out.write(buf)
    if sha256_of(cfg, dst) != want:
        smbclient.remove(unc(cfg, dst))
        raise IOError("Copy did not match the original, nothing was moved")
    try:
        smbclient.remove(unc(cfg, src))
    except OSError:
        try:  # could not remove the original, so do not leave a second copy behind
            smbclient.remove(unc(cfg, dst))
        except OSError:
            pass
        raise


def remove(cfg: dict, rel: str) -> None:
    _ensure(cfg)
    smbclient.remove(unc(cfg, rel))


def rmdir_if_empty(cfg: dict, rel: str) -> bool:
    _ensure(cfg)
    try:
        smbclient.rmdir(unc(cfg, rel))
        return True
    except OSError:
        return False


def exists(cfg: dict, rel: str) -> bool:
    _ensure(cfg)
    return smbclient.path.exists(unc(cfg, rel))


def makedirs(cfg: dict, rel: str) -> None:
    _ensure(cfg)
    smbclient.makedirs(unc(cfg, rel), exist_ok=True)


def unique_name(cfg: dict, folder: str, name: str) -> str:
    stem, ext = posixpath.splitext(name)
    candidate, i = name, 1
    while exists(cfg, posixpath.join(folder, candidate)):
        candidate = "%s (%d)%s" % (stem, i, ext)
        i += 1
    return candidate


def upload(cfg: dict, rel: str, local: str) -> None:
    _ensure(cfg)
    # mode "xb" fails when the file already exists, so we never overwrite
    with open(local, "rb") as src, smbclient.open_file(unc(cfg, rel), mode="xb") as out:
        while True:
            buf = src.read(CHUNK)
            if not buf:
                break
            out.write(buf)


def stat_path(cfg: dict, rel: str) -> Tuple[int, float]:
    """(size, mtime) of one file."""
    _ensure(cfg)
    st = smbclient.stat(unc(cfg, rel))
    return st.st_size, st.st_mtime


def write_stream(cfg: dict, rel: str, chunks: Iterator[bytes]) -> None:
    """Write a file from chunks through a temporary name, then put it in place (replacing an older copy).
    A broken transfer therefore never leaves a half written file under the real name."""
    _ensure(cfg)
    rel = clean_rel(rel)
    smbclient.makedirs(unc(cfg, posixpath.dirname(rel)), exist_ok=True)
    tmp = rel + ".gsync-tmp"
    try:
        with smbclient.open_file(unc(cfg, tmp), mode="wb") as out:
            for buf in chunks:
                out.write(buf)
        if exists(cfg, rel):
            smbclient.remove(unc(cfg, rel))
        smbclient.rename(unc(cfg, tmp), unc(cfg, rel))
    except Exception:
        try:
            smbclient.remove(unc(cfg, tmp))
        except OSError:
            pass
        raise


def test(cfg: dict) -> str:
    """Return a short human readable result, raise on failure."""
    _ensure(cfg)
    n = sum(1 for _ in scandir(cfg, ""))
    return "Connected. %d entries in the root folder." % n
