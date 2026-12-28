"""Google Drive over its plain REST API (v3) with an OAuth refresh token. No Google client library needed."""
from __future__ import annotations

import datetime as dt
import logging
import os
import time
from typing import Dict, Iterator, List, Optional
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from .gsync import DItem, safe_name
from . import smb

log = logging.getLogger("docman.gdrive")

API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3"
AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/drive"
REDIRECT = "http://localhost:8765/"  # nothing listens here: the browser shows an error and the address bar holds the code
FOLDER = "application/vnd.google-apps.folder"
FIELDS = "id,name,mimeType,size,md5Checksum,modifiedTime"


class DriveError(RuntimeError):
    pass


def auth_url(client_id: str) -> str:
    return AUTH + "?" + urlencode({
        "client_id": client_id, "redirect_uri": REDIRECT, "response_type": "code",
        "scope": SCOPE, "access_type": "offline", "prompt": "consent",
    })


def code_from(text: str) -> str:
    """Accept the bare code or the whole address the browser ended up on."""
    text = text.strip()
    if "code=" in text:
        q = parse_qs(urlparse(text).query)
        return (q.get("code") or [""])[0]
    return text


def exchange_code(client_id: str, client_secret: str, code: str) -> str:
    """Trade the one time code for a refresh token."""
    r = httpx.post(TOKEN, data={"code": code_from(code), "client_id": client_id, "client_secret": client_secret,
                                "redirect_uri": REDIRECT, "grant_type": "authorization_code"}, timeout=30)
    data = r.json()
    if r.status_code != 200 or not data.get("refresh_token"):
        raise DriveError(data.get("error_description") or data.get("error") or "Google did not return a refresh token")
    return data["refresh_token"]


def _ts(v: str) -> float:
    try:
        return dt.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return 0.0


class Api:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str):
        self.cid, self.secret, self.refresh = client_id, client_secret, refresh_token
        self._token, self._until = "", 0.0
        self.http = httpx.Client(timeout=httpx.Timeout(60, read=300))

    def token(self) -> str:
        if self._token and time.time() < self._until - 60:
            return self._token
        r = self.http.post(TOKEN, data={"client_id": self.cid, "client_secret": self.secret,
                                        "refresh_token": self.refresh, "grant_type": "refresh_token"})
        data = r.json()
        if r.status_code != 200:
            raise DriveError("Google login failed: %s" % (data.get("error_description") or data.get("error") or r.status_code))
        self._token, self._until = data["access_token"], time.time() + int(data.get("expires_in", 3600))
        return self._token

    def call(self, method: str, url: str, **kw) -> httpx.Response:
        for attempt in range(5):
            headers = dict(kw.pop("headers", {}) or {})
            headers["Authorization"] = "Bearer " + self.token()
            r = self.http.request(method, url, headers=headers, **kw)
            if r.status_code == 401:
                self._token = ""
            elif r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 ** attempt)
            else:
                break
        if r.status_code >= 400:
            raise DriveError("Drive %s %s: %s %s" % (method, url.split("?")[0].rsplit("/", 1)[-1], r.status_code, r.text[:300]))
        return r

    def list(self, q: str) -> List[dict]:
        out, token = [], ""
        while True:
            params = {"q": q, "fields": "nextPageToken,files(%s)" % FIELDS, "pageSize": 1000,
                      "supportsAllDrives": "true", "includeItemsFromAllDrives": "true", "orderBy": "name"}
            if token:
                params["pageToken"] = token
            data = self.call("GET", API + "/files", params=params).json()
            out += data.get("files", [])
            token = data.get("nextPageToken", "")
            if not token:
                return out

    def folders(self, parent: str) -> List[dict]:
        """Sub folders of `parent` ('root' is My Drive), for the folder picker."""
        return self.list("'%s' in parents and mimeType='%s' and trashed=false" % (parent, FOLDER))

    def folder_name(self, folder_id: str) -> str:
        r = self.call("GET", API + "/files/" + folder_id, params={"fields": "id,name", "supportsAllDrives": "true"})
        return r.json().get("name", "")

    def about(self) -> str:
        r = self.call("GET", API + "/about", params={"fields": "user(emailAddress)"})
        return r.json().get("user", {}).get("emailAddress", "")

    def _upload(self, method: str, url: str, meta: dict, local: str) -> dict:
        size = os.path.getsize(local)
        init = self.call(method, url, params={"uploadType": "resumable", "supportsAllDrives": "true", "fields": FIELDS},
                         json=meta, headers={"X-Upload-Content-Length": str(size)})
        session = init.headers["Location"]
        with open(local, "rb") as fh:
            r = self.http.put(session, content=fh, headers={"Content-Length": str(size)})
        if r.status_code >= 400:
            raise DriveError("Drive upload failed: %s %s" % (r.status_code, r.text[:300]))
        return r.json()


class DriveFolder:
    """The Drive side of one pair: everything below one folder."""

    def __init__(self, api: Api, root_id: str):
        self.api, self.root = api, root_id
        self.dirs: Dict[str, str] = {"": root_id}  # relative path to folder id

    def tree(self) -> Dict[str, DItem]:
        out: Dict[str, DItem] = {}
        self.dirs = {"": self.root}
        queue = [("", self.root)]
        while queue:
            rel, fid = queue.pop(0)
            taken = set()
            for f in sorted(self.api.list("'%s' in parents and trashed=false" % fid), key=lambda f: f["id"]):
                if f["mimeType"].startswith("application/vnd.google-apps.") and f["mimeType"] != FOLDER:
                    continue  # Docs, Sheets and the like have no file on disk, they are not synced
                name = safe_name(f["name"])
                if smb.is_ignored(name):
                    continue
                if name in taken:  # Drive allows two items with one name, a NAS does not
                    name = "%s (%s)" % (name, f["id"][:6])
                taken.add(name)
                path = rel + "/" + name if rel else name
                is_dir = f["mimeType"] == FOLDER
                out[f["id"]] = DItem(id=f["id"], path=path, is_dir=is_dir, size=int(f.get("size", 0) or 0),
                                     md5=f.get("md5Checksum", ""), modified=_ts(f.get("modifiedTime", "")))
                if is_dir:
                    self.dirs[path] = f["id"]
                    queue.append((path, f["id"]))
        return out

    def ensure_dir(self, rel: str) -> str:
        if rel in self.dirs:
            return self.dirs[rel]
        parent = self.ensure_dir(os.path.dirname(rel))
        r = self.api.call("POST", API + "/files", params={"supportsAllDrives": "true", "fields": FIELDS},
                          json={"name": os.path.basename(rel), "mimeType": FOLDER, "parents": [parent]})
        self.dirs[rel] = r.json()["id"]
        return self.dirs[rel]

    def download(self, file_id: str) -> Iterator[bytes]:
        for attempt in (1, 2):
            sent = False
            try:
                with self.api.http.stream("GET", API + "/files/" + file_id,
                                          params={"alt": "media", "supportsAllDrives": "true"},
                                          headers={"Authorization": "Bearer " + self.api.token()}) as r:
                    if r.status_code >= 400:
                        raise DriveError("Drive download failed: %s" % r.status_code)
                    for chunk in r.iter_bytes(1024 * 1024):
                        sent = True
                        yield chunk
                return
            except (httpx.TransportError, DriveError):
                if sent or attempt == 2:
                    raise

    def _item(self, f: dict) -> DItem:
        return DItem(id=f["id"], path="", is_dir=False, size=int(f.get("size", 0) or 0),
                     md5=f.get("md5Checksum", ""), modified=_ts(f.get("modifiedTime", "")))

    def upload_new(self, parent_id: str, name: str, local: str) -> DItem:
        return self._item(self.api._upload("POST", UPLOAD + "/files", {"name": name, "parents": [parent_id]}, local))

    def upload_update(self, file_id: str, local: str) -> DItem:
        return self._item(self.api._upload("PATCH", UPLOAD + "/files/" + file_id, {}, local))

    def move(self, file_id: str, new_name: str, new_parent: str) -> None:
        meta = self.api.call("GET", API + "/files/" + file_id, params={"fields": "parents", "supportsAllDrives": "true"}).json()
        old = ",".join(meta.get("parents", []))
        self.api.call("PATCH", API + "/files/" + file_id, json={"name": new_name},
                      params={"addParents": new_parent, "removeParents": old, "supportsAllDrives": "true"})

    def trash(self, file_id: str) -> None:
        self.api.call("PATCH", API + "/files/" + file_id, json={"trashed": True}, params={"supportsAllDrives": "true"})
